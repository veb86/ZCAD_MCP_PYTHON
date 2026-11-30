"""Detect lift shafts: explication names + room shape at marker anchor.

CHEATSHEET:
  run_skill("detect_lifts", params_json={})
    -> result.lifts [{number, name, points, area_m2, source, confidence}]
       result.review [{x, y, reason}]  (fallback-кандидаты на разметку)
  Этап 1.5 конвейера (сразу после detect_boundary). Две стратегии:
  1) экспликация: имена 'лифт|подъёмник' -> номер -> якорь маркера
     (дальний конец выноски) -> КОНТУР помещения у якоря
     (мини-floodfill через rooms_by_floodfill label=номер). Не bbox
     вокруг точки — урок 1.11.
  2) геометрия (fallback, если экспликации нет): вложенные прямоугольники,
     X-графика кабины, близость к лестнице -> кандидаты в review.
  Результат наносится на холст (L_CONTEXT subtype lift_shaft, XDATA).

Params: lift_pattern (regex имен), use_explication (True), out не нужен —
скилл пишет в тот же dxf (холст).
"""

import math
import os
import re
import sys

import ezdxf
from ezdxf import bbox

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import _analysis_io as A
except ImportError:
    A = None

SKILL = {
    "name": "detect_lifts",
    "description": (
        "Lift shaft detection, stage 1.5: by explication names (room "
        "number -> marker leader anchor -> room CONTOUR via mini "
        "floodfill, not bbox around point) with geometric fallback "
        "(nested rects, X-cabin graphics, stairwell adjacency) to review."
    ),
    "params": {
        "lift_pattern": "лифт|подъёмник",
        "use_explication": True,
        "window_mm": 6000.0,
    },
}

LIFT_RE = None


def _markers(doc):
    try:
        import rooms_by_floodfill as ff
        return ff._markers(doc)
    except Exception:
        return []


def _room_at_anchor(dxf_path, label, exclude_symbols):
    """контур помещения для маркера label через floodfill (только эта зона)"""
    try:
        import rooms_by_floodfill as ff
    except ImportError:
        return None
    res = ff.run(dxf_path, {
        "px_per_mm": 0.03, "close_mm": 900.0, "min_area_m2": 0.5,
        "max_area_m2": 60.0, "label": label,
        "exclude_symbols": exclude_symbols or {},
    })
    if not res.get("ok"):
        return None
    rooms = res["result"].get("rooms", [])
    return rooms[0] if rooms else None


def _geometry_candidates(doc, stair_boxes):
    """fallback: вложенные прямоугольники ~шахты + близость к лестнице"""
    rects = []
    for e in doc.modelspace().query("LWPOLYLINE"):
        if not e.closed:
            continue
        pts = list(e.get_points("xy"))
        if not (4 <= len(pts) <= 8):
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        w, h = max(xs) - min(xs), max(ys) - min(ys)
        if 1400 <= w <= 3200 and 1400 <= h <= 3200:
            rects.append((min(xs), min(ys), max(xs), max(ys)))
    cands = []
    for i, a in enumerate(rects):
        inner = any(b != a and b[0] >= a[0] - 60 and b[1] >= a[1] - 60
                    and b[2] <= a[2] + 60 and b[3] <= a[3] + 60 for b in rects)
        if not inner:
            continue
        cx, cy = (a[0] + a[2]) / 2, (a[1] + a[3]) / 2
        near_stair = any(min(abs(cx - (s[0] + s[2]) / 2), abs(cy - (s[1] + s[3]) / 2)) < 6000
                         or math.hypot(cx - (s[0] + s[2]) / 2, cy - (s[1] + s[3]) / 2) < 8000
                         for s in stair_boxes)
        cands.append({"x": round(cx, 1), "y": round(cy, 1),
                      "bbox": [round(v, 1) for v in a],
                      "confidence": "medium" if near_stair else "low",
                      "reason": "вложенные прямоугольники" + (" + рядом лестница" if near_stair else "")})
    return cands


def run(dxf_path: str, params: dict) -> dict:
    pattern = str(params.get("lift_pattern") or "лифт|подъёмник")
    lift_re = re.compile(pattern, re.IGNORECASE)
    doc = ezdxf.readfile(dxf_path)
    # идемпотентность: стираем СВОЙ subtype ДО анализа
    import _analysis_io as A
    A.wipe(doc, A.L_CONTEXT, "lift_shaft")
    doc.saveas(dxf_path)
    msp = doc.modelspace()

    # исключения УГО (лестницы/маркеры) для floodfill
    exclude_symbols = {}
    try:
        import detect_symbols as ds_mod
        exclude_symbols = ds_mod.run(dxf_path, {}).get("result", {})
    except Exception:
        pass
    stair_boxes = [s["bbox"] for s in exclude_symbols.get("stair_symbols", [])]

    lifts = []
    review = []

    # --- стратегия 1: экспликация ---
    ex_rows = []
    if params.get("use_explication", True):
        try:
            import extract_explication as ex_mod
            ex_rows = ex_mod.run(dxf_path, {}).get("result", {}).get("rows", [])
        except Exception:
            ex_rows = []
    lift_rows = [r for r in ex_rows if lift_re.search(r.get("name", ""))]
    markers = _markers(doc)
    by_label = {m["label"]: m for m in markers if m.get("label")}

    for row in lift_rows:
        num = row["number"]
        m = by_label.get(num)
        if m is None:
            review.append({"x": None, "y": None,
                           "reason": f"маркер {num} не найден"})
            continue
        room = _room_at_anchor(dxf_path, num, exclude_symbols)
        if room:
            lifts.append({"number": num, "name": row.get("name", ""),
                          "points": room["points"],
                          "area_m2": room["area_m2"],
                          "source": "explication+geometry",
                          "confidence": "high"})
        else:
            ax, ay = m["anchor"]
            lifts.append({"number": num, "name": row.get("name", ""),
                          "points": None, "x": ax, "y": ay,
                          "source": "explication", "confidence": "low"})
            review.append({"x": ax, "y": ay,
                           "reason": f"{num}: контур не построен, только якорь"})

    # --- стратегия 2: геометрия (нет в экспликации) ---
    if not lift_rows:
        for c in _geometry_candidates(doc, stair_boxes):
            review.append({"x": c["x"], "y": c["y"],
                           "reason": f"кандидат: {c['reason']}",
                           "confidence": c["confidence"], "bbox": c["bbox"]})

    # --- нанесение на холст ---
    if A is not None:
        A.wipe(doc, A.L_CONTEXT, "lift_shaft")
        for lf in lifts:
            if lf.get("points"):
                A.put_poly(doc, A.L_CONTEXT, lf["points"], A.X_CONTEXT,
                           subtype="lift_shaft", source="detect_lifts")
            elif lf.get("x") is not None:
                b = [lf["x"] - 1300, lf["y"] - 1300, lf["x"] + 1300, lf["y"] + 1300]
                A.put_rect(doc, A.L_CONTEXT, b, A.X_CONTEXT,
                           subtype="lift_shaft", source="detect_lifts")
        doc.saveas(dxf_path)

    return {
        "ok": True,
        "skill": SKILL["name"],
        "stats": {"lifts": len(lifts), "review": len(review),
                  "by_explication": len(lift_rows)},
        "result": {"lifts": lifts, "review": review},
        "warnings": [] if lifts else ["no lifts found — see review"],
    }
