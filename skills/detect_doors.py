"""Detect doors by geometric signature (СП-независимо, без слоёв).

CHEATSHEET:
  run_skill("detect_doors", params_json={})
    -> result.{doors, cabin_doors, lift_doors, vent_shafts, review}
  Движок кандидатов + классификатор по сигнатурам из signatures/*.json
  (данные, не код). Дверь = створка наклонная ИЛИ вдоль стены в проёме
  (открыта на 180°). Ложные классы: cabin_door, lift_door, vent_shaft —
  для зонирования это исключения, не двери.
  Потребитель: rooms_by_floodfill seal_doors (запечатывание проёмов) +
  снижение close_mm. review — кропы пользователю (дверь/нет).

Params: signature_dir (signatures), wall_layers, precision.
"""

import json
import math
import os

import ezdxf

SKILL = {
    "name": "detect_doors",
    "description": (
        "Door detector: candidate engine + signature classifier "
        "(signatures/*.json data). Classes: door, cabin_door, lift_door, "
        "vent_shaft, review. Layer-agnostic. Feeds rooms_by_floodfill "
        "seal_doors."
    ),
    "params": {
        "signature_dir": "signatures",
        "wall_layers": [],
        "precision": 1,
        "exclude_symbols": {},
        "exclude_expand": 800,
    },
}

MARKER = ("маркер", "помещ")


def _load_sigs(directory):
    sigs = {}
    d = directory if os.path.isabs(directory) else \
        os.path.join(os.path.dirname(os.path.abspath(__file__)), directory)
    for f in os.listdir(d):
        if f.endswith(".json"):
            with open(os.path.join(d, f), encoding="utf-8") as fh:
                s = json.load(fh)
                sigs[s["name"]] = s
    return sigs


