# Архитектура системы управленческой аналитики EXPIM (Задание №1)

> Проектирование товарного и финансового ядра для селлера на Ozon и Wildberries: нормализация карточек, партионный учёт себестоимости методом FIFO, сквозная трассировка каждой единицы товара и безболезненное расширение модулями без переработки базы.

---

## 1. Ключевые сущности, структура БД и доменные правила

Архитектура разделяет четыре контура данных: **мастер-каталог**, **товарно-партионный контур (FIFO)**, **финансовый контур (расходы и журнал проводок)** и **интеграционный слой идемпотентности**. Полная DDL-схема описана в [schema.sql](../sql/schema.sql), а отчётные выборки — в [reporting_queries.sql](../sql/reporting_queries.sql).

### Основные сущности базы данных (`sql/schema.sql`)

| Таблица | Назначение | Ключевые поля и ограничения |
|---|---|---|
| `products` | Эталонный справочник товаров (Master SKU) | `id`, `sku` (`UNIQUE`), `name`, `category`. Единая точка склейки закупок, продаж, остатков и расходов между площадками. |
| `marketplace_listings` | Маппинг внешних карточек Ozon/WB на `product_id` | `product_id`, `marketplace` (`OZON` / `WB`), `external_product_id`, `external_offer_id`, `is_active`, `UNIQUE(marketplace, external_product_id)`. Покрывает разные ID (Ozon `offer_id`/`product_id`/`sku` и WB `nmID`/`chrtID`/`vendorCode`). |
| `inventory_lots` | Партии закупок (FIFO-очередь) | `product_id`, `lot_date`, `unit_cost`, `initial_qty`, `remaining_qty` (`CHECK >= 0 AND <= initial_qty`), `supplier_name`, `document_ref`, `external_id` (`UNIQUE`). |
| `sales` | Продажи и статусы заказов по площадкам | `product_id`, `listing_id`, `marketplace`, `sale_date`, `qty`, `unit_price`, `revenue_total`, `cogs_total`, `status` (`completed` / `returned` / `cancelled`), `external_order_id` (`UNIQUE`). |
| `fifo_allocations` | Сквозная трассировка списания до партии | `sale_id`, `lot_id`, `qty`, `unit_cost`, `total_cost`. Связь `M:N` между продажами и партиями закупок. |
| `marketplace_expenses` | Операционные расходы и удержания МП | `sale_id` (опциональный, для по-заказных), `product_id` (для кабинетных), `marketplace`, `expense_date`, `category` (`commission`, `logistics`, `advertising`, `storage`, `penalty`, `other`), `amount`, `external_id` (`UNIQUE`). |
| `ledger_entries` | Единый финансовый журнал проводок | `entry_date`, `entry_type` (`purchase`, `revenue`, `cogs`, `expense`, `adjustment`), полиморфная ссылка `(reference_table, reference_id)`, `product_id`, `marketplace`, `amount`, `description`. |
| `sync_events` | Журнал дедупликации и идемпотентности API | `source` (`OZON`, `WB`, `MANUAL`, `SEED`), `external_event_id`, `event_type`, `payload_hash`, `status` (`applied`, `duplicate_skipped`, `retro_recalculated`, `rejected`), `UNIQUE(source, external_event_id)`. |

### Как решаются ключевые доменные задачи

1. **Один товар — разные идентификаторы на Ozon и WB (`products` + `marketplace_listings`):**
   - На Ozon товар может проходить под `offer_id`, `product_id` и `sku` (FBO/FBS), а на Wildberries — под `nmID`, `chrtID` (размер/баркод) и `vendorCode`.
   - `marketplace_listings` связывает внешние карточки через пару `(marketplace, external_product_id)` и `external_offer_id` с одним эталонным `products.id` (в продакшене при необходимости выделяется таблица внешних алиасов, если у одного `product_id` несколько FBO/FBS `sku` или размерных `chrtID`). Нераспознанное внешнее событие фиксируется в `sync_events` со статусом `rejected` до настройки маппинга и не ломает финансовый расчёт.
