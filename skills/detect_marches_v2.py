"""Детектор лестничных маршей v2: кандидаты -> embedding-память -> VLM-судья -> человек.

CHEATSHEET:
  # фаза 1 — анализ (ничего не меняет):
  run_skill("detect_marches_v2", params_json={})
    -> result.{clusters:[{bbox, verdict, distances, crop}], review}
  # фаза 2 — после «ок» на картинку:
  run_skill("detect_marches_v2", params_json={"apply": true})

Пайплайн решения по каждому кластеру-кандидату:
  1. tight-кроп (dxf_crop detail_only по bbox кластера)
  2. knn по библиотеке векторов (library/vectors.jsonl):
     accept: dist(ближ. stair) < t_accept и перекрытие над ближ. negative
     reject: ближе negative, либо dist(stair) > t_reject
     иначе -> 3
  3. VLM-судья (Qwen2.5-VL в LM Studio, кроп с розовой рамкой):
     yes>=0.8 -> accept; no>=0.8 -> reject; иначе -> 4
  4. review: кроп человеку (файл в result.review)
Инвариант: сегменты, присоединённые к стеновой сети (Основная/
Перегородки/Фасад), не удаляются никогда.
"""

import base64
import io
import json
import math
import os
import sys
import tempfile
import urllib.request

import ezdxf

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _analysis_io as A
import _embedder as E
import _marches_geo as G
import dxf_crop

SKILL = {
    "name": "detect_marches_v2",
    "description": (
        "Stair-flight detector v2: geometric candidates -> CLIP embedding "
        "library -> local VLM judge -> human review. Deletes accepted stair "
        "graphics only after human confirms the picture (apply=true)."
    ),
    "params": {
        "apply": False,
        "library": "library/vectors.jsonl",
        "t_accept": 0.28,
        "t_reject": 0.40,
        "margin": 0.04,
        "cluster_gap_mm": 1500.0,
        "expand_mm": 400.0,
        "del_line_max": 3500.0,
        "del_poly_max": 800.0,
        "del_circle_max": 200.0,
        "vlm_url": "http://localhost:1234/v1/chat/completions",
        "vlm_model": "qwen2.5-vl-7b-instruct",
        "vlm_timeout": 90,
        "vlm_confirm": False,
    },
}


def _ok_layer(lname, analysis_layers):
    ll = lname.lower()
    if any(h in ll for h in G.MARKER_HINTS):
        return False
    if lname in analysis_layers:
        return False
    return True


def _entity_bbox(ent):
    if ent.dxftype() == "LINE":
        return (min(ent.dxf.start.x, ent.dxf.end.x), min(ent.dxf.start.y, ent.dxf.end.y),
                max(ent.dxf.start.x, ent.dxf.end.x), max(ent.dxf.start.y, ent.dxf.end.y))
    if ent.dxftype() == "LWPOLYLINE":
        pts = list(ent.get_points("xy"))
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        return (min(xs), min(ys), max(xs), max(ys))
    if ent.dxftype() == "CIRCLE":
        c, r = ent.dxf.center, ent.dxf.radius
        return (c.x - r, c.y - r, c.x + r, c.y + r)
    raise ValueError(ent.dxftype())


def _tight_crop(dxf_path, bbox, out_png, pad=250.0, highlight=None):
    """Tight vector crop по bbox кластера -> png (для embeddings/VLM)."""
    x1, y1, x2, y2 = bbox
    cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
    win = max(x2 - x1, y2 - y1) + 2 * pad
    params = {"center": [cx, cy], "window_mm": win, "mode": "single",
              "detail_only": True, "dpi_detail": 300, "max_size": 2048,
              "skip_analysis": True, "out": out_png}
    if highlight:
        params["highlight"] = highlight
    r = dxf_crop.run(dxf_path, params)
    return r.get("ok"), (r.get("result") or {}).get("path") or r.get("path")


def _vlm_judge(png_path, url, model, timeout):
    from PIL import Image
    im = Image.open(png_path)
    im.thumbnail((1600, 1600))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    img = base64.b64encode(buf.getvalue()).decode()
    body = {"model": model, "temperature": 0.1, "max_tokens": 128,
            "messages": [{"role": "user", "content": [
                {"type": "image_url",
                 "image_url": {"url": "data:image/png;base64," + img}},
                {"type": "text", "text":
                 "Розовая рамка выделяет фрагмент архитектурного плана "
                 "(чертёж САПР). Содержит ли рамка ГРАФИКУ ЛЕСТНИЧНОГО "
                 "МАРША — ступени, стрелки направления (условную графику, "
                 "которую нужно удалить перед анализом помещений)? "
                 "Стены и двери — не марш. Ответь строго JSON: "
                 "{\"stair\": true/false, \"confidence\": 0..1}"}]}]}
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    r = json.loads(urllib.request.urlopen(req, timeout=timeout).read())
    txt = r["choices"][0]["message"]["content"]
    m = json.loads(txt[txt.find("{"):txt.rfind("}") + 1])
    return bool(m.get("stair")), float(m.get("confidence", 0.0))


