"""Build a SPACE_ADD_ROOM request for a room on the current DXF.

CHEATSHEET:
  run_skill("build_room_zone", params_json={"label": "0.19"})
    -> result.request = {"points": [[xW,yS],[xE,yS],[xE,yN],[xW,yN]],
                         "number": "0.19", ...}
  Передай его ИИ: zcad_execute("SPACE_ADD_ROOM", json.dumps([request]))
  (через MCP-инструмент zcad_execute или ZcadClient.execute).
  Точка помещения = дальний конец ВЫНОСКИ (LINE маркерного слоя), как в
  extract_room_zones. Контур = центральные линии стен по 4 лучам.

ВАЖНО: прямоугольные комнаты only (лучи в 4 стороны). Для Г-образных
  верни points вручную по картинке.
"""

import math

import ezdxf

SKILL = {
    "name": "build_room_zone",
    "description": (
        "Builds SPACE_ADD_ROOM request: room anchor from marker leader, "
        "contour from 4 rays against wall segments. Params: label (room "
        "number), number/name/category/illumination overrides, "
        "max_room_size (default 30000), inset (pull contour inward, default 0)."
    ),
    "params": {
        "label": "",
        "number": "",
        "name": "",
        "category": "",
        "illumination": 0,
        "max_room_size": 30000.0,
        "inset": 0.0,
        "precision": 1,
    },
}

MARKER_HINTS = ("маркер", "помещ")


def _is_marker(layer: str) -> bool:
    l = layer.lower()
    return any(h in l for h in MARKER_HINTS)


def run(dxf_path: str, params: dict) -> dict:
    label = str(params.get("label") or "").strip()
    if not label:
        return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                "warnings": ["label (room number) is required"]}
    maxd = float(params.get("max_room_size", 30000.0) or 30000.0)
    inset = float(params.get("inset", 0.0) or 0.0)
    precision = int(params.get("precision", 1))

    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()

    # --- markers: circles + leader lines + texts (как extract_room_zones) ---
    texts = []
    for e in msp.query("TEXT MTEXT"):
        if _is_marker(e.dxf.layer):
            try:
                t = e.dxf.text if e.dxftype() == "TEXT" else e.text
            except Exception:
                continue
            t = str(t).strip()
            if t:
                texts.append({"label": t, "x": e.dxf.insert.x, "y": e.dxf.insert.y})

    circles = [(e.dxf.center.x, e.dxf.center.y)
               for e in msp.query("CIRCLE") if _is_marker(e.dxf.layer)]
    leaders = [((e.dxf.start.x, e.dxf.start.y), (e.dxf.end.x, e.dxf.end.y))
               for e in msp.query("LINE") if _is_marker(e.dxf.layer)]

    used_leaders = set()

    def anchor_of(cx, cy):
        best = None
        for i, ((x1, y1), (x2, y2)) in enumerate(leaders):
            if i in used_leaders:
                continue
            d1 = (x1 - cx) ** 2 + (y1 - cy) ** 2
            d2 = (x2 - cx) ** 2 + (y2 - cy) ** 2
            if min(d1, d2) <= 2500 ** 2:
                d = min(d1, d2)
                if best is None or d < best[0]:
                    best = (d, i, (x2, y2) if d1 <= d2 else (x1, y1))
        if best:
            used_leaders.add(best[1])
            return best[2]
        return cx, cy

    anchors = [anchor_of(cx, cy) for cx, cy in circles] or [(t["x"], t["y"]) for t in texts]
    # метке соответствует ближайшая к ее тексту точка-якорь
    tx = next((t for t in texts if t["label"] == label), None)
    if tx is None:
        return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                "warnings": [f"label {label!r} not found among markers"]}
    ax, ay = min(anchors, key=lambda p: (p[0] - tx["x"]) ** 2 + (p[1] - tx["y"]) ** 2)

    # --- стеновые сегменты (все кроме маркерных слоев) ---
    segs = []
    for e in msp.query("LINE"):
        if not _is_marker(e.dxf.layer):
            s, t = e.dxf.start, e.dxf.end
            segs.append((s.x, s.y, t.x, t.y))
    for e in msp.query("LWPOLYLINE"):
        if not _is_marker(e.dxf.layer):
            pts = list(e.get_points("xy"))
            for i in range(len(pts) - 1):
                segs.append((pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1]))
            if e.closed and len(pts) > 2:
                segs.append((pts[-1][0], pts[-1][1], pts[0][0], pts[0][1]))

    def ray(dx, dy):
        best = None
        for x1, y1, x2, y2 in segs:
            vx, vy = x2 - x1, y2 - y1
            den = dx * vy - dy * vx
            if abs(den) < 1e-12:
                continue
            t = ((x1 - ax) * vy - (y1 - ay) * vx) / den
            u = ((x1 - ax) * dy - (y1 - ay) * dx) / den
            if t > 1e-6 and -1e-9 <= u <= 1 + 1e-9:
                if best is None or t < best:
                    best = t
        return best

    hits = {"E": ray(1, 0), "W": ray(-1, 0), "N": ray(0, 1), "S": ray(0, -1)}
    missing = [k for k, v in hits.items() if v is None or v > maxd]
    if missing:
        return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                "warnings": [f"no wall within {maxd:.0f} on sides: {','.join(missing)}"]}

    x_w, x_e = ax - hits["W"], ax + hits["E"]
    y_s, y_n = ay - hits["S"], ay + hits["N"]
    if inset > 0:
        x_w, x_e = x_w + inset, x_e - inset
        y_s, y_n = y_s + inset, y_n - inset
    r = lambda v: round(v, precision)
    points = [[r(x_w), r(y_s)], [r(x_e), r(y_s)], [r(x_e), r(y_n)], [r(x_w), r(y_n)]]

    request = {"points": points, "number": str(params.get("number") or label)}
    if params.get("name"):
        request["name"] = str(params["name"])
    if params.get("category"):
        request["category"] = str(params["category"])
    if int(params.get("illumination") or 0) > 0:
        request["illumination"] = int(params["illumination"])

    return {
        "ok": True,
        "skill": SKILL["name"],
        "stats": {"sides": {k: round(v, 1) for k, v in hits.items()},
                  "room_w": round(x_e - x_w, 1), "room_h": round(y_n - y_s, 1)},
        "result": {
            "label": label,
            "anchor": [r(ax), r(ay)],
            "request": request,
        },
        "warnings": [],
    }