2. **Закупки по разным ценам и хронологический FIFO (`inventory_lots` + `fifo_allocations`):**
   - Каждое поступление создаёт отдельную партию в `inventory_lots` с собственной ценой `unit_cost` и датой `lot_date`.
   - При расчёте продажа потребляет партии строго по возрастанию `(lot_date, id)`. Если первой партии не хватает, списание расщепляется на несколько записей в `fifo_allocations` (например: 1 шт. × 800 ₽ + 1 шт. × 1 000 ₽ = `cogs_total` 1 800 ₽).
   - Дефицит проверяется **строго на хронологическую дату продажи `sale_date`**, а не по итоговому общему остатку на складе: попытка списать 2 декабря товар, который поступит только 5 декабря, отклоняется доменной ошибкой нехватки остатка на дату (`InsufficientStockError`). Все денежные расчёты в ядре выполняются в `Decimal` с коммерческим округлением `ROUND_HALF_UP` (в локальном SQLite-прототипе колонки хранятся как `NUMERIC`/`REAL`, в production PostgreSQL — строго `NUMERIC(14, 2)`).
   - **Двунаправленная трассировка и dry-run превью:** таблица `fifo_allocations` даёт сквозной разбор в обе стороны — от продажи к партиям (`GET /api/sales/<id>/drilldown`) и от партии закупки к продажам (`GET /api/lots/<id>/drilldown`). Перед проведением продажи интерфейс вызывает `POST /api/sales/preview`, который прогоняет тот же FIFO-движок внутри откатываемого `SAVEPOINT`, исключая дублирование расчётов на клиенте.
3. **Связь поступлений, продаж, расходов и финансов:**
   - **Поступление** создаёт лот в `inventory_lots` и проводку `purchase` в `ledger_entries` (`reference_table = 'inventory_lots'`).
   - **Продажа** со статусом `completed` фиксируется в `sales` (с привязкой к `product_id` и опционально `listing_id`), формирует фрагменты списания в `fifo_allocations`, обновляет `remaining_qty` лотов и `cogs_total`, а в `ledger_entries` создаёт две проводки — `revenue` и `cogs`.
   - **Расходы** в `marketplace_expenses` крепятся либо к конкретному заказу (`sale_id` — комиссия и прямая логистика), либо при `sale_id IS NULL` к `(product_id, marketplace, expense_date)` для кабинетных затрат (хранение, реклама, штрафы) и порождают проводку `expense`.
   - В отчётных SQL-запросах (`pnl_by_product`, `pnl_by_marketplace` в [reporting_queries.sql](../sql/reporting_queries.sql)) продажи (с `fifo_allocations`) и расходы агрегируются в **независимых CTE** (`sales_agg` и `expenses_agg`) до соединения с `products` — это полностью исключает ошибку декартова произведения при одновременном `LEFT JOIN`.
4. **Возвраты и отмены (`sales.status`):**
   - `cancelled` (отмена до выкупа): продажа не участвует в списании FIFO, выручке, COGS и расходах (`WHERE s.status = 'completed'` для выручки и `s.status != 'cancelled'` для удержаний).
   - `returned` (возврат от покупателя): при смене статуса с `completed` на `returned` движок освобождает аллокации в `fifo_allocations` и возвращает товар в остаток лота, а фактические затраты на обратную логистику в `marketplace_expenses` сохраняются в P&L (`s.status != 'cancelled'`), не искажая реальную прибыль. В продовой модели с браком дополнительно разделяются ликвидный возврат и списание брака через проводку `adjustment` в `ledger_entries`.
5. **Математический инвариант баланса (контроль целостности ядра):**
   - Запрос `stock_balance_invariant` в [reporting_queries.sql](../sql/reporting_queries.sql) контролирует, что по складу в целом и по каждому SKU всегда сходится баланс в штуках и в деньгах (с допуском `< 0.01 ₽`):
     $$\sum \text{inventory\_lots.initial\_qty} = \sum \text{fifo\_allocations.qty (completed)} + \sum \text{inventory\_lots.remaining\_qty}$$

---

## 2. Архитектурная схема системы

