"""Fill BD_ZCAD.grist with an electrical device (Grist doc = SQLite).

CHEATSHEET (как пользоваться, минимум токенов):
  1) Я парсю страницу производителя (FetchURL/браузер - network в skill
     запрещен) -> device_json {name, manufacturer, model, unit, category,
     category_parent?, series?, parameters:[{name,unit,data_type,value}]}.
  2) run_skill("fill_device_db", params_json={device_json, db_path:<abs .grist>}).
     db_path ОБЯЗАТЕЛЬНО абсолютный: дефолт "workspace/BD_ZCAD.grist" не
     резолвится из cwd раннера.
  3) mode upsert (матч по manufacturer+model) - безопасен для повторов;
     dry_run=true показывает план без записи.
  Перед записью проси пользователя закрыть документ в Grist.

Tables written: Categories (tree via parent_id), Parameters,
CategoryParameters, Series, Devices, DeviceParameters.
gristHelper_Display* columns are Grist formula caches: they are filled
best-effort with display strings; Grist recalculates them on next open.

device_json format:
{
  "name": "LED lamp 10W",
  "manufacturer": "Philips",
  "model": "A60-10W",
  "unit": "pcs",
  "category": "Кабельно-проводниковая продукция",
  "category_parent": "",              # optional parent category name
  "series": "SVET",                   # optional
  "parameters": [
    {"name": "Мощность", "unit": "Вт", "data_type": "float", "value": 10},
    {"name": "Напряжение", "unit": "В", "data_type": "float", "value": 220}
  ]
}

mode: "upsert" (default) - match Devices by (manufacturer, model) or name;
"insert" - always create a new row; "update" - error if not found.
dry_run=true - validate and report the plan without writing.
"""

import json
import os
import sqlite3

SKILL = {
    "name": "fill_device_db",
    "description": (
        "Inserts/updates an electrical device in BD_ZCAD.grist (Grist/SQLite) "
        "from structured device_json: upserts Category(+parent), Series, "
        "Parameters, CategoryParameters, Devices, DeviceParameters. "
        "mode: upsert|insert|update; dry_run validates without writing."
    ),
    "params": {
        "device_json": "",
        "db_path": "workspace/BD_ZCAD.grist",
        "mode": "upsert",
        "dry_run": False,
    },
}

_DATA_TYPES = {"float", "int", "string"}


def _one(cur, sql, args=()):
    row = cur.execute(sql, args).fetchone()
    return row[0] if row else None


def _upsert_category(cur, name, parent_id, dry, plan):
    cid = _one(cur, "SELECT id FROM Categories WHERE name=?", (name,))
    if cid:
        return cid, False
    plan.append("create category %r (parent_id=%s)" % (name, parent_id))
    if dry:
        return -1, True
    cur.execute("INSERT INTO Categories (name, parent_id) VALUES (?,?)", (name, parent_id))
    return cur.lastrowid, True


