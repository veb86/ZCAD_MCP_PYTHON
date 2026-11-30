"""Детектор УГО уровня пола: находит и УДАЛЯЕТ их из плана.

CHEATSHEET:
  # фаза 1 — только анализ (ничего не меняет):
  run_skill("detect_level_marks", params_json={})
    -> result.{markers:[{value,x,y,target,frame}], review, stats}
  # фаза 2 — после «ок» на картинку (удалить и сохранить тот же файл):
  run_skill("detect_level_marks", params_json={"apply": true})

УГО уровня пола (образец skills/level_floor.dxf):
  TEXT уровня («-1,500», «±0,000», h~500, слой типа «Сплошная тонкая»)
  + рамка вокруг текста (LWPOLYLINE ~2.3x0.9 м, замкнутая по координатам)
  + выноска-LINE от рамки к цели + засечка-стрелка (крошечная LWPOLYLINE).
Эти объекты режут помещения при растрировании — детектор запускается
ПОСЛЕ detect_boundary (ограничение границей здания) и ПЕРЕД остальными
анализаторами: удалённые выноски downstream не видят вообще.

Протокол: фаза 1 -> картинка в чат (dxf_crop/dxf_annotate по markers)
-> «ок» человека -> фаза 2 (apply). Фото — ДО сохранения.
"""

import math
import os
import re
import sys

import ezdxf

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _analysis_io as A

SKILL = {
    "name": "detect_level_marks",
    "description": (
        "Finds floor-level graphic symbols (level text + frame + leader "
        "with tick) and DELETES them from the plan DXF so downstream "
        "analyzers never rasterize them. Two-phase: analyze (apply=false, "
        "default) then delete+save after human confirms the picture."
    ),
    "params": {
        "apply": False,
        "level_pattern": r"^[+\-±]?\s*\d{1,2}\s*[,.\u002e]\s*\d{3}\s*$",
        "frame_w_mm": [500.0, 4000.0],
        "frame_h_mm": [300.0, 2500.0],
        "leader_tol_mm": 3000.0,
        "leader_len_mm": [400.0, 6000.0],
        "arrow_mm": 300.0,
    },
}

LEVEL_RE = re.compile(SKILL["params"]["level_pattern"])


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
    level_re = re.compile(params.get("level_pattern") or SKILL["params"]["level_pattern"])
    fw = params.get("frame_w_mm") or SKILL["params"]["frame_w_mm"]
    fh = params.get("frame_h_mm") or SKILL["params"]["frame_h_mm"]
    tol = float(params.get("leader_tol_mm") or SKILL["params"]["leader_tol_mm"])
    llen = params.get("leader_len_mm") or SKILL["params"]["leader_len_mm"]
    arrow_mm = float(params.get("arrow_mm") or SKILL["params"]["arrow_mm"])

    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()

    # граница здания с холста (этап 1) — ограничение поиска
    boundary = None
    for m in A.read(doc, A.L_BOUNDARY):
        if m.get("points"):
            boundary = m["points"]
            break
    warnings = [] if boundary else ["boundary не найдена на холсте — "
                                    "ограничение только bbox плана"]

    texts = []   # (entity, value, x, y)
    for e in msp.query("TEXT MTEXT"):
        try:
            t = str(e.dxf.text if e.dxftype() == "TEXT" else e.text).strip()
        except Exception:
            continue
        if level_re.match(t):
            ix, iy = e.dxf.insert.x, e.dxf.insert.y
            if boundary is not None and not _pip(ix, iy, boundary):
                continue
            texts.append((e, t, ix, iy))

    polys = list(msp.query("LWPOLYLINE"))
    lines = list(msp.query("LINE"))

    def poly_bbox(e):
        pts = list(e.get_points("xy"))
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        return min(xs), min(ys), max(xs), max(ys)

    to_delete = set()
    markers = []
    review = []
    for e_txt, val, ix, iy in texts:
        found = {"value": val, "x": round(ix, 1), "y": round(iy, 1),
                 "target": None, "frame": None}
        to_delete.add(e_txt)

        # рамка вокруг текста
        for p in polys:
            if p in to_delete:
                continue
            fx1, fy1, fx2, fy2 = poly_bbox(p)
            w, h = fx2 - fx1, fy2 - fy1
            if not (fw[0] <= w <= fw[1] and fh[0] <= h <= fh[1]):
                continue
            if fx1 - 50 <= ix <= fx2 + 50 and fy1 - 50 <= iy <= fy2 + 50:
                found["frame"] = [round(fx1, 1), round(fy1, 1),
                                  round(fx2, 1), round(fy2, 1)]
                to_delete.add(p)
                break

        # выноска: ближайшая LINE, конец рядом с текстом
        best = None
        for ln in lines:
            if ln in to_delete:
                continue
            x1, y1, x2, y2 = ln.dxf.start.x, ln.dxf.start.y, ln.dxf.end.x, ln.dxf.end.y
            L = math.hypot(x2 - x1, y2 - y1)
            if not (llen[0] <= L <= llen[1]):
                continue
            d1 = math.hypot(x1 - ix, y1 - iy)
            d2 = math.hypot(x2 - ix, y2 - iy)
            if min(d1, d2) <= tol and (best is None or min(d1, d2) < best[0]):
                best = (min(d1, d2), ln, x1, y1, x2, y2)
        if best is not None:
            _, ln, x1, y1, x2, y2 = best
            to_delete.add(ln)
            d1 = math.hypot(x1 - ix, y1 - iy)
            far = (x2, y2) if d1 <= math.hypot(x2 - ix, y2 - iy) else (x1, y1)
            found["target"] = [round(far[0], 1), round(far[1], 1)]
            # засечка-стрелка у дальнего конца (крошечная полилиния)
            for p in polys:
                if p in to_delete:
                    continue
                fx1, fy1, fx2, fy2 = poly_bbox(p)
                if max(fx2 - fx1, fy2 - fy1) <= arrow_mm * 2 and \
                        fx1 - arrow_mm <= far[0] <= fx2 + arrow_mm and \
                        fy1 - arrow_mm <= far[1] <= fy2 + arrow_mm:
                    to_delete.add(p)
                    break
        else:
            # выноска в составе полилинии — удалить нельзя, на review
            review.append({"x": round(ix, 1), "y": round(iy, 1),
                           "reason": "выноска в полилинии — удалить не удалось"})
        markers.append(found)

    if apply and to_delete:
        for e in to_delete:
            msp.delete_entity(e)
        doc.saveas(dxf_path)

    return {
        "ok": True,
        "skill": SKILL["name"],
        "stats": {"markers": len(markers),
                  "entities_to_delete": len(to_delete),
                  "review": len(review),
                  "applied": apply},
        "result": {"markers": markers, "review": review},
        "warnings": warnings,
    }