```mermaid
flowchart TD
    subgraph ext ["1. Внешние источники и ввод"]
        OZ["Ozon Seller API - заказы, финансы, остатки"]
        WB["WB Statistics and Analytics API - отчёты, продажи, удержания"]
        MAN["Ручной ввод - закупки, продажи, корректировки"]
    end

    subgraph sync ["2. Слой интеграции и синхронизации"]
        ADP["Marketplace Adapters - нормализация схем Ozon и WB"]
        QUE["Sync Queue and Scheduler - polling, webhooks, rate limiter"]
        IDEM["Idempotency Store - таблица sync_events и payload_hash"]
    end

    subgraph core ["3. Доменное ядро и учётный движок"]
        MAP["Catalog Mapper - резолвинг SKU через marketplace_listings"]
        FIFO["Chronological FIFO Engine - аллокации и Deterministic Replay"]
        LED["Ledger and Financial Calculator - ledger_entries, P&L, инвариант"]
    end

    subgraph storage ["4. Хранилище и витрины чтения"]
        DB["Transactional DB - 8 таблиц ядра в ACID-транзакции"]
        MARTS["Analytical Marts and SQL Views - витрины по SKU, МП и остаткам"]
    end

    subgraph consumers ["5. Потребители и будущие модули"]
        UI["Web Dashboard собственника - KPI, P&L, детализация FIFO"]
        ROP["Закупки и прогноз - остатки, days of supply, ROP"]
        AUTO["Автоматизация и алерты - Telegram-уведомления и сверка"]
        AI["ИИ-ассистенты - только read-only витрины и Tool API"]
    end

    OZ --> ADP
    WB --> ADP
    ADP --> QUE
    QUE --> IDEM
    IDEM --> MAP
    MAN --> FIFO
    MAP --> FIFO
    FIFO --> LED
    LED --> DB
    DB --> MARTS

    MARTS --> UI
    MARTS --> ROP
    MARTS --> AUTO
    MARTS -->|"read-only без прямого доступа к мутации БД"| AI
    UI -->|"доменные команды закупки и продажи"| MAN
```

---

## 3. ER-диаграмма базы данных

```mermaid
erDiagram
    products {
        integer id PK
        text sku UK "Эталонный SKU"
        text name "Наименование товара"
        text category "Категория"
        text created_at
    }

    marketplace_listings {
        integer id PK
        integer product_id FK
        text marketplace "OZON или WB"
        text external_product_id "ID карточки на МП"
        text external_offer_id "Артикул продавца на МП"
        integer is_active "Флаг активности 0 или 1"
    }

    inventory_lots {
        integer id PK
        integer product_id FK
        text lot_date "Дата поступления"
        real unit_cost "Закупочная цена за ед."
        integer initial_qty "Исходное количество"
        integer remaining_qty "Текущий остаток партии"
        text supplier_name "Поставщик"
        text document_ref "Документ прихода"
        text external_id UK "Внешний ID поступления"
    }

    sales {
        integer id PK
        integer product_id FK
        integer listing_id FK "Опционально на карточку МП"
        text marketplace "OZON или WB"
        text sale_date "Дата продажи"
        integer qty "Количество"
        real unit_price "Цена реализации за ед."
        real revenue_total "Выручка итого"
        real cogs_total "Себестоимость FIFO итого"
        text status "completed, returned, cancelled"
        text external_order_id UK "Внешний номер заказа"
    }

    fifo_allocations {
        integer id PK
        integer sale_id FK
        integer lot_id FK
        integer qty "Списано из партии"
        real unit_cost "Цена единицы партии"
        real total_cost "Сумма списания по фрагменту"
    }

    marketplace_expenses {
        integer id PK
        integer sale_id FK "Опционально для по-заказных затрат"
        integer product_id FK "Для кабинетных затрат по SKU"
        text marketplace "OZON или WB"
        text expense_date "Дата расхода"
        text category "commission, logistics, advertising, storage, penalty, other"
        real amount "Сумма расхода"
        text external_id UK "Внешний ID операции"
    }

    ledger_entries {
        integer id PK
        text entry_date "Дата проводки"
        text entry_type "purchase, revenue, cogs, expense, adjustment"
        text reference_table "Источник проводки"
        integer reference_id "ID записи источника"
        integer product_id FK "Опционально"
        text marketplace "OZON, WB или NULL"
        real amount "Сумма проводки"
        text description "Расшифровка операции"
    }

    sync_events {
        integer id PK
        text source "OZON, WB, MANUAL, SEED"
        text external_event_id "Внешний ID события"
        text event_type "Тип входящего события"
        text payload_hash "SHA-256 канонического JSON"
        text status "applied, duplicate_skipped, retro_recalculated, rejected"
        text processed_at
    }

    products ||--o{ marketplace_listings : "маппится на площадки"
    products ||--o{ inventory_lots : "партии закупок"
    products ||--o{ sales : "продажи товара"
    products |o--o{ marketplace_expenses : "кабинетные расходы"
    products |o--o{ ledger_entries : "движения по SKU"

    marketplace_listings |o--o{ sales : "карточка продажи"
    sales ||--o{ fifo_allocations : "детализация COGS"
    inventory_lots ||--o{ fifo_allocations : "списание из партии"
    sales |o--o{ marketplace_expenses : "по-заказные удержания"

    inventory_lots |o..o{ ledger_entries : "reference purchase"
    sales |o..o{ ledger_entries : "reference revenue и cogs"
    marketplace_expenses |o..o{ ledger_entries : "reference expense"

    sync_events |o..o{ inventory_lots : "дедупликация прихода"
    sync_events |o..o{ sales : "дедупликация заказа"
    sync_events |o..o{ marketplace_expenses : "дедупликация расхода"
```

