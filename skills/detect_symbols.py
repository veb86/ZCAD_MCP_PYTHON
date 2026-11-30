"""Detect informative graphic symbols BEFORE wall analysis.

CHEATSHEET:
  run_skill("detect_symbols")   # на floor DXF
  -> result.level_markers [{value, x, y, target: [x,y]}]
     result.stair_symbols [{bbox: [x1,y1,x2,y2], centroid, marsh_count}]
  Использование:
  - сегменты внутри stair_symbols[].bbox и рядом с level_markers
    НЕ участвуют в анализе стен (rooms_by_floodfill / find_walls);
  - level value + target -> при создании зоны: values={"Space_RoomLevel": value},
    target попадает в полигон помещения - уровень этого помещения.

СИГНАТУРЫ (образцы: skills/level_floor.dxf, skills/stairwell.dxf):
  уровень: TEXT ^[+-]?\d+,\d{3}$ (или ±0,000) + выноска-LINE рядом;
  лестница: >=5 коротких (150-600 мм) параллельных сегментов с шагом
  150-350 мм (марш); кластер + CIRCLE/LINE рядом, габарит <= 6x3 м.
"""

import math
import os
import re

import ezdxf

SKILL = {
    "name": "detect_symbols",
    "description": (
        "Pre-analysis symbol detection: floor level markers (numeric TEXT "
        "+ leader -> value and target point) and stair symbols (regular "
        "grids of short parallel segments + circles). Returns bboxes for "
        "exclusion from wall analysis and values for room filling. "
        "Params: level_pattern, seg_len_min/max, pitch_min/max, marsh_min, "
        "cluster_radius, max_symbol_size."
    ),
    "params": {
        "level_pattern": r"^[+\-±]?\s*\d{1,2}\s*[,.\u002e]\s*\d{3}\s*$",
        "seg_len_min": 120.0,
        "seg_len_max": 700.0,
        "pitch_min": 140.0,
        "pitch_max": 400.0,
        "marsh_min": 5,
        "cluster_radius": 2500.0,
        "max_symbol_size": 8000.0,
    },
}

LEVEL_RE = None


def _segments(doc):
    msp = doc.modelspace()
    segs = []
    frames = []  # замкнутые рамки: (minx, miny, maxx, maxy)
    for e in msp.query("LINE"):
        s, t = e.dxf.start, e.dxf.end
        segs.append((s.x, s.y, t.x, t.y, e.dxf.layer))
    for e in msp.query("LWPOLYLINE"):
        pts = list(e.get_points("xy"))
        for i in range(len(pts) - 1):
            segs.append((pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], e.dxf.layer))
        # замкнутость: по флагу ИЛИ последняя точка = первой (часто так
        # рисуют рамки, не выставляя флаг)
        closed = e.closed or (len(pts) > 2
                              and abs(pts[-1][0] - pts[0][0]) < 1.0
                              and abs(pts[-1][1] - pts[0][1]) < 1.0)
        if closed:
            segs.append((pts[-1][0], pts[-1][1], pts[0][0], pts[0][1], e.dxf.layer))
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            w = max(xs) - min(xs)
            h = max(ys) - min(ys)
            # рамка вокруг текста маркера уровня: небольшой прямоугольник
            if 400.0 <= w <= 4000.0 and 300.0 <= h <= 1500.0:
                frames.append((min(xs), min(ys), max(xs), max(ys)))
    return segs, frames


