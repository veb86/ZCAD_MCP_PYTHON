"""Detect the building outer boundary and WRITE it onto the plan DXF.

CHEATSHEET:
  run_skill("detect_boundary", params_json={})
    -> result.{path, bbox, perimeter_m}
  ПЕРВЫЙ скилл конвейера: находит внешний контур здания (силуэт стен
  Фасад/Основная, заделка обрезанных краёв фрагмента), записывает его
  ЗАМКНУТОЙ полилинией на слой ZCAD_ANALYSIS_BOUNDARY с XDATA
  appid ZCAD_ANALYSIS -> "building_boundary" В ТОТ ЖЕ ФАЙЛ, который
  открыл (идемпотентно: старая полилиния стирается). Контур = стена,
  вытеканий за здание нет. Пользователь МОЖЕТ править полилинию руками.
  Картинку для проверки делай через dxf_to_png/dxf_annotate.

Params: out (опционально — доп. копия файла), wall_hints
(фасад/основн/стен), px_mm (0.02), close_mm (2000), simplify_mm (250).
"""

import math
import os

import ezdxf
import numpy as np
from PIL import Image, ImageDraw

SKILL = {
    "name": "detect_boundary",
    "description": (
        "First-in-pipeline: detects the building outer contour (wall "
        "silhouette, cut fragment edges sealed), writes it as a closed "
        "polyline on layer ZCAD_ANALYSIS_BOUNDARY with XDATA "
        "ZCAD_ANALYSIS=building_boundary into a NEW DXF. Downstream "
        "skills consume the bounded DXF: the contour acts as a wall. "
        "User may edit the polyline manually in ZCAD."
    ),
    "params": {
        "out": "",
        "wall_hints": ["фасад", "основн", "стен"],
        "px_mm": 0.02,
        "close_mm": 2000.0,
        "simplify_mm": 250.0,
    },
}

LAYER = "ZCAD_ANALYSIS_BOUNDARY"
APPID = "ZCAD_ANALYSIS"


