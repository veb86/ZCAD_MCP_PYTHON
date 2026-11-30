"""Place point fire detectors (СП 484.1311500.2020 с Изм. N 1) in room zones.

CHEATSHEET:
  run_skill("place_fire_detectors", params_json={})
    -> result.devices [{block, x, y, room, kind}]
  Читает зоны (POLYLINE/LWPOLYLINE на слое spaceRoom), номер комнаты ищет
  текстом-маркером внутри полигона. Для каждой зоны рассчитывает покрытие
  кругами зоны контроли (дым 6,4 м / тепло 3,5 м) на сетке R*sqrt(2) с
  отступом от стен, проверяет растром и досыпает извещатели до полного
  покрытия каждой точки (п. 6.6.5). Отрисовка: INSERT_DEV через zcad_execute.

Params:
  radius_smoke / radius_heat — радиусы зон контроли, м (6.4 / 3.5);
  wall_margin — мин. отступ от стен, м (0 — как в эталоне: точки
  в центрах ячеек);
  algorithm — "A" (однократное покрытие, адресный ИП) / "C" (двойное);
  heat_rooms — список номеров помещений под тепловые (остальные — дымовые);
  layer_zone — слой зон ("spaceRoom");
  check_step — шаг проверочного растра, м (0.5).
  units_mm — True, если координаты DXF в мм (по умолчанию; R/отступ/шаг
  переводятся из метров в мм автоматически);
  with_hand — True: также расставить ИПР (п. 6.6.27) у выходов из
  помещений (граница с коридором) и проконтролировать ≤45 м вдоль
  коридоров; hand_max_spacing (45 м), corridor_keywords (по названию зоны).
"""

import math

import ezdxf
import numpy as np

SKILL = {
    "name": "place_fire_detectors",
    "description": (
        "Places point fire detectors per SP 484.1311500.2020 (Изм. N 1): "
        "full circle coverage (R=6.4 m smoke / 3.5 m heat) of each room "
        "zone with wall margin. Params: radius_smoke, radius_heat, "
        "wall_margin, algorithm (A/C), heat_rooms (list of room numbers), "
        "layer_zone, check_step, units_mm (default True)."
    ),
    "params": {
        "radius_smoke": 6.4,
        "radius_heat": 3.5,
        "wall_margin": 0.0,
        "algorithm": "A",
        "heat_rooms": [],
        "layer_zone": "spaceRoom",
        "check_step": 0.5,
        "units_mm": True,
    },
}

BLOCK_SMOKE = "DEVICE_PS_DAT_SMOKE"
BLOCK_HEAT = "DEVICE_PS_DAT_TERMO"
BLOCK_HAND = "DEVICE_PS_DAT_HAND"


def _point_in_poly(px, py, poly):
    inside = False
    j = len(poly) - 1
    for i in range(len(poly)):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if ((yi > py) != (yj > py)) and \
                (px < (xj - xi) * (py - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def _dist_to_poly(px, py, poly):
    best = float("inf")
    j = len(poly) - 1
    for i in range(len(poly)):
        x1, y1 = poly[j]
        x2, y2 = poly[i]
        dx, dy = x2 - x1, y2 - y1
        ll = dx * dx + dy * dy
        if ll < 1e-12:
            d = math.hypot(px - x1, py - y1)
        else:
            t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / ll))
            d = math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))
        best = min(best, d)
        j = i
    return best


def _is_orthogonal(poly, tol_deg=1.0):
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        ang = math.degrees(math.atan2(y2 - y1, x2 - x1)) % 180
        if min(ang, 180 - ang) > tol_deg and abs(ang - 90) > tol_deg:
            return False
    return True


