"""Pass B: rooms by raster flood fill (robust to wall gaps).

CHEATSHEET:
  run_skill("rooms_by_floodfill", params_json={"label": "0.19"})
  run_skill("rooms_by_floodfill", params_json={})   # все маркеры
  -> result.rooms [{label, points, area_m2, confidence}]
  points - реальный полигон помещения (не прямоугольник), готов для
  SPACE_ADD_ROOM. confidence: high = маркер внутри, площадь 2-250 m2;
  low = проверить ИИ кропом.
  Работает там, где extract_room_faces (вектор) спотыкается о двери:
  проёмы закрываются морфологическим closing'ом.

Pipeline:
0. ПЕРЕД анализом: показать пользователю рендер плана + список слоёв
   с количеством объектов; дождаться подтверждения, что мусорных
   слоёв (оси, размеры, разрывы) в выделении нет. Иначе заливку режут
   лишние линии (баг: оси из центра зала дали сектор вместо круга).
   Если найден мусор — выдать пользователю ЗАДАЧУ НА ЧИСТКУ:
     "В ZCAD удали РУКАМИ лишние линии: <список: слой - что это -
     сколько объектов>. Затем выдели план заново и напиши «готово»."
   Чистку делает ТОЛЬКО пользователь (программно DXF не чистить).
   Перед созданием нового скила — спросить разрешение.
1. Rasterize wall segments (non-marker layers) at px_per_mm.
   all_angles=True — включать наклонные сегменты (кривые стены,
   хорды круглых залов). Маркеры: кружки+выноски ИЛИ блоки-INSERT
   с текстом номера (layer типа _НОМЕР ПОМЕЩЕНИЯ_).
2. Morphological closing with close_mm kernel - seals door/window gaps.
3. For each marker (leader anchor, fallback circle) BFS flood fill.
4. Region boundary -> Moore contour -> model coords -> snap to walls,
   remove collinear vertices.
"""

import math
import os
import sys
from collections import deque

import ezdxf
import numpy as np
from PIL import Image, ImageDraw, ImageFilter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _analysis_io as A

SKILL = {
    "name": "rooms_by_floodfill",
    "description": (
        "Pass B room detection via raster flood fill: rasterize walls, close "
        "door gaps, flood fill from markers, trace contours. Returns real "
        "room polygons for SPACE_ADD_ROOM. Params: label (single room, "
        "default all), px_per_mm (default 0.15), close_mm (default 1800), "
        "min_area_m2, max_area_m2."
    ),
    "params": {
        "label": "",
        "px_per_mm": 0.03,
        "close_mm": 1800.0,
        "close_mm_big": 0.0,
        "min_area_m2": 2.0,
        "max_area_m2": 250.0,
        "snap_mm": 150.0,
        "precision": 1,
    },
}

MARKER_HINTS = ("маркер", "помещ")


