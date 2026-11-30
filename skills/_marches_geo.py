"""Генератор кандидатов лестничных маршей (геометрия, без удаления).

Используется detect_stair_marches (legacy) и detect_marches_v2.
Кандидат = кластер цепочек коллинеарных коротких сегментов (ступени)
+ bbox + исходные entities. Удалением занимаются потребители.
"""

import math

import ezdxf

WALL_HINTS = ("основн", "перегород", "фасад", "стен", "wall")
MARKER_HINTS = ("маркер", "помещ")

ANALYSIS_LAYERS = ("ZCAD_ANALYSIS_BOUNDARY", "ZCAD_ANALYSIS_CONTEXT",
                   "ZCAD_ANALYSIS_DOORS", "ZCAD_ANALYSIS_ZONES",
                   "ZCAD_ANALYSIS_DEVICES")


def pip(x, y, pts):
    inside = False
    n = len(pts)
    j = n - 1
    for i in range(n):
        xi, yi = pts[i]
        xj, yj = pts[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def collect_segs(msp, ok_layer):
    """[(x1,y1,x2,y2,entity)] не-стеновые источники ступеней."""
    segs = []
    for e in msp.query("LINE"):
        if not ok_layer(e.dxf.layer) or \
                any(h in e.dxf.layer.lower() for h in WALL_HINTS):
            continue
        segs.append((e.dxf.start.x, e.dxf.start.y, e.dxf.end.x, e.dxf.end.y, e))
    for e in msp.query("LWPOLYLINE"):
        if not ok_layer(e.dxf.layer) or \
                any(h in e.dxf.layer.lower() for h in WALL_HINTS):
            continue
        pts = list(e.get_points("xy"))
        n = len(pts)
        rng = range(n) if (e.closed and n > 2) else range(n - 1)
        for i in rng:
            j = (i + 1) % n
            segs.append((pts[i][0], pts[i][1], pts[j][0], pts[j][1], e))
    return segs


def find_chains(segs, slen=(120.0, 700.0), chain_min=4, chain_len_min=1000.0):
    """цепочки ступеней: коллинеарные сегменты, шаг вдоль оси <=600."""
    cands = []
    for x1, y1, x2, y2, ent in segs:
        L = math.hypot(x2 - x1, y2 - y1)
        if not (slen[0] <= L <= slen[1]):
            continue
        ang = math.degrees(math.atan2(y2 - y1, x2 - x1)) % 180.0
        key = round(ang / 5.0) * 5.0 % 180.0
        nx, ny = -math.sin(math.radians(ang)), math.cos(math.radians(ang))
        cands.append({"key": key, "off": x1 * nx + y1 * ny, "e": ent,
                      "cx": (x1 + x2) / 2, "cy": (y1 + y2) / 2,
                      "x1": x1, "y1": y1, "x2": x2, "y2": y2, "len": L})
    by_key = {}
    for c in cands:
        by_key.setdefault(c["key"], []).append(c)

    def chains_for(key, items):
        by_off = {}
        for c in items:
            k = round(c["off"] / 20.0) * 20.0
            by_off.setdefault(k, []).append(c)
        out = []
        ang = math.radians(key)
        dx, dy = math.cos(ang), math.sin(ang)
        for _off, grp in by_off.items():
            grp.sort(key=lambda c: c["cx"] * dx + c["cy"] * dy)
            chain = [grp[0]]
            for c in grp[1:]:
                pm = chain[-1]["cx"] * dx + chain[-1]["cy"] * dy
                if abs((c["cx"] * dx + c["cy"] * dy) - pm) <= 600.0:
                    chain.append(c)
                else:
                    out.append(chain)
                    chain = [c]
            out.append(chain)
        return [ch for ch in out if len(ch) >= chain_min
                and sum(c["len"] for c in ch) >= chain_len_min]

    chains = []
    for key, items in by_key.items():
        chains.extend(chains_for(key, items))
    return chains


def cluster_chains(chains, boundary=None, cluster_gap=1500.0):
    """union-find по bbox-зазорам; -> [{entities, bbox}]."""
    units = []
    for ch in chains:
        srcs = []
        for c in ch:
            if c["e"] not in srcs:
                srcs.append(c["e"])
        xs = [c["cx"] for c in ch]
        ys = [c["cy"] for c in ch]
        bb = [min(xs), min(ys), max(xs), max(ys)]
        cx, cy = (bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2
        if boundary is not None and not pip(cx, cy, boundary):
            continue
        units.append({"entities": list(srcs), "bbox": list(bb),
                      "chain_bbox": list(bb), "chain_entities": list(srcs)})

    def gap_ok(a, b):
        return a["bbox"][0] <= b["bbox"][2] + cluster_gap and \
               b["bbox"][0] <= a["bbox"][2] + cluster_gap and \
               a["bbox"][1] <= b["bbox"][3] + cluster_gap and \
               b["bbox"][1] <= a["bbox"][3] + cluster_gap

    parent = list(range(len(units)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(units)):
        for j in range(i + 1, len(units)):
            if gap_ok(units[i], units[j]):
                parent[find(i)] = find(j)

    clusters = []
    for i in range(len(units)):
        r = find(i)
        for cl in clusters:
            if cl["_root"] == r:
                for s in units[i]["entities"]:
                    if s not in cl["entities"]:
                        cl["entities"].append(s)
                b = units[i]["bbox"]
                cl["bbox"] = [min(cl["bbox"][0], b[0]), min(cl["bbox"][1], b[1]),
                              max(cl["bbox"][2], b[2]), max(cl["bbox"][3], b[3])]
                cl["chains"].append({"bbox": units[i]["chain_bbox"],
                                     "entities": units[i]["chain_entities"]})
                break
        else:
            clusters.append({"_root": r, "bbox": list(units[i]["bbox"]),
                             "entities": list(units[i]["entities"]),
                             "chains": [{"bbox": units[i]["chain_bbox"],
                                         "entities": units[i]["chain_entities"]}]})
    for cl in clusters:
        del cl["_root"]
    return clusters


def wall_endpoints(msp, tol_layers=WALL_HINTS):
    """концы стеновых сегментов — для теста связности (инвариант защиты)."""
    pts = []
    for e in msp.query("LINE"):
        if any(h in e.dxf.layer.lower() for h in tol_layers):
            pts.append((e.dxf.start.x, e.dxf.start.y))
            pts.append((e.dxf.end.x, e.dxf.end.y))
    for e in msp.query("LWPOLYLINE"):
        if any(h in e.dxf.layer.lower() for h in tol_layers):
            for p in e.get_points("xy"):
                pts.append((p[0], p[1]))
    return pts


def wall_segments(msp, tol_layers=WALL_HINTS):
    """стеновые сегменты [(x1,y1,x2,y2)] — для point-to-segment теста."""
    segs = []
    for e in msp.query("LINE"):
        if any(h in e.dxf.layer.lower() for h in tol_layers):
            segs.append((e.dxf.start.x, e.dxf.start.y, e.dxf.end.x, e.dxf.end.y))
    for e in msp.query("LWPOLYLINE"):
        if any(h in e.dxf.layer.lower() for h in tol_layers):
            pts = list(e.get_points("xy"))
            n = len(pts)
            rng = range(n) if (e.closed and n > 2) else range(n - 1)
            for i in rng:
                j = (i + 1) % n
                segs.append((pts[i][0], pts[i][1], pts[j][0], pts[j][1]))
    return segs


def _pt_seg_dist(px, py, x1, y1, x2, y2):
    dx, dy = x2 - x1, y2 - y1
    ll = dx * dx + dy * dy
    if ll < 1:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / ll))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def attached_to_wall(entity, wall_segs, tol=80.0):
    """True, если объект КАСАЕТСЯ стеновой сети: любая его вершина ближе
    tol к ЛЮБОЙ ТОЧКЕ стенового сегмента (не только концам — стыки бывают
    в середине сегмента, T-образные)."""
    ends = []
    if entity.dxftype() == "LINE":
        ends = [(entity.dxf.start.x, entity.dxf.start.y),
                (entity.dxf.end.x, entity.dxf.end.y)]
    elif entity.dxftype() == "LWPOLYLINE":
        ends = [(p[0], p[1]) for p in entity.get_points("xy")]
    for ex, ey in ends:
        for x1, y1, x2, y2 in wall_segs:
            if _pt_seg_dist(ex, ey, x1, y1, x2, y2) < tol:
                return True
    return False
