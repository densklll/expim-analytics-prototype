"""Модуль работы с SQLite, Decimal-округлением, загрузкой SQL и контрольным seed по ТЗ."""

from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Iterator
import uuid

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SQL_DIR = PROJECT_ROOT / "sql"
SCHEMA_PATH = SQL_DIR / "schema.sql"
REPORTING_QUERIES_PATH = SQL_DIR / "reporting_queries.sql"
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "expim.db"

MONEY_QUANT = Decimal("0.01")
_QUERY_HEADER_RE = re.compile(r"^--\s*name:\s*([A-Za-z0-9_]+)\s*$")


def to_decimal(value: Any, *, field: str = "amount") -> Decimal:
    """Преобразовать входное значение в точный Decimal."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"Поле '{field}' должно быть числом")
    if isinstance(value, Decimal):
        dec = value
    else:
        try:
            dec = Decimal(str(value).strip())
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"Некорректное числовое значение в поле '{field}': {value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"Поле '{field}' должно быть конечным числом")
    return dec


def round_money(value: Any) -> Decimal:
    """Округлить сумму до 2 знаков после запятой — коммерческое округление (`ROUND_HALF_UP`)."""
    dec = value if isinstance(value, Decimal) else to_decimal(value)
    return dec.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def money_float(value: Any) -> float:
    """Округлить сумму до 2 знаков через Decimal и вернуть float для SQLite/JSON."""
    return float(round_money(value))


def round_pct(numerator: Any, denominator: Any) -> float:
    """Вычислить процент (0..100) с округлением до 2 знаков ROUND_HALF_UP."""
    num = numerator if isinstance(numerator, Decimal) else to_decimal(numerator)
    den = denominator if isinstance(denominator, Decimal) else to_decimal(denominator)
    if den == 0:
        return 0.0
    return float(((num * Decimal("100")) / den).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP))


def get_db_path(db_path: str | Path | None = None) -> Path | str:
    """Определить путь к SQLite БД (аргумент -> EXPIM_DB_PATH -> data/expim.db)."""
    if db_path is not None:
        raw = str(db_path)
        return raw if raw == ":memory:" else Path(raw)
    env_path = os.environ.get("EXPIM_DB_PATH")
    if env_path:
        return env_path if env_path == ":memory:" else Path(env_path)
    return DEFAULT_DB_PATH


def get_connection(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Создать настроенное подключение SQLite с PRAGMA foreign_keys = ON."""
    resolved = get_db_path(db_path)
    if resolved != ":memory:":
        Path(resolved).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(resolved), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    if resolved != ":memory:":
        conn.execute("PRAGMA busy_timeout = 10000;")
        mode_row = conn.execute("PRAGMA journal_mode;").fetchone()
        if mode_row is None or str(mode_row[0]).lower() != "wal":
            conn.execute("PRAGMA journal_mode = WAL;")
    return conn


@contextmanager
def atomic(conn: sqlite3.Connection) -> Iterator[None]:
    """Гарантировать атомарную транзакцию (BEGIN IMMEDIATE/COMMIT/ROLLBACK или вложенный SAVEPOINT)."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            conn.rollback()
            raise
        else:
            conn.commit()
    else:
        sp_name = f"sp_{uuid.uuid4().hex[:12]}"
        conn.execute(f"SAVEPOINT {sp_name}")
        try:
            yield
        except Exception:
            conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            raise
        else:
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")


def init_db(conn: sqlite3.Connection) -> None:
    """Создать все таблицы, ограничения и индексы из sql/schema.sql."""
    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    conn.executescript(schema_sql)
    conn.execute("PRAGMA foreign_keys = ON;")


def is_db_empty(conn: sqlite3.Connection) -> bool:
    """Проверить, отсутствуют ли таблицы или данные в таблице products."""
    table_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'products'"
    ).fetchone()
    if table_exists is None:
        return True
    count = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    return int(count) == 0


def ensure_initialized(conn: sqlite3.Connection) -> bool:
    """Инициализировать схему и засеять данные ТЗ, если БД пуста.

    Возвращает True, если был выполнен первичный seed.
    """
    init_db(conn)
    if is_db_empty(conn):
        reset_to_tz_seed(conn)
        return True
    return False


def load_reporting_queries(path: Path = REPORTING_QUERIES_PATH) -> dict[str, str]:
    """Загрузить именованные SQL-блоки `-- name: <query_name>` из файла отчётности."""
    text = path.read_text(encoding="utf-8")
    queries: dict[str, str] = {}
    current_name: str | None = None
    buffer: list[str] = []

    def _flush() -> None:
        if current_name is not None:
            sql_text = "\n".join(buffer).strip()
            if sql_text.endswith(";"):
                sql_text = sql_text[:-1].rstrip()
            queries[current_name] = sql_text

    for line in text.splitlines():
        match = _QUERY_HEADER_RE.match(line)
        if match:
            _flush()
            current_name = match.group(1)
            buffer = []
        elif current_name is not None:
            buffer.append(line)

    _flush()
    return queries


def get_reporting_query(name: str, path: Path = REPORTING_QUERIES_PATH) -> str:
    """Получить исходный SQL-запрос по имени из sql/reporting_queries.sql."""
    queries = load_reporting_queries(path)
    if name not in queries:
        raise KeyError(f"SQL-запрос {name!r} не найден в {path}")
    return queries[name]


def run_reporting_query(
    conn: sqlite3.Connection,
    name: str,
    params: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Выполнить именованный SQL-запрос отчётности и вернуть список словарей."""
    sql = get_reporting_query(name)
    rows = conn.execute(sql, params or {}).fetchall()
    return [dict(row) for row in rows]