def _rect_decompose(poly):
    """Ортогональное полигон -> список непересекающихся прямоугольников,
    в сумме дающих полигон. Сканлайн: ячейки между уникальными координатами
    вершин, центр внутри -> жадное слияние по строкам и столбцам."""
    xs = sorted({round(p[0], 6) for p in poly})
    ys = sorted({round(p[1], 6) for p in poly})
    cells = set()
    for j in range(len(ys) - 1):
        cy = (ys[j] + ys[j + 1]) / 2
        for i in range(len(xs) - 1):
            cx = (xs[i] + xs[i + 1]) / 2
            if _point_in_poly(cx, cy, poly):
                cells.add((i, j))
    rects = []
    used = set()
    for j in range(len(ys) - 1):
        i = 0
        while i < len(xs) - 1:
            if (i, j) in cells and (i, j) not in used:
                i2 = i
                while (i2 + 1, j) in cells and (i2 + 1, j) not in used:
                    i2 += 1
                # пытаемся расширить вниз на максимум строк
                j2 = j
                while j2 + 1 < len(ys) - 1 and \
                        all((ii, j2 + 1) in cells and (ii, j2 + 1) not in used
                            for ii in range(i, i2 + 1)):
                    j2 += 1
                for ii in range(i, i2 + 1):
                    for jj in range(j, j2 + 1):
                        used.add((ii, jj))
                rects.append((xs[i], ys[j], xs[i2 + 1], ys[j2 + 1]))
                i = i2 + 1
            else:
                i += 1
    return rects


def _raster_inside(poly, step):
    """Растр полигона. Возвращает (mask, min_x, min_y, step) — mask[i,j]=True
    внутри; i — строка (y), j — столбец (x)."""
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    nx = max(1, int((max_x - min_x) / step))
    ny = max(1, int((max_y - min_y) / step))
    gx = min_x + (np.arange(nx) + 0.5) * (max_x - min_x) / nx
    gy = min_y + (np.arange(ny) + 0.5) * (max_y - min_y) / ny
    mx, my = np.meshgrid(gx, gy)
    px = mx.ravel()
    py = my.ravel()
    inside = np.zeros(len(px), dtype=bool)
    j = len(poly) - 1
    for i in range(len(poly)):
        xi, yi = poly[i]
        xj, yj = poly[j]
        with np.errstate(divide="ignore", invalid="ignore"):
            cond = ((yi > py) != (yj > py)) & \
                   (px < (xj - xi) * (py - yi) / (yj - yi) + xi)
        inside ^= np.nan_to_num(cond, nan=False).astype(bool)
        j = i
    return inside.reshape(ny, nx), min_x, min_y, (max_x - min_x) / nx, (max_y - min_y) / ny


def _dist_transform(mask):
    """Двухпроходный chamfer-DT: расстояние до ближайшей границы
    (в ячейках растра). Медиальная ось = гребень DT."""
    h, w = mask.shape
    INF = 1e9
    D = np.where(mask, INF, 0.0)
    r2 = math.sqrt(2.0)
    # forward
    for i in range(h):
        for j in range(w):
            if not mask[i, j]:
                continue
            best = D[i, j]
            if i > 0:
                best = min(best, D[i - 1, j] + 1)
                if j > 0:
                    best = min(best, D[i - 1, j - 1] + r2)
                if j + 1 < w:
                    best = min(best, D[i - 1, j + 1] + r2)
            if j > 0:
                best = min(best, D[i, j - 1] + 1)
            D[i, j] = best
    # backward
    for i in range(h - 1, -1, -1):
        for j in range(w - 1, -1, -1):
            if not mask[i, j]:
                continue
            best = D[i, j]
            if i + 1 < h:
                best = min(best, D[i + 1, j] + 1)
                if j > 0:
                    best = min(best, D[i + 1, j - 1] + r2)
                if j + 1 < w:
                    best = min(best, D[i + 1, j + 1] + r2)
            if j + 1 < w:
                best = min(best, D[i, j + 1] + 1)
            D[i, j] = best
    return D


