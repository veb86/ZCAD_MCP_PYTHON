"""Детектор лестничных маршей: находит и УДАЛЯЕТ их из плана.

CHEATSHEET:
  # фаза 1 — только анализ (ничего не меняет):
  run_skill("detect_stair_marches", params_json={})
    -> result.{clusters:[{bbox, chains}], entities_to_delete, review}
  # фаза 2 — после «ок» на картинку (удалить и сохранить тот же файл):
  run_skill("detect_stair_marches", params_json={"apply": true})

Марш (образец skills/stairwell.dxf): цепочка >=4 коротких коллинеарных
сегментов (ступени, 120-700 мм, шаг 140-400) + граничные линии марша +
стрелки (пара линий под углом) + окружность-наконечник. Всё это лежит
на слое типа «Сплошная тонкая» внутри лестничной клетки и режет растр
(фантомные стены) — детектор удаляет графику марша целиком.

Стены (основн/перегород/фасад/стен/wall) и маркерные слои защищены:
удаляются только объекты НЕ на стеновых слоях внутри bbox кластера.
Запускается ПОСЛЕ detect_boundary (ограничение границей здания).

Протокол: фаза 1 -> картинка в чат -> «ок» -> фаза 2 (apply).
"""

import math
import os
import sys

import ezdxf

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _analysis_io as A

SKILL = {
    "name": "detect_stair_marches",
    "description": (
        "Finds stair flight graphics (step chains + boundary lines + "
        "arrows + tip circles) and DELETES them from the plan DXF so "
        "raster analyzers never see phantom walls. Two-phase: analyze "
        "(apply=false, default) then delete+save after human confirms."
    ),
    "params": {
        "apply": False,
        "seg_len_mm": [120.0, 700.0],
        "pitch_mm": [140.0, 400.0],
        "chain_min": 4,
        "chain_len_min": 1000.0,
        "cluster_gap_mm": 1500.0,
        "expand_mm": 400.0,
        "del_line_max": 3500.0,
        "del_poly_max": 800.0,
        "del_circle_max": 200.0,
    },
}

WALL_HINTS = ("основн", "перегород", "фасад", "стен", "wall")
MARKER_HINTS = ("маркер", "помещ")