def run(dxf_path: str, params: dict) -> dict:
    raw = params.get("device_json") or ""
    if isinstance(raw, dict):
        dev = raw
    else:
        try:
            dev = json.loads(raw)
        except Exception as e:
            return {"ok": False, "skill": SKILL["name"], "stats": {},
                    "result": {}, "warnings": ["invalid device_json: %s" % e]}

    mode = str(params.get("mode") or "upsert").lower()
    if mode not in ("upsert", "insert", "update"):
        return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                "warnings": ["mode must be upsert|insert|update"]}
    dry = bool(params.get("dry_run", False))

    name = str(dev.get("name") or "").strip()
    manufacturer = str(dev.get("manufacturer") or "").strip()
    model = str(dev.get("model") or "").strip()
    unit = str(dev.get("unit") or "").strip()
    category = str(dev.get("category") or "").strip()
    parent_name = str(dev.get("category_parent") or "").strip()
    series_name = str(dev.get("series") or "").strip()
    params_list = dev.get("parameters") or []

    if not name:
        return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                "warnings": ["device name is empty"]}
    if not category:
        return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                "warnings": ["category is empty"]}
    for p in params_list:
        dt = str(p.get("data_type") or "float").lower()
        if dt not in _DATA_TYPES:
            return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                    "warnings": ["parameter %r: bad data_type %r" % (p.get("name"), dt)]}

    db_path = params.get("db_path") or "workspace/BD_ZCAD.grist"
    if not os.path.exists(db_path):
        return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                "warnings": ["db not found: %s" % db_path]}

    plan = []
    created = {"categories": 0, "parameters": 0, "category_links": 0,
               "series": 0, "devices": 0, "device_parameters": 0}
    warnings = []

    con = sqlite3.connect(db_path)
    try:
        cur = con.cursor()
        cur.execute("BEGIN")

        # --- category (with optional parent) ---
        parent_id = 0
        if parent_name:
            parent_id, made = _upsert_category(cur, parent_name, 0, dry, plan)
            created["categories"] += 1 if made else 0
        cat_id, made = _upsert_category(cur, category, parent_id, dry, plan)
        created["categories"] += 1 if made else 0

        # --- series ---
        series_id = 0
        if series_name:
            series_id = _one(cur,
                "SELECT id FROM Series WHERE name=? AND category_id=?", (series_name, cat_id))
            if not series_id and not dry:
                series_id = _one(cur, "SELECT id FROM Series WHERE name=?", (series_name,))
            if not series_id:
                plan.append("create series %r (category_id=%s)" % (series_name, cat_id))
                created["series"] = 1
                if not dry:
                    cur.execute("INSERT INTO Series (category_id, name) VALUES (?,?)",
                                (cat_id, series_name))
                    series_id = cur.lastrowid

        # --- device ---
        dev_id = None
        if mode != "insert":
            if manufacturer and model:
                dev_id = _one(cur,
                    "SELECT id FROM Devices WHERE manufacturer=? AND model=?",
                    (manufacturer, model))
            if not dev_id:
                dev_id = _one(cur, "SELECT id FROM Devices WHERE name=?", (name,))
        if mode == "update" and not dev_id:
            con.rollback()
            return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                    "warnings": ["mode=update: device not found"]}
        if dev_id:
            plan.append("update device id=%s %r" % (dev_id, name))
            if not dry:
                cur.execute(
                    "UPDATE Devices SET name=?, manufacturer=?, model=?, unit=?, "
                    "categories_id=?, series_id=?, gristHelper_Display2=? WHERE id=?",
                    (name, manufacturer, model, unit, cat_id, series_id,
                     series_name, dev_id))
        else:
            plan.append("create device %r" % name)
            created["devices"] = 1
            if not dry:
                cur.execute(
                    "INSERT INTO Devices (name, series_id, manufacturer, model, "
                    "categories_id, unit, gristHelper_Display2) VALUES (?,?,?,?,?,?,?)",
                    (name, series_id, manufacturer, model, cat_id, unit, series_name))
                dev_id = cur.lastrowid

        # --- parameters ---
        for p in params_list:
            pname = str(p.get("name") or "").strip()
            if not pname:
                continue
            punit = str(p.get("unit") or "").strip()
            dtype = str(p.get("data_type") or "float").lower()
            value = p.get("value")
            par_id = _one(cur, "SELECT id FROM Parameters WHERE name=?", (pname,))
            if not par_id:
                plan.append("create parameter %r (%s, %s)" % (pname, punit, dtype))
                created["parameters"] += 1
                if not dry:
                    cur.execute(
                        "INSERT INTO Parameters (name, unit, data_type) VALUES (?,?,?)",
                        (pname, punit, dtype))
                    par_id = cur.lastrowid

            if cat_id != -1 and par_id:
                linked = _one(cur,
                    "SELECT id FROM CategoryParameters WHERE category_id=? AND parameter_id=?",
                    (cat_id, par_id))
                if not linked:
                    plan.append("link category<->parameter %r" % pname)
                    created["category_links"] += 1
                    if not dry:
                        cur.execute(
                            "INSERT INTO CategoryParameters (category_id, parameter_id, "
                            "gristHelper_Display, gristHelper_Display2) VALUES (?,?,?,?)",
                            (cat_id, par_id, pname, category))

            if dev_id:
                vfloat, vint, vstr = 0, 0, ""
                if dtype == "float":
                    try:
                        vfloat = float(value)
                    except (TypeError, ValueError):
                        warnings.append("parameter %r: value %r not float, stored as string" % (pname, value))
                        vstr = str(value)
                elif dtype == "int":
                    try:
                        vint = int(float(value))
                    except (TypeError, ValueError):
                        warnings.append("parameter %r: value %r not int, stored as string" % (pname, value))
                        vstr = str(value)
                else:
                    vstr = str(value if value is not None else "")
                row_id = _one(cur,
                    "SELECT id FROM DeviceParameters WHERE device_id=? AND parameter_id=?",
                    (dev_id, par_id))
                if row_id:
                    plan.append("update device parameter %r" % pname)
                    if not dry:
                        cur.execute(
                            "UPDATE DeviceParameters SET value_float=?, value_int=?, "
                            "value_string=?, gristHelper_Display2=?, gristHelper_Display3=? "
                            "WHERE id=?",
                            (vfloat, vint, vstr, name, pname, row_id))
                else:
                    plan.append("create device parameter %r" % pname)
                    created["device_parameters"] += 1
                    if not dry:
                        cur.execute(
                            "INSERT INTO DeviceParameters (device_id, parameter_id, "
                            "value_float, value_int, value_string, "
                            "gristHelper_Display2, gristHelper_Display3) "
                            "VALUES (?,?,?,?,?,?,?)",
                            (dev_id, par_id, vfloat, vint, vstr, name, pname))

        if dry:
            con.rollback()
        else:
            con.commit()
    except Exception as e:
        con.rollback()
        return {"ok": False, "skill": SKILL["name"], "stats": {}, "result": {},
                "warnings": ["db error: %s" % e]}
    finally:
        con.close()

    return {
        "ok": True,
        "skill": SKILL["name"],
        "stats": {"mode": mode, "dry_run": dry, "created": created},
        "result": {"device_id": dev_id, "category_id": cat_id,
                   "series_id": series_id, "plan": plan[:int(params.get("max_segments", 50))]},
        "warnings": warnings,
    }