def _place_universal(poly, R, need, raster_step, interior_margin, lloyd_iters):
    """Форма-агностичное покрытие: дистанционная трансформация ->
    жадный посев кандидатов -> прореживание -> Ллойд -> подъём на гребень DT.
    Работает для коридоров (прямых/колец/Г-обр.), рекреаций, залов."""
    mask, min_x, min_y, sx, sy = _raster_inside(poly, raster_step)
    h, w = mask.shape
    if not mask.any():
        return []
    dt = _dist_transform(mask) * (sx + sy) / 2  # мм до границы
    ys_ix, xs_ix = np.nonzero(mask)
    cx = min_x + (xs_ix + 0.5) * sx
    cy = min_y + (ys_ix + 0.5) * sy
    cells = np.column_stack([cx, cy])
    n = len(cells)

    # кандидаты — внутренние точки с запасом от стен; если таких нет —
    # все внутренние (узкая щель)
    cand_mask = dt >= interior_margin
    if not cand_mask.any():
        cand_mask = mask
    cys, cxs = np.nonzero(cand_mask)
    cand = np.column_stack([min_x + (cxs + 0.5) * sx,
                            min_y + (cys + 0.5) * sy])

    covered = np.zeros(n, dtype=np.int32)
    nodes = []
    R2 = R * R
    # жадный посев: каждый следующий датчик покрывает максимум
    # ещё непокрытых (need раз — повторные проходы)
    for _pass in range(need):
        for _ in range(500):
            lack = np.where(covered < need)[0]
            if len(lack) == 0:
                break
            best_gain, best_pt = -1, None
            lack_cells = cells[lack]
            step_c = 512
            for s0 in range(0, len(cand), step_c):
                cc = cand[s0:s0 + step_c]
                d2 = ((lack_cells[:, None, 0] - cc[None, :, 0]) ** 2 +
                      (lack_cells[:, None, 1] - cc[None, :, 1]) ** 2)
                gains = np.count_nonzero(d2 <= R2, axis=0)
                gi = int(np.argmax(gains))
                if int(gains[gi]) > best_gain:
                    best_gain = int(gains[gi])
                    best_pt = cc[gi]
            if best_gain <= 0 or best_pt is None:
                break
            nodes.append((float(best_pt[0]), float(best_pt[1])))
            # пересчёт покрытия
            nd = np.asarray(nodes)
            d2 = ((cells[:, None, 0] - nd[None, :, 0]) ** 2 +
                  (cells[:, None, 1] - nd[None, :, 1]) ** 2)
            covered = np.count_nonzero(d2 <= R2, axis=1)

    def worst_ratio(test_nodes):
        """max по ячейкам (расстояние до ближайшего центра)/R — худшая точка."""
        if not test_nodes:
            return float("inf") if n else 0.0
        nd = np.asarray(test_nodes)
        dmin = np.full(n, np.inf)
        for s0 in range(0, len(nd), 256):
            nn = nd[s0:s0 + 256]
            d2 = ((cells[:, None, 0] - nn[None, :, 0]) ** 2 +
                  (cells[:, None, 1] - nn[None, :, 1]) ** 2)
            dmin = np.minimum(dmin, np.sqrt(d2.min(axis=1)))
        return float(dmin.max() / R)

    # целевой запас покрытия (проектный запас, не голая норма)
    margin_target = 0.85
    improved = True
    while improved:
        improved = False
        for i in range(len(nodes) - 1, -1, -1):
            trial = nodes[:i] + nodes[i + 1:]
            if not trial:
                continue
            if worst_ratio(trial) <= margin_target:
                nodes = trial
                improved = True

    # Ллойд: центр -> центроид своей области Вороного
    for _ in range(lloyd_iters):
        if not nodes:
            break
        nd = np.asarray(nodes)
        d2 = ((cells[:, None, 0] - nd[None, :, 0]) ** 2 +
              (cells[:, None, 1] - nd[None, :, 1]) ** 2)
        own = np.argmin(d2, axis=1)
        moved = False
        for k in range(len(nodes)):
            sel = cells[own == k]
            if len(sel) == 0:
                continue
            tx, ty = float(sel[:, 0].mean()), float(sel[:, 1].mean())
            if _point_in_poly(tx, ty, poly):
                if abs(tx - nodes[k][0]) > 1e-6 or abs(ty - nodes[k][1]) > 1e-6:
                    nodes[k] = (tx, ty)
                    moved = True
        if not moved:
            break

    # антисклейка: Ллойд может притянуть два центра в одну точку —
    # сливаем пары ближе 0.35R, недопокрытие добираем жадно
    dedup = []
    for p in nodes:
        if all((p[0] - d[0]) ** 2 + (p[1] - d[1]) ** 2 > (0.35 * R) ** 2
               for d in dedup):
            dedup.append(p)
    nodes = dedup
    for _ in range(50):
        lack = worst_ratio(nodes)
        if lack <= 1.0:
            break
        # добавить в худшую точку
        nd = np.asarray(nodes) if nodes else np.empty((0, 2))
        dmin = np.full(n, np.inf)
        if len(nd):
            for s0 in range(0, len(nd), 256):
                nn = nd[s0:s0 + 256]
                d2 = ((cells[:, None, 0] - nn[None, :, 0]) ** 2 +
                      (cells[:, None, 1] - nn[None, :, 1]) ** 2)
                dmin = np.minimum(dmin, np.sqrt(d2.min(axis=1)))
        kmax = int(np.argmax(dmin))
        nodes.append((float(cells[kmax, 0]), float(cells[kmax, 1])))

    # подъём на гребень DT (прищёлкивание к оси коридора/центру зоны)
    for k in range(len(nodes)):
        x, y = nodes[k]
        for _ in range(10):
            bx, by = x, y
            bd = _dist_to_poly(x, y, poly)
            for dx, dy in ((sx, 0), (-sx, 0), (0, sy), (0, -sy)):
                tx, ty = x + dx, y + dy
                if _point_in_poly(tx, ty, poly):
                    dd = _dist_to_poly(tx, ty, poly)
                    if dd > bd:
                        bd, bx, by = dd, tx, ty
            if bx == x and by == y:
                break
            x, y = bx, by
        nodes[k] = (x, y)
    return nodes