def _markers(doc):
    msp = doc.modelspace()
    is_m = lambda l: any(h in l.lower() for h in MARKER_HINTS)
    texts = {}
    for e in msp.query("TEXT"):
        if is_m(e.dxf.layer):
            t = str(e.dxf.text).strip()
            if t:
                texts[(round(e.dxf.insert.x), round(e.dxf.insert.y))] = t
    circles = [(round(e.dxf.center.x), round(e.dxf.center.y))
               for e in msp.query("CIRCLE") if is_m(e.dxf.layer)]
    leaders = [((round(e.dxf.start.x), round(e.dxf.start.y)),
                (round(e.dxf.end.x), round(e.dxf.end.y)))
               for e in msp.query("LINE") if is_m(e.dxf.layer)]
    # маркеры-блоки: INSERT на маркерном слое, текст внутри определения
    # блока (планировка без кружков/выносок — якорь = точка вставки)
    inserts = []
    for e in msp.query("INSERT"):
        if not is_m(e.dxf.layer):
            continue
        lab = None
        try:
            blk = doc.blocks.get(e.dxf.name)
        except Exception:
            blk = None
        if blk is not None:
            for be in blk:
                if be.dxftype() == "TEXT":
                    try:
                        lab = str(be.dxf.text).strip()
                    except Exception:
                        lab = None
                    if lab:
                        break
        if lab:
            inserts.append((e.dxf.insert.x, e.dxf.insert.y, lab))
    used = set()

    # жадное глобальное сопоставление выносок: выноска достаётся маркеру
    # с минимальным расстоянием (иначе соседний круг перехватывал чужую)
    pairs = []
    for ci, (cx, cy) in enumerate(circles):
        for i, ((x1, y1), (x2, y2)) in enumerate(leaders):
            d1 = (x1 - cx) ** 2 + (y1 - cy) ** 2
            d2 = (x2 - cx) ** 2 + (y2 - cy) ** 2
            if min(d1, d2) <= 2500 ** 2:
                near = (x1, y1) if d1 <= d2 else (x2, y2)
                far = (x2, y2) if d1 <= d2 else (x1, y1)
                pairs.append((min(d1, d2), ci, i, near, far))
    pairs.sort()
    cand_of = {}
    for d, ci, i, near, far in pairs:
        if ci in cand_of or i in used:
            continue
        # кандидаты якоря: дальний конец выноски часто лежит на стене
        # помещения, а само помещение может быть по любую сторону от него.
        # Пробуем по очереди и берём первого, чей регион похож на комнату
        # (площадь в допуске) — см. process().
        dx, dy = far[0] - near[0], far[1] - near[1]
        ln = math.hypot(dx, dy) or 1.0
        ux, uy = dx / ln, dy / ln
        cand_of[ci] = [
            far,                                              # дальний конец
            ((near[0] + far[0]) / 2, (near[1] + far[1]) / 2), # середина
            (far[0] + ux * 250, far[1] + uy * 250),           # за конец
        ]
        used.add(i)

    out = []
    for ci, (cx, cy) in enumerate(circles or list(texts)):
        cands = cand_of.get(ci) or [(cx, cy)]
        a = cands[0]
        # метка = текст, ближайший к ТОЧКЕ ОКРУЖНОСТИ (выноска длинная)
        k = min(texts, key=lambda p: (p[0] - cx) ** 2 + (p[1] - cy) ** 2)
        d2 = (k[0] - cx) ** 2 + (k[1] - cy) ** 2
        lab = texts[k] if d2 <= 7000 ** 2 else None
        out.append({"anchor": a, "candidates": cands, "circle": (cx, cy),
                    "label": lab})
    # маркеры-блоки: точка вставки = якорь, подпись из блока
    for ix, iy, lab in inserts:
        out.append({"anchor": (ix, iy), "candidates": [(ix, iy)],
                    "circle": (ix, iy), "label": lab})
    return [m for m in out if m["label"]]


