"""Учитель библиотеки: добавить объект в память (embedding-библиотеку).

CHEATSHEET:
  # объект с плана (tight-кроп по bbox, векторная отрисовка):
  run_skill("library_add", params_json={
      "bbox": [x1, y1, x2, y2], "label": "stair"})
  # готовая картинка (например, кроп из review-протокола):
  run_skill("library_add", params_json={"png": "path/to.png", "label": "wall"})
    -> result.{added, dist_nearest, label, provenance, library_size}

Дедуп: образец с косинусным расстоянием < 0.05 до любого существующего
не добавляется. provenance: human (по умолчанию) | vlm | bootstrap.
Каждая запись: label, source (файл кропа), bbox, vector, provenance, date.
Картинки хранятся в library/ — библиотеку можно аудировать глазами.
"""

import datetime
import os
import sys

import ezdxf  # noqa: F401  (единый стиль скиллов)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _embedder as E
import dxf_crop

SKILL = {
    "name": "library_add",
    "description": (
        "Adds an object sample to the CLIP embedding library: tight vector "
        "crop -> embed -> dedup -> append with provenance. This is how the "
        "memory learns from human answers and VLM verdicts."
    ),
    "params": {"bbox": [], "label": "", "png": "", "provenance": "human",
               "dxf": "workspace/plan.dxf", "dedup": 0.05},
}

LIB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                   "library", "vectors.jsonl")
IMG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                       "library")


def run(dxf_path: str, params: dict) -> dict:
    label = str(params.get("label") or "").strip()
    if not label:
        return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                "warnings": ["label обязателен"]}
    provenance = str(params.get("provenance") or "human")
    dedup = float(params.get("dedup", 0.05) or 0.05)
    png = str(params.get("png") or "")
    bbox = params.get("bbox") or []

    lib = E.load_library(LIB)
    if not png:
        if not bbox or len(bbox) != 4:
            return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                    "warnings": ["нужен png или bbox [x1,y1,x2,y2]"]}
        src = str(params.get("dxf") or dxf_path or SKILL["params"]["dxf"])
        x1, y1, x2, y2 = [float(v) for v in bbox]
        cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
        win = max(x2 - x1, y2 - y1) + 500.0
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        png = os.path.join(IMG_DIR, f"{label}_{ts}.png")
        r = dxf_crop.run(src, {"center": [cx, cy], "window_mm": win,
                               "mode": "single", "detail_only": True,
                               "dpi_detail": 300, "max_size": 2048,
                               "skip_analysis": True, "out": png})
        if not r.get("ok"):
            return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                    "warnings": [f"crop failed: {r.get('warnings')}"]}

    v = E.embed_image(png)
    nearest = 9.9
    for it in lib:
        d = E.cosine(v, __import__("numpy").asarray(it["vector"], dtype="float32"))
        nearest = min(nearest, d)
    if nearest < dedup:
        return {"ok": True, "skill": SKILL["name"],
                "stats": {"added": False, "dist_nearest": round(nearest, 4),
                          "library_size": len(lib)},
                "result": {"label": label, "provenance": provenance,
                           "png": png, "reason": "дубликат"},
                "warnings": []}
    lib.append({"label": label,
                "source": os.path.basename(png),
                "bbox": [round(float(b), 1) for b in bbox] if bbox else None,
                "vector": [round(float(x), 5) for x in v],
                "provenance": provenance,
                "date": datetime.datetime.now().isoformat(timespec="seconds")})
    E.save_library(lib, LIB)
    return {"ok": True, "skill": SKILL["name"],
            "stats": {"added": True, "dist_nearest": round(nearest, 4),
                      "library_size": len(lib)},
            "result": {"label": label, "provenance": provenance, "png": png},
            "warnings": []}
