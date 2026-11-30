# Контракты данных между скиллами (JSON)

Единые форматы результатов. Скилл-потребитель обязан принимать формат
скилла-производителя без трансформации.

## zones (rooms_by_floodfill → SPACE_ADD_ROOM, place_fire_detectors)

```json
{
  "ok": true, "skill": "...", "stats": {...},
  "result": {
    "rooms": [
      {"label": "0.01", "points": [[x,y], ...], "area_m2": 12.3,
       "confidence": "high"}
    ],
    "problems": ["0.03: area 200.0 m2 out of range"]
  },
  "warnings": []
}
```
- координаты в единицах DXF (мм), precision 1;
- label=null — маркер не найден, зону не выкидывать;
- problems — строки "label: причина", потребитель решает сам.

## exclude_symbols (detect_symbols → rooms_by_floodfill)

```json
{"level_markers": [{"value": "-1,500", "x":.., "y":.., "target": [x,y],
                    "leader": [x1,y1,x2,y2], "frame": [x1,y1,x2,y2]}],
 "stair_symbols": [{"bbox": [x1,y1,x2,y2], "centroid": [x,y]}]}
```
- rooms_by_floodfill принимает сырой dict целиком в params.exclude_symbols.

## explication (extract_explication)

```json
{"rows": [{"section": "Цокольный этаж", "number": "0.01",
           "name": "Коридор", "area": "127.54", "category": "В4"}]}
```
- правило: экспликация на ВСЁ здание; отсутствующие зоны — skip, не ошибка.

## devices (place_fire_detectors → INSERT_DEV)

```json
{"devices": [{"block": "DEVICE_PS_DAT_SMOKE", "x": 19882.0, "y": 38385.2,
              "room": "0.01", "kind": "smoke"}],
 "quality": {"0.01": {"n": 5, "mode": "universal", "margin_max": 0.85,
                      "nn_median_m": 7.02, "wall_min_m": 1.06, "flags": []}}}
```
- kind: smoke | heat | hand;
- quality.margin_max <= 1.0 — покрыто (worst-точка/R); flags ≠ [] —
  зона требует внимания;
- вставка: x/2, y/2 (INSERT_DEV ×2 в наших чертежах), scale 100.

## Общий ответ скилла

Всегда {"ok", "skill", "stats", "result", "warnings"}. ok=false →
result={}, в warnings — причина. Потребитель проверяет ok.

## Зарезервированные артефакты анализа (на плане)

- Слой `ZCAD_ANALYSIS_BOUNDARY` + XDATA appid `ZCAD_ANALYSIS` =
  "building_boundary": внешний контур здания от detect_boundary.
  Скиллы НЕ исключают этот слой из растра (он = стена). Пользователь
  может править полилинию руками.

## Аннотированный холст (стандарт передачи между скиллами)

Скиллы общаются ГЕОМЕТРИЕЙ НА ЧЕРТЕЖЕ, а не JSON через ИИ. Каждый скилл
читает план + разметку предшественников, наносит свою на свои слои и
сохраняет ТОТ ЖЕ файл. JSON-вывод остаётся только для stats/quality.

### Слои (префикс ZCAD_ANALYSIS_, скилл-владелец стирает слой перед записью)

| Слой | Цвет ACI | Кладёт | Геометрия |
|---|---|---|---|
| ZCAD_ANALYSIS_BOUNDARY | 3 | detect_boundary | замкнутая LWPOLYLINE контура здания |
| ZCAD_ANALYSIS_CONTEXT | 6 | detect_symbols | рамки контекстов (sanitary_block, vent_cell, lift_shaft, stair) |
| ZCAD_ANALYSIS_DOORS | 1 | detect_doors | двери: LINE вдоль стены проёма; УГО вентшахт; review — CIRCLE |
| ZCAD_ANALYSIS_ZONES | 4 | rooms_by_floodfill | замкнутые LWPOLYLINE зон |
| ZCAD_ANALYSIS_DEVICES | 30 | place_* | точки расстановки |

### XDATA (appid ZCAD_ANALYSIS, на каждом объекте разметки)

[(1000, "<class>"), (1000, "<subtype>"), (1040, version), (1000, "<source_skill>")]
class: building_boundary | context | door | vent_ugo | room_zone | device

### Правила

1. Скилл — владелец своих слоёв: повторный запуск СНАЧАЛА удаляет объекты
   своих слоёв, потом рисует заново (идемпотентность).
2. Слои разметки НЕ исключаются из растров анализа (BOUNDARY = стена).
3. Пользователь может править объекты разметки руками в ZCAD — правки
   уходят downstream автоматически.
4. После каждого этапа конвейера ИИ выводит в чат КАРТИНКУ класса
   (dxf_annotate: все двери / контексты / зоны) с одной строкой описания.
   Картинка — для пользователя, ИИ её не анализирует.

## Реестр записей этапов (кто, куда, как помечает)

Порядок этапа: прочитать чужие слои -> анализ непокрытого -> картинка
в чат -> записать в тот же DXF. Повторный запуск: wipe своего слоя.

| Этап | Слой | class (XDATA) | subtype | Геометрия |
|---|---|---|---|---|
| detect_boundary | ZCAD_ANALYSIS_BOUNDARY | building_boundary | — | замкнутая LWPOLYLINE |
| detect_lifts | ZCAD_ANALYSIS_CONTEXT | context | lift_shaft | контур шахты (LWPOLYLINE) |
| detect_symbols | ZCAD_ANALYSIS_CONTEXT | context | sanitary_block / vent_cell / vk_node / stair / level_marker | рамки bbox |
| detect_doors | ZCAD_ANALYSIS_DOORS | door | leaf:<kind> / seal | LINE створки; LINE запечатывания проёма (ВДОЛЬ стены) |
| detect_doors | ZCAD_ANALYSIS_DOORS | vent_ugo | — | УГО вентшахт |
| detect_doors | ZCAD_ANALYSIS_DOORS | door | review | CIRCLE кандидата на разметку |
| rooms_by_floodfill | ZCAD_ANALYSIS_ZONES | room_zone | <номер помещения> | замкнутая LWPOLYLINE зоны |
| place_* | ZCAD_ANALYSIS_DEVICES | device | <kind> | точка расстановки |

- Все объекты разметки несут XDATA [(1000,class),(1000,subtype),
  (1040,version),(1000,source_skill)], appid ZCAD_ANALYSIS.
- Потребитель обязан читать subtype: seal-линии = стены для растра;
  lift_shaft:* и stair = готовые зоны, не переоткрывать floodfill'ем.
