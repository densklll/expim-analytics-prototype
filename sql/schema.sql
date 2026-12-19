-- Схема базы данных SQLite для прототипа управленческой аналитики ООО «Экспим-Консалт»
-- Поддерживает: партионный учёт закупок (FIFO), мультиканальные продажи (Ozon/WB),
-- расходы маркетплейсов, журнал финансовых операций и идемпотентный лог синхронизации.

PRAGMA foreign_keys = ON;

-- 1. Номенклатура (единый мастер-справочник товаров)
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'Общая',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 2. Листинги / карточки товаров на маркетплейсах (разные внешние ID для одного SKU)
CREATE TABLE IF NOT EXISTS marketplace_listings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    marketplace TEXT NOT NULL CHECK (marketplace IN ('OZON', 'WB')),
    external_product_id TEXT NOT NULL,
    external_offer_id TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    UNIQUE (marketplace, external_product_id)
);

-- 3. Партии закупок / складские поступления (источник слоёв для FIFO)
CREATE TABLE IF NOT EXISTS inventory_lots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE RESTRICT,
    lot_date TEXT NOT NULL,
    unit_cost REAL NOT NULL CHECK (unit_cost >= 0),
    initial_qty INTEGER NOT NULL CHECK (initial_qty > 0),
    remaining_qty INTEGER NOT NULL CHECK (remaining_qty >= 0 AND remaining_qty <= initial_qty),
    supplier_name TEXT NOT NULL DEFAULT '',
    document_ref TEXT NOT NULL DEFAULT '',
    external_id TEXT UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 4. Продажи на маркетплейсах
CREATE TABLE IF NOT EXISTS sales (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE RESTRICT,
    listing_id INTEGER REFERENCES marketplace_listings(id) ON DELETE SET NULL,
    marketplace TEXT NOT NULL CHECK (marketplace IN ('OZON', 'WB')),
    sale_date TEXT NOT NULL,
    qty INTEGER NOT NULL CHECK (qty > 0),
    unit_price REAL NOT NULL CHECK (unit_price >= 0),
    revenue_total REAL NOT NULL CHECK (revenue_total >= 0),
    cogs_total REAL NOT NULL DEFAULT 0 CHECK (cogs_total >= 0),
    status TEXT NOT NULL DEFAULT 'completed' CHECK (status IN ('completed', 'returned', 'cancelled')),
    external_order_id TEXT UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 5. Детализация списания себестоимости по методу FIFO (связь Продажа <-> Партия)
CREATE TABLE IF NOT EXISTS fifo_allocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_id INTEGER NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
    lot_id INTEGER NOT NULL REFERENCES inventory_lots(id) ON DELETE RESTRICT,
    qty INTEGER NOT NULL CHECK (qty > 0),
    unit_cost REAL NOT NULL CHECK (unit_cost >= 0),
    total_cost REAL NOT NULL CHECK (total_cost >= 0),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 6. Операционные расходы маркетплейсов
CREATE TABLE IF NOT EXISTS marketplace_expenses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_id INTEGER REFERENCES sales(id) ON DELETE CASCADE,
    product_id INTEGER REFERENCES products(id) ON DELETE SET NULL,
    marketplace TEXT NOT NULL CHECK (marketplace IN ('OZON', 'WB')),
    expense_date TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN ('commission', 'logistics', 'advertising', 'storage', 'penalty', 'other')),
    amount REAL NOT NULL CHECK (amount >= 0),
    external_id TEXT UNIQUE,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 7. Единый финансовый журнал проводок (управленческая главная книга)
CREATE TABLE IF NOT EXISTS ledger_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_date TEXT NOT NULL,
    entry_type TEXT NOT NULL CHECK (entry_type IN ('purchase', 'revenue', 'cogs', 'expense', 'adjustment')),
    reference_table TEXT NOT NULL,
    reference_id INTEGER NOT NULL,
    product_id INTEGER REFERENCES products(id) ON DELETE SET NULL,
    marketplace TEXT CHECK (marketplace IS NULL OR marketplace IN ('OZON', 'WB')),
    amount REAL NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 8. Журнал синхронизации и идемпотентности входящих событий API
CREATE TABLE IF NOT EXISTS sync_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL CHECK (source IN ('OZON', 'WB', 'MANUAL', 'SEED')),
    external_event_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('applied', 'duplicate_skipped', 'retro_recalculated', 'rejected')),
    details TEXT NOT NULL DEFAULT '',
    processed_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (source, external_event_id)
);

-- Индексы для аналитики, FIFO-пересчёта и фильтрации по периодам/площадкам
CREATE INDEX IF NOT EXISTS idx_listings_product ON marketplace_listings(product_id);
CREATE INDEX IF NOT EXISTS idx_lots_product_date ON inventory_lots(product_id, lot_date, id);
CREATE INDEX IF NOT EXISTS idx_sales_product_date ON sales(product_id, sale_date, id);
CREATE INDEX IF NOT EXISTS idx_sales_date_mkt ON sales(sale_date, marketplace, status);
CREATE INDEX IF NOT EXISTS idx_fifo_sale ON fifo_allocations(sale_id);
CREATE INDEX IF NOT EXISTS idx_fifo_lot ON fifo_allocations(lot_id);
CREATE INDEX IF NOT EXISTS idx_expenses_sale ON marketplace_expenses(sale_id);
CREATE INDEX IF NOT EXISTS idx_expenses_date_mkt_prod ON marketplace_expenses(expense_date, marketplace, product_id);
CREATE INDEX IF NOT EXISTS idx_ledger_date_type ON ledger_entries(entry_date, entry_type);
CREATE INDEX IF NOT EXISTS idx_sync_processed ON sync_events(processed_at);
