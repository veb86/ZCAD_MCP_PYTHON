"""Pass A: rooms as faces of the wall planar graph (vector-exact).

CHEATSHEET:
  run_skill("extract_room_faces")   # на floor DXF
  -> result.rooms [{label, points, area_m2, centroid}] - готовые полигоны
     для SPACE_ADD_ROOM (points НЕ прямоугольник, реальная форма грани).
  result.unmarked_faces - коридоры/шахты (площадь, центроид) - ИИ смотрит
  кропы и решает. result.multi_marker - ошибки разметки маркеров.
  ПРИНЦИП: одна грань = одно помещение. Маркер = центр окружности
  (point-in-polygon), выноски НЕ нужны.

Pipeline:
1. Orthogonal wall segments (all non-marker layers), coords quantized 1 mm.
2. Split at intersections -> atomic edges -> graph nodes/edges.
3. Door gaps: pair dangling collinear ends <= door_gap (default 2000 mm)
   with a virtual edge.
4. Clockwise face traversal from every directed edge -> minimal faces.
5. Classify: marker circle inside face -> room; tiny face -> shaft;
   huge face -> outside; rest -> unmarked (corridor candidates).
6. Collinear vertices removed; polygon oriented for SpaceAddPoly.
"""

import math

import ezdxf

SKILL = {
    "name": "extract_room_faces",
    "description": (
        "Pass A room detection via planar-graph faces: split wall segments, "
        "close door gaps, extract faces, assign marker circles. Returns room "
        "polygons for SPACE_ADD_ROOM + unmarked/multi-marker diagnostics. "
        "Params: door_gap, min_area_m2, max_area_m2, angle_tol_deg."
    ),
    "params": {
        "door_gap": 2000.0,
        "min_area_m2": 0.5,
        "max_area_m2": 500.0,
        "angle_tol_deg": 1.0,
        "precision": 1,
    },
}

MARKER_HINTS = ("маркер", "помещ")


def _segments(doc, tol):
    msp = doc.modelspace()
    segs = []
    for e in msp.query("LINE"):
        if any(h in e.dxf.layer.lower() for h in MARKER_HINTS):
            continue
        segs.append((e.dxf.start.x, e.dxf.start.y, e.dxf.end.x, e.dxf.end.y))
    for e in msp.query("LWPOLYLINE"):
        if any(h in e.dxf.layer.lower() for h in MARKER_HINTS):
            continue
        pts = list(e.get_points("xy"))
        for i in range(len(pts) - 1):
            segs.append((pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1]))
        if e.closed and len(pts) > 2:
            segs.append((pts[-1][0], pts[-1][1], pts[0][0], pts[0][1]))
    out = []
    for x1, y1, x2, y2 in segs:
        dx, dy = x2 - x1, y2 - y1
        L = math.hypot(dx, dy)
        if L < 1:
            continue
        ang = math.degrees(math.atan2(dy, dx)) % 180.0
        ortho = ang <= tol or abs(ang - 90.0) <= tol or 180.0 - ang <= tol
        if not ortho:
            continue  # не ортогональные (дверные раскрытия и пр.)
        out.append((x1, y1, x2, y2))
    return out


