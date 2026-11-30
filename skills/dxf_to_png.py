"""DXF -> PNG (ezdxf + PyMuPDF), цвета сохраняются.

CHEATSHEET:
  run_skill("dxf_to_png")  # -> result.path = <dxf stem>.png
  ReadMediaFile(result.path)
  Пиксель->координаты: x_img=(x-minx)/sizex*width (extents в result).
  Работает без ZCAD. Параметры по умолчанию уже правильные - не менять.

ЛОГИКА ЦВЕТА:
  * фон белый; цвета СОХРАНЯЮТСЯ (ColorPolicy.COLOR);
  * белые сущности (ACI 7/true white) -> черный true_color=0 до рендера;
  * штрихи: LineweightPolicy.RELATIVE - толщина линий УЧИТЫВАЕТСЯ
    (0.05мм->~1px, 1.00мм->~10px); Settings(max_stroke_width=0.01,
    min_stroke_width=0.05) задает диапазон; пол min_stroke спасает
    субпиксельные тонкие линии от исчезновения;
  * пост-обработка numpy: ахроматические "чернила" -> чисто черный,
    цветные пиксели - усиление до полной насыщенности.

ВАЖНО: skill_worker.py разрешает чтение %SystemRoot%\Fonts - без этого
PyMuPDF молча не рисует TEXT/MTEXT ("no default font found" в stderr).
"""

import os

import ezdxf
import pymupdf
from ezdxf.addons.drawing import Frontend, RenderContext
from ezdxf.addons.drawing.config import (
    BackgroundPolicy,
    ColorPolicy,
    Configuration,
    LineweightPolicy,
)
from ezdxf.addons.drawing.layout import Margins, Page, Settings, Units
from ezdxf.addons.drawing.pymupdf import PyMuPdfBackend
from ezdxf.addons.drawing.properties import LayoutProperties

SKILL = {
    "name": "dxf_to_png",
    "description": (
        "DXF->PNG: run_skill('dxf_to_png') -> result.path, then ReadMediaFile. "
        "Colors preserved (white->black). Pixel mapping: "
        "x_img=(x-minx)/sizex*width via result.extents. "
        "Defaults are correct; params: out_path, max_size."
    ),
    "params": {
        "out_path": "",
        "padding": 0.0,
        "margin_mm": 2.0,
        "max_size": 2000,
        "precision": 2,
    },
}


def run(dxf_path: str, params: dict) -> dict:
    max_size = int(params.get("max_size", 2000) or 2000)
    margin_mm = float(params.get("margin_mm", 2.0) or 0.0)
    out_path = str(params.get("out_path") or "")
    if not out_path:
        root, _ = os.path.splitext(dxf_path)
        out_path = root + ".png"

    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()

    # Recolor: entities resolving to WHITE become BLACK so they stay visible
    # on the white page. Other colors are kept as-is.
    probe = RenderContext(doc)
    for container in [msp] + [b for b in doc.blocks]:
        for e in container:
            try:
                col = probe.resolve_all(e).color
                if isinstance(col, str) and col.startswith("#"):
                    r, g, b = (int(col[i:i + 2], 16) for i in (1, 3, 5))
                else:
                    r, g, b = (int(c) for c in col)
            except Exception:
                continue
            achromatic = max(r, g, b) - min(r, g, b) < 12
            if achromatic and (r + g + b) / 3 > 150:
                e.dxf.true_color = 0x000000
                try:
                    e.dxf.color = 7
                except Exception:
                    pass
    # Fresh context: the probe cached pre-edit colors per entity.
    ctx = RenderContext(doc)

    ext = ezdxf.bbox.extents(msp)
    if not ext.has_data:
        return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                "warnings": ["empty drawing extents; nothing to render"]}
    size_x, size_y = ext.size.x, ext.size.y
    xmin, ymin = ext.extmin.x, ext.extmin.y

    padding = float(params.get("padding") or 0.0)
    if padding <= 0:
        padding = max(size_x, size_y) * 0.05

    backend = PyMuPdfBackend()
    config = Configuration(background_policy=BackgroundPolicy.CUSTOM,
                           custom_bg_color="#ffffff",
                           color_policy=ColorPolicy.COLOR,
                           lineweight_policy=LineweightPolicy.RELATIVE)
    frontend = Frontend(ctx, backend, config=config)
    # Tell ezdxf the layout background is LIGHT: ACI 7 (white) entities,
    # e.g. room-marker TEXT, must resolve to BLACK instead of white-on-white.
    layout_props = LayoutProperties.from_layout(msp)
    layout_props.set_colors("#ffffff")
    frontend.draw_layout(msp, finalize=True, layout_properties=layout_props)

    page = Page(
        width=size_x + 2 * padding,
        height=size_y + 2 * padding,
        units=Units.mm,
        margins=Margins.all(margin_mm),
    )
    # Lineweights are honored: stroke = min + (lw-0.05mm)/(2.11mm) * (max-min)
    # in output units (1e6 across the page). Floor ~1px keeps hairlines
    # visible; thick entities (e.g. 1.00 mm axes) render proportionally wider.
    settings = Settings(max_stroke_width=0.01, min_stroke_width=0.05)
    replay = backend.get_replay(page=page, settings=settings)
    pdf_bytes = replay.doc.tobytes()
    replay.doc.close()

    pdf = pymupdf.open("pdf", pdf_bytes)
    try:
        page_pdf = pdf[0]
        zoom = max_size / max(page_pdf.rect.width, page_pdf.rect.height)
        pix = page_pdf.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
        pix.save(out_path)
        width_px, height_px = pix.width, pix.height

        # Snap colors: sub-pixel anti-aliasing turns thin strokes into light
        # gray - snap achromatic ink to BLACK (white CAD entities become
        # black) and amplify chromatic colors toward full saturation so
        # red/yellow/blue lines stay clearly visible on the white page.
        import numpy as np
        from PIL import Image
        a = np.asarray(Image.open(out_path).convert("RGB")).astype(np.int16)
        mx = a.max(axis=2)
        mn = a.min(axis=2)
        ink = mx < 250                      # non-background pixel
        achromatic = (mx - mn) < 15
        black_mask = ink & achromatic
        a[black_mask] = (0, 0, 0)
        chroma = ink & ~achromatic
        scale = np.where(mx > 0, 255.0 / np.maximum(mx, 1), 1.0)
        for i in range(3):
            channel = a[:, :, i]
            channel[chroma] = np.clip(channel[chroma] * scale[chroma], 0, 255)
            a[:, :, i] = channel
        Image.fromarray(a.astype(np.uint8), "RGB").save(out_path)
    finally:
        pdf.close()

    if not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
        return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                "warnings": ["render produced no file"]}

    return {
        "ok": True,
        "skill": SKILL["name"],
        "stats": {
            "entities": sum(1 for _ in msp),
            "out_size_bytes": os.path.getsize(out_path),
        },
        "result": {
            "path": out_path,
            "width": width_px,
            "height": height_px,
            "pixels": width_px * height_px,
            "dxf_path": dxf_path,
            "extents": [round(xmin, 2), round(ymin, 2),
                        round(xmin + size_x, 2), round(ymin + size_y, 2)],
        },
        "warnings": [],
    }
