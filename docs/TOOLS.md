# Каталог инструментов ZCAD MCP (для ИИ: читать первым при новой задаче)

Иерархия знаний: ANALYSIS_ORCHESTRATOR.md (правила оркестрации — читать ПЕРВЫМ) → этот файл (что есть и когда применять) → плейбуки
(docs/ROOM_ZONES_PLAYBOOK.md — зоны и пожарные извещатели: как связать
скиллы в сценарий) → CHEATSHEET в docstring скилла (как вызвать).

## Правила ведения

1. Новый скилл — только с разрешения пользователя.
2. Геометрия/растр — только через `skills/_geo.py` (когда появится);
   дублирование функций запрещено.
3. «Решающие» скиллы обязаны иметь self-check (quality flags), а не
   молчать при проблемах.
4. SKILL-dict обязательные поля: category, status (stable/experimental),
   verified_on (имя плана/файла, где проверен).
5. Параметры — в метрах; координаты DXF — в мм (units_mm конверсия).
6. Перед пакетной вставкой в ZCAD — контрольная точка (INSERT_DEV может
   умножать координаты; в одном чертеже ×2).

## Статусы планов-проверок

- floor1 / building3 / plan_ps / plan_v4 / plan_v5 — планы одного здания
  (цокольный этаж), итерации одной задачи.

## Инструменты по ролям

### analyze — чтение/анализ DXF

| Скилл | Назначение | Статус |
|---|---|---|
| **detect_marches_v2** | Марши: геометрия -> CLIP-память -> Qwen2.5-VL -> человек; удаление принятых цепочек, стены нерушимы | experimental (plan3) |
| **library_add** | Учитель памяти: bbox/png -> вектор в библиотеку, дедуб, provenance | stable v1.0 |
| **detect_lifts** | Шахты лифтов (этап 1.5): экспликация -> якорь -> контур помещения; fallback-геометрия в review | stable v1.0 |
| **detect_boundary** | **ПЕРВЫЙ шаг**: внешний контур здания -> полилиния на плане (XDATA), downstream получают ограничение бесплатно | stable v1.0 |
| rooms_by_floodfill | Зоны помещений: растр + floodfill. Читает холст: seal-двери=стены, lift_shaft/stair=готовые зоны (не переоткрывает); свои зоны пишет на ZONES (идемпотентно). JSON-параметры seal_doors/exclude_symbols — legacy | stable v3.0 (plan3) |
| detect_symbols | УГО: маркеры уровней пола (текст+выноска+рамка) и символы лестниц (bbox) | stable |
| extract_explication | Сборка разорванной таблицы экспликации в строки {section, number, name, area, category} | stable (building3) |
| find_walls | Оси стен по перекрытию пар параллельных (запечатывание разрывов) | stable |
| **detect_doors** | Двери по сигнатурам (signatures/*.json — данные): двери/вентшахты/кабинки/лифт + review на разметку | stable (ground truth 51/51) |
| extract_room_zones | Маркеры помещений (точка = конец выноски) | legacy |
| extract_room_faces | Векторный граф граней | legacy — проёмы ломают |

### place — генерация решений

| Скилл | Назначение | Статус |
|---|---|---|
| place_fire_detectors | Извещатели по СП 484.1311500.2020 (Изм.1). Режимы designer/universal/auto, quality-отчёт, ИПР (with_hand). Пишет точки на DEVICES (идемпотентно) | stable v1.1 (plan_v5) |

Планируемые (с разрешения): place_cable_routes (трассы между извещателями
мин. остов, как у эталона 18ГИ.132), place_sounders (СОУЭ по СП 3.13130).

### draw — отрисовка в ZCAD

| Инструмент | Назначение | Статус |
|---|---|---|
| IPC INSERT_DEV | Вставка блоков устройств; scale=100 для М1:200; coords ÷2 (проверять контрольной точкой) | stable |
| IPC SPACE_ADD_ROOM | Зоны: {points, number, name?, category?}; площадь ZCAD считает сам | stable |
| draw_lines_dxf / build_room_zone | Линии в DXF-файл / запрос SPACE_ADD_ROOM | legacy |

### io — инфраструктура

| Скилл | Назначение | Статус |
|---|---|---|
| init_canvas | Копия выгрузки ZCAD (plan_clear.dxf) -> единый файл plan.dxf; все анализаторы читают/сохраняют его | stable v1.0 |

| Скилл | Назначение | Статус |
|---|---|---|
| dxf_to_png | Рендер DXF → PNG для проверки глазами (шаг 0 стратегии) | stable |
| fill_device_db | Заполнение Grist БД устройств (db_path абсолютный!) | stable |

## Пайплайны (кто кого кормит)

- **Зоны помещений**: export → dxf_to_png (проверка слоёв пользователем)
  → detect_symbols → rooms_by_floodfill(+exclude_symbols) → SPACE_ADD_ROOM.
- **Экспликация → зоны**: extract_explication → слияние по номеру →
  SPACE_ADD_ROOM(points+number+name+category).
- **Пожарные извещатели**: зоны → place_fire_detectors → INSERT_DEV.