def _pip(x, y, pts):
    inside = False
    n = len(pts)
    j = n - 1
    for i in range(n):
        xi, yi = pts[i]
        xj, yj = pts[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def run(dxf_path: str, params: dict) -> dict:
    apply = bool(params.get("apply", False))
    slen = params.get("seg_len_mm") or SKILL["params"]["seg_len_mm"]
    pitch = params.get("pitch_mm") or SKILL["params"]["pitch_mm"]
    chain_min = int(params.get("chain_min") or SKILL["params"]["chain_min"])
    chain_len_min = float(params.get("chain_len_min") or SKILL["params"]["chain_len_min"])
    cluster_gap = float(params.get("cluster_gap_mm") or SKILL["params"]["cluster_gap_mm"])
    expand = float(params.get("expand_mm") or SKILL["params"]["expand_mm"])
    dline = float(params.get("del_line_max") or SKILL["params"]["del_line_max"])
    dpoly = float(params.get("del_poly_max") or SKILL["params"]["del_poly_max"])
    dcirc = float(params.get("del_circle_max") or SKILL["params"]["del_circle_max"])

    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()

    boundary = None
    for m in A.read(doc, A.L_BOUNDARY):
        if m.get("points"):
            boundary = m["points"]
            break
    warnings = [] if boundary else ["boundary не найдена на холсте — "
                                    "ограничение только bbox плана"]

    def ok_layer(lname):
        ll = lname.lower()
        if any(h in ll for h in MARKER_HINTS):
            return False
        if lname in (A.L_BOUNDARY, A.L_CONTEXT, A.L_DOORS, A.L_ZONES, A.L_DEVICES):
            return False
        return True

    # ---------- 1. цепочки ступеней ----------
    # ступени — КОЛЛИНЕАРНЫЕ короткие сегменты, идущие подряд вдоль оси
    # марша (символ-развертка, образец stairwell.dxf): сначала группировка
    # по линии (offset +-10 мм), затем шаг вдоль оси <=600 мм.
    # Источники — LINE и LWPOLYLINE (ступени-rect'ы), запоминаем для
    # удаления целиком.
    segs = []
    for e in msp.query("LINE"):
        if not ok_layer(e.dxf.layer) or \
                any(h in e.dxf.layer.lower() for h in WALL_HINTS):
            continue
        segs.append((e.dxf.start.x, e.dxf.start.y, e.dxf.end.x, e.dxf.end.y, e))
    for e in msp.query("LWPOLYLINE"):
        if not ok_layer(e.dxf.layer) or \
                any(h in e.dxf.layer.lower() for h in WALL_HINTS):
            continue
        pts = list(e.get_points("xy"))
        n = len(pts)
        rng = range(n) if (e.closed and n > 2) else range(n - 1)
        for i in rng:
            j = (i + 1) % n
            segs.append((pts[i][0], pts[i][1], pts[j][0], pts[j][1], e))

    cands = []
    for x1, y1, x2, y2, ent in segs:
        L = math.hypot(x2 - x1, y2 - y1)
        if not (slen[0] <= L <= slen[1]):
            continue
        ang = math.degrees(math.atan2(y2 - y1, x2 - x1)) % 180.0
        key = round(ang / 5.0) * 5.0 % 180.0
        nx, ny = -math.sin(math.radians(ang)), math.cos(math.radians(ang))
        cands.append({"key": key, "off": x1 * nx + y1 * ny, "e": ent,
                      "cx": (x1 + x2) / 2, "cy": (y1 + y2) / 2,
                      "x1": x1, "y1": y1, "x2": x2, "y2": y2, "len": L})
    by_key = {}
    for c in cands:
        by_key.setdefault(c["key"], []).append(c)

    def chains_for(key, items):
        by_off = {}
        for c in items:
            k = round(c["off"] / 20.0) * 20.0
            by_off.setdefault(k, []).append(c)
        out = []
        ang = math.radians(key)
        dx, dy = math.cos(ang), math.sin(ang)
        for _off, grp in by_off.items():
            grp.sort(key=lambda c: c["cx"] * dx + c["cy"] * dy)
            chain = [grp[0]]
            for c in grp[1:]:
                prev = chain[-1]
                prev_mid = (prev["cx"] * dx + prev["cy"] * dy)
                if abs((c["cx"] * dx + c["cy"] * dy) - prev_mid) <= 600.0:
                    chain.append(c)
                else:
                    out.append(chain)
                    chain = [c]
            out.append(chain)
        return [ch for ch in out if len(ch) >= chain_min
                and sum(c["len"] for c in ch) >= chain_len_min]

    chains = []
    for key, items in by_key.items():
        chains.extend(chains_for(key, items))

    # ---------- 2. кластеры = лестничная графика ----------
    # union-find по парам цепочек: порядок обработки не влияет на результат
    # (жадный одиночный проход терял цепочки на границе допуска)
    units = []  # (src_entities, bbox, centroid)
    for ch in chains:
        srcs = []
        for c in ch:
            if c["e"] not in srcs:
                srcs.append(c["e"])
        xs = [c["cx"] for c in ch]
        ys = [c["cy"] for c in ch]
        bb = [min(xs), min(ys), max(xs), max(ys)]
        total = sum(c["len"] for c in ch)
        if total < chain_len_min:
            continue
        cx, cy = (bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2
        if boundary is not None and not _pip(cx, cy, boundary):
            continue
        units.append({"entities": list(srcs), "bbox": list(bb)})

    def _gap_ok(a, b):
        return a["bbox"][0] <= b["bbox"][2] + cluster_gap and \
               b["bbox"][0] <= a["bbox"][2] + cluster_gap and \
               a["bbox"][1] <= b["bbox"][3] + cluster_gap and \
               b["bbox"][1] <= a["bbox"][3] + cluster_gap

    parent = list(range(len(units)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(units)):
        for j in range(i + 1, len(units)):
            if _gap_ok(units[i], units[j]):
                parent[find(i)] = find(j)

    clusters = []
    for i in range(len(units)):
        r = find(i)
        for cl in clusters:
            if cl["_root"] == r:
                for s in units[i]["entities"]:
                    if s not in cl["entities"]:
                        cl["entities"].append(s)
                b = units[i]["bbox"]
                cl["bbox"] = [min(cl["bbox"][0], b[0]), min(cl["bbox"][1], b[1]),
                              max(cl["bbox"][2], b[2]), max(cl["bbox"][3], b[3])]
                break
        else:
            clusters.append({"_root": r, "bbox": list(units[i]["bbox"]),
                             "entities": list(units[i]["entities"])})
    for cl in clusters:
        del cl["_root"]

    # ---------- 3. что удалять внутри bbox кластера ----------
    to_delete = set()
    review = []
    for cl in clusters:
        bx1, by1, bx2, by2 = (cl["bbox"][0] - expand, cl["bbox"][1] - expand,
                              cl["bbox"][2] + expand, cl["bbox"][3] + expand)
        for e in cl["entities"]:
            to_delete.add(e)
        for e in msp.query("LINE"):
            if e in to_delete or not ok_layer(e.dxf.layer):
                continue
            if any(h in e.dxf.layer.lower() for h in WALL_HINTS):
                continue
            mx = (e.dxf.start.x + e.dxf.end.x) / 2
            my = (e.dxf.start.y + e.dxf.end.y) / 2
            L = math.hypot(e.dxf.end.x - e.dxf.start.x, e.dxf.end.y - e.dxf.start.y)
            if L <= dline and bx1 <= mx <= bx2 and by1 <= my <= by2:
                to_delete.add(e)
        for e in msp.query("LWPOLYLINE"):
            if e in to_delete or not ok_layer(e.dxf.layer) or not e.closed:
                continue
            pts = list(e.get_points("xy"))
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            if max(max(xs) - min(xs), max(ys) - min(ys)) > dpoly:
                continue
            cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
            if bx1 <= cx <= bx2 and by1 <= cy <= by2:
                to_delete.add(e)
        for e in msp.query("CIRCLE"):
            if not ok_layer(e.dxf.layer):
                continue
            if e.dxf.radius <= dcirc and \
                    bx1 <= e.dxf.center.x <= bx2 and by1 <= e.dxf.center.y <= by2:
                to_delete.add(e)

    if apply and to_delete:
        for e in to_delete:
            msp.delete_entity(e)
        doc.saveas(dxf_path)

    return {
        "ok": True,
        "skill": SKILL["name"],
        "stats": {"chains": len(chains), "clusters": len(clusters),
                  "entities_to_delete": len(to_delete),
                  "applied": apply},
        "result": {"clusters": [{"bbox": [round(v, 1) for v in cl["bbox"]]}
                                for cl in clusters]},
        "warnings": warnings,
    }