def _place_in_room(poly, R, margin, need, check_step):
    """Возвращает список точек покрытия полигона кругами радиуса R.
    Методика (по СП 484.1311500.2020, п. 6.6.5, как в эталонных проектах):
    помещение делится на прямоугольные ячейки со стороной <= R, извещатель
    в центре каждой ячейки -> регулярная сетка, привязанная к комнате.
    need — сколькими кругами должна покрываться каждая точка (1 или 2):
    для need=2 сетка сдвигается половиной шага и удваивается."""
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    W = max_x - min_x
    H = max_y - min_y

    # проверочные точки — растр полигона (numpy для скорости).
    # адаптивный шаг: не более ~400x400 образцов (защита от вырожденных
    # полигонов с гигантским bbox)
    step = check_step
    while (max_x - min_x) / step * ((max_y - min_y) / step) > 160000:
        step *= 2.0
    grid_x = np.arange(min_x + step / 2, max_x, step)
    grid_y = np.arange(min_y + step / 2, max_y, step)
    if len(grid_x) == 0 or len(grid_y) == 0:
        return []
    mx, my = np.meshgrid(grid_x, grid_y)
    px = mx.ravel()
    py = my.ravel()
    inside = np.zeros(len(px), dtype=bool)
    j = len(poly) - 1
    for i in range(len(poly)):
        xi, yi = poly[i]
        xj, yj = poly[j]
        cond = ((yi > py) != (yj > py)) & \
               (px < (xj - xi) * (py - yi) / (yj - yi) + xi)
        inside ^= cond
        j = i
    sx_all = px[inside]
    sy_all = py[inside]

    def lattice(nx, ny, rx1, ry1, rx2, ry2):
        """Центры ячеек при делении прямоугольника на nx*ny ячеек
        (точки вне полигона отбрасываются)."""
        pts = []
        for iy in range(ny):
            cy = ry1 + (ry2 - ry1) * (iy + 0.5) / ny
            for ix in range(nx):
                cx = rx1 + (rx2 - rx1) * (ix + 0.5) / nx
                if _point_in_poly(cx, cy, poly):
                    pts.append((cx, cy))
        return pts

    def uncovered_count(nodes):
        if len(sx_all) == 0:
            return 0
        if not nodes:
            return len(sx_all)
        nd = np.asarray(nodes)
        d2 = (sx_all[:, None] - nd[None, :, 0]) ** 2 + \
             (sy_all[:, None] - nd[None, :, 1]) ** 2
        cnt = np.count_nonzero(d2 <= R * R, axis=1)
        return int(np.count_nonzero(cnt < need))

    # --- базовое размещение ---
    mult = 2 if need >= 2 else 1
    nodes = []
    if _is_orthogonal(poly):
        # гибрид: разбиение на прямоугольники + локальная решётка
        # в каждом (решётка привязана к плечам коридора, не к bbox)
        for rx1, ry1, rx2, ry2 in _rect_decompose(poly):
            rw, rh = rx2 - rx1, ry2 - ry1
            # сливеры лесенчатых контуров (шириной с шаг растра) не
            # порождают датчики — они и так внутри круга соседней ячейки
            if min(rw, rh) < 0.25 * R:
                continue
            rnx = max(1, math.ceil(rw / R)) * mult
            rny = max(1, math.ceil(rh / R)) * mult
            nodes.extend(lattice(rnx, rny, rx1, ry1, rx2, ry2))
    else:
        # криволинейный полигон: решётка по bbox + дробление до покрытия
        nx = max(1, math.ceil(W / R)) * mult
        ny = max(1, math.ceil(H / R)) * mult
        for extra in range(8):
            nodes = lattice(nx, ny, min_x, min_y, max_x, max_y)
            if uncovered_count(nodes) == 0:
                break
            if W / nx >= H / ny:
                nx += 1
            else:
                ny += 1

    # --- Ллойд-ремонт карманов: недопокрытые места тянут ближайший
    # центр к себе (сетка ломается минимально, новые точки не добавляем),
    # в конце — точечная досыпка, если карман не залатался ---
    for _ in range(30):
        bad_n = uncovered_count(nodes)
        if bad_n == 0:
            break
        if not nodes:
            # не осталось ни одной базовой точки: ставим в карман
            if len(sx_all):
                nodes.append((float(sx_all[0]), float(sy_all[0])))
            continue
        nd = np.asarray(nodes)
        d2 = (sx_all[:, None] - nd[None, :, 0]) ** 2 + \
             (sy_all[:, None] - nd[None, :, 1]) ** 2
        cnt = np.count_nonzero(d2 <= R * R, axis=1)
        bad = np.where(cnt < need)[0]
        k = bad[0]
        wx, wy = float(sx_all[k]), float(sy_all[k])
        dists = (nd[:, 0] - wx) ** 2 + (nd[:, 1] - wy) ** 2
        ci = int(np.argmin(dists))
        cx, cy = nodes[ci]
        # шаг к карману 40% расстояния, точка должна остаться в полигоне
        moved = False
        for frac in (0.4, 0.6, 0.8, 1.0):
            tx = cx + (wx - cx) * frac
            ty = cy + (wy - cy) * frac
            if _point_in_poly(tx, ty, poly):
                trial = list(nodes)
                trial[ci] = (tx, ty)
                if uncovered_count(trial) < bad_n:
                    nodes = trial
                    moved = True
                    break
        if not moved:
            nodes.append((wx, wy))

    # --- гарантия полноты сегментов: ни один прямоугольник разбиения
    # (кроме сливеров) не должен остаться без датчика — иначе плечо
    # коридора формально покрыто соседями, но визуально и фактически
    # обслуживается «через стену». Возвращаем None -> вызывающий код
    # переключает зону на universal ---
    seg_rects = []
    if _is_orthogonal(poly):
        for r in _rect_decompose(poly):
            rw, rh = r[2] - r[0], r[3] - r[1]
            if min(rw, rh) >= 0.25 * R:
                seg_rects.append(r)
    for rx1, ry1, rx2, ry2 in seg_rects:
        has = any(rx1 - 1 <= x <= rx2 + 1 and ry1 - 1 <= y <= ry2 + 1
                  for x, y in nodes)
        if not has:
            return None
    return nodes


