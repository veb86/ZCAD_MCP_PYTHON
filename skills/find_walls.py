"""Detect walls from a fragmented plan: pairs of parallel close segments.

CHEATSHEET (как пользоваться, минимум токенов):
  run_skill("find_walls", params_json={"layers": [], "merge_gap": 2000})
    -> axes [{x1,y1,x2,y2}] -> zcad_draw_lines(lines_json=json.dumps(axes)).
  ПРОВЕРЕНО НА ПЛАНЕ ZCAD (помещение 10.98x6.54 м, контур замкнут):
    ПРОХОД 0+1 (здание): сначала run_skill('extract_room_zones') ->
    service_zones=боксы [[x1,y1,x2,y2],...] вокруг лифтов/лестниц
    (контуры взять с картинки dxf_to_png). Сегменты ВНУТРИ боксов
    (ступени/перила/обводка шахт) не участвуют в парах. Эффект:
    73 -> 63 оси, контур шахт чистый. clusters из room_zones -
    отправлять ИИ на визуальную проверку.
    layers=[] (ВСЕ слои! грани одной стены бывают на разных слоях:
    "Основная"+"Сплошная тонкая"), merge_gap=2000 (ось сквозь проёмы),
    dedup_offset=250, join_corners=true (join_tolerance=800, ПОСЛЕДНИЙ
    этап - иначе мусорные оси портят замыкание; умеет extend И trim),
    orthogonal_only=true, min_axis_length=800 (СПРАШИВАЙ у пользователя
    масштаб плана: ~5-10% от меньшей стороны помещения),
    cluster_drop/cluster_anchor=true (короткие оси <1500 в скоплении
    radius=2000 или у длинной оси = узлы/колонны, НЕ рисовать).
  КЛЮЧЕВОЕ ПРАВИЛО ОТДЕЛКИ (прижалось на реальном плане): пары ищутся
  EVIDENCE-FIRST - сортировка по min(длина грани) по убыванию. Примыкающие
  пары, разделяющие одну линию: одна из них отделка (у неё одна короткая
  грань). Близость (distance-first) НЕ работает - отделка ворует грань стены.
  Стена = пара: зазор 100..800, overlap >=150.
  Ответ бери из result.axes, НЕ walls (axes готовы для zcad_draw_lines).

Pipeline:
1. Collect straight segments from LINE and straight parts of LWPOLYLINE/POLYLINE.
2. Group segments by direction (angle modulo 180, tolerance angle_tol_deg).
3. Inside each group project segments onto the group normal; sort by offset.
4. A wall = two parallel segments with distance in [min_wall, max_wall]
   whose projections onto the direction overlap by at least min_overlap.
   The axis is the midline over the overlap interval.
5. Merge collinear axis pieces closer than merge_gap into one wall axis.

The result contains wall axes as {x1,y1,x2,y2} - ready for zcad_draw_lines.
"""

import math

import ezdxf

SKILL = {
    "name": "find_walls",
    "description": (
        "Detects walls in a fragmented plan DXF: pairs parallel segments with "
        "distance in [min_wall,max_wall] and enough overlap, returns wall axes "
        "(midlines) {x1,y1,x2,y2} for zcad_draw_lines plus per-wall thickness/"
        "length/angle/layers."
    ),
    "params": {
        "min_wall": 100.0,
        "max_wall": 800.0,
        "angle_tol_deg": 1.0,
        "min_overlap": 100.0,
        "min_length": 50.0,
        "layers": [],
        "merge_gap": 200.0,
        "join_corners": True,
        "join_tolerance": 800.0,
        "orthogonal_only": True,
        "dedup_offset": 250.0,
        "min_axis_length": 800.0,
        "cluster_drop": True,
        "cluster_short": 1500.0,
        "cluster_radius": 2000.0,
        "cluster_anchor": True,
        "precision": 2,
    },
}


def _segments(doc, min_length, layers):
    segs = []
    msp = doc.modelspace()

    def add(x1, y1, x2, y2, layer):
        dx, dy = x2 - x1, y2 - y1
        length = math.hypot(dx, dy)
        if length < min_length:
            return
        if layers and layer not in layers:
            return
        segs.append((x1, y1, x2, y2, layer, length))

    for e in msp.query("LINE"):
        s, t = e.dxf.start, e.dxf.end
        add(s.x, s.y, t.x, t.y, e.dxf.layer)
    for e in msp.query("LWPOLYLINE"):
        pts = list(e.get_points("xy"))
        for i in range(len(pts) - 1):
            add(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], e.dxf.layer)
        if e.closed and len(pts) > 2:
            add(pts[-1][0], pts[-1][1], pts[0][0], pts[0][1], e.dxf.layer)
    for e in msp.query("POLYLINE"):
        pts = [(v.dxf.location.x, v.dxf.location.y) for v in e.vertices]
        for i in range(len(pts) - 1):
            add(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], e.dxf.layer)
    return segs