def run(dxf_path: str, params: dict) -> dict:
    global LEVEL_RE
    MARKER = ("маркер", "помещ")
    LEVEL_RE = re.compile(params.get("level_pattern") or SKILL["params"]["level_pattern"])
    len_min = float(params.get("seg_len_min", 120.0))
    len_max = float(params.get("seg_len_max", 700.0))
    pitch_min = float(params.get("pitch_min", 140.0))
    pitch_max = float(params.get("pitch_max", 400.0))
    marsh_min = int(params.get("marsh_min", 5))
    cluster_radius = float(params.get("cluster_radius", 2500.0))
    max_size = float(params.get("max_symbol_size", 8000.0))

    doc = ezdxf.readfile(dxf_path)
    # идемпотентность: стираем СВОЮ прошлую разметку ДО анализа
    import sys as _sys
    _sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import _analysis_io as A
    for st in ("sanitary_block", "vent_cell", "stair", "level_marker", "vk_node"):
        A.wipe(doc, A.L_CONTEXT, st)
    doc.saveas(dxf_path)
    msp = doc.modelspace()
    segs, frames = _segments(doc)

    # ---------- 1. маркеры уровней ----------
    level_markers = []
    lines = [(e.dxf.start.x, e.dxf.start.y, e.dxf.end.x, e.dxf.end.y)
             for e in msp.query("LINE")]
    for e in msp.query("TEXT MTEXT"):
        try:
            txt = e.dxf.text if e.dxftype() == "TEXT" else e.text
        except Exception:
            continue
        t = str(txt).strip()
        if not LEVEL_RE.match(t):
            continue
        ix, iy = e.dxf.insert.x, e.dxf.insert.y
        # рамка вокруг текста (если есть): текст внутри неё
        frame = None
        for fx1, fy1, fx2, fy2 in frames:
            if fx1 - 50 <= ix <= fx2 + 50 and fy1 - 50 <= iy <= fy2 + 50:
                frame = [round(fx1, 1), round(fy1, 1),
                         round(fx2, 1), round(fy2, 1)]
                break
        # выноска: ближайший сегмент (LINE или часть полилинии), конец
        # которого рядом с текстом; цель = дальний конец. Возвращаем ВСЮ
        # линию выноски — тело выноски иначе остаётся в растре и режет
        # помещение (исключение радиусом вокруг цели её не покрывает)
        target = None
        leader = None
        best = None
        for x1, y1, x2, y2 in lines:
            d1 = math.hypot(x1 - ix, y1 - iy)
            d2 = math.hypot(x2 - ix, y2 - iy)
            if min(d1, d2) <= 3000:
                d = min(d1, d2)
                if best is None or d < best:
                    best = d
                    near, far = ((x1, y1), (x2, y2)) if d1 <= d2 else ((x2, y2), (x1, y1))
                    target = [round(far[0], 1), round(far[1], 1)]
                    leader = [round(near[0], 1), round(near[1], 1),
                              round(far[0], 1), round(far[1], 1)]
        if target is None:
            for x1, y1, x2, y2, _ly in segs:
                d1 = math.hypot(x1 - ix, y1 - iy)
                d2 = math.hypot(x2 - ix, y2 - iy)
                if min(d1, d2) <= 3000:
                    d = min(d1, d2)
                    if best is None or d < best:
                        best = d
                        near, far = ((x1, y1), (x2, y2)) if d1 <= d2 else ((x2, y2), (x1, y1))
                        target = [round(far[0], 1), round(far[1], 1)]
                        leader = [round(near[0], 1), round(near[1], 1),
                                  round(far[0], 1), round(far[1], 1)]
        level_markers.append({"value": t, "x": round(ix, 1), "y": round(iy, 1),
                              "target": target, "leader": leader, "frame": frame})

    # ---------- 2. лестницы: цепочки коллинеарных коротких сегментов ----------
    # ступени маршей рисуются подряд вдоль линии марша (символ-развертка):
    # >=4 сегментов подряд на одной линии, суммарно >= 1000 мм = марш;
    # символ лестницы = кластер таких маршей (+ окружности-стрелки).
    chain_min = 4
    chain_len_min = 1000.0

    cands = []
    for x1, y1, x2, y2, layer in segs:
        L = math.hypot(x2 - x1, y2 - y1)
        if not (len_min <= L <= len_max):
            continue
        ang = math.degrees(math.atan2(y2 - y1, x2 - x1)) % 180.0
        key = (round(ang / 5.0) * 5.0) % 180.0
        nx, ny = -math.sin(math.radians(ang)), math.cos(math.radians(ang))
        off = x1 * nx + y1 * ny
        cands.append({"key": key, "off": off, "cx": (x1 + x2) / 2, "cy": (y1 + y2) / 2,
                      "x1": x1, "y1": y1, "x2": x2, "y2": y2})
    by_angle = {}
    for c in cands:
        by_angle.setdefault(c["key"], []).append(c)

    def chains_for(key, items):
        """items: сегменты одного угла -> цепочки по offset + проекции"""
        by_off = {}
        for c in items:
            k = round(c["off"] / 20.0) * 20.0  # одинаковая линия +-10 мм
            by_off.setdefault(k, []).append(c)
        out = []
        for off, grp in by_off.items():
            # проекция на направление линии
            ang = math.radians(key if key < 90 or key > 90 else key)
            dx, dy = math.cos(ang), math.sin(ang)
            grp.sort(key=lambda c: c["cx"] * dx + c["cy"] * dy)
            chain = [grp[0]]
            for c in grp[1:]:
                prev_end = (chain[-1]["x1"] + chain[-1]["x2"]) / 2 * dx +                            (chain[-1]["y1"] + chain[-1]["y2"]) / 2 * dy
                cur_mid = c["cx"] * dx + c["cy"] * dy
                if abs(cur_mid - prev_end) <= 600:
                    chain.append(c)
                else:
                    out.append(chain)
                    chain = [c]
            out.append(chain)
        return out

    marsh_bboxes = []
    for key, items in by_angle.items():
        for chain in chains_for(key, items):
            if len(chain) < chain_min:
                continue
            xs = [s for c in chain for s in (c["x1"], c["x2"])]
            ys = [s for c in chain for s in (c["y1"], c["y2"])]
            length = math.hypot(max(xs) - min(xs), max(ys) - min(ys))
            if length < chain_len_min:
                continue
            marsh_bboxes.append({"series": chain,
                                 "bbox": [min(xs), min(ys), max(xs), max(ys)]})

    circles = [(e.dxf.center.x, e.dxf.center.y, e.dxf.radius)
               for e in msp.query("CIRCLE")]
    used = set()
    stair_symbols = []
    for i, m1 in enumerate(marsh_bboxes):
        if i in used:
            continue
        group = [m1]
        used.add(i)
        for j in range(i + 1, len(marsh_bboxes)):
            if j in used:
                continue
            m2 = marsh_bboxes[j]
            c1 = [(m1["bbox"][0] + m1["bbox"][2]) / 2, (m1["bbox"][1] + m1["bbox"][3]) / 2]
            c2 = [(m2["bbox"][0] + m2["bbox"][2]) / 2, (m2["bbox"][1] + m2["bbox"][3]) / 2]
            if math.hypot(c1[0] - c2[0], c1[1] - c2[1]) <= cluster_radius:
                group.append(m2)
                used.add(j)
        xs = [v for m in group for v in (m["bbox"][0], m["bbox"][2])]
        ys = [v for m in group for v in (m["bbox"][1], m["bbox"][3])]
        for cx, cy, r in circles:
            if min(xs) - 1500 <= cx <= max(xs) + 1500 and min(ys) - 1500 <= cy <= max(ys) + 1500:
                xs += [cx - r, cx + r]
                ys += [cy - r, cy + r]
        w, h = max(xs) - min(xs), max(ys) - min(ys)
        if w > max_size or h > max_size:
            continue
        stair_symbols.append({
            "bbox": [round(min(xs), 1), round(min(ys), 1),
                     round(max(xs), 1), round(max(ys), 1)],
            "centroid": [round((min(xs) + max(xs)) / 2, 1), round((min(ys) + max(ys)) / 2, 1)],
            "marsh_count": len(group),
        })

    # ---------- 3. КОНТЕКСТЫ (крупные объекты, top-down) ----------
    # Иерархия: сначала крупное (лифт/санблок/вентшахта), потом мелкое
    # (кабинки/УГО/двери) классифицируется по контексту — см. SYMPTOMS.md.
    contexts = []

    # замкнутые прямоугольники (кандидаты в ячейки)
    def _rect_bbox(pts):
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        return min(xs), min(ys), max(xs), max(ys)

    rects = []
    for e in msp.query("LWPOLYLINE"):
        if e.closed:
            pts = list(e.get_points("xy"))
            if 4 <= len(pts) <= 8:
                rects.append(_rect_bbox(pts))
    for e in msp.query("POLYLINE"):
        try:
            closed = bool(e.dxf.flags & 1)
        except Exception:
            closed = False
        if closed:
            pts = [(v.dxf.location.x, v.dxf.location.y) for v in e.vertices]
            if 4 <= len(pts) <= 8:
                rects.append(_rect_bbox(pts))
    rects = [r for r in rects if 300 <= (r[2] - r[0]) <= 4000
             and 300 <= (r[3] - r[1]) <= 4000]
    rects = sorted(set(rects))

    # прямоугольники, собранные из отрезков LINE (двухлинейные стены):
    # пара параллельных горизонталей + пара вертикалей, их замыкающих
    hor, ver = [], []
    for e in msp.query("LINE"):
        if any(h in e.dxf.layer.lower() for h in MARKER):
            continue
        a, b = e.dxf.start, e.dxf.end
        dx, dy = abs(b.x - a.x), abs(b.y - a.y)
        if dx > 5 and dy <= 5 and 300 <= dx <= 4200:
            hor.append((min(a.x, b.x), a.y, max(a.x, b.x)))
        elif dy > 5 and dx <= 5 and 300 <= dy <= 4200:
            ver.append((a.x, min(a.y, b.y), max(a.y, b.y)))
    TOL = 15.0
    for i in range(len(hor)):
        for j in range(i + 1, len(hor)):
            x1a, y1, x2a = hor[i]
            x1b, y2, x2b = hor[j]
            if abs(y1 - y2) < 300:
                continue
            lx, rx = max(x1a, x1b), min(x2a, x2b)
            if rx - lx < 300:
                continue
            w = min(x2a - x1a, x2b - x1b)
            if rx - lx < 0.6 * w:
                continue
            ya, yb = min(y1, y2), max(y1, y2)
            ok_l = any(abs(vx - lx) < TOL and vy <= ya + TOL and vy2 >= yb - TOL
                       for vx, vy, vy2 in ver)
            ok_r = any(abs(vx - rx) < TOL and vy <= ya + TOL and vy2 >= yb - TOL
                       for vx, vy, vy2 in ver)
            if ok_l and ok_r:
                rects.append((lx, ya, rx, yb))
    rects = sorted(set(rects))

    def overlap(a, b, pad=0):
        return not (a[2] + pad < b[0] or b[2] + pad < a[0]
                    or a[3] + pad < b[1] or b[3] + pad < a[1])

    def gap(a, b):
        dx = max(b[0] - a[2], a[0] - b[2], 0)
        dy = max(b[1] - a[3], a[1] - b[3], 0)
        return math.hypot(dx, dy)

    # 3a0. узел ВК (стек из клеток ~2-3 м вдоль фасада, 2-4 шт) —
    # признак зоны лифтов/лестниц; внутри — лифтовая шахта
    cell_min = float(params.get("vk_cell_min", 1600.0) or 1600.0)
    cell_max = float(params.get("vk_cell_max", 4200.0) or 4200.0)
    cells = [r for r in rects if cell_min <= (r[2] - r[0]) <= cell_max
             and cell_min <= (r[3] - r[1]) <= cell_max]
    vk_used = set()
    for i, a in enumerate(cells):
        if i in vk_used:
            continue
        row = [a]
        vk_used.add(i)
        for j in range(i + 1, len(cells)):
            if j in vk_used:
                continue
            b = cells[j]
            if overlap(a, b, 500) or gap(a, b) < 800:
                row.append(b)
                vk_used.add(j)
        if len(row) >= 2:
            xs = [v for r in row for v in (r[0], r[2])]
            ys = [v for r in row for v in (r[1], r[3])]
            contexts.append({
                "type": "vk_node",
                "bbox": [round(min(xs), 1), round(min(ys), 1),
                         round(max(xs), 1), round(max(ys), 1)],
                "cells": len(row),
                "confidence": "medium",
            })

    # 3a. лифтовая шахта: вложенные прямоугольники (проём + кабина)
    lift_used = set()
    for i, a in enumerate(rects):
        if i in lift_used:
            continue
        wa, ha = a[2] - a[0], a[3] - a[1]
        if not (1400 <= wa <= 3200 and 1400 <= ha <= 3200):
            continue
        for j, b in enumerate(rects):
            if i == j:
                continue
            wb, hb = b[2] - b[0], b[3] - b[1]
            if wb >= wa - 150 or hb >= ha - 150:
                continue
            if b[0] >= a[0] - 60 and b[1] >= a[1] - 60 and \
               b[2] <= a[2] + 60 and b[3] <= a[3] + 60:
                lift_used.add(i)
                lift_used.add(j)
                contexts.append({
                    "type": "lift_shaft",
                    "bbox": [round(v, 1) for v in a],
                    "confidence": "high",
                })
                break

    # 3b. санитарный блок: кластер сантехники-INSERTов
    FURN = ("унитаз", "раковина", "писуар", "биде", "душевой")
    furn_pts = []
    for e in msp.query("INSERT"):
        nm = e.dxf.name.lower()
        if any(f in nm for f in FURN):
            furn_pts.append((e.dxf.insert.x, e.dxf.insert.y))
    furn_pts = sorted(set(furn_pts))
    parent = list(range(len(furn_pts)))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    link = float(params.get("sanitary_link", 3000.0) or 3000.0)
    for i in range(len(furn_pts)):
        for j in range(i + 1, len(furn_pts)):
            if math.hypot(furn_pts[i][0] - furn_pts[j][0],
                          furn_pts[i][1] - furn_pts[j][1]) <= link:
                parent[find(i)] = find(j)
    groups = {}
    for i in range(len(furn_pts)):
        groups.setdefault(find(i), []).append(furn_pts[i])
    sanitary_boxes = []
    for g in groups.values():
        if len(g) < int(params.get("sanitary_min", 2) or 2):
            continue
        xs = [p[0] for p in g]
        ys = [p[1] for p in g]
        pad = 1000.0
        box = (min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)
        sanitary_boxes.append(box)
        contexts.append({
            "type": "sanitary_block",
            "bbox": [round(v, 1) for v in box],
            "furniture": len(g),
            "confidence": "high",
        })

    # 3c. вентшахта-кандидат: глухая мелкая ячейка 0,35-1,4 м без мебели.
    # Близость к санблоку/лифту НЕ требуется (шахты бывают в помещениях);
    # финальное решение — на этапе мелкого: УГО-пара внутри (detect_doors).
    # Вложенность двух таких квадратов (сигнатура 400/600) = сильный признак.
    lift_boxes = [c["bbox"] for c in contexts if c["type"] == "lift_shaft"]
    stair_boxes2 = [s["bbox"] for s in stair_symbols]
    small_cells = []
    for r in rects:
        w, h = r[2] - r[0], r[3] - r[1]
        if 350 <= w <= 1400 and 350 <= h <= 1400:
            small_cells.append(r)

    # колонны: центр ячейки лежит на стеновой линии -> не вентшахта
    line_segs = []
    for e in msp.query("LINE"):
        if any(h in e.dxf.layer.lower() for h in MARKER):
            continue
        a, b = e.dxf.start, e.dxf.end
        line_segs.append((a.x, a.y, b.x, b.y))
    for e in msp.query("LWPOLYLINE"):
        if any(h in e.dxf.layer.lower() for h in MARKER):
            continue
        pts = list(e.get_points("xy"))
        for i in range(len(pts) - 1):
            line_segs.append((pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1]))

    def on_wall(pt, tol=120.0):
        for x1, y1, x2, y2 in line_segs:
            dx, dy = x2 - x1, y2 - y1
            ll2 = dx * dx + dy * dy
            if ll2 < 1:
                continue
            t = max(0.0, min(1.0, ((pt[0] - x1) * dx + (pt[1] - y1) * dy) / ll2))
            if math.hypot(pt[0] - (x1 + t * dx), pt[1] - (y1 + t * dy)) < tol:
                return True
        return False

    vent_raw = []
    for r in small_cells:
        if any(overlap(r, b, 100) for b in lift_boxes):
            continue
        if any(overlap(r, b, 100) for b in stair_boxes2):
            continue
        if any(r[0] < fx < r[2] and r[1] < fy < r[3] for fx, fy in furn_pts):
            continue
        cx, cy = (r[0] + r[2]) / 2, (r[1] + r[3]) / 2
        if on_wall((cx, cy)):
            continue  # колонна (сетка здания на стенах)
        vent_raw.append(r)
    # слияние вложенных/перекрывающихся ячеек одной шахты
    vent_raw.sort(key=lambda r: (r[2] - r[0]) * (r[3] - r[1]), reverse=True)
    merged = []
    for r in vent_raw:
        host = None
        for m in merged:
            if overlap(r, m["bbox"], 100):
                host = m
                break
        if host:
            b = host["bbox"]
            host["bbox"] = [min(b[0], r[0]), min(b[1], r[1]),
                            max(b[2], r[2]), max(b[3], r[3])]
            host["confidence"] = "high"
        else:
            merged.append({"bbox": list(r), "confidence": "low"})
    for m in merged:
        contexts.append({
            "type": "vent_cell",
            "bbox": [round(float(v), 1) for v in m["bbox"]],
            "confidence": m["confidence"],
        })

    # --- нанесение на холст (ТОТ ЖЕ файл; свои subtype, чужие не трогаем) ---
    import sys as _sys
    _sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import _analysis_io as A
    doc = ezdxf.readfile(dxf_path)
    # lift_shaft НЕ трогаем: этот subtype владеет detect_lifts (этап 1.5)
    for st in ("sanitary_block", "vent_cell", "stair", "level_marker", "vk_node"):
        A.wipe(doc, A.L_CONTEXT, st)
    for c in contexts:
        if c.get("bbox") and c.get("type") != "lift_shaft":
            A.put_rect(doc, A.L_CONTEXT, c["bbox"], A.X_CONTEXT,
                       subtype=c.get("type", ""), source="detect_symbols")
    for s in stair_symbols:
        if s.get("bbox"):
            A.put_rect(doc, A.L_CONTEXT, s["bbox"], A.X_CONTEXT,
                       subtype="stair", source="detect_symbols")
    for m in level_markers:
        b = [m["x"] - 400, m["y"] - 300, m["x"] + 400, m["y"] + 300]
        A.put_rect(doc, A.L_CONTEXT, b, A.X_CONTEXT,
                   subtype="level_marker", source="detect_symbols")
    doc.saveas(dxf_path)

    return {
        "ok": True,
        "skill": SKILL["name"],
        "stats": {"level_markers": len(level_markers),
                  "stair_symbols": len(stair_symbols),
                  "marsh_candidates": len(marsh_bboxes),
                  "contexts": len(contexts)},
        "result": {"level_markers": level_markers, "stair_symbols": stair_symbols,
                   "contexts": contexts},
        "warnings": [],
    }
