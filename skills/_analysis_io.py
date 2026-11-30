"""Frozen foundation: write/read analysis marks on the annotated canvas.

CHEATSHEET (для скиллов):
  import sys, os; sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
  import _analysis_io as A

  A.wipe(doc, A.L_DOORS)                      # стереть свою прошлую разметку
  A.put_poly(doc, A.L_DOORS, [(x,y),...], A.X_DOOR, close=True, subtype="leaf")
  A.put_line(doc, A.L_DOORS, x1,y1,x2,y2, A.X_DOOR, subtype="seal")
  A.put_rect(doc, A.L_CONTEXT, bbox, A.X_CONTEXT, subtype="sanitary_block")
  marks = A.read(doc, A.L_DOORS)              # [{type, subtype, x, y, bbox...}]

Слои/XDATA — по DATA_CONTRACTS. Версия API заморожена (только bugfix).
"""

import os
import sys

import ezdxf

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

APPID = "ZCAD_ANALYSIS"
VERSION = 1.0

L_BOUNDARY = "ZCAD_ANALYSIS_BOUNDARY"
L_CONTEXT = "ZCAD_ANALYSIS_CONTEXT"
L_DOORS = "ZCAD_ANALYSIS_DOORS"
L_ZONES = "ZCAD_ANALYSIS_ZONES"
L_DEVICES = "ZCAD_ANALYSIS_DEVICES"

_LAYERS = {
    L_BOUNDARY: 3,
    L_CONTEXT: 6,
    L_DOORS: 1,
    L_ZONES: 4,
    L_DEVICES: 30,
}

X_BOUNDARY = "building_boundary"
X_CONTEXT = "context"
X_DOOR = "door"
X_VENT_UGO = "vent_ugo"
X_ZONE = "room_zone"
X_DEVICE = "device"


def _ensure(doc, layer, color):
    if layer not in [l.dxf.name for l in doc.layers]:
        doc.layers.add(layer, color=color)
    if APPID not in [a.dxf.name for a in doc.appids]:
        doc.appids.add(APPID)


def wipe(doc, layer, subtype=None):
    """удалить объекты слоя; если subtype задан — только с таким subtype
    в XDATA (не трогая разметку других этапов на том же слое)"""
    if layer not in [l.dxf.name for l in doc.layers]:
        return
    msp = doc.modelspace()
    for e in list(msp.query(f'*[layer=="{layer}"]')):
        if subtype is not None:
            xd = _xdata(e)
            if xd.get("subtype") != subtype:
                continue
        msp.delete_entity(e)


def _tag(e, cls, subtype, source):
    e.set_xdata(APPID, [(1000, cls), (1000, subtype or ""),
                        (1040, VERSION), (1000, source)])


def put_poly(doc, layer, pts, cls, close=True, subtype="", source="", lw=100):
    _ensure(doc, layer, _LAYERS[layer])
    e = doc.modelspace().add_lwpolyline(
        [(float(x), float(y)) for x, y in pts], close=close,
        dxfattribs={"layer": layer, "color": _LAYERS[layer], "lineweight": lw})
    _tag(e, cls, subtype, source)
    return e


def put_line(doc, layer, x1, y1, x2, y2, cls, subtype="", source="", lw=100):
    _ensure(doc, layer, _LAYERS[layer])
    e = doc.modelspace().add_line(
        (float(x1), float(y1)), (float(x2), float(y2)),
        dxfattribs={"layer": layer, "color": _LAYERS[layer], "lineweight": lw})
    _tag(e, cls, subtype, source)
    return e


def put_circle(doc, layer, x, y, r, cls, subtype="", source=""):
    _ensure(doc, layer, _LAYERS[layer])
    e = doc.modelspace().add_circle(
        (float(x), float(y)), float(r),
        dxfattribs={"layer": layer, "color": _LAYERS[layer], "lineweight": 100})
    _tag(e, cls, subtype, source)
    return e


def put_rect(doc, layer, bbox, cls, subtype="", source=""):
    b = [float(v) for v in bbox]
    return put_poly(doc, layer,
                    [(b[0], b[1]), (b[2], b[1]), (b[2], b[3]), (b[0], b[3])],
                    cls, close=True, subtype=subtype, source=source)


def _xdata(e):
    try:
        items = e.get_xdata(APPID)
        vals = [i.value for i in items]
        return {"cls": vals[0] if len(vals) > 0 else "",
                "subtype": vals[1] if len(vals) > 1 else "",
                "version": vals[2] if len(vals) > 2 else 0,
                "source": vals[3] if len(vals) > 3 else ""}
    except Exception:
        return {"cls": "", "subtype": "", "version": 0, "source": ""}


def read(doc, layer):
    """все метки слоя: полилинии/линии/окружности с bbox и XDATA"""
    out = []
    if layer not in [l.dxf.name for l in doc.layers]:
        return out
    for e in doc.modelspace().query(f'*[layer=="{layer}"]'):
        t = e.dxftype()
        xd = _xdata(e)
        rec = {"dxftype": t, **xd}
        if t == "LWPOLYLINE":
            pts = list(e.get_points("xy"))
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            rec["points"] = [[round(x, 1), round(y, 1)] for x, y in pts]
            rec["bbox"] = [round(min(xs), 1), round(min(ys), 1),
                           round(max(xs), 1), round(max(ys), 1)]
        elif t == "LINE":
            rec["x1"], rec["y1"] = e.dxf.start.x, e.dxf.start.y
            rec["x2"], rec["y2"] = e.dxf.end.x, e.dxf.end.y
        elif t == "CIRCLE":
            rec["x"], rec["y"] = e.dxf.center.x, e.dxf.center.y
            rec["r"] = e.dxf.radius
        out.append(rec)
    return out