def _place_hand_points(rooms, corridors, max_spacing_m, k):
    """ИПР: у выходов из помещений (граница комната-коридор) + контроль
    расстояния max_spacing вдоль коридоров. rooms/corridors — списки
    (label, poly). Возвращает [(x, y)]."""
    wall_gap = 2.5 * k
    pts = []

    def near_corridor(x, y):
        return any(_dist_to_poly(x, y, cp) <= wall_gap for _, cp in corridors)

    # выходы: смежные с коридором рёбра комнат, по ИПР на середину прогона
    for lab, poly in rooms:
        n = len(poly)
        run = []
        for i in range(n):
            x1, y1 = poly[i]
            x2, y2 = poly[(i + 1) % n]
            mx, my = (x1 + x2) / 2, (y1 + y2) / 2
            if near_corridor(mx, my):
                run.append((x1, y1, x2, y2))
            else:
                if run:
                    # середина прогона
                    ax = sum(r[0] for r in run) / len(run)
                    ay = sum(r[1] for r in run) / len(run)
                    bx = sum(r[2] for r in run) / len(run)
                    by = sum(r[3] for r in run) / len(run)
                    pts.append(((ax + bx) / 2, (ay + by) / 2, run))
                    run = []
        if run:
            ax = sum(r[0] for r in run) / len(run)
            ay = sum(r[1] for r in run) / len(run)
            bx = sum(r[2] for r in run) / len(run)
            by = sum(r[3] for r in run) / len(run)
            pts.append(((ax + bx) / 2, (ay + by) / 2, run))

    # подвинуть точку внутрь коридора (идём к центроиду ближайшего коридора)
    out = []
    for mx, my, run in pts:
        best_cp = min(corridors, key=lambda lc: _dist_to_poly(mx, my, lc[1]))[1]
        cx = sum(p[0] for p in best_cp) / len(best_cp)
        cy = sum(p[1] for p in best_cp) / len(best_cp)
        x, y = mx, my
        for _ in range(60):
            if _point_in_poly(x, y, best_cp):
                break
            x += (cx - x) * 0.1
            y += (cy - y) * 0.1
        out.append((x, y))

    # дедупликация (ближе 2 м)
    dedup = []
    for x, y in out:
        if all((x - dx) ** 2 + (y - dy) ** 2 > (2.0 * k) ** 2 for dx, dy in dedup):
            dedup.append((x, y))

    # контроль max_spacing вдоль коридоров
    R = max_spacing_m * k
    for _, cp in corridors:
        xs = [p[0] for p in cp]
        ys = [p[1] for p in cp]
        gx = np.arange(min(xs) + 1.5 * k, max(xs), 3.0 * k)
        gy = np.arange(min(ys) + 1.5 * k, max(ys), 3.0 * k)
        if len(gx) == 0 or len(gy) == 0:
            continue
        mx_, my_ = np.meshgrid(gx, gy)
        px_ = mx_.ravel()
        py_ = my_.ravel()
        inside = np.zeros(len(px_), dtype=bool)
        j = len(cp) - 1
        for i in range(len(cp)):
            xi, yi = cp[i]
            xj, yj = cp[j]
            cond = ((yi > py_) != (yj > py_)) & \
                   (px_ < (xj - xi) * (py_ - yi) / (yj - yi) + xi)
            inside ^= cond
            j = i
        sx = px_[inside]
        sy = py_[inside]
        for _ in range(200):
            if len(dedup) == 0:
                break
            d2 = (sx[:, None] - np.array([d[0] for d in dedup])[None, :]) ** 2 + \
                 (sy[:, None] - np.array([d[1] for d in dedup])[None, :]) ** 2
            cnt = np.count_nonzero(d2 <= R * R, axis=1)
            bad = np.where(cnt == 0)[0]
            if len(bad) == 0:
                break
            dedup.append((float(sx[bad[0]]), float(sy[bad[0]])))
    return dedup