def run(dxf_path: str, params: dict) -> dict:
    apply = bool(params.get("apply", False))
    lib_path = str(params.get("library") or SKILL["params"]["library"])
    t_accept = float(params.get("t_accept") or SKILL["params"]["t_accept"])
    t_reject = float(params.get("t_reject") or SKILL["params"]["t_reject"])
    margin = float(params.get("margin") or SKILL["params"]["margin"])
    cluster_gap = float(params.get("cluster_gap_mm") or SKILL["params"]["cluster_gap_mm"])
    expand = float(params.get("expand_mm") or SKILL["params"]["expand_mm"])
    dline = float(params.get("del_line_max") or SKILL["params"]["del_line_max"])
    dpoly = float(params.get("del_poly_max") or SKILL["params"]["del_poly_max"])
    dcirc = float(params.get("del_circle_max") or SKILL["params"]["del_circle_max"])
    vlm_url = str(params.get("vlm_url") or SKILL["params"]["vlm_url"])
    vlm_model = str(params.get("vlm_model") or SKILL["params"]["vlm_model"])
    vlm_to = int(params.get("vlm_timeout") or SKILL["params"]["vlm_timeout"])
    vlm_confirm = bool(params.get("vlm_confirm", SKILL["params"]["vlm_confirm"]))

    _dir = os.path.dirname(os.path.abspath(__file__))
    if not os.path.isabs(lib_path):
        lib_path = os.path.join(_dir, "..", lib_path)
    lib = E.load_library(lib_path)
    if not lib:
        return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                "warnings": [f"библиотека пуста: {lib_path}"]}

    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()
    boundary = None
    for m in A.read(doc, A.L_BOUNDARY):
        if m.get("points"):
            boundary = m["points"]
            break
    warnings = [] if boundary else ["boundary не найдена — ограничение bbox"]

    analysis_layers = (A.L_BOUNDARY, A.L_CONTEXT, A.L_DOORS, A.L_ZONES, A.L_DEVICES)
    segs = G.collect_segs(msp, lambda l: _ok_layer(l, analysis_layers))
    clusters = G.cluster_chains(G.find_chains(segs), boundary, cluster_gap)

    tmpdir = tempfile.mkdtemp(prefix="_marches_v2_")
    results, review = [], []
    accepted = []
    for i, cl in enumerate(clusters):
        bb = cl["bbox"]
        png = os.path.join(tmpdir, f"cand_{i}.png")
        hl = {"rects": [[bb[0], bb[1], bb[2], bb[3]]]}
        ok, path = _tight_crop(dxf_path, bb, png, highlight=hl)
        if not ok:
            review.append({"bbox": [round(v, 1) for v in bb],
                           "reason": "crop failed"})
            continue
        v = E.embed_image(path)  # кроп кластера — для review/архива
        # вердикт по ЦЕПОЧКАМ: кластер = лестница, если хоть одна цепочка
        # уверенно марш; удаляются ТОЛЬКО принятые цепочки (+ их антураж)
        neg_labels = {it.get("label") for it in lib if it.get("label") != "stair"}
        ch_ok = []
        ch_details = []
        d_pos_best, d_neg_best = 9.9, 9.9
        for j, chd in enumerate(cl.get("chains") or [{"bbox": bb, "entities": cl["entities"]}]):
            cb = chd["bbox"]
            cpng = os.path.join(tmpdir, f"cand_{i}_ch{j}.png")
            cok, cpath = _tight_crop(dxf_path, cb, cpng)
            if not cok:
                continue
            cv = E.embed_image(cpng)
            p_hits = E.knn(cv, lib, k=1, label="stair")
            d_p = p_hits[0][1] if p_hits else 9.9
            d_n = 9.9
            for lab in neg_labels:
                n_hits = E.knn(cv, lib, k=1, label=lab)
                if n_hits:
                    d_n = min(d_n, n_hits[0][1])
            d_pos_best = min(d_pos_best, d_p)
            d_neg_best = min(d_neg_best, d_n)
            ch_verdict = None
            mem_accept = d_p < t_accept and d_p + margin < d_n
            if mem_accept:
                ch_verdict = "accept"  # VLM-подтверждение — на уровне кластера
            elif d_n + margin < d_p or d_p > t_reject:
                ch_verdict = "reject"
            if ch_verdict is None:
                ch_verdict = "gray"  # не удаляется; кластер уходит в review
            if ch_verdict == "accept":
                ch_ok.append(chd)
            ch_details.append({"bbox": [round(x, 1) for x in cb],
                               "d_stair": round(d_p, 3), "d_neg": round(d_n, 3),
                               "verdict": ch_verdict})
        # VLM-судья: один вызов на кластер, рамка = весь кластер (графика
        # марши видна целиком). Удаляются только memory-accept цепочки
        # внутри VLM-подтверждённого кластера.
        if ch_ok and vlm_confirm:
            try:
                yes, conf = _vlm_judge(path, vlm_url, vlm_model, vlm_to)
                if not (yes and conf >= 0.7):
                    for d in ch_details:
                        if d["verdict"] == "accept":
                            d["verdict"] = "vlm_no"
                    ch_ok = []
            except Exception as ex:
                for d in ch_details:
                    if d["verdict"] == "accept":
                        d["verdict"] = "vlm_error"
                ch_ok = []
                review.append({"bbox": [round(x, 1) for x in bb],
                               "reason": f"vlm_error: {ex}", "crop": path})
        if ch_ok:
            verdict = "accept"
            ub = [min(c["bbox"][0] for c in ch_ok), min(c["bbox"][1] for c in ch_ok),
                  max(c["bbox"][2] for c in ch_ok), max(c["bbox"][3] for c in ch_ok)]
            ents = []
            for c in ch_ok:
                for ent in c["entities"]:
                    if ent not in ents:
                        ents.append(ent)
            cl2 = {"bbox": ub, "entities": ents}
            if ents:
                accepted.append(cl2)
        else:
            verdict = "unsure" if any(
                isinstance(d["verdict"], str) and d["verdict"].startswith(("unsure", "vlm_error"))
                for d in ch_details) else "reject"
        if verdict == "unsure":
            review.append({"bbox": [round(x, 1) for x in bb],
                           "reason": f"chains: {ch_details}", "crop": path})
        results.append({"bbox": [round(x, 1) for x in bb], "verdict": verdict,
                        "d_stair": round(d_pos_best, 3), "d_neg": round(d_neg_best, 3),
                        "chains": ch_details, "crop": path})

    # ---------- удаление (accept-кластеры) с инвариантом связности ----------
    to_delete = set()
    protected = 0
    if accepted:
        wall_pts = G.wall_segments(msp)
        for cl in accepted:
            bx1, by1, bx2, by2 = (cl["bbox"][0] - expand, cl["bbox"][1] - expand,
                                  cl["bbox"][2] + expand, cl["bbox"][3] + expand)
            for e in cl["entities"]:
                if G.attached_to_wall(e, wall_pts):
                    protected += 1
                    continue
                to_delete.add(e)
            for e in msp.query("LINE"):
                if e in to_delete or not _ok_layer(e.dxf.layer, analysis_layers) or \
                        any(h in e.dxf.layer.lower() for h in G.WALL_HINTS):
                    continue
                mx, my = (e.dxf.start.x + e.dxf.end.x) / 2, (e.dxf.start.y + e.dxf.end.y) / 2
                L = math.hypot(e.dxf.end.x - e.dxf.start.x, e.dxf.end.y - e.dxf.start.y)
                if L <= dline and bx1 <= mx <= bx2 and by1 <= my <= by2 and \
                        not G.attached_to_wall(e, wall_pts):
                    to_delete.add(e)
            for e in msp.query("LWPOLYLINE"):
                if e in to_delete or not _ok_layer(e.dxf.layer, analysis_layers) or not e.closed:
                    continue
                pts = list(e.get_points("xy"))
                xs, ys = [p[0] for p in pts], [p[1] for p in pts]
                if max(max(xs) - min(xs), max(ys) - min(ys)) > dpoly:
                    continue
                cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
                if bx1 <= cx <= bx2 and by1 <= cy <= by2 and \
                        not G.attached_to_wall(e, wall_pts):
                    to_delete.add(e)
            for e in msp.query("CIRCLE"):
                if not _ok_layer(e.dxf.layer, analysis_layers):
                    continue
                if e.dxf.radius <= dcirc and \
                        bx1 <= e.dxf.center.x <= bx2 and by1 <= e.dxf.center.y <= by2:
                    to_delete.add(e)

    if apply and to_delete:
        for e in to_delete:
            msp.delete_entity(e)
        doc.saveas(dxf_path)

    return {
        "ok": True,
        "skill": SKILL["name"],
        "stats": {"clusters": len(clusters),
                  "accept": sum(1 for r in results if r["verdict"] == "accept"),
                  "reject": sum(1 for r in results if r["verdict"] == "reject"),
                  "unsure": len(review),
                  "protected_wall": protected,
                  "entities_to_delete": len(to_delete),
                  "applied": apply},
        "result": {"clusters": results, "review": review,
                   "tmpdir": tmpdir},
        "warnings": warnings,
    }