def reset_to_tz_seed(conn: sqlite3.Connection) -> dict[str, Any]:
    """Очистить все таблицы, сбросить sequence и засеять контрольные данные из ТЗ.

    Контрольные даты: 2026-12-01 .. 2026-12-07.
    """
    from app.fifo_engine import recalculate_fifo

    init_db(conn)
    with atomic(conn):
        for table in (
            "ledger_entries",
            "fifo_allocations",
            "marketplace_expenses",
            "sales",
            "inventory_lots",
            "marketplace_listings",
            "sync_events",
            "products",
        ):
            conn.execute(f"DELETE FROM {table}")

        has_seq = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_sequence'"
        ).fetchone()
        if has_seq is not None:
            conn.execute("DELETE FROM sqlite_sequence")

        # 1. Номенклатура (2 контрольных товара из ТЗ)
        conn.executemany(
            "INSERT INTO products (id, sku, name, category) VALUES (?, ?, ?, ?)",
            [
                (1, "SKU-A", "Товар А", "Основной ассортимент"),
                (2, "SKU-B", "Товар Б", "Основной ассортимент"),
            ],
        )

        # 2. Листинги маркетплейсов (демонстрация разных внешних ID на Ozon и WB)
        conn.executemany(
            """
            INSERT INTO marketplace_listings
                (id, product_id, marketplace, external_product_id, external_offer_id, is_active)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (1, 1, "OZON", "OZN-1001", "SKU-A-OZN", 1),
                (2, 1, "WB", "WB-2001", "SKU-A-WB", 1),
                (3, 2, "OZON", "OZN-1002", "SKU-B-OZN", 1),
                (4, 2, "WB", "WB-2002", "SKU-B-WB", 1),
            ],
        )

        # 3. Закупки (поступления товаров)
        conn.executemany(
            """
            INSERT INTO inventory_lots
                (id, product_id, lot_date, unit_cost, initial_qty, remaining_qty, supplier_name, document_ref, external_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (1, 1, "2026-12-01", 800.0, 1, 1, "Поставщик №1", "ПН-2026-001", "SEED-LOT-01"),
                (2, 1, "2026-12-03", 1000.0, 3, 3, "Поставщик №1", "ПН-2026-002", "SEED-LOT-02"),
                (3, 2, "2026-12-04", 600.0, 5, 5, "Поставщик №2", "ПН-2026-003", "SEED-LOT-03"),
            ],
        )

        # 4. Продажи
        conn.executemany(
            """
            INSERT INTO sales
                (id, product_id, listing_id, marketplace, sale_date, qty, unit_price, revenue_total, cogs_total, status, external_order_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (1, 1, 1, "OZON", "2026-12-05", 2, 1500.0, 3000.0, 0.0, "completed", "SEED-ORD-01"),
                (2, 1, 2, "WB", "2026-12-06", 1, 1500.0, 1500.0, 0.0, "completed", "SEED-ORD-02"),
                (3, 2, 3, "OZON", "2026-12-07", 2, 1200.0, 2400.0, 0.0, "completed", "SEED-ORD-03"),
            ],
        )

        # 5. Расходы маркетплейсов по продажам
        conn.executemany(
            """
            INSERT INTO marketplace_expenses
                (sale_id, product_id, marketplace, expense_date, category, amount, external_id, note)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (1, 1, "OZON", "2026-12-05", "commission", 300.0, "SEED-EXP-01-COMM", "Комиссия Ozon"),
                (1, 1, "OZON", "2026-12-05", "logistics", 100.0, "SEED-EXP-01-LOG", "Логистика Ozon"),
                (1, 1, "OZON", "2026-12-05", "advertising", 150.0, "SEED-EXP-01-ADV", "Реклама Ozon"),
                (2, 1, "WB", "2026-12-06", "commission", 150.0, "SEED-EXP-02-COMM", "Комиссия WB"),
                (2, 1, "WB", "2026-12-06", "logistics", 50.0, "SEED-EXP-02-LOG", "Логистика WB"),
                (2, 1, "WB", "2026-12-06", "advertising", 100.0, "SEED-EXP-02-ADV", "Реклама WB"),
                (3, 2, "OZON", "2026-12-07", "commission", 240.0, "SEED-EXP-03-COMM", "Комиссия Ozon"),
                (3, 2, "OZON", "2026-12-07", "logistics", 120.0, "SEED-EXP-03-LOG", "Логистика Ozon"),
                (3, 2, "OZON", "2026-12-07", "advertising", 80.0, "SEED-EXP-03-ADV", "Реклама Ozon"),
            ],
        )

        # 6. Запись о seed в sync_events
        seed_hash = hashlib.sha256(b"TZ-SEED-2026-12").hexdigest()
        conn.execute(
            """
            INSERT INTO sync_events (source, external_event_id, event_type, payload_hash, status, details)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                "SEED",
                "TZ-SEED-2026-12",
                "seed_reset",
                seed_hash,
                "applied",
                "Контрольные данные ТЗ (закупки 01.12–04.12, продажи 05.12–07.12)",
            ),
        )

        recalc_result = recalculate_fifo(conn)
    return recalc_result