def run(dxf_path: str, params: dict) -> dict:
    door_gap = float(params.get("door_gap", 2000.0) or 2000.0)
    min_a = float(params.get("min_area_m2", 0.5) or 0.5) * 1e6
    max_a = float(params.get("max_area_m2", 500.0) or 500.0) * 1e6
    precision = int(params.get("precision", 1))
    max_segments = int(params.get("max_segments", 100))

    doc = ezdxf.readfile(dxf_path)
    segs = _segments(doc, float(params.get("angle_tol_deg", 1.0)))
    Q = lambda v: round(v)  # квантование 1 мм

    # --- 2. разбиение в точках пересечения ---
    cuts = {}  # (x1,y1,x2,y2) in quantized -> set of t params (0..1)
    qsegs = []
    for x1, y1, x2, y2 in segs:
        qsegs.append((Q(x1), Q(y1), Q(x2), Q(y2)))
    n = len(qsegs)
    for i in range(n):
        ax1, ay1, ax2, ay2 = qsegs[i]
        amin_x, amax_x = min(ax1, ax2), max(ax1, ax2)
        amin_y, amax_y = min(ay1, ay2), max(ay1, ay2)
        for j in range(i + 1, n):
            bx1, by1, bx2, by2 = qsegs[j]
            if (max(ax1, bx1) > min(ax2, bx2) + 1) or (max(ay1, by1) > min(by2, by2) + 1):
                continue  # bbox не пересекаются
            dax, day = ax2 - ax1, ay2 - ay1
            dbx, dby = bx2 - bx1, by2 - by1
            den = dax * dby - day * dbx
            if abs(den) < 1e-9:
                continue
            t = ((bx1 - ax1) * dby - (by1 - ay1) * dbx) / den
            u = ((bx1 - ax1) * day - (by1 - ay1) * dax) / den
            if -1e-9 <= t <= 1 + 1e-9 and -1e-9 <= u <= 1 + 1e-9:
                t = min(max(t, 0.0), 1.0)
                cuts.setdefault(i, set()).add(t)
                cuts.setdefault(j, set()).add(u)

    # --- 3. атомарные рёбра ---
    edges = set()  # frozenset двух узлов
    adj = {}       # node -> set(nodes)
    def add_edge(p, q):
        if p == q:
            return
        e = (p, q) if p <= q else (q, p)
        edges.add(e)
        adj.setdefault(p, set()).add(q)
        adj.setdefault(q, set()).add(p)

    for i, (x1, y1, x2, y2) in enumerate(qsegs):
        ts = cuts.get(i, set()) | {0.0, 1.0}
        pts = sorted((x1 + (x2 - x1) * t, y1 + (y2 - y1) * t) for t in ts)
        nodes = [(Q(px), Q(py)) for px, py in pts]
        for a, b in zip(nodes, nodes[1:]):
            add_edge(a, b)

    # --- 3б. виртуальные рёбра через дверные проёмы ---
    def proper_cross(p, q, r, s):
        """пара отрезков p-q и r-s пересекается внутри обоих"""
        def o(a, b, c):
            return (b[0]-a[0])*(c[1]-a[1]) - (b[1]-a[1])*(c[0]-a[0])
        d1, d2 = o(r, s, p), o(r, s, q)
        d3, d4 = o(p, q, r), o(p, q, s)
        return ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0))

    def crosses_any(p, q):
        gx1, gx2 = min(p[0], q[0]), max(p[0], q[0])
        gy1, gy2 = min(p[1], q[1]), max(p[1], q[1])
        for a, b in edges:
            if max(a[0], b[0]) < gx1 or min(a[0], b[0]) > gx2:
                continue
            if max(a[1], b[1]) < gy1 or min(a[1], b[1]) > gy2:
                continue
            if a in (p, q) or b in (p, q):
                continue
            if proper_cross(p, q, a, b):
                return True
        return False

    def collinear_pair(p, q):
        gap = abs(p[0] - q[0]) + abs(p[1] - q[1])
        return (p[0] == q[0] or p[1] == q[1]) and 300 < gap <= door_gap

    dangling = [p for p, ns in adj.items() if len(ns) == 1]
    used = set()
    for i, p in enumerate(dangling):
        if i in used:
            continue
        for j in range(i + 1, len(dangling)):
            if j in used:
                continue
            q = dangling[j]
            if (collinear_pair(p, q) and q not in adj.get(p, ())
                    and not crosses_any(p, q)):
                add_edge(p, q)
                used.add(i)
                used.add(j)
                break

    # --- 4. обход граней (правый поворот, по часовой) ---
    def turn_angle(prev, node, nxt):
        v1 = (node[0] - prev[0], node[1] - prev[1])
        v2 = (nxt[0] - node[0], nxt[1] - node[1])
        a1 = math.atan2(v1[1], v1[0])
        a2 = math.atan2(v2[1], v2[0])
        da = a2 - a1
        while da <= -math.pi:
            da += 2 * math.pi
        while da > math.pi:
            da -= 2 * math.pi
        return da  # <0 правый поворот

    visited = set()
    faces = []
    for a, b in list(edges):
        for start in ((a, b), (b, a)):
            if start in visited:
                continue
            face = []
            prev, node = start[0], start[1]
            loop = [(prev, node)]
            guard = 0
            while True:
                guard += 1
                if guard > 100000:
                    break
                nbs = [x for x in adj.get(node, ()) if x != prev]
                if not nbs:
                    break
                # резкий правый поворот (по часовой) - грань справа
                nxt = min(nbs, key=lambda x: turn_angle(prev, node, x))
                loop.append((node, nxt))
                prev, node = node, nxt
                if (prev, node) == start:
                    break
            for d in loop:
                visited.add(d)
                visited.add((d[1], d[0]))
            if node == start[1] and len(loop) >= 3:
                poly = [loop[0][0]] + [e[1] for e in loop]
                # площадь
                s = 0.0
                for (x1, y1), (x2, y2) in zip(poly, poly[1:] + [poly[0]]):
                    s += x1 * y2 - x2 * y1
                faces.append((abs(s) / 2.0, poly))

    # --- 5. классификация ---
    def simplify(poly):
        out = []
        m = len(poly)
        for i in range(m):
            p, c, nx = poly[i - 1], poly[i], poly[(i + 1) % m]
            v1 = (c[0] - p[0], c[1] - p[1])
            v2 = (nx[0] - c[0], nx[1] - c[1])
            if v1[0] * v2[1] - v1[1] * v2[0] != 0:  # угол, не коллинеарен
                out.append(c)
        return out

    def inside(pt, poly):
        x, y = pt
        inn = False
        m = len(poly)
        for i in range(m):
            x1, y1 = poly[i]
            x2, y2 = poly[(i + 1) % m]
            if (y1 > y) != (y2 > y):
                xin = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
                if xin > x:
                    inn = not inn
        return inn

    markers = []
    for e in doc.modelspace().query("CIRCLE"):
        if any(h in e.dxf.layer.lower() for h in MARKER_HINTS):
            markers.append((Q(e.dxf.center.x), Q(e.dxf.center.y)))
    labels = {}
    for e in doc.modelspace().query("TEXT"):
        if any(h in e.dxf.layer.lower() for h in MARKER_HINTS):
            t = str(e.dxf.text).strip()
            if t:
                labels[(Q(e.dxf.insert.x), Q(e.dxf.insert.y))] = t

    rooms, unmarked, multi, tiny, huge = [], [], [], 0, 0
    for area, poly in faces:
        if area > max_a:
            huge += 1
            continue
        if area < min_a:
            tiny += 1
            continue
        sp = simplify(poly)
        if len(sp) < 3:
            continue
        found = [(labels.get((mx, my)), (mx, my)) for mx, my in markers if inside((mx, my), sp)]
        found = [(l, p) for l, p in found if l]
        cx = sum(p[0] for p in sp) / len(sp)
        cy = sum(p[1] for p in sp) / len(sp)
        if len(found) == 1:
            rooms.append({"label": found[0][0],
                          "points": [[round(px, precision), round(py, precision)] for px, py in sp],
                          "area_m2": round(area / 1e6, 1),
                          "centroid": [round(cx, precision), round(cy, precision)]})
        elif len(found) > 1:
            multi.append({"labels": [l for l, _ in found],
                          "area_m2": round(area / 1e6, 1),
                          "centroid": [round(cx, precision), round(cy, precision)]})
        else:
            unmarked.append({"area_m2": round(area / 1e6, 1),
                             "centroid": [round(cx, precision), round(cy, precision)]})

    rooms.sort(key=lambda r: r["label"])
    unmarked.sort(key=lambda f: -f["area_m2"])
    return {
        "ok": True,
        "skill": SKILL["name"],
        "stats": {"segments": len(segs), "nodes": len(adj), "edges": len(edges),
                  "faces": len(faces), "rooms": len(rooms),
                  "unmarked": len(unmarked), "multi_marker": len(multi),
                  "tiny": tiny, "huge": huge},
        "result": {"rooms": rooms[:max_segments],
                   "unmarked_faces": unmarked[:30],
                   "multi_marker": multi[:10]},
        "warnings": [] if len(rooms) <= max_segments else ["rooms truncated"],
    }
