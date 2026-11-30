# HTTP IPC команды ZCAD — инструкция для Python-клиентов

Каталог команд HTTPServer ZCAD (`POST /ipc`, конверт `{"id","cmd","args","token?"}`)
и способы вызова из Python. Источник: `zcadvelecAI/cad_source/zcad/velec/IPCserver`.

## Способы вызова

### 1. Через MCP-инструмент `zcad_execute` (из этой сессии ИИ)

```
zcad_execute(cmd="PING", args_json="[]")
zcad_execute(cmd="INSERT_DEV", args_json='["QF1", 100, 200, 1, 1, 0, [["Power","FLOAT_3.5"]]]')
```

### 2. Напрямую через класс ZcadClient (внутри ZCAD_MCP_PYTHON)

```python
import asyncio, sys
sys.path.insert(0, r"C:\zcad\ZCAD_MCP_PYTHON")
from config import load_settings
from zcad_client import ZcadClient

async def main():
    client = ZcadClient(load_settings())
    try:
        print(await client.execute("PING"))                       # -> "pong"
        print(await client.execute("TEXT", [100, 200, "Hello", 5]))
        print(await client.execute("INSERT_DEV", [
            "QF1", 100, 200,      # имя блока, x, y
            1, 1, 0,              # scaleX, scaleY, rotate
            [["Power", "FLOAT_3.5"], ["Count", "INTEGER_2"], ["Flag", "BOOLEAN_1"]],
        ]))
    finally:
        await client.aclose()

asyncio.run(main())
```

### 3. Сырым HTTP (httpx/requests)

```python
import uuid, httpx
body = {"id": str(uuid.uuid4()), "cmd": "PING", "args": []}
r = httpx.post("http://127.0.0.1:5000/ipc", json=body, timeout=40)
print(r.json())   # {"id": "...", "status": "ok", "result": "pong"}
```

Ошибки команд приходят с HTTP 200 и `{"status":"error","error":"..."}`.
Таймаут исполнения в ZCAD — 30 с (команда остаётся в очереди и может
выполниться позже; отмены нет). Все команды выполняются в GUI-потоке ZCAD.

## Каталог команд

### PING — доступность
```json
{"cmd":"PING","args":[]}   ->  result: "pong"
```

### LINE / CIRCLE — примитивы
```json
{"cmd":"LINE","args":[x1,y1,x2,y2]}
{"cmd":"CIRCLE","args":[x,y,radius]}
```
`ARC` и `POLYLINE` зарегистрированы, но возвращают «not implemented yet».

### TEXT — текст
```json
{"cmd":"TEXT","args":[x,y,"текст",height]}
```
`height` необязателен (default 2.5). Создаётся с Undo + redraw.

### BEGIN_BATCH / BATCH_LINES / END_BATCH — пакет линий одним Undo
```json
{"cmd":"BEGIN_BATCH","args":[]}
{"cmd":"BATCH_LINES","args":[[[x1,y1,x2,y2],[x1,y1,x2,y2],...]]}
{"cmd":"END_BATCH","args":[]}
```
BATCH_LINES принимает **массив массивов** четвёрок. Порядок обязателен:
BEGIN → BATCH_LINES (можно несколько) → END. `END_BATCH` всегда вызывать
(состояние batch глобальное). Это основной способ массовой отрисовки осей.

### INSERT_DEV — вставка блока/устройства
```json
{"cmd":"INSERT_DEV","args":[
  "ИмяБлока", x, y, scaleX, scaleY, rotate,
  [
    ["Параметр", "строка"],
    ["Флаг",     "BOOLEAN_1"],
    ["Количество","INTEGER_10"],
    ["Мощность", "FLOAT_3.5"]
  ]
]}
```
- префикс `<device>` в имени обрабатывается автоматически;
- блок подгружается из библиотеки устройств (`AddBlockFromDBIfNeed`) —
  имя должно существовать в БД блоков ZCAD;
- типы значений: `BOOLEAN_0/1`, `INTEGER_<n>`, `FLOAT_<n>`, иначе строка;
  отсутствующий параметр **создаётся автоматически** с нужным типом;
- внутри BEGIN_BATCH/END_BATCH перенос в чертёж выполняет END_BATCH;
- успех: `result: "Device \"QF1\" inserted"`.

### SAVE / EXPORT — файлы
```json
{"cmd":"SAVE","args":[]}                        // QSave текущего чертежа
{"cmd":"EXPORT","args":["C:/temp/plan.dxf"]}    // SaveAs DXF (только .dxf)
```

### EXPORT_SELECTION — выкопировка в DXF
```json
{"cmd":"EXPORT_SELECTION","args":[{"out_path":"C:/.../sel.dxf",
  "scope":"selection","overwrite":true,"include_xdata":true}]}
```
Предпочтительно через REST: `POST /api/export_selection` (тот же body).
Ответ ZCAD отдаёт JSON-строкой в `result`; коды ошибок: NO_DOCUMENT,
EMPTY_SELECTION, INVALID_PATH, FILE_EXISTS, EXPORT_FAILED, TIMEOUT.

### SPACE_ADD_ROOM / SPACE_ADD_POLY — зоны (пространства)
```json
{"cmd":"SPACE_ADD_ROOM","args":[{ "...":"см. SPACE_ADD_ROOM.md в IPCserver" }]}
{"cmd":"SPACE_ADD_POLY","args":[{ "...":"операнды/точки/значения" }]}
```
Оба принимают ОДИН аргумент — JSON-объект (или строку с ним). Зона создаётся
той же логикой, что интерактивная команда SpaceAddPoly (номер, площадь,
категория и пр. — поля объекта). Детальный контракт: `SPACE_ADD_ROOM.md`.

## Примеры сценариев

```python
# Вставка светильника с параметрами
await client.execute("INSERT_DEV", [
    "DEVICE_VEL_LIGHT_2x36", 97327, 67587, 1, 1, 0,
    [["NMO_BaseName", "Светильник 2x36"], ["Power", "FLOAT_72"]],
])

# Пакетное черчение осей стен (через MCP-инструмент zcad_draw_lines
# это делает автоматически; вручную — так):
await client.execute("BEGIN_BATCH", [])
await client.execute("BATCH_LINES", [[s.x1, s.y1, s.x2, s.y2] for s in segments])
await client.execute("END_BATCH", [])

# Проверка связки перед мутациями
assert await client.execute("PING") == "pong"
```

## Ограничения (подтверждено исходниками)

- 30-секундный таймаут исполнения; timeout не отменяет команду.
- Нет команд удаления/выделения/чтения чертежа (чтение — только через
  EXPORT → анализ DXF, см. skills find_walls / extract_room_zones).
- Нет передачи слоя/цвета для LINE/BATCH_LINES (текущие настройки чертежа).
- Нет version/discovery: список команд выше — из исходников, не из рантайма.