def run(dxf_path: str, params: dict) -> dict:
    k = 1000.0 if params.get("units_mm", True) else 1.0  # м -> единицы DXF
    r_smoke = float(params.get("radius_smoke", 6.4) or 6.4) * k
    r_heat = float(params.get("radius_heat", 3.5) or 3.5) * k
    margin = float(params.get("wall_margin", 0.5) or 0.5) * k
    need = 2 if str(params.get("algorithm", "A")).upper() == "C" else 1
    heat_rooms = set(str(x).strip() for x in (params.get("heat_rooms") or []))
    layer = str(params.get("layer_zone") or "spaceRoom").lower()
    step = float(params.get("check_step", 0.5) or 0.5) * k

    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()

    zones = []
    for e in msp:
        t = e.dxftype()
        if t == "POLYLINE" and e.dxf.layer.lower() == layer:
            pts = [(v.dxf.location.x, v.dxf.location.y) for v in e.vertices]
            if len(pts) >= 3:
                zones.append(pts)
        elif t == "LWPOLYLINE" and e.dxf.layer.lower() == layer:
            pts = list(e.get_points("xy"))
            if len(pts) >= 3:
                zones.append(pts)
    if not zones:
        return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                "warnings": [f"no zones on layer {layer}"]}

    # номера комнат — текстами-маркерами внутри полигона
    marks = []
    for e in msp.query("TEXT"):
        lay = e.dxf.layer.lower()
        if "маркер" in lay or "помещ" in lay:
            t = str(e.dxf.text).strip()
            if t:
                marks.append((e.dxf.insert.x, e.dxf.insert.y, t))

    def label_of(poly):
        for mx, my, t in marks:
            if _point_in_poly(mx, my, poly):
                return t
        return None

    mode = str(params.get("mode", "auto")).lower()
    raster_step = float(params.get("raster_step", 0.25) or 0.25) * k
    interior_margin = float(params.get("interior_margin", 0.5) or 0.5) * k
    lloyd_iters = int(params.get("lloyd_iters", 8) or 8)

    def worst_of(nodes_poly, R):
        """худшая точка покрытия (растр check_step) — для авто-выбора."""
        poly_, nodes = nodes_poly
        mask, mnx, mny, sxr, syr = _raster_inside(poly_, step)
        ys_ix, xs_ix = np.nonzero(mask)
        if len(xs_ix) == 0 or not nodes:
            return 0.0
        cells = np.column_stack([mnx + (xs_ix + 0.5) * sxr,
                                 mny + (ys_ix + 0.5) * syr])
        nd = np.asarray(nodes)
        dmin = np.full(len(cells), np.inf)
        for s0 in range(0, len(nd), 256):
            nn = nd[s0:s0 + 256]
            d2 = ((cells[:, None, 0] - nn[None, :, 0]) ** 2 +
                  (cells[:, None, 1] - nn[None, :, 1]) ** 2)
            dmin = np.minimum(dmin, np.sqrt(d2.min(axis=1)))
        return float(dmin.max() / R)

    def quality(poly, nodes, R):
        """Самодиагностика: запас покрытия, регулярность, отступ от стен."""
        q = {"n": len(nodes), "flags": []}
        if not nodes:
            q["flags"].append("нет датчиков")
            return q
        mask, mnx, mny, sxr, syr = _raster_inside(poly, raster_step)
        ys_ix, xs_ix = np.nonzero(mask)
        if len(xs_ix) == 0:
            return q
        cells = np.column_stack([mnx + (xs_ix + 0.5) * sxr,
                                 mny + (ys_ix + 0.5) * syr])
        nd = np.asarray(nodes)
        dmin = np.full(len(cells), np.inf)
        for s0 in range(0, len(nd), 256):
            nn = nd[s0:s0 + 256]
            d2 = ((cells[:, None, 0] - nn[None, :, 0]) ** 2 +
                  (cells[:, None, 1] - nn[None, :, 1]) ** 2)
            dmin = np.minimum(dmin, np.sqrt(d2.min(axis=1)))
        q["margin_max"] = round(float(dmin.max() / R), 2)   # <=1.0 = покрыто
        q["margin_mean"] = round(float(dmin.mean() / R), 2)
        if q["margin_max"] > 1.0:
            q["flags"].append("НЕПОКРЫТО")
        elif q["margin_max"] > 0.9:
            q["flags"].append("натяжка покрытия")
        # регулярность: расстояния до ближайшего соседа
        if len(nd) >= 2:
            nn_d = np.full(len(nd), np.inf)
            for i in range(len(nd)):
                dd = np.sqrt(((nd - nd[i]) ** 2).sum(axis=1))
                dd[i] = np.inf
                nn_d[i] = dd.min()
            med = float(np.median(nn_d))
            q["nn_median_m"] = round(med / k, 2)
            q["nn_min_m"] = round(float(nn_d.min()) / k, 2)
            dups = int(np.count_nonzero(nn_d < 0.5 * med))
            if dups:
                q["flags"].append(f"дубли: {dups}")
        wall = min(_dist_to_poly(x, y, poly) for x, y in nodes)
        q["wall_min_m"] = round(wall / k, 2)
        if wall < 0.25 * k:
            q["flags"].append("датчик у стены")
        return q

    devices = []
    labeled = []
    quality_report = {}
    for poly in zones:
        lab = label_of(poly)
        labeled.append((lab, poly))
        kind = "heat" if (lab and lab in heat_rooms) else "smoke"
        R = r_heat if kind == "heat" else r_smoke
        block = BLOCK_HEAT if kind == "heat" else BLOCK_SMOKE
        used = mode
        # вытянутые/низкоплотные формы (коридоры, зигзаги, кольца) — сразу
        # universal: решётка по bbox даёт смещённые ряды и пустые плечи
        if used == "auto":
            xs = [p[0] for p in poly]
            ys = [p[1] for p in poly]
            bbox_a = (max(xs) - min(xs)) * (max(ys) - min(ys))
            a = abs(sum(xs[i] * ys[(i + 1) % len(poly)] - xs[(i + 1) % len(poly)] * ys[i]
                        for i in range(len(poly))) / 2)
            long_thin = False
            if _is_orthogonal(poly):
                for r in _rect_decompose(poly):
                    rw, rh = r[2] - r[0], r[3] - r[1]
                    if min(rw, rh) >= 0.25 * R and max(rw, rh) / max(min(rw, rh), 1) > 3:
                        long_thin = True
            if bbox_a > 0 and a / bbox_a < 0.55:
                used = "universal"
            elif long_thin:
                used = "universal"
        nodes = None
        if used in ("auto", "designer"):
            # designer может отказать (пустый сегмент/карман) -> universal
            nodes = _place_in_room(poly, R, margin, need, step)
            if nodes and (used == "designer" or
                          worst_of((poly, nodes), R) <= 0.95):
                used = "designer"
            else:
                nodes = None
        if nodes is None:
            nodes = _place_universal(poly, R, need, raster_step,
                                     interior_margin, lloyd_iters)
            used = "universal"
        for nx, ny in nodes:
            devices.append({"block": block, "x": round(nx, 1), "y": round(ny, 1),
                            "room": lab, "kind": kind})
        q = quality(poly, nodes, R)
        q["mode"] = used
        quality_report[lab or f"zone_{len(quality_report)}"] = q

    hand = 0
    if params.get("with_hand"):
        corr_kw = [s.lower() for s in (params.get("corridor_keywords")
                   or ["коридор", "холл", "вестибюль"])]
        corridor_rooms = set(str(x).strip() for x in (params.get("corridor_rooms") or []))
        corridors = []
        rooms_side = []
        for lab, poly in labeled:
            is_corr = (lab in corridor_rooms) if corridor_rooms else False
            (corridors if is_corr else rooms_side).append((lab, poly))
        if corridors:
            max_sp = float(params.get("hand_max_spacing", 45.0) or 45.0)
            for hx, hy in _place_hand_points(rooms_side, corridors, max_sp, k):
                devices.append({"block": BLOCK_HAND, "x": round(hx, 1),
                                "y": round(hy, 1), "room": None, "kind": "hand"})
                hand += 1

    # запись на холст (ТОТ ЖЕ файл; DEVICES — наш слой)
    import os as _os, sys as _sys
    _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
    import _analysis_io as A
    A.wipe(doc, A.L_DEVICES)
    for d in devices:
        A.put_rect(doc, A.L_DEVICES,
                   [d["x"] - 150, d["y"] - 150, d["x"] + 150, d["y"] + 150],
                   A.X_DEVICE, subtype=str(d.get("kind", "")),
                   source="place_fire_detectors")
    doc.saveas(dxf_path)

    return {
        "ok": True,
        "skill": SKILL["name"],
        "stats": {"zones": len(zones), "devices": len(devices),
                  "smoke": sum(1 for d in devices if d["kind"] == "smoke"),
                  "heat": sum(1 for d in devices if d["kind"] == "heat"),
                  "hand": hand,
                  "flagged_zones": sum(1 for q in quality_report.values() if q["flags"])},
        "result": {"devices": devices, "quality": quality_report},
        "warnings": [] if devices else ["no devices placed"],
    }