def run(dxf_path: str, params: dict) -> dict:
    sigs = _load_sigs(str(params.get("signature_dir") or "signatures"))
    door = sigs.get("door", {})
    prec = int(params.get("precision", 1))
    wall_filter = [s.lower() for s in (params.get("wall_layers") or [])]

    is_marker = lambda l: any(h in l.lower() for h in MARKER)
    doc = ezdxf.readfile(dxf_path)
    # идемпотентность: стираем СВОЙ слой ДО анализа (прошлые seal/leaf
    # иначе становятся «стенами» при повторном запуске)
    import sys as _sys, os as _os
    _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
    import _analysis_io as A
    A.wipe(doc, A.L_DOORS)
    doc.saveas(dxf_path)
    msp = doc.modelspace()

    segs = []
    # чужая разметка холста не является стенами для поиска дверей
    _EXCLUDE_LAYERS = (A.L_CONTEXT, A.L_ZONES, A.L_DEVICES)
    for e in msp.query("LINE"):
        s, t = e.dxf.start, e.dxf.end
        if not is_marker(e.dxf.layer) and e.dxf.layer not in _EXCLUDE_LAYERS:
            segs.append((s.x, s.y, t.x, t.y, e.dxf.layer))
    for e in msp.query("LWPOLYLINE"):
        if is_marker(e.dxf.layer) or e.dxf.layer in _EXCLUDE_LAYERS:
            continue
        pts = list(e.get_points("xy"))
        for i in range(len(pts) - 1):
            segs.append((pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], e.dxf.layer))
        if e.closed and len(pts) > 2:
            segs.append((pts[-1][0], pts[-1][1], pts[0][0], pts[0][1], e.dxf.layer))
    if wall_filter:
        segs = [s for s in segs if any(w in s[4].lower() for w in wall_filter)]
    # дуги открывания дверей: центр дуги = петля, лежит на линии стены
    arcs = [(e.dxf.center.x, e.dxf.center.y, e.dxf.radius,
             e.dxf.start_angle, e.dxf.end_angle) for e in msp.query("ARC")]

    def _seal_geometry(dx_, dy_, wd):
        """(px, py, angle_deg, source): точка и направление seal-линии
        ВДОЛЬ стены в створе проёма. Приоритет: дуга открывания ->
        пара торцов стен -> None (fallback на старый wall_angle)."""
        # 1) центр ближайшей дуги открывания — петля на стене
        bp = None
        for ax, ay, ar, _a1, _a2 in arcs:
            d = math.hypot(ax - dx_, ay - dy_)
            if d <= max(1300.0, wd) and (bp is None or d < bp[0]):
                bp = (d, ax, ay)
        if bp:
            px_, py_ = bp[1], bp[2]
            wseg = None
            for x1, y1, x2, y2, _l in segs:
                vx, vy = x2 - x1, y2 - y1
                ll = vx * vx + vy * vy
                if ll < 1:
                    continue
                t = max(0.0, min(1.0, ((px_ - x1) * vx + (py_ - y1) * vy) / ll))
                dperp = math.hypot(px_ - (x1 + t * vx), py_ - (y1 + t * vy))
                if dperp <= 300.0 and (wseg is None or dperp < wseg[0]):
                    wseg = (dperp, x1, y1, x2, y2)
            if wseg:
                _, x1, y1, x2, y2 = wseg
                return px_, py_, math.degrees(math.atan2(y2 - y1, x2 - x1)), "arc"
        # 2) пара торцов стеновых сегментов по сторонам проёма
        ends = []
        for x1, y1, x2, y2, _l in segs:
            for ex, ey in ((x1, y1), (x2, y2)):
                d = math.hypot(ex - dx_, ey - dy_)
                if d <= 1400.0:
                    ends.append((ex, ey, d))
        best = None
        for i in range(len(ends)):
            for j in range(i + 1, len(ends)):
                ax_, ay_, ad = ends[i]
                bx_, by_, bd = ends[j]
                L = math.hypot(bx_ - ax_, by_ - ay_)
                if not (300.0 <= L <= 2600.0):
                    continue
                mx_, my_ = (ax_ + bx_) / 2, (ay_ + by_) / 2
                if math.hypot(mx_ - dx_, my_ - dy_) > 900.0:
                    continue
                score = ad + bd
                if best is None or score < best[0]:
                    best = (score, ax_, ay_, bx_, by_)
        if best:
            _, ax_, ay_, bx_, by_ = best
            return ax_, ay_, math.degrees(math.atan2(by_ - ay_, bx_ - ax_)), "ends"
        return None

    endpoints = []
    for x1, y1, x2, y2, _l in segs:
        endpoints.append((x1, y1))
        endpoints.append((x2, y2))

    def near_wall_line(pt, tol, skip=-1):
        best = tol + 1
        for si, (x1, y1, x2, y2, _l) in enumerate(segs):
            if si == skip:
                continue
            dx, dy = x2 - x1, y2 - y1
            ll2 = dx * dx + dy * dy
            if ll2 < 1:
                continue
            t = max(0.0, min(1.0, ((pt[0] - x1) * dx + (pt[1] - y1) * dy) / ll2))
            d = math.hypot(pt[0] - (x1 + t * dx), pt[1] - (y1 + t * dy))
            best = min(best, d)
        return best

    # ---------- кандидаты ----------
    cands = []  # {x, y, width, angle, kind: angled|open180|arc}

    def nearest_wall_angle(pt, skip=-1):
        """угол ближайшего к pt стенового сегмента (проём запечатывается
        линией ВДОЛЬ СТЕНЫ, не вдоль створки)"""
        best_d, best_a = 1e18, None
        for si2, (x1, y1, x2, y2, _l2) in enumerate(segs):
            if si2 == skip:
                continue
            dx, dy = x2 - x1, y2 - y1
            ll2 = dx * dx + dy * dy
            if ll2 < 1:
                continue
            t = max(0.0, min(1.0, ((pt[0] - x1) * dx + (pt[1] - y1) * dy) / ll2))
            d = math.hypot(pt[0] - (x1 + t * dx), pt[1] - (y1 + t * dy))
            if d < best_d:
                best_d = d
                best_a = math.degrees(math.atan2(dy, dx))
        return best_a

    la = door.get("leaf_angled", {})
    for si, (x1, y1, x2, y2, _lay) in enumerate(segs):
        ln = math.hypot(x2 - x1, y2 - y1)
        if not (la.get("len_min", 450) <= ln <= la.get("len_max", 1400)):
            continue
        ang = math.degrees(math.atan2(y2 - y1, x2 - x1)) % 180
        ex = la.get("ortho_exclude_deg", 8)
        if min(ang, 180 - ang) < ex or abs(ang - 90) < ex:
            continue
        d1 = near_wall_line((x1, y1), 1e9, si)
        d2 = near_wall_line((x2, y2), 1e9, si)
        if min(d1, d2) > la.get("hinge_snap", 300):
            continue
        hinge_pt = (x1, y1) if d1 <= d2 else (x2, y2)
        wa = nearest_wall_angle(hinge_pt, si)
        cands.append({"x": (x1 + x2) / 2, "y": (y1 + y2) / 2,
                      "width": ln, "angle": math.degrees(math.atan2(y2 - y1, x2 - x1)),
                      "wall_angle": wa, "kind": "angled"})

    lo = door.get("leaf_open180", {})
    if lo:
        def wall_behind(mid, wd, half):
            for x1, y1, x2, y2, _l2 in segs:
                dx, dy = x2 - x1, y2 - y1
                ll = math.hypot(dx, dy)
                if ll < 1:
                    continue
                sa = math.atan2(dy, dx)
                da = abs((sa - math.atan2(wd[1], wd[0]) + math.pi) % (2 * math.pi) - math.pi)
                if min(da, math.pi - da) > math.radians(lo.get("ortho_within_deg", 8)):
                    continue
                t = ((mid[0] - x1) * dx + (mid[1] - y1) * dy) / (ll * ll)
                if t < -0.05 or t > 1.05:
                    continue
                px, py = x1 + t * dx, y1 + t * dy
                if math.hypot(mid[0] - px, mid[1] - py) < lo.get("wall_gap_behind", 120):
                    return True
            return False

        for si, (x1, y1, x2, y2, _lay) in enumerate(segs):
            ln = math.hypot(x2 - x1, y2 - y1)
            if not (lo.get("len_min", 450) <= ln <= lo.get("len_max", 1400)):
                continue
            ang = math.degrees(math.atan2(y2 - y1, x2 - x1)) % 180
            ex = lo.get("ortho_within_deg", 8)
            if not (min(ang, 180 - ang) <= ex or abs(ang - 90) <= ex):
                continue
            mid = ((x1 + x2) / 2, (y1 + y2) / 2)
            wd = ((x2 - x1) / ln, (y2 - y1) / ln)
            if wall_behind(mid, wd, ln / 2):
                continue  # за створкой стена непрерывна — не проём
            if min(near_wall_line((x1, y1), 1e9, si), near_wall_line((x2, y2), 1e9, si)) > \
                    lo.get("hinge_snap", 300):
                continue
            wa = math.degrees(math.atan2(y2 - y1, x2 - x1))
            cands.append({"x": mid[0], "y": mid[1], "width": ln,
                          "angle": wa, "wall_angle": wa,
                          "kind": "open180"})

    def ang_diff_c(a, b):
        return abs((a - b) % 180)

    # дедупликация кандидатов (наклонный + вдоль стены одной двери)
    uniq = []
    for c in cands:
        dup = False
        for u in uniq:
            if math.hypot(c["x"] - u["x"], c["y"] - u["y"]) < 350 and                     ang_diff_c(c["angle"], u["angle"]) < 25:
                dup = True  # тот же лист, разорванный/задвоенный
                break
        if not dup:
            uniq.append(c)
    cands = uniq

    def mid_dist(a, b):
        return math.hypot(a["x"] - b["x"], a["y"] - b["y"])

    def ang_diff(a, b):
        return abs((a - b) % 180)

    # склейка двустворчатых дверей: две половинки на одной стене -> одна
    # дверь с шириной всего проёма (иначе половинки считались отдельными
    # дверями и seal оставлял края проёма открытыми)
    lp = door.get("leaf_pair", {})
    if lp and lp.get("enabled"):
        used = set()
        merged = []
        for i in range(len(cands)):
            if i in used:
                continue
            a = cands[i]
            partner = None
            for j in range(i + 1, len(cands)):
                if j in used:
                    continue
                b = cands[j]
                if mid_dist(a, b) > lp.get("pair_mid_dist", 1300):
                    continue
                wa = a.get("wall_angle")
                wb = b.get("wall_angle")
                if wa is None or wb is None:
                    continue
                if ang_diff(wa, wb) > lp.get("wall_angle_diff_deg", 15):
                    continue
                # В-образность: углы СТВОРОК различаются (двустворчатая);
                # соседние одиночные двери открыты одинаково -> пропуск
                la = ang_diff(a["angle"], b["angle"])
                if la < lp.get("leaf_angle_diff_min_deg", 25) or                         la > lp.get("leaf_angle_diff_max_deg", 150):
                    continue
                if mid_dist(a, b) < 150:
                    continue  # одна и та же створка (дедуп не сработал)
                if not (lp.get("len_min", 450) <= a["width"] <= lp.get("len_max", 1000)):
                    continue
                if not (lp.get("len_min", 450) <= b["width"] <= lp.get("len_max", 1000)):
                    continue
                partner = b
                used.add(j)
                break
            if partner:
                used.add(i)
                # проём = объединение створок: центр между серединами,
                # ширина = размах вдоль стены + половинки по краям
                wa = math.radians(a["wall_angle"])
                ux, uy = math.cos(wa), math.sin(wa)
                axp = a["x"] * ux + a["y"] * uy
                bxp = partner["x"] * ux + partner["y"] * uy
                c_al = (axp + bxp) / 2
                width = abs(axp - bxp) + (a["width"] + partner["width"]) / 2
                if width > lp.get("max_total_width", 1800):
                    continue
                cx = c_al * ux + ((a["y"] + partner["y"]) / 2) * (-uy) * 0 + c_al * 0
                # точка на оси стены: перпендикулярная координата усредняем
                perp_a = -a["x"] * uy + a["y"] * ux
                perp_b = -partner["x"] * uy + partner["y"] * ux
                perp = (perp_a + perp_b) / 2
                mx = c_al * ux - perp * uy
                my = c_al * uy + perp * ux
                merged.append({"x": mx, "y": my, "width": width,
                               "angle": a["angle"], "wall_angle": a["wall_angle"],
                               "kind": "double"})
            else:
                if i not in used:
                    merged.append(a)
                    used.add(i)
        cands = merged

    # ---------- классификатор по сигнатурам ----------
    cls = [None] * len(cands)
    for i, c in enumerate(cands):
        c["id"] = i

    # lift_door: пара пересекающихся диагоналей
    ls = sigs.get("lift_door", {}).get("rules", {})
    for i in range(len(cands)):
        for j in range(i + 1, len(cands)):
            a, b = cands[i], cands[j]
            if cls[a["id"]] or cls[b["id"]]:
                continue
            d = mid_dist(a, b)
            da = ang_diff(a["angle"], b["angle"])
            if d < ls.get("pair_mid_dist", 300) and \
                    ls.get("angle_diff_min_deg", 40) < da < ls.get("angle_diff_max_deg", 140):
                cls[a["id"]] = cls[b["id"]] = "lift_door"

    # vent_shaft: пара коротких параллельных
    vs = sigs.get("vent_shaft", {}).get("rules", {})
    for i in range(len(cands)):
        for j in range(i + 1, len(cands)):
            a, b = cands[i], cands[j]
            if cls[a["id"]] or cls[b["id"]]:
                continue
            if not (vs.get("len_min", 380) <= a["width"] <= vs.get("len_max", 560)):
                continue
            if not (vs.get("len_min", 380) <= b["width"] <= vs.get("len_max", 560)):
                continue
            if mid_dist(a, b) < vs.get("pair_mid_dist", 450) and \
                    ang_diff(a["angle"], b["angle"]) < vs.get("angle_diff_max_deg", 20):
                cls[a["id"]] = cls[b["id"]] = "vent_shaft"

    # cabin_door: рядом >=2 сантехприбора (INSERT)
    cb = sigs.get("cabin_door", {}).get("rules", {})
    furn = []
    names = cb.get("furniture_blocks", [])
    for e in msp.query("INSERT"):
        nm = e.dxf.name.lower()
        if any(n in nm for n in names):
            furn.append((e.dxf.insert.x, e.dxf.insert.y))
    rad = cb.get("furniture_radius", 1500)
    for c in cands:
        if cls[c["id"]]:
            continue
        n = sum(1 for fx, fy in furn if math.hypot(c["x"] - fx, c["y"] - fy) < rad)
        if n >= cb.get("furniture_count", 2):
            cls[c["id"]] = "review_cabin"  # авто-неуверенность: кабинка?"

    # исключения УГО (результат detect_symbols): лестницы/маркеры уровней
    # и кандидаты рядом с ними не двери, а графика
    raw_ex = params.get("exclude_symbols") or {}
    no_go = []
    for b in raw_ex.get("stair_symbols", []):
        bb = b["bbox"]
        e = float(params.get("exclude_expand", 800))
        no_go.append((bb[0] - e, bb[1] - e, bb[2] + e, bb[3] + e))
    for m in raw_ex.get("level_markers", []):
        for kk in ("leader", "frame"):
            if m.get(kk):
                b = m[kk]
                no_go.append((min(b[0], b[2]) - 800, min(b[1], b[3]) - 800,
                              max(b[0], b[2]) + 800, max(b[1], b[3]) + 800))
    if no_go:
        cands = [c for c in cands if not any(
            b[0] <= c["x"] <= b[2] and b[1] <= c["y"] <= b[3] for b in no_go)]

    # остальное — двери
    out = {"doors": [], "cabin_doors": [], "lift_doors": [], "vent_shafts": [], "review": []}
    for c in cands:
        rec = {"x": round(c["x"], prec), "y": round(c["y"], prec),
               "width": round(c["width"], prec),
               "angle": round(c["angle"], 1), "kind": c["kind"]}
        if c.get("wall_angle") is not None:
            rec["wall_angle"] = round(c["wall_angle"], 1)
        k = cls[c["id"]] or "door"
        if k == "review_cabin":
            rec["reason"] = "у сантехники — дверь кабинки?"
            out["review"].append(rec)
            continue
        out[{"door": "doors", "cabin_door": "cabin_doors", "lift_door": "lift_doors",
             "vent_shaft": "vent_shafts"}[k]].append(rec)

    # --- нанесение на холст (ТОТ ЖЕ файл; слой DOORS — наш, стираем целиком) ---
    import sys as _sys
    _sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import _analysis_io as A
    doc = ezdxf.readfile(dxf_path)
    A.wipe(doc, A.L_DOORS)
    for grp, kind in (("doors", "door"), ("cabin_doors", "cabin_door"),
                      ("lift_doors", "lift_door")):
        for d in out[grp]:
            la = math.radians(d["angle"])
            hx = math.cos(la) * d["width"] / 2
            hy = math.sin(la) * d["width"] / 2
            A.put_line(doc, A.L_DOORS, d["x"] - hx, d["y"] - hy,
                       d["x"] + hx, d["y"] + hy, A.X_DOOR,
                       subtype=f"leaf:{kind}", source="detect_doors")
            # seal = ограничительная линия В СТВОРЕ СТЕНЫ (вдоль стены),
            # не перпендикулярно из центра: угол от геометрии проёма
            g = _seal_geometry(d["x"], d["y"], d["width"])
            if g is not None:
                gx, gy, gang, gsrc = g
                d["wall_angle"] = round(gang, 1)
                d["seal_source"] = gsrc
                ga = math.radians(gang)
                kx = math.cos(ga) * (d["width"] / 2 + 150.0)
                ky = math.sin(ga) * (d["width"] / 2 + 150.0)
                A.put_line(doc, A.L_DOORS, gx - kx, gy - ky,
                           gx + kx, gy + ky, A.X_DOOR,
                           subtype="seal", source="detect_doors")
            elif d.get("wall_angle") is not None:
                d["seal_source"] = "wall_angle_fallback"
                wa = math.radians(d["wall_angle"])
                kx = math.cos(wa) * (d["width"] / 2 + 100.0)
                ky = math.sin(wa) * (d["width"] / 2 + 100.0)
                A.put_line(doc, A.L_DOORS, d["x"] - kx, d["y"] - ky,
                           d["x"] + kx, d["y"] + ky, A.X_DOOR,
                           subtype="seal", source="detect_doors")
    for d in out["vent_shafts"]:
        A.put_rect(doc, A.L_DOORS,
                   [d["x"] - 300, d["y"] - 300, d["x"] + 300, d["y"] + 300],
                   A.X_VENT_UGO, subtype="", source="detect_doors")
    for d in out["review"]:
        A.put_circle(doc, A.L_DOORS, d["x"], d["y"], 400, A.X_DOOR,
                     subtype="review", source="detect_doors")
    doc.saveas(dxf_path)

    return {
        "ok": True,
        "skill": SKILL["name"],
        "stats": {k: len(v) for k, v in out.items()},
        "result": out,
        "warnings": [],
    }