---

## 4. Интеграция с Ozon и WB и обработка ретро-обновлений

### Организация интеграционного слоя

1. **Раздельные адаптеры под модели API Ozon и Wildberries:**
   - **Ozon Seller API:** заказы и статусы забираются из методов отправлений FBO/FBS (`/v2/posting/fbo/list`, `/v3/posting/fbs/list`) с курсорной/offset-пагинацией, а фактические комиссии, логистика, эквайринг и возвраты — из финансовых транзакций (`/v3/finance/transaction/list`).
   - **Wildberries API:** финансовым источником истины выступает детализация отчёта реализации (`/api/v1/supplier/reportDetailByPeriod`), которая инкрементально вычитывается по курсору `rrd_id`, отдавая продажи, возвраты, логистику, штрафы и хранение; оперативные заказы/остатки подтягиваются из Marketplace/Statistics API.
2. **Rate limits и гибрид Webhook + Polling:**
   - Каждый адаптер ограничен собственным token bucket под лимиты конкретных эндпоинтов и использует экспоненциальный backoff с обработкой `429 Retry-After`.
   - Push-уведомления (вебхуки, где поддерживаются, например Ozon) запускают точечное внеочередное обновление, а гарантией полноты служит регулярный polling: каждые 15 минут по скользящему окну 48 часов + ночной полный проход за 14–30 дней, так как начисления МП финализируются с задержкой.

### Обработка обновлений задним числом (*Deterministic FIFO Replay*)

При получении изменённого события по уже известному `(source, external_event_id)` (например, статус заказа сменился на `returned`, WB скорректировал логистику или пользователь внёс забытую закупку прошлой датой) запускается **Deterministic FIFO Replay**:

```mermaid
sequenceDiagram
    participant MP as Ozon and WB API
    participant Sync as Adapter and Sync Queue
    participant Store as Idempotency Store
    participant Core as FIFO Engine
    participant Marts as Ledger and Marts

    MP->>Sync: События заказа, возврата или отчёта с курсором
    Sync->>Store: Поиск по source и external_event_id и сверка payload_hash

    alt Полный дубль события
        Store-->>Sync: payload_hash совпал -> duplicate_skipped
    else Новое событие
        Store->>Core: Блокировка по product_id и запись продажи или лота
        Core->>Core: Хронологическая аллокация FIFO в fifo_allocations
        Core->>Marts: Запись проводок в ledger_entries и обновление витрин
    else Ретро-изменение данных или ввод задним числом
        Store->>Core: payload_hash изменился -> статус retro_recalculated
        Core->>Core: Атомарная транзакция с блокировкой по product_id
        Core->>Core: Сброс fifo_allocations и восстановление remaining_qty
        Core->>Core: Детерминированный replay всех лотов и продаж по дате и id
        Core->>Marts: Перерасчёт COGS или проводка adjustment в открытом периоде
    end
```

