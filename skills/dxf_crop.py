"""Crops of the plan for the USER, ready to view: no AI-side PIL work.

CHEATSHEET:
  run_skill("dxf_crop", params_json={"center": [x, y], "label": "дверь #12",
      "highlight": {"lines": [[x1,y1,x2,y2]]}, "window_mm": 3000})
    -> result.path — композит: ВЕСЬ ПЛАН (приглушен, рамка участка) +
       ДЕТАЛЬ, отрендеренная ИЗ ВЕКТОРА окна (точность идеальная,
       хайлайт — векторные entities, не пиксели).
  mode: "sheet" — сетка деталей с номерами для разметки.

Деталь строится так: entities, пересекающие окно, копируются Importer'ом
в новый DXF, сдвигаются в ноль, highlight добавляется векторными LINE/
LWPOLYLINE (красные), рендерится в высоком dpi. Никакой пиксельной
математики для оверлеев — линии не «уплывают».
Params: center|points, window_mm (3000), label|labels, highlight
{lines, points, rects}, mode, dpi_detail (300), sheet_cell, out.
"""

import math
import os
import sys

import ezdxf
from ezdxf import bbox
from ezdxf.addons import Importer
from PIL import Image, ImageDraw, ImageEnhance, ImageFont

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import dxf_to_png as _tp
except ImportError:
    _tp = None

SKILL = {
    "name": "dxf_crop",
    "description": (
        "User-facing plan crops. single = composite: dimmed whole plan + "
        "frame + vector-rendered detail (entities of the window copied to "
        "a fresh DXF, highlights as vector entities — pixel-perfect). "
        "sheet = grid of labeled details for batch labeling. Cyrillic "
        "captions via TTF."
    ),
    "params": {
        "center": [],
        "points": [],
        "window_mm": 3000.0,
        "label": "",
        "labels": [],
        "highlight": {},
        "mode": "single",
        "dpi": 150,
        "dpi_detail": 300,
        "sheet_cell": 900,
        "out": "",
    },
}