def run(dxf_path: str, params: dict) -> dict:
    px_mm = float(params.get("px_per_mm", 0.15) or 0.15)
    close_mm = float(params.get("close_mm", 1800.0) or 1800.0)
    close_mm_big = float(params.get("close_mm_big", 0.0) or 0.0)
    min_a = float(params.get("min_area_m2", 2.0) or 2.0)
    max_a = float(params.get("max_area_m2", 250.0) or 250.0)
    snap_mm = float(params.get("snap_mm", 150.0) or 150.0)
    precision = int(params.get("precision", 1))
    only = str(params.get("label") or "").strip()
    all_angles = bool(params.get("all_angles", False))
    doors_in = params.get("seal_doors") or []
    bbox_from_facade = bool(params.get("bbox_from_facade", False))
    max_segments = int(params.get("max_segments", 100))

    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()
    is_m = lambda l: any(h in l.lower() for h in MARKER_HINTS)

    # --- холст (контракт DATA_CONTRACTS): стираем СВОИ зоны, читаем чужое ---
    A.wipe(doc, A.L_ZONES)
    marks_ctx = A.read(doc, A.L_CONTEXT)
    marks_doors = A.read(doc, A.L_DOORS)
    lift_polys = [m["points"] for m in marks_ctx
                  if m.get("subtype") == "lift_shaft" and m.get("points")]
    stair_boxes = [m["bbox"] for m in marks_ctx
                   if m.get("subtype") == "stair" and m.get("bbox")]
    # seal-линии дверей = стены; остальное на слое DOORS в растр не идёт
    seal_segs = [(m["x1"], m["y1"], m["x2"], m["y2"]) for m in marks_doors
                 if m.get("subtype") == "seal" and m.get("dxftype") == "LINE"]
    # растр: свои зоны/устройства и чужие рамки контекстов не являются стенами
    ANALYSIS_EXCLUDE = (A.L_CONTEXT, A.L_ZONES, A.L_DEVICES)

    # границы
    xs, ys = [], []
    segs = []
    for x1, y1, x2, y2 in seal_segs:
        segs.append((x1, y1, x2, y2))

    # исключение условно-графических обозначений (результат detect_symbols:
    # либо сырой dict {"level_markers": [...], "stair_symbols": [...]},
    # либо список элементов с полями type/target/bbox)
    ex_boxes = []    # bbox символов: [minx, miny, maxx, maxy]
    ex_points = []   # точки маркеров уровней (цель выноски)
    ex_leaders = []  # тело выносок уровней: (x1, y1, x2, y2)
    raw_ex = params.get("exclude_symbols") or {}
    if isinstance(raw_ex, dict):
        items = ([dict(t="level_marker", **m) for m in raw_ex.get("level_markers", [])]
                 + [dict(t="symbol", **s) for s in raw_ex.get("stair_symbols", [])])
    else:
        items = raw_ex
    for item in items:
        try:
            typ = item.get("type") or item.get("t")
            if typ == "level_marker":
                if item.get("leader"):
                    L = item["leader"]
                    ex_leaders.append((float(L[0]), float(L[1]),
                                       float(L[2]), float(L[3])))
                elif item.get("target"):
                    ex_points.append((float(item["target"][0]),
                                      float(item["target"][1])))
                # рамка вокруг текста маркера — целиком в исключение
                if item.get("frame"):
                    f = item["frame"]
                    ex_boxes.append((float(f[0]), float(f[1]),
                                     float(f[2]), float(f[3])))
            elif item.get("bbox"):
                b = item["bbox"]
                ex_boxes.append((float(b[0]), float(b[1]), float(b[2]), float(b[3])))
        except Exception:
            continue
    EX_EXPAND = 300.0   # мм, запас вокруг bbox символа
    LVL_RADIUS = 600.0  # мм, радиус вокруг цели выноски (полочка-штрих)
    LVL_TOL = 150.0     # мм, допуск коллинеарности с телом выноски
    # слои несущих/капитальных стен — их сегменты НЕ исключаются никогда
    WALL_LAYER_HINTS = ("основн", "перегород", "фасад", "стен", "wall")

    def _collinear_on_leader(x1, y1, x2, y2):
        # сегмент лежит на выноске: оба конца близко к её прямой и
        # проекция перекрывает линию выноски (исключаем саму выноску,
        # нарисованную кусками; перпендикулярные стены не трогаем)
        for lx1, ly1, lx2, ly2 in ex_leaders:
            ldx, ldy = lx2 - lx1, ly2 - ly1
            ll = math.hypot(ldx, ldy)
            if ll < 1.0:
                continue
            dist = lambda px, py: abs((px - lx1) * ldy - (py - ly1) * ldx) / ll
            if max(dist(x1, y1), dist(x2, y2)) > LVL_TOL:
                continue
            proj = lambda px, py: ((px - lx1) * ldx + (py - ly1) * ldy) / ll
            a, b = sorted((proj(x1, y1), proj(x2, y2)))
            if a <= ll + LVL_TOL and b >= -LVL_TOL:
                return True
        return False

    def excluded(x1, y1, x2, y2, layer=""):
        # сегмент исключается только если ЦЕЛИКОМ внутри зоны исключения —
        # иначе смежные стены, проходящие через bbox символа, вырезались бы.
        # Сегменты на стеновых слоях защищены полностью: bbox символа лестницы
        # обязан перекрывать внутренности клетки, но не должен есть стены.
        if any(h in layer.lower() for h in WALL_LAYER_HINTS):
            return False
        if _collinear_on_leader(x1, y1, x2, y2):
            return True
        cx = (x1 + x2) * 0.5
        cy = (y1 + y2) * 0.5
        for bx1, by1, bx2, by2 in ex_boxes:
            if (bx1 - EX_EXPAND <= min(x1, x2) and max(x1, x2) <= bx2 + EX_EXPAND
                    and by1 - EX_EXPAND <= min(y1, y2) and max(y1, y2) <= by2 + EX_EXPAND):
                return True
        for px, py in ex_points:
            if (px - LVL_RADIUS <= cx <= px + LVL_RADIUS
                    and py - LVL_RADIUS <= cy <= py + LVL_RADIUS):
                return True
        return False

    for e in msp.query("LINE"):
        if is_m(e.dxf.layer) or e.dxf.layer in ANALYSIS_EXCLUDE \
                or e.dxf.layer == A.L_DOORS:  # seal уже добавлены из холста
            continue
        s, t = e.dxf.start, e.dxf.end
        if not excluded(s.x, s.y, t.x, t.y, e.dxf.layer):
            segs.append((s.x, s.y, t.x, t.y))
    for e in msp.query("LWPOLYLINE"):
        if is_m(e.dxf.layer) or e.dxf.layer in ANALYSIS_EXCLUDE \
                or e.dxf.layer == A.L_DOORS:
            continue
        pts = list(e.get_points("xy"))
        for i in range(len(pts) - 1):
            if not excluded(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], e.dxf.layer):
                segs.append((pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1]))
        if e.closed and len(pts) > 2:
            if not excluded(pts[-1][0], pts[-1][1], pts[0][0], pts[0][1], e.dxf.layer):
                segs.append((pts[-1][0], pts[-1][1], pts[0][0], pts[0][1]))
    # дуги (ARC) — стены круглых залов/кривые фасады. Растр понимает только
    # сегменты, поэтому дуга аппроксимируется хордами ~300 мм
    # (без этого круглый зал «открыт» и заливка утекает)
    for e in msp.query("ARC"):
        if is_m(e.dxf.layer) or e.dxf.layer in ANALYSIS_EXCLUDE \
                or e.dxf.layer == A.L_DOORS:
            continue
        cx, cy, r = e.dxf.center.x, e.dxf.center.y, e.dxf.radius
        a1 = math.radians(e.dxf.start_angle)
        a2 = math.radians(e.dxf.end_angle)
        if a2 < a1:
            a2 += 2 * math.pi
        n = max(2, int((a2 - a1) * r / 300.0))
        px_, py_ = cx + r * math.cos(a1), cy + r * math.sin(a1)
        for i in range(1, n + 1):
            a = a1 + (a2 - a1) * i / n
            qx, qy = cx + r * math.cos(a), cy + r * math.sin(a)
            if not excluded(px_, py_, qx, qy, e.dxf.layer):
                segs.append((px_, py_, qx, qy))
            px_, py_ = qx, qy
    # seal_doors: проёмы дверей запечатываются линиями ВДОЛЬ СТЕН
    # (detect_doors отдаёт wall_angle) -> close_mm можно снизить до
    # небольшого (не закрывать реальные открытые проходы)
    for d in doors_in:
        try:
            a = math.radians(float(d.get("wall_angle", d.get("angle", 0.0))))
            half = float(d["width"]) / 2 + 100.0
            hx = math.cos(a) * half
            hy = math.sin(a) * half
            segs.append((float(d["x"]) - hx, float(d["y"]) - hy,
                         float(d["x"]) + hx, float(d["y"]) + hy))
        except Exception:
            continue
    for x1, y1, x2, y2 in segs:
        xs += [x1, x2]
        ys += [y1, y2]
    if not xs:
        return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                "warnings": ["no segments"]}
    # сетка(растр) для произвольного окна: общий код глобального и
    # локального проходов. bbox = (min_x, min_y, max_x, max_y) в модели.
    def make_grid(bbox, segs_, px):
        bx1, by1, bx2, by2 = bbox
        pad = 2000
        W_ = int((bx2 - bx1 + 2 * pad) * px) + 2
        H_ = int((by2 - by1 + 2 * pad) * px) + 2

        def to_px_(x, y):
            return ((x - bx1 + pad) * px, (by2 - y + pad) * px)

        def to_model_(px_, py_):
            return (bx1 - pad + px_ / px, by2 + pad - py_ / px)

        img_ = Image.new("L", (W_, H_), 0)
        dr_ = ImageDraw.Draw(img_)
        lw_ = max(2, int(100 * px))
        for x1, y1, x2, y2 in segs_:
            if not all_angles:
                ang = math.degrees(math.atan2(y2 - y1, x2 - x1)) % 180
                if min(ang, 180 - ang) > 1 and abs(ang - 90) > 1:
                    continue  # ортогональные только
            dr_.line([to_px_(x1, y1), to_px_(x2, y2)], fill=255, width=lw_)

        def analyze_(close):
            k = max(3, int(close * px))
            wall = np.asarray(img_) > 0
            # рамка-заграждение по краю: внешний мир отсекаётся, проёмы во
            # внешних стенах становятся обычными зазорами (см. edge ниже)
            R = lw_ + 2
            wall[0:R, :] = True
            wall[-R:, :] = True
            wall[:, 0:R] = True
            wall[:, -R:] = True

            # линейное закрытие зазоров: свободный интервал <= k между
            # стенами вдоль строки/столбца закрашивается. Квадратный SE
            # (Max+Min filter) заполнял полости помещений размером < SE —
            # кабину лифта и санузлы целиком; линейный не заполняет
            # (закрывает щели только вдоль одной оси на длину SE).
            free = ~wall
            for axis in (0, 1):
                m = free if axis == 0 else free.T
                for i in range(m.shape[0]):
                    row = m[i]
                    if row.all() or not row.any():
                        continue
                    d = np.diff(row.astype(np.int8))
                    starts = list(np.where(d == 1)[0] + 1)
                    ends = list(np.where(d == -1)[0] + 1)
                    if row[0]:
                        starts.insert(0, 0)
                    if row[-1]:
                        ends.append(len(row))
                    for a, b in zip(starts, ends):
                        left_wall = a > 0 and not row[a - 1]
                        right_wall = b < len(row) and not row[b]
                        if not (left_wall or right_wall):
                            continue
                        # интервал, прижатый к рамке, — снаружи здания:
                        # лимит 2k (там ещё pad), внутри здания — k
                        edge = a <= R or (len(row) - b) <= R
                        if b - a <= (2 * k if edge else k):
                            if axis == 0:
                                wall[i, a:b] = True
                            else:
                                wall[a:b, i] = True
                            row[a:b] = False

            return ~wall  # True = пустое пространство

        return to_px_, to_model_, analyze_, W_, H_

    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    if bbox_from_facade:
        # рамка анализа по фасаду: bbox стен «Фасад»/«Основная» (+pad)
        # вместо extents растра — фрагмент с обрезанными краями не течёт
        # наружу; рамка рисуется как стена в растре
        fx, fy = [], []
        for e in msp.query("LINE"):
            if any(h in e.dxf.layer.lower() for h in ("фасад", "основн")):
                fx += [e.dxf.start.x, e.dxf.end.x]
                fy += [e.dxf.start.y, e.dxf.end.y]
        for e in msp.query("LWPOLYLINE"):
            if any(h in e.dxf.layer.lower() for h in ("фасад", "основн")):
                for p in e.get_points("xy"):
                    fx.append(p[0])
                    fy.append(p[1])
        if fx:
            pad_f = 1000.0
            min_x, max_x = min(fx) - pad_f, max(fx) + pad_f
            min_y, max_y = min(fy) - pad_f, max(fy) + pad_f
            segs.append((min_x, min_y, max_x, min_y))
            segs.append((max_x, min_y, max_x, max_y))
            segs.append((max_x, max_y, min_x, max_y))
            segs.append((min_x, max_y, min_x, min_y))
    to_px, to_model, analyze, W, H = make_grid(
        (min_x, min_y, max_x, max_y), segs, px_mm)

    mm_per_px = 1.0 / px_mm

    def labeling(free):
        """Run-length CCL: интервалы свободных пикселей по строкам + union-find.
        Возвращает (row_intervals, root_of, root_sizes):
        row_intervals[y] = [(x1, x2, id), ...]; root_of[id] -> корень."""
        row_intervals = []
        all_ids = []
        nxt_id = 0
        Hg, Wg = free.shape
        for y in range(Hg):
            row = free[y]
            d = np.diff(row.astype(np.int8))
            starts = list(np.where(d == 1)[0] + 1)
            ends = list(np.where(d == -1)[0] + 1)
            if row[0]:
                starts.insert(0, 0)
            iv = []
            for a, b in zip(starts, ends):
                iv.append((int(a), int(b), nxt_id))
                all_ids.append(nxt_id)
                nxt_id += 1
            row_intervals.append(iv)

        parent = list(range(nxt_id))

        def find(a):
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a

        def union(a, b):
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[ra] = rb

        for y in range(1, Hg):
            up = row_intervals[y - 1]
            cur = row_intervals[y]
            i = j = 0
            while i < len(up) and j < len(cur):
                ua, ub, uid = up[i]
                ca, cb, cid = cur[j]
                if ca <= ub and ua <= cb:  # пересечение по x
                    union(uid, cid)
                if cb <= ub:
                    j += 1
                else:
                    i += 1

        root_sizes = {}
        root_of = {}
        for iid in all_ids:
            r = find(iid)
            root_of[iid] = r
            root_sizes[r] = root_sizes.get(r, 0)
        # размеры считаем по длинам интервалов
        for y in range(Hg):
            for a, b, iid in row_intervals[y]:
                root_sizes[root_of[iid]] += b - a
        return row_intervals, root_of, root_sizes

    def rid_at(row_intervals, sx, sy, shape):
        Hg, Wg = shape
        if not (0 <= sy < Hg and 0 <= sx < Wg):
            return None
        for a, b, iid in row_intervals[sy]:
            if a <= sx < b:
                return iid
        return None

    def region_mask(row_intervals, root_of, rid, shape):
        Hg, Wg = shape
        root = root_of.get(rid, rid)
        mask = np.zeros((Hg, Wg), dtype=bool)
        for y in range(Hg):
            for a, b, iid in row_intervals[y]:
                if root_of.get(iid) == root:
                    mask[y, a:b] = True
        return mask

    def contour(mask):
        """внешний контур региона (marching squares, chaining), в px"""
        Hg, Wg = mask.shape
        m = np.zeros((Hg + 2, Wg + 2), dtype=bool)
        m[1:-1, 1:-1] = mask
        edges_from = {}
        ys, xs = np.where(m)
        for y, x in zip(ys, xs):
            if not m[y - 1, x]:
                edges_from.setdefault((x, y), []).append((x + 1, y))
            if not m[y, x + 1]:
                edges_from.setdefault((x + 1, y), []).append((x + 1, y + 1))
            if not m[y + 1, x]:
                edges_from.setdefault((x + 1, y + 1), []).append((x, y + 1))
            if not m[y, x - 1]:
                edges_from.setdefault((x, y + 1), []).append((x, y))
        loops = []
        while edges_from:
            p0 = next(iter(edges_from))
            loop = [p0]
            cur = p0
            for _ in range(500000):
                nxt = edges_from.get(cur)
                if not nxt:
                    break
                q = nxt.pop()
                if not nxt:
                    del edges_from[cur]
                loop.append(q)
                cur = q
                if cur == p0:
                    break
            if len(loop) >= 4 and loop[-1] == loop[0]:
                loops.append(loop[:-1])
        if not loops:
            return []
        loops.sort(key=len)
        return max(loops, key=lambda lp: len(lp))  # внешний = самый длинный

    # стены для снапа
    vx = sorted({s[0] for s in segs} | {s[2] for s in segs})
    vy = sorted({s[1] for s in segs} | {s[3] for s in segs})

    def snap(val, axis):
        arr = vx if axis == 0 else vy
        i = 0
        while i < len(arr) and arr[i] < val:
            i += 1
        cands = []
        if i < len(arr):
            cands.append(arr[i])
        if i > 0:
            cands.append(arr[i - 1])
        best = min(cands, key=lambda c: abs(c - val))
        return best if abs(best - val) <= snap_mm else val

    def douglas_peucker(pts, eps):
        if len(pts) < 3:
            return pts
        keep = [False] * len(pts)
        keep[0] = keep[-1] = True
        stack = [(0, len(pts) - 1)]
        while stack:
            a, b = stack.pop()
            if b <= a + 1:
                continue
            x1, y1 = pts[a]
            x2, y2 = pts[b]
            dx, dy = x2 - x1, y2 - y1
            norm = math.hypot(dx, dy)
            dmax, imax = -1.0, -1
            for i in range(a + 1, b):
                px, py = pts[i]
                if norm < 1e-9:
                    d = math.hypot(px - x1, py - y1)
                else:
                    d = abs((px - x1) * dy - (py - y1) * dx) / norm
                if d > dmax:
                    dmax, imax = d, i
            if dmax > eps:
                keep[imax] = True
                stack.append((a, imax))
                stack.append((imax, b))
        return [p for p, k in zip(pts, keep) if k]

    def simplify(pts):
        out = []
        m = len(pts)
        for i in range(m):
            p, c, nx = pts[i - 1], pts[i], pts[(i + 1) % m]
            if (c[0]-p[0])*(nx[1]-c[1]) - (c[1]-p[1])*(nx[0]-c[0]) != 0:
                out.append(c)
        return out

    markers = _markers(doc)
    rooms, problems = [], []
    rid_owner = {}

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

    def _poly_area_m2(pts):
        s = 0.0
        for i in range(len(pts)):
            x1, y1 = pts[i]
            x2, y2 = pts[(i + 1) % len(pts)]
            s += x1 * y2 - x2 * y1
        return abs(s) / 2 / 1e6

    # готовые зоны лифтов (этап 1.5): контур с холста, floodfill не переоткрывает
    lift_used = [False] * len(lift_polys)

    def process(ms, row_intervals, root_of, root_sizes, shape,
                to_px_f, to_model_f, mpp, errs):
        def area_of(rid):
            return float(root_sizes.get(root_of.get(rid, rid), 0)) * mpp ** 2 / 1e6

        for m in ms:
            if only and m["label"] != only:
                continue
            # якорь внутри контура шахты -> зона = контур с холста
            lift_done = False
            for li, lp in enumerate(lift_polys):
                if lift_used[li]:
                    continue
                cands = m.get("candidates") or [m["anchor"]]
                if any(_pip(ax, ay, lp) for ax, ay in cands):
                    lift_used[li] = True
                    rooms.append({
                        "label": m["label"],
                        "points": [[round(x, precision), round(y, precision)]
                                   for x, y in lp],
                        "area_m2": round(_poly_area_m2(lp), 1),
                        "confidence": "high",
                    })
                    lift_done = True
                    break
            if lift_done:
                continue
            # кандидаты якоря (концы/середина выноски): выбираем наименьший
            # регион в допуске по любому кандидату — дальний конец может
            # падать на стену, середина — на обстановку, а помещение бывает
            # по любую сторону от конца выноски. Если пиксель кандидата —
            # стена/обстановка, ищем ближайший свободный маленьким спиральным
            # поиском (до ~1.2 м), чтобы не выскочить в соседнее крыло.
            best = None
            for ax, ay in m.get("candidates") or [m["anchor"]]:
                px, py = to_px_f(ax, ay)
                sx, sy = int(px), int(py)
                for rad in [0] + list(range(2, 40, 2)):
                    hits = [(sx, sy)] if rad == 0 else []
                    if rad:
                        hits = [(sx, sy - rad), (sx, sy + rad),
                                (sx - rad, sy), (sx + rad, sy)]
                    for hx, hy in hits:
                        rid_c = rid_at(row_intervals, hx, hy, shape)
                        if rid_c is None:
                            continue
                        a_c = area_of(rid_c)
                        if min_a <= a_c <= max_a and \
                                (best is None or a_c < best[0]):
                            best = (a_c, rid_c)
                    if best is not None and rad > 0:
                        break
            rid = best[1] if best else None
            if rid is None:
                ax, ay = m["anchor"]
                px, py = to_px_f(ax, ay)
                sx, sy = int(px), int(py)
                rid = rid_at(row_intervals, sx, sy, shape)
            if rid is None:
                ax, ay = m["anchor"]
                px, py = to_px_f(ax, ay)
                sx, sy = int(px), int(py)
                found = None
                for rad in range(2, 250, 2):
                    for yy in (sy - rad, sy + rad):
                        rid2 = rid_at(row_intervals, sx, yy, shape)
                        if rid2 is not None and min_a <= area_of(rid2) <= max_a * 4:
                            found = rid2
                            break
                    if found:
                        break
                    for xx in (sx - rad, sx + rad):
                        rid2 = rid_at(row_intervals, xx, sy, shape)
                        if rid2 is not None and min_a <= area_of(rid2) <= max_a * 4:
                            found = rid2
                            break
                    if found:
                        break
                if found is None:
                    errs.append((m["label"], "anchor inside wall"))
                    continue
                rid = found
            area_m2 = area_of(rid)
            if area_m2 < min_a or area_m2 > max_a:
                errs.append((m["label"], f"area {area_m2:.1f} m2 out of range"))
                continue
            root = root_of.get(rid, rid)
            if root in rid_owner:
                errs.append((m["label"], f"region shared with {rid_owner[root]}"))
                continue
            mask = region_mask(row_intervals, root_of, rid, shape)
            poly_px = contour(mask)
            if len(poly_px) < 4:
                errs.append((m["label"], "contour failed"))
                continue
            pts = [to_model_f(x, y) for x, y in poly_px]
            closed = pts + [pts[0]]
            closed = douglas_peucker(closed, 2.5 * mpp)
            pts = closed[:-1]
            pts = [(snap(x, 0), snap(y, 1)) for x, y in pts]
            pts = simplify(pts)
            if len(pts) < 3:
                errs.append((m["label"], "degenerate"))
                continue
            rid_owner[root] = m["label"]
            confidence = "high" if len(pts) <= 12 else "low"
            rooms.append({
                "label": m["label"],
                "points": [[round(x, precision), round(y, precision)] for x, y in pts],
                "area_m2": round(area_m2, 1),
                "confidence": confidence,
            })

    # проход 1: сначала маркеры, у которых якорь близко к окружности
    # (реальные помещения), подозрительные выноски - в последнюю очередь
    markers.sort(key=lambda m: (m["anchor"][0] - m["circle"][0]) ** 2
                               + (m["anchor"][1] - m["circle"][1]) ** 2)
    ri, ro, rs = labeling(analyze(close_mm))
    process(markers, ri, ro, rs, (H, W), to_px, to_model, mm_per_px, problems)

    # проход 2: большой kernel для протёкших
    if close_mm_big > close_mm:
        failed = {l for l, _ in problems}
        retry = [m for m in markers if m["label"] in failed
                 and not (only and m["label"] != only)]
        if retry:
            problems[:] = [p for p in problems if p[0] not in {m["label"] for m in retry}]
            ri2, ro2, rs2 = labeling(analyze(close_mm_big))
            process(retry, ri2, ro2, rs2, (H, W), to_px, to_model,
                    mm_per_px, problems)

    # проход 3: локальная перестройка окна вокруг проблемных якорей.
    # На глобальном растре с грубым px_per_mm мелкие помещения (кабина
    # лифта ~2x1 м) съедаются закрытием проёмов; в окне 18x18 м считаем
    # растр с точностью 0.08 px/mm и малым close — мелкие полости выживают.
    if not only:
        failed_labels = {l for l, _ in problems}
        retry = [m for m in markers if m["label"] in failed_labels]
        for m in retry:
            problems[:] = [p for p in problems if p[0] != m["label"]]
        for m in retry:
            ax, ay = m["anchor"]
            WIN = 9000.0
            bx1, by1, bx2, by2 = ax - WIN, ay - WIN, ax + WIN, ay + WIN
            segs_l = [s for s in segs
                      if max(s[0], s[2]) >= bx1 and min(s[0], s[2]) <= bx2
                      and max(s[1], s[3]) >= by1 and min(s[1], s[3]) <= by2]
            if len(segs_l) < 8:
                problems.append((m["label"], "no walls near anchor"))
                continue
            px_loc = 0.08
            to_px_l, to_model_l, analyze_l, Wl, Hl = make_grid(
                (bx1, by1, bx2, by2), segs_l, px_loc)
            free_l = analyze_l(min(close_mm, 1200.0))
            ri3, ro3, rs3 = labeling(free_l)
            errs3 = []
            process([m], ri3, ro3, rs3, (Hl, Wl), to_px_l, to_model_l,
                    1.0 / px_loc, errs3)
            if errs3:
                problems.extend(errs3)
            elif not any(r["label"] == m["label"] for r in rooms):
                problems.append((m["label"], "local retry failed"))

    rooms.sort(key=lambda r: r["label"])

    # запись зон на холст (ТОТ ЖЕ файл; свой слой стёрт в начале)
    for r in rooms:
        A.put_poly(doc, A.L_ZONES, r["points"], A.X_ZONE,
                   close=True, subtype=str(r["label"]),
                   source="rooms_by_floodfill")
    doc.saveas(dxf_path)

    return {
        "ok": True,
        "skill": SKILL["name"],
        "stats": {"markers": len(markers), "rooms": len(rooms),
                  "problems": len(problems),
                  "img": [W, H]},
        "result": {"rooms": rooms[:max_segments],
                   "problems": [f"{l}: {w}" for l, w in problems]},
        "warnings": [],
    }
