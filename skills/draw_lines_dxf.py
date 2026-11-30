"""Draw lines INTO the DXF file via ezdxf (offline, no ZCAD needed).

CHEATSHEET:
  run_skill("draw_lines_dxf", params_json={"lines": <axes from find_walls>,
      "layer": "IM_WALLS_AXIS", "color": 1})
  -> правит DXF на диске (out_path; по умолчанию - тот же файл).
  Потом dxf_to_png -> картинка с наложенными линиями, или
  ZCAD: открыть этот DXF (это КОПИЯ выкопировки, исходный чертёж не тронут).

Input lines format: same as find_walls result.axes -> [{"x1","y1","x2","y2"}].
color = ACI (1=red, 2=yellow, 3=green, 5=blue, 7=white/black).
lineweight_mm: line thickness in mm (DXF stores 1/100 mm), default 1.0.
Layer is created if missing.
"""

import json
import os

import ezdxf
from ezdxf import colors

SKILL = {
    "name": "draw_lines_dxf",
    "description": (
        "Draws [{x1,y1,x2,y2}] lines INTO the DXF via ezdxf and saves it "
        "(offline, no ZCAD). Params: lines (JSON), layer=IM_ANALYSIS, "
        "color=1 (ACI), lineweight_mm=1.0, out_path (default: overwrite input DXF)."
    ),
    "params": {
        "lines": "",
        "layer": "IM_ANALYSIS",
        "color": 1,
        "lineweight_mm": 1.0,
        "out_path": "",
    },
}


def run(dxf_path: str, params: dict) -> dict:
    raw = params.get("lines")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else []
        except ValueError as e:
            return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                    "warnings": [f"lines is not valid JSON: {e}"]}
    if not isinstance(raw, list) or not raw:
        return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                "warnings": ["lines must be a non-empty JSON array of {x1,y1,x2,y2}"]}

    layer = str(params.get("layer") or "IM_ANALYSIS")
    color = int(params.get("color", 1) or 1)
    lineweight = int(round(float(params.get("lineweight_mm", 1.0) or 1.0) * 100))
    out_path = str(params.get("out_path") or dxf_path)

    segments = []
    for index, item in enumerate(raw):
        try:
            x1, y1, x2, y2 = (float(item[k]) for k in ("x1", "y1", "x2", "y2"))
        except (KeyError, TypeError, ValueError):
            return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                    "warnings": [f"lines[{index}] must be an object with numeric x1,y1,x2,y2"]}
        segments.append((x1, y1, x2, y2))

    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()

    if layer not in doc.layers:
        doc.layers.add(layer, color=color)
    attribs = {"layer": layer, "lineweight": lineweight}
    if color != colors.BYLAYER:
        attribs["color"] = color

    for x1, y1, x2, y2 in segments:
        msp.add_line((x1, y1), (x2, y2), dxfattribs=attribs)

    doc.saveas(out_path)

    return {
        "ok": True,
        "skill": SKILL["name"],
        "stats": {"drawn": len(segments), "out_size_bytes": os.path.getsize(out_path)},
        "result": {"path": out_path, "layer": layer, "color": color,
                   "lineweight_mm": lineweight / 100.0},
        "warnings": [],
    }