- **Изоляция конкурентного доступа:** пересчёт выполняется атомарно в рамках одного `product_id` (`BEGIN IMMEDIATE` в SQLite прототипа / `SELECT ... FOR UPDATE` на строке `products` в PostgreSQL), исключая гонки при параллельной обработке событий разных площадок.
- **Прототип vs Production для `ledger_entries`:** в локальном прототипе (`_rebuild_ledger_for_product` в [fifo_engine.py](../app/fifo_engine.py)) при ретро-пересчёте обновляется актуальная проекция проводок `purchase`, `revenue`, `cogs`, `expense` по товару, что делает прототип прозрачным при вводе документов задним числом. В production-контуре `ledger_entries` работает в режиме **append-only**: закрытые периоды блокируются (`period_lock`), история не переписывается, а любая ретро-разница отражается корректирующей проводкой `adjustment` со ссылкой на вызвавший её `sync_event`.

---

## 5. Подключение новых модулей без переработки ядра

Ядро хранит первичный факт, трассировку партий и нормализованные финансовые операции, поэтому будущие направления подключаются поверх него без ломки базовых таблиц:

1. **Закупки и прогноз остатков (ROP):** читает текущие `inventory_lots.remaining_qty` и темп продаж из `sales` за 7/14/30 дней, рассчитывая `days_of_supply` и точку дозаказа `ROP = плечо_поставки * дневные_продажи + страховой_запас`.
2. **Возвраты, брак и претензионная работа с МП:** опирается на `sales.status` (`returned`/`cancelled`), расходы обратной логистики в `marketplace_expenses` и корректирующие проводки `adjustment` в `ledger_entries` (списание брака или компенсация МП).
3. **Платёжный календарь (Cash Flow vs P&L):** дополняет `ledger_entries` датой фактического расчёта/выплаты от МП (`settlement_date`) и графиками оплат поставщикам, разделяя начисленную прибыль и движение денег на расчётном счёте.
4. **Автоматизация и Telegram-алерты:** подписывается на события пересчёта (Outbox) и сигнализирует при падении маржинальности SKU, аномальном росте логистики/хранения, приближении `out-of-stock` или нарушении инварианта `stock_balance_invariant`.
5. **ИИ-ассистенты и аналитические агенты:** получают доступ строго к **read-only витринам** и типизированному **Tool API** (`get_sku_pnl`, `explain_fifo_cogs`, `get_stock_runway`). Ассистент не может выполнять сырые мутации БД и не считает суммы в тексте «на глаз» — все цифры возвращаются SQL-ядром с трассировкой до партий и заказов.

---

## 6. Обоснование выбора стека: прототип vs production

| Слой системы | Стек прототипа (Задание №2) | Стек production | Обоснование решения и путь миграции |
|---|---|---|---|
| **База данных** | SQLite (`WAL`, `BEGIN IMMEDIATE`, `PRAGMA foreign_keys = ON`, `CHECK`) | PostgreSQL 16+ (`NUMERIC(14, 2)`) | В прототипе ноль внешнего инфра-порога (один файл БД, запуск за секунду), при этом полностью работают CTE, внешние ключи, сериализация записи и строгие инварианты. В проде PostgreSQL даёт точную десятичную арифметику на уровне СУБД, строчную блокировку `FOR UPDATE`, партиционирование фактов по датам и `JSONB`. |
| **Backend и домен** | Python stdlib (`http.server`, `sqlite3`, `decimal`) | FastAPI + `asyncpg` / SQLAlchemy + Celery/Dramatiq + Redis | Прототип стартует без `pip install` и Docker, а вся логика FIFO и точность `Decimal` (`ROUND_HALF_UP`) переносится в FastAPI и фоновые воркеры практически 1-в-1. |
| **Frontend** | Нативный ES6 + HTML/CSS + SVG | Next.js / React + TypeScript | В прототипе чистый интерфейс без тяжёлой сборки и бандлеров, с полным контролем над таблицами, фильтрами и графиками. В проде Next.js добавит ролевую модель (собственник / финансист / менеджер) и сложные отчёты. |
| **Синхронизация** | Локальный пересчёт + симуляция/фикстуры API | Redis + воркеры синка + Scheduler + DLQ | Позволяет демонстрировать и тестировать идемпотентность и ретро-пересчёт локально, а в проде масштабируется на десятки кабинетов Ozon/WB. |
