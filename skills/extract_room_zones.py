"""Pass 0: semantic zoning from room markers (TEXT/MTEXT).

Reads room labels already present in the drawing and classifies zones:
  1.xx  -> service zone (staircase / lift shaft): interior lines ignored
  0.xx  -> room (zones validated against wall axes later)
Clusters of 3+ markers closer than cluster_dist are flagged as utility
blocks (sanitary units etc.) - a hint for the ИИ spot check.

CHEATSHEET:
  run_skill("extract_room_zones")  # на текущем DXF
  -> result.zones [{label,x,y,kind}], result.clusters [[labels]]
  Используй ПЕРЕД find_walls: зоны kind="service" - маскировать,
  clusters - отправлять ИИ на визуальную проверку.
ВАЖНО: точка зоны = дальний конец ВЫНОСКИ (LINE на маркерном слое),
НЕ insert текста и НЕ центр окружности - они часто за фасадом.
ВАЛИДАЦИЯ: для каждой зоны пусти лучи в 4 стороны к осям
(find_walls result); GAP = незамкнутая зона. Вентшахты в толще
стены - не помещения, кластерный фильтр find_walls правильно их ест.
"""

import math
import re

import ezdxf

SKILL = {
    "name": "extract_room_zones",
    "description": (
        "Pass 0 zoning: extracts TEXT/MTEXT room markers with positions, "
        "classifies 1.xx as service (stair/shaft), flags dense marker "
        "clusters (utility blocks). Returns zones+clusters for find_walls "
        "masking and ИИ spot checks."
    ),
    "params": {
        "marker_layer": "Маркеры помещений",
        "any_text": True,
        "cluster_dist": 6000.0,
        "precision": 1,
    },
}


def _classify(label):
    if re.match(r"^1\.", label):
        return "service"      # лестничная клетка / шахта
    if re.match(r"^\d+\.\d+$", label):
        return "room"
    return "other"


def run(dxf_path: str, params: dict) -> dict:
    marker_layer = str(params.get("marker_layer") or "")
    any_text = bool(params.get("any_text", True))
    cdist = float(params.get("cluster_dist", 6000.0) or 6000.0)
    precision = int(params.get("precision", 1))
    max_segments = int(params.get("max_segments", 200))

    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()

    texts = []
    for e in msp.query("TEXT MTEXT"):
        layer = e.dxf.layer
        if marker_layer and layer == marker_layer:
            pass
        elif not any_text:
            continue
        elif "маркер" not in layer.lower() and "помещ" not in layer.lower():
            # не маркерные слои пропускаем, если any_text не отключен
            # и слой явно не маркерный
            continue
        try:
            text = e.dxf.text if e.dxftype() == "TEXT" else e.text
        except Exception:
            continue
        label = str(text).strip()
        if not label or len(label) > 12:
            continue
        ins = e.dxf.insert
        texts.append({"label": label, "x": ins.x, "y": ins.y})

    # Точка помещения = центр окружности-маркера; TEXT часто стоит на
    # выноске ВНЕ помещения (например за фасадом) - брать его нельзя.
    circles = []
    for e in msp.query("CIRCLE"):
        if "маркер" in e.dxf.layer.lower() or "помещ" in e.dxf.layer.lower():
            circles.append((e.dxf.center.x, e.dxf.center.y))
    # выноски: LINE на маркерном слое, один конец у окружности,
    # второй - ВНУТРИ помещения. Точка зоны = дальний конец выноски.
    leader_tol = float(params.get("leader_tol", 2500.0) or 2500.0)
    leaders = []
    for e in msp.query("LINE"):
        if "маркер" in e.dxf.layer.lower() or "помещ" in e.dxf.layer.lower():
            leaders.append(((e.dxf.start.x, e.dxf.start.y),
                            (e.dxf.end.x, e.dxf.end.y)))

    used_leaders = set()

    def anchor(cx, cy):
        best = None
        for i, ((x1, y1), (x2, y2)) in enumerate(leaders):
            if i in used_leaders:
                continue
            d1 = (x1 - cx) ** 2 + (y1 - cy) ** 2
            d2 = (x2 - cx) ** 2 + (y2 - cy) ** 2
            if min(d1, d2) <= leader_tol ** 2:
                d = min(d1, d2)
                if best is None or d < best[0]:
                    best = (d, i, (x2, y2) if d1 <= d2 else (x1, y1))
        if best:
            used_leaders.add(best[1])
            return best[2]
        return cx, cy

    if not circles:
        circles = [(t["x"], t["y"]) for t in texts]
    circles = [anchor(cx, cy) for cx, cy in circles]

    used = set()
    zones = []
    for cx, cy in circles:
        # ближайший неиспользованный текст
        best, bi = None, -1
        for i, t in enumerate(texts):
            if i in used:
                continue
            d = (t["x"] - cx) ** 2 + (t["y"] - cy) ** 2
            if best is None or d < best:
                best, bi = d, i
        if bi < 0:
            continue
        used.add(bi)
        t = texts[bi]
        zones.append({
            "label": t["label"],
            "x": round(cx, precision),
            "y": round(cy, precision),
            "kind": _classify(t["label"]),
        })

    # marker density clusters (union-find over expanded points)
    parent = list(range(len(zones)))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    for a in range(len(zones)):
        for b in range(a + 1, len(zones)):
            dx = zones[a]["x"] - zones[b]["x"]
            dy = zones[a]["y"] - zones[b]["y"]
            if dx * dx + dy * dy <= cdist * cdist:
                parent[find(a)] = find(b)
    groups = {}
    for i, z in enumerate(zones):
        groups.setdefault(find(i), []).append(z)
    clusters = [sorted(g, key=lambda z: z["label"]) for g in groups.values() if len(g) >= 3]

    kinds = {}
    for z in zones:
        kinds[z["kind"]] = kinds.get(z["kind"], 0) + 1

    return {
        "ok": True,
        "skill": SKILL["name"],
        "stats": {
            "markers_total": len(zones),
            "by_kind": kinds,
            "clusters": len(clusters),
        },
        "result": {
            "zones": zones[:max_segments],
            "clusters": [[z["label"] for z in c] for c in clusters[:20]],
            "service_labels": sorted(z["label"] for z in zones if z["kind"] == "service"),
        },
        "warnings": [] if len(zones) <= max_segments else
        ["zones truncated to max_segments=%d" % max_segments],
    }