FONT_CANDIDATES = (
    r"C:\Windows\Fonts\arial.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)


def _font(size):
    for f in FONT_CANDIDATES:
        if os.path.exists(f):
            try:
                return ImageFont.truetype(f, size)
            except Exception:
                continue
    return ImageFont.load_default()


def _render(dxf_path, dpi):
    r = _tp.run(dxf_path, {"dpi": dpi})
    if not r.get("ok"):
        raise RuntimeError(f"dxf_to_png failed: {r.get('warnings')}")
    return r["result"]


def _detail_doc(doc, cx, cy, window, highlights, skip_layers=()):
    """Новый DXF: entities окна + векторный хайлайт. Возвращает (doc2, x1, y1, w, h).
    skip_layers — слои, не входящие в деталь (например разметка анализа)."""
    x1, y1 = cx - window / 2, cy - window / 2
    x2, y2 = cx + window / 2, cy + window / 2
    msp = doc.modelspace()
    picked = []
    for e in msp:
        if skip_layers and e.dxf.layer in skip_layers:
            continue
        try:
            b = bbox.extents([e])
        except Exception:
            continue
        if b is None:
            continue
        if b.extmax.x < x1 - 200 or b.extmin.x > x2 + 200 or \
           b.extmax.y < y1 - 200 or b.extmin.y > y2 + 200:
            continue
        picked.append(e)
    doc2 = ezdxf.new("R2010")
    doc2.layers.add("CROP_HIGHLIGHT", color=6)  # magenta/розовый
    imp = Importer(doc, doc2)
    imp.import_entities(picked, doc2.modelspace())
    block_names = {e.dxf.name for e in picked if e.dxftype() == "INSERT"}
    if block_names:
        try:
            imp.import_blocks(block_names)
        except Exception:
            pass
    imp.finalize()
    for e in doc2.modelspace():
        try:
            e.translate(-x1, -y1, 0)
        except Exception:
            pass

    # хайлайт = ЕДИНАЯ розовая рамка по bbox переданных объектов
    # (не линия поверх объекта: объекты бывают красными -> путаница)
    xs_h, ys_h = [], []
    for ln in highlights.get("lines", []):
        xs_h += [ln[0], ln[2]]
        ys_h += [ln[1], ln[3]]
    for pt in highlights.get("points", []):
        xs_h.append(pt[0])
        ys_h.append(pt[1])
    for rc in highlights.get("rects", []):
        xs_h += [rc[0], rc[2]]
        ys_h += [rc[1], rc[3]]
    if xs_h:
        m = 150.0
        bx1, by1 = min(xs_h) - m - x1, min(ys_h) - m - y1
        bx2, by2 = max(xs_h) + m - x1, max(ys_h) + m - y1
        pts = [(bx1, by1), (bx2, by1), (bx2, by2), (bx1, by2)]
        doc2.modelspace().add_lwpolyline(
            pts, close=True,
            dxfattribs={"layer": "CROP_HIGHLIGHT", "color": 6, "lineweight": 100})
    return doc2, x1, y1, window, window


def _render_detail(doc2, dpi, label, cell_px, max_size=None):
    """Рендер детали из вектора + подпись кириллицей."""
    import tempfile
    fd, tmp = tempfile.mkstemp(suffix=".dxf", prefix="_crop_")
    os.close(fd)
    doc2.saveas(tmp)
    try:
        tp_params = {"dpi": dpi}
        if max_size:
            tp_params["max_size"] = int(max_size)
        r = _tp.run(tmp, tp_params)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    if not r.get("ok"):
        raise RuntimeError(f"detail render failed: {r.get('warnings')}")
    img = Image.open(r["result"]["path"]).convert("RGB")
    if cell_px and img.width > cell_px:
        sc = cell_px / img.width
        img = img.resize((cell_px, int(img.height * sc)), Image.LANCZOS)
    if label:
        bar = max(34, img.width // 10)
        top = Image.new("RGB", (img.width, img.height + bar), "white")
        top.paste(img, (0, bar))
        d = ImageDraw.Draw(top)
        d.rectangle([0, 0, img.width, bar], fill=(255, 255, 255))
        d.text((10, max(4, bar // 6)), label, fill=(230, 0, 140),
               font=_font(max(18, bar // 2)))
        img = top
    return img


def run(dxf_path: str, params: dict) -> dict:
    mode = str(params.get("mode") or "single")
    dpi = int(params.get("dpi", 150) or 150)
    dpi_det = int(params.get("dpi_detail", 300) or 300)
    window = float(params.get("window_mm", 3000.0) or 3000.0)
    hl = params.get("highlight") or {}
    cell = int(params.get("sheet_cell", 900) or 900)
    out = str(params.get("out") or "")
    if not out:
        stem = os.path.splitext(os.path.basename(dxf_path))[0]
        out = f"_crop_{stem}.png"
    if not os.path.isabs(out):
        for pref in ("workspace/", "workspace\\"):
            if out.startswith(pref):
                out = out[len(pref):]
        out = os.path.join(os.path.dirname(os.path.abspath(dxf_path)), out)

    res = _render(dxf_path, dpi)
    img = Image.open(res["path"]).convert("RGB")
    ext = res["extents"]
    doc = ezdxf.readfile(dxf_path)

    if mode == "sheet":
        points = params.get("points") or ([params["center"]] if params.get("center") else [])
        labels = params.get("labels") or [""] * len(points)
        if not points:
            return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                    "warnings": ["no points for sheet"]}
        cols = 2
        rows = (len(points) + cols - 1) // cols
        sheet = Image.new("RGB", (cols * cell, rows * (cell + 8)), "white")
        for i, (cx, cy) in enumerate(points):
            doc2, x1, y1, w, h = _detail_doc(doc, float(cx), float(cy), window, hl)
            det = _render_detail(doc2, dpi_det,
                                 labels[i] if i < len(labels) else f"#{i}", cell)
            det = det.resize((cell, cell)) if det.width != cell else det
            sheet.paste(det, ((i % cols) * cell, (i // cols) * (cell + 8)))
        sheet.save(out)
        return {"ok": True, "skill": SKILL["name"],
                "stats": {"cells": len(points)}, "result": {"path": out},
                "warnings": []}

    center = params.get("center") or []
    if not center:
        return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                "warnings": ["center required for single"]}
    cx, cy = float(center[0]), float(center[1])
    label = str(params.get("label") or "")
    if hl and "рамке" not in label:
        label += " (объект в розовой рамке)"

    skip = ("ZCAD_ANALYSIS_BOUNDARY", "ZCAD_ANALYSIS_CONTEXT",
            "ZCAD_ANALYSIS_DOORS", "ZCAD_ANALYSIS_ZONES",
            "ZCAD_ANALYSIS_DEVICES") if params.get("skip_analysis") else ()
    doc2, x1, y1, w, h = _detail_doc(doc, cx, cy, window, hl, skip_layers=skip)
    if params.get("detail_only"):
        # векторный детальный рендер без композита (embeddings/ИИ-анализ):
        # без даунскейла и без подписи; max_size задаёт потолок пикселей
        ms = int(params.get("max_size") or 0) or None
        det = _render_detail(doc2, dpi_det, "", 0, max_size=ms)
        outp = out or os.path.join(os.path.dirname(os.path.abspath(dxf_path)),
                                   f"_detail_{int(cx)}_{int(cy)}.png")
        det.save(outp)
        return {"ok": True, "skill": SKILL["name"],
                "stats": {"window_mm": window, "dpi": dpi_det,
                          "size": [det.width, det.height]},
                "result": {"path": os.path.abspath(outp)}, "warnings": []}
    det = _render_detail(doc2, dpi_det, label, 1000)

    # обзор: весь план, приглушен, рамка участка
    ov_w = 780
    ov = ImageEnhance.Brightness(img).enhance(0.55)
    d = ImageDraw.Draw(ov)
    W, H = ov.size

    def T(x, y):
        return (x - ext[0]) / (ext[2] - ext[0]) * W, \
               H - (y - ext[1]) / (ext[3] - ext[1]) * H

    q1, q2 = T(x1, y1), T(x1 + w, y1 + h)
    d.rectangle([min(q1[0], q2[0]) - 3, min(q1[1], q2[1]) - 3,
                 max(q1[0], q2[0]) + 3, max(q1[1], q2[1]) + 3],
                outline=(255, 220, 0), width=6)
    sc = ov_w / W
    ov = ov.resize((ov_w, int(H * sc)), Image.LANCZOS)

    comp = Image.new("RGB", (ov.width + det.width + 16,
                             max(ov.height, det.height) + 16), "white")
    comp.paste(ov, (8, 8))
    comp.paste(det, (ov.width + 8, 8))
    comp.save(out)
    return {"ok": True, "skill": SKILL["name"],
            "stats": {"mode": "single"}, "result": {"path": out},
            "warnings": []}