def _group_key(angle_deg, tol):
    # angle modulo 180, quantized by tolerance
    a = angle_deg % 180.0
    if a >= 180.0 - tol / 2.0:
        a = 0.0
    return round(a / tol) * tol


def run(dxf_path: str, params: dict) -> dict:
    min_wall = float(params.get("min_wall", 100.0))
    max_wall = float(params.get("max_wall", 800.0))
    tol = float(params.get("angle_tol_deg", 1.0))
    min_overlap = float(params.get("min_overlap", 100.0))
    min_length = float(params.get("min_length", 50.0))
    merge_gap = float(params.get("merge_gap", 200.0))
    precision = int(params.get("precision", 2))
    layers = params.get("layers") or []
    max_segments = int(params.get("max_segments", 200))

    doc = ezdxf.readfile(dxf_path)
    segs = _segments(doc, min_length, layers)

    # Pass 1: mask service zones (staircases / lift shafts). Segments fully
    # inside a service box are interior detail (steps, railings, shaft trim)
    # and never form wall axes. Boundary-crossing segments are kept.
    # service_zones: JSON [[x1,y1,x2,y2], ...] in model units.
    raw_zones = params.get("service_zones") or []
    if isinstance(raw_zones, str):
        try:
            import json as _json
            raw_zones = _json.loads(raw_zones)
        except Exception:
            raw_zones = []
    if raw_zones:
        boxes = [(min(z[0], z[2]), min(z[1], z[3]), max(z[0], z[2]), max(z[1], z[3]))
                 for z in raw_zones]
        kept = []
        for s in segs:
            inside = 0
            for bx1, by1, bx2, by2 in boxes:
                if (bx1 <= s[0] <= bx2 and by1 <= s[1] <= by2
                        and bx1 <= s[2] <= bx2 and by1 <= s[3] <= by2):
                    inside += 1
                    break
            if not inside:
                kept.append(s)
        segs = kept

    # group by direction
    groups = {}
    for s in segs:
        ang = math.degrees(math.atan2(s[3] - s[1], s[2] - s[0])) % 180.0
        key = _group_key(ang, tol)
        groups.setdefault(key, []).append((s, ang))

    # keep only directions orthogonal to the plan (0/90 deg) unless disabled
    if params.get("orthogonal_only", True):
        groups = {k: v for k, v in groups.items()
                  if min(k % 180.0, abs(90.0 - k % 180.0)) <= tol + 0.5}

    walls = []
    for key, items in groups.items():
        rad = math.radians(key)
        d = (math.cos(rad), math.sin(rad))       # direction
        n = (-math.sin(rad), math.cos(rad))      # normal
        proj = []
        for (x1, y1, x2, y2, layer, length), ang in items:
            o = x1 * n[0] + y1 * n[1]
            t1 = x1 * d[0] + y1 * d[1]
            t2 = x2 * d[0] + y2 * d[1]
            if t1 > t2:
                t1, t2 = t2, t1
            proj.append({"o": o, "t1": t1, "t2": t2, "layer": layer,
                         "len": length})
        proj.sort(key=lambda p: p["o"])

        # Evidence-first pairing: a wall is a pair of LONG parallel lines;
        # trim/otdelka pairs share one long and one short line (user rule:
        # adjacent pairs sharing one side mean one of them is trim). Sort
        # candidates by min(face length) desc so the real wall pair wins
        # over nearer trim pairs; then greedily accept.
        candidates = []
        for i in range(len(proj)):
            oi, ai, bi = proj[i]["o"], proj[i]["t1"], proj[i]["t2"]
            for j in range(i + 1, len(proj)):
                dist = proj[j]["o"] - oi
                if dist > max_wall:
                    break
                if dist < min_wall - 1e-6:
                    continue
                ov1 = max(ai, proj[j]["t1"])
                ov2 = min(bi, proj[j]["t2"])
                if ov2 - ov1 < min_overlap:
                    continue
                evidence = min(proj[i]["len"], proj[j]["len"])
                overlap = ov2 - ov1
                candidates.append((-overlap, -evidence, dist, i, j, ov1, ov2))
        candidates.sort()
        used = set()
        for _negov, _negev, dist, i, j, ov1, ov2 in candidates:
            if i in used or j in used:
                continue
            used.add(i)
            used.add(j)
            o_mid = (proj[i]["o"] + proj[j]["o"]) / 2.0
            walls.append({
                "key": key, "o": o_mid, "t1": ov1, "t2": ov2,
                "thickness": dist,
                "layers": sorted({proj[i]["layer"], proj[j]["layer"]}),
            })

    # merge collinear axis pieces (same group, same offset, small gap)
    walls.sort(key=lambda w: (w["key"], round(w["o"], 1), w["t1"]))
    merged = []
    for w in walls:
        if merged:
            m = merged[-1]
            if (m["key"] == w["key"] and abs(m["o"] - w["o"]) < 1.0
                    and w["t1"] - m["t2"] <= merge_gap):
                m["t2"] = max(m["t2"], w["t2"])
                m["thickness"] = (m["thickness"] + w["thickness"]) / 2.0
                m["layers"] = sorted(set(m["layers"]) | set(w["layers"]))
                continue
        merged.append(dict(w))

    # Deduplicate near-coincident axes (e.g. window casements on furnishing
    # layers pair into axes parallel and close to the real wall axis): keep
    # the strongest (longest) axis of each cluster and union its interval.
    dd = float(params.get("dedup_offset", 250.0) or 250.0)
    if dd > 0 and merged:
        kept = []
        for m in sorted(merged, key=lambda w: (w["key"], w["o"], w["t1"])):
            matches = [k for k in kept
                       if k["key"] == m["key"] and abs(k["o"] - m["o"]) < dd
                       and m["t1"] <= k["t2"] and m["t2"] >= k["t1"]]
            if not matches:
                kept.append(dict(m))
                continue
            base = max(matches + [m], key=lambda w: w["t2"] - w["t1"])
            keep = dict(base)
            for w in matches + [m]:
                keep["t1"] = min(keep["t1"], w["t1"])
                keep["t2"] = max(keep["t2"], w["t2"])
                keep["layers"] = sorted(set(keep["layers"]) | set(w["layers"]))
            for w in matches:
                kept.remove(w)
            kept.append(keep)
        kept.sort(key=lambda w: (w["key"], w["o"], w["t1"]))
        merged = kept

    # Drop axes too short to be a room wall. Ask the user for the plan scale
    # (typical room size) and set min_axis_length ~5-10% of the smallest
    # room dimension (default 800 mm suits rooms of ~6 m and larger).
    min_axis = float(params.get("min_axis_length", 800.0) or 0.0)
    if min_axis > 0:
        merged = [m for m in merged if (m["t2"] - m["t1"]) >= min_axis]

    # Cluster filter: short axes crowded in one zone are column/window-block
    # nodes ("columns are part of the wall - nothing should be drawn inside
    # them"). Short axis = shorter than cluster_short; short axes whose
    # expanded bounding boxes (by cluster_radius) intersect form a cluster;
    # every short axis in a cluster of 2+ is dropped. Lonely short axes
    # (shafts etc.) survive.
    if params.get("cluster_drop", True):
        short_len = float(params.get("cluster_short", 1500.0) or 1500.0)
        radius = float(params.get("cluster_radius", 2000.0) or 2000.0)
        shorts = [m for m in merged if (m["t2"] - m["t1"]) < short_len]

        def _bbox(m):
            rad = math.radians(m["key"])
            d = (math.cos(rad), math.sin(rad))
            n = (-math.sin(rad), math.cos(rad))
            pts = [(d[0] * m["t1"] + n[0] * m["o"], d[1] * m["t1"] + n[1] * m["o"]),
                   (d[0] * m["t2"] + n[0] * m["o"], d[1] * m["t2"] + n[1] * m["o"])]
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            return (min(xs) - radius, min(ys) - radius,
                    max(xs) + radius, max(ys) + radius)

        if len(shorts) >= 2:
            parent = list(range(len(shorts)))

            def _find(a):
                while parent[a] != a:
                    parent[a] = parent[parent[a]]
                    a = parent[a]
                return a

            boxes = [_bbox(m) for m in shorts]
            for a in range(len(shorts)):
                for b in range(a + 1, len(shorts)):
                    if (boxes[a][0] <= boxes[b][2] and boxes[b][0] <= boxes[a][2]
                            and boxes[a][1] <= boxes[b][3] and boxes[b][1] <= boxes[a][3]):
                        parent[_find(a)] = _find(b)
            drop_ids = set()
            roots = {}
            for idx, m in enumerate(shorts):
                roots.setdefault(_find(idx), []).append(idx)
            for members in roots.values():
                if len(members) >= 2:
                    drop_ids.update(id(shorts[i]) for i in members)
            merged = [m for m in merged if id(m) not in drop_ids]

        # Anchored short axes: a short axis crossing a LONG axis is a wall
        # node/column corner, not a wall - drop it too (columns are part of
        # the wall; nothing is drawn inside them).
        if params.get("cluster_anchor", True) and merged:
            longs = [(m, _bbox(m)) for m in merged
                     if (m["t2"] - m["t1"]) >= short_len]
            keep = []
            for m in merged:
                if (m["t2"] - m["t1"]) >= short_len:
                    keep.append(m)
                    continue
                bb = _bbox(m)
                hit = any(lb[0] <= bb[2] and bb[0] <= lb[2]
                          and lb[1] <= bb[3] and bb[1] <= lb[3]
                          for _lm, lb in longs)
                if not hit:
                    keep.append(m)
            merged = keep

    # Join corners: extend axis endpoints to intersections with perpendicular
    # axes within join_tolerance, so wall centerlines meet at corners instead
    # of stopping short (double-line plans have small mismatches at corners).
    join = params.get("join_corners", True)
    jtol = float(params.get("join_tolerance", 800.0) or 800.0)
    if join and jtol > 0:
        def _unit(key):
            rad = math.radians(key)
            return ((math.cos(rad), math.sin(rad)),
                    (-math.sin(rad), math.cos(rad)))

        def _join_pass(moving_key):
            movers = [m for m in merged if m["key"] == moving_key]
            fixed = [m for m in merged if m["key"] != moving_key]
            if not movers or not fixed:
                return
            d_m, n_m = _unit(moving_key)
            for m in movers:
                for f in fixed:
                    d_f, n_f = _unit(f["key"])
                    # solve d_m*t - d_f*s = n_f*f.o - n_m*m.o
                    det = d_m[0] * (-d_f[1]) - d_m[1] * (-d_f[0])
                    if abs(det) < 1e-9:
                        continue
                    rx = n_f[0] * f["o"] - n_m[0] * m["o"]
                    ry = n_f[1] * f["o"] - n_m[1] * m["o"]
                    t = (rx * (-d_f[1]) - ry * (-d_f[0])) / det
                    s = (d_m[0] * ry - d_m[1] * rx) / det
                    if not (f["t1"] - jtol <= s <= f["t2"] + jtol):
                        continue
                    # snap either end to the intersection: extend OR trim.
                    # Without trimming, an axis overshooting a corner node
                    # (thicker corner zone pushes the midline past the
                    # perpendicular wall axis) never connects.
                    if -jtol <= m["t1"] - t <= jtol:
                        m["t1"] = t
                    elif -jtol <= t - m["t2"] <= jtol:
                        m["t2"] = t

        _join_pass(0.0)
        _join_pass(90.0)

    axes = []
    out_walls = []
    for m in merged:
        rad = math.radians(m["key"])
        d = (math.cos(rad), math.sin(rad))
        n = (-math.sin(rad), math.cos(rad))
        p1 = (d[0] * m["t1"] + n[0] * m["o"], d[1] * m["t1"] + n[1] * m["o"])
        p2 = (d[0] * m["t2"] + n[0] * m["o"], d[1] * m["t2"] + n[1] * m["o"])
        length = m["t2"] - m["t1"]
        axes.append({"x1": round(p1[0], precision), "y1": round(p1[1], precision),
                     "x2": round(p2[0], precision), "y2": round(p2[1], precision)})
        out_walls.append({
            "axis": axes[-1],
            "thickness": round(m["thickness"], precision),
            "length": round(length, precision),
            "angle_deg": round(m["key"], 2),
            "layers": m["layers"],
        })

    return {
        "ok": True,
        "skill": SKILL["name"],
        "stats": {
            "segments_total": len(segs),
            "direction_groups": len(groups),
            "wall_pairs": len(walls),
            "walls_merged": len(merged),
        },
        "result": {
            "walls": out_walls[:max_segments],
            "axes": axes[:max_segments],
        },
        "warnings": [] if len(merged) <= max_segments else
        ["result truncated to max_segments=%d" % max_segments],
    }
