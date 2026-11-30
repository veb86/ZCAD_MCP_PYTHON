"""Annotated full-plan map: vector frames/labels over the whole drawing.

CHEATSHEET:
  run_skill("dxf_annotate", params_json={
      "annotations": [
          {"type": "rect", "bbox": [x1,y1,x2,y2], "label": "1", "color": 6},
          {"type": "point", "x": x, "y": y, "label": "2", "color": 3},
          {"type": "line", "coords": [x1,y1,x2,y2], "color": 1}
      ], "dpi": 200})
    -> result.path — весь план, отрендеренный ИЗ ВЕКТОРА с аннотациями:
       рамки/точки/линии + ТЕКСТ-подписи (в мм, читаемые). Никакого
       пиксельного наложения — рамки не съезжают.

Тот же подход, что dxf_crop: Importer копирует entities в новый DXF,
аннотации добавляются векторными primitives (LWPOLYLINE/CIRCLE/LINE/TEXT),
рендер через pymupdf в dpi. Labels — короткие (номера); легенду давать
в сообщении ИИ, не на карте.
Params: annotations[], dpi (200), text_height_mm (авто), out.
"""

import os
import sys

import ezdxf
from ezdxf.addons import Importer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import dxf_to_png as _tp
except ImportError:
    _tp = None

SKILL = {
    "name": "dxf_annotate",
    "description": (
        "Full-plan annotated map: copies all entities to a fresh DXF, adds "
        "vector annotation entities (rect frames, point circles, lines, TEXT "
        "labels in mm height), renders at high dpi. Pixel-perfect frames; "
        "labels are short ids (legend goes in the AI message)."
    ),
    "params": {
        "annotations": [],
        "dpi": 200,
        "text_height_mm": 0.0,
        "out": "",
    },
}

LAYER = "ANNOTATE"


def run(dxf_path: str, params: dict) -> dict:
    anns = params.get("annotations") or []
    dpi = int(params.get("dpi", 200) or 200)
    out = str(params.get("out") or "")
    if not out:
        stem = os.path.splitext(os.path.basename(dxf_path))[0]
        out = f"_map_{stem}.png"
    if not os.path.isabs(out):
        for pref in ("workspace/", "workspace\\"):
            if out.startswith(pref):
                out = out[len(pref):]
        out = os.path.join(os.path.dirname(os.path.abspath(dxf_path)), out)

    doc = ezdxf.readfile(dxf_path)
    doc2 = ezdxf.new("R2010")
    doc2.layers.add(LAYER)
    imp = Importer(doc, doc2)
    imp.import_modelspace()
    imp.finalize()
    m2 = doc2.modelspace()

    # размер плана для авто-высоты текста
    ext = _tp.run(dxf_path, {"dpi": 72})["result"]["extents"]
    plan_w = ext[2] - ext[0]
    th = float(params.get("text_height_mm", 0.0) or 0.0)
    if th <= 0:
        th = max(250.0, plan_w / 160.0)

    for a in anns:
        col = int(a.get("color", 6))
        t = a.get("type")
        lab = str(a.get("label") or "")
        if t == "rect":
            b = a["bbox"]
            pts = [(b[0], b[1]), (b[2], b[1]), (b[2], b[3]), (b[0], b[3])]
            m2.add_lwpolyline(pts, close=True,
                              dxfattribs={"layer": LAYER, "color": col,
                                          "lineweight": 100})
            if lab:
                m2.add_text(lab, height=th, dxfattribs={
                    "layer": LAYER, "color": col}).set_placement(
                    (b[0], b[3] + th * 0.4))
        elif t == "point":
            r = th * 0.7
            m2.add_circle((a["x"], a["y"]), r,
                          dxfattribs={"layer": LAYER, "color": col,
                                      "lineweight": 100})
            if lab:
                m2.add_text(lab, height=th, dxfattribs={
                    "layer": LAYER, "color": col}).set_placement(
                    (a["x"] + r * 1.4, a["y"] + r * 1.4))
        elif t == "line":
            c = a["coords"]
            m2.add_line((c[0], c[1]), (c[2], c[3]),
                        dxfattribs={"layer": LAYER, "color": col,
                                    "lineweight": 100})
            if lab:
                m2.add_text(lab, height=th, dxfattribs={
                    "layer": LAYER, "color": col}).set_placement(
                    ((c[0] + c[2]) / 2, (c[1] + c[3]) / 2 + th))

    import tempfile
    fd, tmp = tempfile.mkstemp(suffix=".dxf", prefix="_annotate_")
    os.close(fd)
    doc2.saveas(tmp)
    try:
        r = _tp.run(tmp, {"dpi": dpi})
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    if not r.get("ok"):
        return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                "warnings": [f"render failed: {r.get('warnings')}"]}
    # переименовать результат рядом с запрошенным out
    rendered = r["result"]["path"]
    if os.path.abspath(rendered) != os.path.abspath(out):
        import shutil
        shutil.copy(rendered, out)
    return {"ok": True, "skill": SKILL["name"],
            "stats": {"annotations": len(anns)}, "result": {"path": out},
            "warnings": []}
