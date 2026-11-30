"""Find and assemble a broken room-schedule table (экспликация) in DXF.

CHEATSHEET:
  run_skill("extract_explication", params_json={})
    -> result.rows [{section, number, name, area, category}]
  Таблица "разорвана": каждая ячейка — отдельный TEXT/MTEXT, границы —
  отдельные LINE. Скилл группирует ячейки по строкам (координата Y) и
  собирает колонки по порядку X: номер | наименование | площадь | категория.
  Строки-заголовки этажей ("Цокольный этаж" и т.п.) идут в section.
  Строка данных = первая ячейка похожа на номер помещения ^\d+\.\d+$.

ПРАВИЛО ЗАПОЛНЕНИЯ ЗОН: экспликация даётся на ВСЁ здание, а выделен
фрагмент. Помещения, для которых в выделении НЕТ зоны (Space_*, POLYLINE
на space-слое), НЕ заполняются — пропускаем без ошибки, помечаем в
отчёте как skipped.
"""

import re

import ezdxf

SKILL = {
    "name": "extract_explication",
    "description": (
        "Finds a room-schedule (экспликация) table split into individual "
        "TEXT/MTEXT cells and reassembles it into rows: section (floor "
        "header), number, name, area, category. Params: title_hint (default "
        "'Экспликация'), row_tol (default 250), min_x (default 0)."
    ),
    "params": {
        "title_hint": "Экспликация",
        "row_tol": 250.0,
        "min_x": 0.0,
    },
}

NUM_RE = re.compile(r"^\d{1,3}\.\d{1,3}$")
AREA_RE = re.compile(r"^\d{1,5}([,.]\d{1,2})?$")
FLOOR_RE = re.compile(r"этаж", re.IGNORECASE)


def _clean(t: str) -> str:
    t = str(t)
    t = re.sub(r"\\U\+([0-9A-Fa-f]{4})",
               lambda m: chr(int(m.group(1), 16)), t)
    for tok in ("\\L", "\\l", "\\O", "\\o", "%%U", "%%u", "%%O", "%%o"):
        t = t.replace(tok, "")
    t = t.replace("{", "").replace("}", "")
    return " ".join(t.split())


def run(dxf_path: str, params: dict) -> dict:
    title_hint = str(params.get("title_hint") or "Экспликация")
    row_tol = float(params.get("row_tol", 250.0) or 250.0)
    min_x = float(params.get("min_x", 0.0) or 0.0)

    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()

    cells = []
    for e in msp.query("TEXT MTEXT"):
        try:
            t = e.dxf.text if e.dxftype() == "TEXT" else e.text
        except Exception:
            continue
        t = _clean(t).strip()
        if not t:
            continue
        ix, iy = e.dxf.insert.x, e.dxf.insert.y
        if ix < min_x:
            continue
        cells.append({"x": ix, "y": iy, "t": t})

    if not cells:
        return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                "warnings": ["no TEXT/MTEXT cells found"]}

    # опорная точка таблицы — заголовок "Экспликация..." (самый правый
    # верхний такой текст); если не найден — берём всё поле
    anchors = [c for c in cells if title_hint.lower() in c["t"].lower()]
    if anchors:
        a = max(anchors, key=lambda c: (c["x"], c["y"]))
        cells = [c for c in cells
                 if c["x"] >= a["x"] - 4000 and c["y"] <= a["y"] + 500]

    # группировка по строкам (y по убыванию)
    cells.sort(key=lambda c: (-c["y"], c["x"]))
    rows = []
    for c in cells:
        if rows and abs(rows[-1][0]["y"] - c["y"]) <= row_tol:
            rows[-1].append(c)
        else:
            rows.append([c])

    out = []
    section = ""
    skipped = 0
    for row in rows:
        row.sort(key=lambda c: c["x"])
        texts = [c["t"] for c in row]
        joined = " ".join(texts)
        # заголовок этажа: одна ячейка со словом "этаж"
        if len(texts) <= 2 and FLOOR_RE.search(joined) and not NUM_RE.match(texts[0]):
            section = joined
            continue
        # строка данных: первая ячейка = номер помещения
        if not NUM_RE.match(texts[0]):
            skipped += 1
            continue
        rec = {"section": section, "number": texts[0], "name": "", "area": ""}
        rest = texts[1:]
        area_idx = next((i for i, t in enumerate(rest) if AREA_RE.match(t)), None)
        if area_idx is not None:
            rec["name"] = " ".join(rest[:area_idx])
            rec["area"] = rest[area_idx].replace(",", ".")
            if area_idx + 1 < len(rest):
                rec["category"] = " ".join(rest[area_idx + 1:])
            else:
                rec["category"] = ""
        else:
            rec["name"] = " ".join(rest)
            rec["category"] = ""
        if not rec["name"]:
            skipped += 1
            continue
        out.append(rec)

    return {
        "ok": True,
        "skill": SKILL["name"],
        "stats": {"cells": len(cells), "rows": len(out), "skipped_rows": skipped},
        "result": {"rows": out},
        "warnings": [] if out else ["no data rows assembled"],
    }