def run(dxf_path: str, params: dict) -> dict:
    # единый холст: результат пишется В ТОТ ЖЕ файл; out (опционально)
    # = дополнительная копия для совместимости
    out = str(params.get("out") or "")
    if out and not os.path.isabs(out):
        for pref in ("workspace/", "workspace\\"):
            if out.startswith(pref):
                out = out[len(pref):]
        out = os.path.join(os.path.dirname(os.path.abspath(dxf_path)), out)
    hints = [h.lower() for h in (params.get("wall_hints") or ["фасад", "основн"])]
    px = float(params.get("px_mm", 0.02) or 0.02)
    close_mm = float(params.get("close_mm", 4000.0) or 4000.0)
    eps = float(params.get("simplify_mm", 250.0) or 250.0)

    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()
    segs = []
    for e in msp.query("LINE"):
        if any(h in e.dxf.layer.lower() for h in hints):
            segs.append((e.dxf.start.x, e.dxf.start.y, e.dxf.end.x, e.dxf.end.y))
    for e in msp.query("LWPOLYLINE"):
        if not any(h in e.dxf.layer.lower() for h in hints):
            continue
        pts = list(e.get_points("xy"))
        for i in range(len(pts) - 1):
            segs.append((pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1]))
        if e.closed and len(pts) > 2:
            segs.append((pts[-1][0], pts[-1][1], pts[0][0], pts[0][1]))
    if not segs:
        return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                "warnings": ["no wall segments on hint layers"]}
    xs = [v for s in segs for v in (s[0], s[2])]
    ys = [v for s in segs for v in (s[1], s[3])]
    min_x, max_x = min(xs) - 3000, max(xs) + 3000
    min_y, max_y = min(ys) - 3000, max(ys) + 3000
    W = int((max_x - min_x) * px) + 2
    H = int((max_y - min_y) * px) + 2

    img = Image.new("L", (W, H), 0)
    dr = ImageDraw.Draw(img)
    lw = max(2, int(100 * px))
    for x1, y1, x2, y2 in segs:
        p1 = ((x1 - min_x) * px, (max_y - y1) * px)
        p2 = ((x2 - min_x) * px, (max_y - y2) * px)
        dr.line([p1, p2], fill=255, width=lw)
    wall = np.asarray(img) > 0
    # заделка обрезанных краёв: квадратное закрытие, затем заливка дыр
    k = max(3, int(close_mm * px))
    if k % 2 == 0:
        k += 1
    from PIL import ImageFilter
    w2 = np.asarray(Image.fromarray((wall * 255).astype("uint8"))
                    .filter(ImageFilter.MaxFilter(k)).filter(ImageFilter.MinFilter(k))) > 0
    # fill holes: BFS свободы от углов; недостижимое свободное = дыра = стена
    free = ~w2
    seen = np.zeros_like(free)
    from collections import deque
    q = deque()
    for x in range(W):
        for y in (0, H - 1):
            if free[y, x] and not seen[y, x]:
                seen[y, x] = True
                q.append((x, y))
    for y in range(H):
        for x in (0, W - 1):
            if free[y, x] and not seen[y, x]:
                seen[y, x] = True
                q.append((x, y))
    while q:
        x, y = q.popleft()
        for nx, ny in ((x+1, y), (x-1, y), (x, y+1), (x, y-1)):
            if 0 <= nx < W and 0 <= ny < H and free[ny, nx] and not seen[ny, nx]:
                seen[ny, nx] = True
                q.append((nx, ny))
    solid = w2 | (~seen)  # стены + дыры

    # внешний контур: обход границы маски (marching squares упрощённо —
    # точки, где solid соседствует с внешним свободным)
    m = np.zeros((H + 2, W + 2), dtype=bool)
    m[1:-1, 1:-1] = solid
    edges = {}
    for y in range(H + 1):
        for x in range(W + 1):
            if not m[y, x]:
                continue
            if not m[y - 1, x]:
                edges.setdefault((x, y), []).append((x + 1, y))
            if not m[y, x + 1]:
                edges.setdefault((x + 1, y), []).append((x + 1, y + 1))
            if not m[y + 1, x]:
                edges.setdefault((x + 1, y + 1), []).append((x, y + 1))
            if not m[y, x - 1]:
                edges.setdefault((x, y + 1), []).append((x, y))
    loops = []
    while edges:
        p0 = next(iter(edges))
        loop = [p0]
        cur = p0
        for _ in range(2000000):
            nxt = edges.get(cur)
            if not nxt:
                break
            q2 = nxt.pop()
            if not nxt:
                del edges[cur]
            loop.append(q2)
            cur = q2
            if cur == p0:
                break
        if len(loop) >= 4 and loop[-1] == loop[0]:
            loops.append(loop[:-1])
    if not loops:
        return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                "warnings": ["contour not found"]}
    loop = max(loops, key=len)  # внешний = самый длинный

    def to_model(px_, py_):
        return (min_x + px_ / px, max_y - py_ / px)

    pts = [to_model(x, y) for x, y in loop]

    # Douglas-Peucker
    def dp(points, eps_px):
        if len(points) < 3:
            return points
        keep = [False] * len(points)
        keep[0] = keep[-1] = True
        stack = [(0, len(points) - 1)]
        while stack:
            a, b = stack.pop()
            if b <= a + 1:
                continue
            x1, y1 = points[a]
            x2, y2 = points[b]
            dx, dy = x2 - x1, y2 - y1
            norm = math.hypot(dx, dy)
            dmax, imax = -1, -1
            for i in range(a + 1, b):
                px_, py_ = points[i]
                d = abs((px_ - x1) * dy - (py_ - y1) * dx) / norm if norm > 1e-9 \
                    else math.hypot(px_ - x1, py_ - y1)
                if d > dmax:
                    dmax, imax = d, i
            if dmax > eps_px:
                keep[imax] = True
                stack.append((a, imax))
                stack.append((imax, b))
        return [p for p, k in zip(points, keep) if k]

    pts_px = [(p[0], p[1]) for p in loop]
    simp = dp(pts_px, eps * px)
    out_pts = [to_model(x, y) for x, y in simp]

    # прищёлкивание к фасаду: вершина -> проекция на ближайший стеновой
    # сегмент (если < 1200 мм) — контур ложится на реальные стены, а не
    # на разъехавшийся силуэт морфологии
    def snap(px_, py_):
        best_d, best_pt = 1200.0, None
        for x1, y1, x2, y2 in segs:
            dx, dy = x2 - x1, y2 - y1
            ll2 = dx * dx + dy * dy
            if ll2 < 1:
                continue
            t = max(0.0, min(1.0, ((px_ - x1) * dx + (py_ - y1) * dy) / ll2))
            qx, qy = x1 + t * dx, y1 + t * dy
            d = math.hypot(px_ - qx, py_ - qy)
            if d < best_d:
                best_d, best_pt = d, (qx, qy)
        return best_pt if best_pt else (px_, py_)

    out_pts = [snap(x, y) for x, y in out_pts]

    # запись НА ТОТ ЖЕ файл (идемпотентно: старая разметка стирается)
    doc2 = ezdxf.readfile(dxf_path)
    import sys as _sys
    _sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import _analysis_io as A
    A.wipe(doc2, A.L_BOUNDARY)
    A.put_poly(doc2, A.L_BOUNDARY, out_pts, A.X_BOUNDARY,
               close=True, subtype="", source="detect_boundary", lw=100)
    doc2.saveas(dxf_path)
    if out:
        doc2.saveas(out)

    oxs = [p[0] for p in out_pts]
    oys = [p[1] for p in out_pts]
    per = sum(math.hypot(out_pts[(i + 1) % len(out_pts)][0] - out_pts[i][0],
                         out_pts[(i + 1) % len(out_pts)][1] - out_pts[i][1])
              for i in range(len(out_pts)))
    return {
        "ok": True,
        "skill": SKILL["name"],
        "stats": {"vertices": len(out_pts), "perimeter_m": round(per / 1000, 1)},
        "result": {"path": os.path.abspath(dxf_path),
                   "bbox": [round(min(oxs), 1), round(min(oys), 1),
                            round(max(oxs), 1), round(max(oys), 1)]},
        "warnings": [],
    }
