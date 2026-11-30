"""Локальная embedding-память на jina-clip-v2 (ONNX, CPU).

CHEATSHEET (для скиллов):
  import sys, os; sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
  import _embedder as E

  v = E.embed_image(path_png)            # -> np.array(1024,), L2-нормирован
  v = E.embed_image(pil_img)
  d = E.cosine(v1, v2)                   # 0..2 (0 = одинаковые)
  E.save_library(vectors, "library/x.jsonl")
  hits = E.knn(v, library, k=3)          # [(idx, dist), ...]

Модель: models/jina-clip-v2-int8.onnx (jinaai, офиц. экспорт).
Препроцессинг по preprocessor_config.json: resize shortest=512 (bicubic),
center-crop 512, mean/std CLIP. Только vision-ветка (int8, CPU).
Первый запуск: загрузка ~833 МБ в RAM, инференс ~1-3 с/картинка.
"""

import json
import os
import sys

import numpy as np
from PIL import Image

_DIR = os.path.dirname(os.path.abspath(__file__))
MODEL_PATH = os.path.join(_DIR, "..", "models", "jina-clip-v2-int8.onnx")

_SIZE = 512
_MEAN = np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
_STD = np.array([0.26862954, 0.26130258, 0.27577711], dtype=np.float32)

_session = None
_in_name = None
_out_name = None
_ins = set()


def _load():
    global _session, _in_name, _out_name, _ins
    if _session is not None:
        return
    import onnxruntime as ort
    if not os.path.exists(MODEL_PATH):
        raise FileNotFoundError(f"модель не найдена: {MODEL_PATH}")
    opts = ort.SessionOptions()
    opts.log_severity_level = 3
    _session = ort.InferenceSession(MODEL_PATH, opts, providers=["CPUExecutionProvider"])
    _ins = {i.name for i in _session.get_inputs()}
    # модель двухветочная (текст+vision): берём vision-вход
    _in_name = "pixel_values" if "pixel_values" in _ins else sorted(_ins)[0]
    outs = [o.name for o in _session.get_outputs()]
    for pref in ("l2norm_image_embeddings", "image_embeds", "image_embeddings"):
        if pref in outs:
            _out_name = pref
            break
    else:
        _out_name = outs[0]


def _prep(img):
    if img.mode != "RGB":
        img = img.convert("RGB")
    w, h = img.size
    scale = _SIZE / min(w, h)
    nw, nh = max(_SIZE, round(w * scale)), max(_SIZE, round(h * scale))
    img = img.resize((nw, nh), Image.BICUBIC)
    x0, y0 = (nw - _SIZE) // 2, (nh - _SIZE) // 2
    img = img.crop((x0, y0, x0 + _SIZE, y0 + _SIZE))
    a = np.asarray(img, dtype=np.float32) / 255.0
    a = (a - _MEAN) / _STD
    return a.transpose(2, 0, 1)[None]  # NCHW


def embed_image(src):
    """src: путь к png/jpg или PIL.Image -> вектор (1024,), L2-норма 1."""
    _load()
    img = Image.open(src) if isinstance(src, (str, os.PathLike)) else src
    x = _prep(img)
    feed = {_in_name: x}
    # двухветочный экспорт требует оба входа; text-ветка не влияет на
    # image-выход — подаём заглушку
    if "input_ids" in _ins and "input_ids" not in feed:
        feed["input_ids"] = np.zeros((1, 4), dtype=np.int64)
    (y,) = _session.run([_out_name], feed)
    v = np.asarray(y, dtype=np.float32).reshape(-1)
    n = np.linalg.norm(v)
    return v / n if n else v


def cosine(v1, v2):
    return float(1.0 - np.dot(v1, v2))


def save_library(items, path):
    """items: [{vector, label, source, bbox?}] -> jsonl."""
    with open(path, "w", encoding="utf-8") as f:
        for it in items:
            f.write(json.dumps({
                "label": it["label"],
                "source": it.get("source", ""),
                "bbox": it.get("bbox"),
                "vector": [round(float(x), 5) for x in it["vector"]],
            }, ensure_ascii=False) + "\n")


def load_library(path):
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def knn(v, library, k=3, label=None):
    """ближайшие соседи; label=None — по всей библиотеке."""
    cands = [(i, it) for i, it in enumerate(library)
             if label is None or it.get("label") == label]
    scored = [(i, cosine(v, np.asarray(it["vector"], dtype=np.float32)))
              for i, it in cands]
    scored.sort(key=lambda t: t[1])
    return scored[:k]
