"""Ядро хронологического расчёта и пересчёта себестоимости методом FIFO."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import re
import sqlite3
from typing import Any

from app.db import (
    atomic,
    money_float,
    round_money,
    round_pct,
    to_decimal,
)

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_INT_STR_RE = re.compile(r"^[+-]?[0-9]+$")
_VALID_MARKETPLACES = ("OZON", "WB")
_VALID_SALE_STATUSES = ("completed", "returned", "cancelled")
_EXPENSE_CATEGORIES = ("commission", "logistics", "advertising", "storage", "penalty", "other")
_CATEGORY_LABELS_RU = {
    "commission": "Комиссия",
    "logistics": "Логистика",
    "advertising": "Реклама",
    "storage": "Хранение",
    "penalty": "Штраф",
    "other": "Прочие расходы",
}


class ValidationError(ValueError):
    """Ошибка валидации входных данных домена."""


class InsufficientStockError(Exception):
    """Исключение при нехватке доступного на дату продажи остатка FIFO."""

    def __init__(
        self,
        *,
        product_id: int,
        product_name: str,
        date: str,
        requested_qty: int,
        available_qty: int,
        deficit_qty: int,
        message: str | None = None,
    ) -> None:
        self.product_id = product_id
        self.product_name = product_name
        self.date = date
        self.requested_qty = requested_qty
        self.available_qty = available_qty
        self.deficit_qty = deficit_qty
        if message is None:
            message = (
                f"Недостаточно остатка для товара «{product_name}» на дату {date}: "
                f"запрошено {requested_qty} шт., доступно {available_qty} шт. "
                f"(дефицит {deficit_qty} шт.)."
            )
        super().__init__(message)

    def to_dict(self) -> dict[str, Any]:
        """Представить детали ошибки для JSON-ответа API."""
        return {
            "product_id": self.product_id,
            "product_name": self.product_name,
            "date": self.date,
            "requested_qty": self.requested_qty,
            "available_qty": self.available_qty,
            "deficit_qty": self.deficit_qty,
            "message": str(self),
        }


def parse_iso_date(value: Any, *, field: str = "date") -> str:
    """Проверить и нормализовать дату в строгом формате YYYY-MM-DD."""
    if not isinstance(value, str):
        raise ValidationError(f"Поле '{field}' должно быть строкой в формате YYYY-MM-DD")
    cleaned = value.strip()
    if not _ISO_DATE_RE.match(cleaned):
        raise ValidationError(f"Поле '{field}' должно быть в формате YYYY-MM-DD (получено: {value!r})")
    try:
        date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValidationError(f"Некорректная календарная дата в поле '{field}': {value!r}") from exc
    return cleaned


def _parse_positive_int(value: Any, *, field: str) -> int:
    if isinstance(value, bool) or value is None:
        raise ValidationError(f"Поле '{field}' должно быть целым положительным числом")
    if isinstance(value, int):
        qty = value
    elif isinstance(value, str):
        cleaned = value.strip()
        if not _INT_STR_RE.fullmatch(cleaned):
            raise ValidationError(
                f"Поле '{field}' должно быть целым положительным числом (получено: {value!r})"
            )
        try:
            qty = int(cleaned)
        except ValueError as exc:
            raise ValidationError(
                f"Поле '{field}' должно быть целым положительным числом (получено: {value!r})"
            ) from exc
    else:
        raise ValidationError(f"Поле '{field}' должно быть целым положительным числом (получено: {value!r})")
    if qty <= 0:
        raise ValidationError(f"Поле '{field}' должно быть больше нуля (получено: {qty})")
    return qty


def _parse_non_negative_money(value: Any, *, field: str) -> Decimal:
    if value is None or (isinstance(value, str) and value.strip() == ""):
        raise ValidationError(f"Поле '{field}' обязательно для заполнения")
    try:
        dec = to_decimal(value, field=field)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    if dec < Decimal("0"):
        raise ValidationError(f"Поле '{field}' не может быть отрицательным (получено: {dec})")
    return round_money(dec)


def _parse_optional_money(value: Any, *, field: str) -> Decimal:
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return Decimal("0.00")
    return _parse_non_negative_money(value, field=field)


def normalize_marketplace(value: Any) -> str:
    """Нормализовать код маркетплейса ('OZON' или 'WB')."""
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("Поле 'marketplace' обязательно ('OZON' или 'WB')")
    normalized = value.strip().upper()
    if normalized == "WILDBERRIES":
        normalized = "WB"
    if normalized not in _VALID_MARKETPLACES:
        raise ValidationError(f"Недопустимый маркетплейс {value!r}; ожидается 'OZON' или 'WB'")
    return normalized


def _normalize_optional_id(value: Any) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    return cleaned or None


def _rebuild_ledger_for_product(conn: sqlite3.Connection, product_id: int, product_name: str) -> None:
    """Пересобрать проводки журнала (purchase, revenue, cogs, expense) для товара."""
    conn.execute(
        """
        DELETE FROM ledger_entries
        WHERE entry_type IN ('purchase', 'revenue', 'cogs', 'expense')
          AND (
              product_id = ?
              OR (
                  reference_table = 'marketplace_expenses'
                  AND reference_id IN (
                      SELECT e.id
                      FROM marketplace_expenses e
                      LEFT JOIN sales s ON s.id = e.sale_id
                      WHERE COALESCE(e.product_id, s.product_id) = ?
                  )
              )
          )
        """,
        (product_id, product_id),
    )

    entries: list[tuple[str, str, str, int, int, str | None, float, str]] = []

    lots = conn.execute(
        """
        SELECT id, lot_date, unit_cost, initial_qty, document_ref
        FROM inventory_lots
        WHERE product_id = ?
        ORDER BY lot_date ASC, id ASC
        """,
        (product_id,),
    ).fetchall()
    for lot in lots:
        total = money_float(Decimal(lot["initial_qty"]) * to_decimal(lot["unit_cost"]))
        doc_suffix = f" ({lot['document_ref']})" if lot["document_ref"] else ""
        entries.append(
            (
                lot["lot_date"],
                "purchase",
                "inventory_lots",
                lot["id"],
                product_id,
                None,
                total,
                f"Закупка {product_name}: {lot['initial_qty']} шт × {money_float(lot['unit_cost']):.2f} ₽{doc_suffix}",
            )
        )

    sales = conn.execute(
        """
        SELECT id, sale_date, marketplace, qty, unit_price, revenue_total, cogs_total
        FROM sales
        WHERE product_id = ? AND status = 'completed'
        ORDER BY sale_date ASC, id ASC
        """,
        (product_id,),
    ).fetchall()
    for sale in sales:
        entries.append(
            (
                sale["sale_date"],
                "revenue",
                "sales",
                sale["id"],
                product_id,
                sale["marketplace"],
                money_float(sale["revenue_total"]),
                f"Выручка ({sale['marketplace']}) {product_name}: {sale['qty']} шт × {money_float(sale['unit_price']):.2f} ₽",
            )
        )
        entries.append(
            (
                sale["sale_date"],
                "cogs",
                "sales",
                sale["id"],
                product_id,
                sale["marketplace"],
                money_float(sale["cogs_total"]),
                f"Себестоимость FIFO ({sale['marketplace']}) {product_name}",
            )
        )

    expenses = conn.execute(
        """
        SELECT e.id, e.expense_date, e.marketplace, e.category, e.amount, e.note
        FROM marketplace_expenses e
        LEFT JOIN sales s ON s.id = e.sale_id
        WHERE COALESCE(e.product_id, s.product_id) = ?
          AND (e.sale_id IS NULL OR s.status != 'cancelled')
        ORDER BY e.expense_date ASC, e.id ASC
        """,
        (product_id,),
    ).fetchall()
    for exp in expenses:
        label = _CATEGORY_LABELS_RU.get(exp["category"], exp["category"])
        note_suffix = f" — {exp['note']}" if exp["note"] else ""
        entries.append(
            (
                exp["expense_date"],
                "expense",
                "marketplace_expenses",
                exp["id"],
                product_id,
                exp["marketplace"],
                money_float(exp["amount"]),
                f"{label} ({exp['marketplace']}) {product_name}{note_suffix}",
            )
        )

    if entries:
        conn.executemany(
            """
            INSERT INTO ledger_entries
                (entry_date, entry_type, reference_table, reference_id, product_id, marketplace, amount, description)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            entries,
        )


def _rebuild_unallocated_expenses_ledger(conn: sqlite3.Connection) -> None:
    """Пересобрать проводки журнала по общекабинетным расходам (без привязки к товару и продаже)."""
    conn.execute(
        """
        DELETE FROM ledger_entries
        WHERE entry_type = 'expense'
          AND reference_table = 'marketplace_expenses'
          AND product_id IS NULL
        """
    )

    unallocated = conn.execute(
        """
        SELECT id, expense_date, marketplace, category, amount, note
        FROM marketplace_expenses
        WHERE sale_id IS NULL AND product_id IS NULL
        ORDER BY expense_date ASC, id ASC
        """
    ).fetchall()

    entries: list[tuple[str, str, str, int, None, str, float, str]] = []
    for exp in unallocated:
        label = _CATEGORY_LABELS_RU.get(exp["category"], exp["category"])
        note_suffix = f" — {exp['note']}" if exp["note"] else ""
        entries.append(
            (
                str(exp["expense_date"]),
                "expense",
                "marketplace_expenses",
                int(exp["id"]),
                None,
                str(exp["marketplace"]),
                money_float(exp["amount"]),
                f"{label} ({exp['marketplace']}) Общекабинетный расход{note_suffix}",
            )
        )

    if entries:
        conn.executemany(
            """
            INSERT INTO ledger_entries
                (entry_date, entry_type, reference_table, reference_id, product_id, marketplace, amount, description)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            entries,
        )


def recalculate_fifo(conn: sqlite3.Connection, product_id: int | None = None) -> dict[str, Any]:
    """Детерминированно пересчитать FIFO-аллокации, остатки партий и журнал проводок.

    Алгоритм:
    1. Берёт партии товара в порядке `lot_date ASC, id ASC`.
    2. Берёт завершённые продажи (`status = 'completed'`) в порядке `sale_date ASC, id ASC`.
    3. На дату каждой продажи `sale_date` учитывает только партии с `lot_date <= sale_date`.
    4. Если суммарного доступного остатка на эту дату меньше `sale.qty`, выбрасывает
       `InsufficientStockError` (внутри транзакции изменения откатываются).
    5. Пересобирает `fifo_allocations`, обновляет `sales.cogs_total`,
       `inventory_lots.remaining_qty` и консистентные проводки `ledger_entries`.
    """
    with atomic(conn):
        if product_id is not None:
            products = conn.execute(
                "SELECT id, name FROM products WHERE id = ?",
                (product_id,),
            ).fetchall()
            if not products:
                raise ValidationError(f"Товар с id={product_id} не найден")
        else:
            products = conn.execute("SELECT id, name FROM products ORDER BY id ASC").fetchall()

        total_allocations = 0
        recalculated_products: list[int] = []

        for prod in products:
            pid = int(prod["id"])
            pname = str(prod["name"])

            lot_rows = conn.execute(
                """
                SELECT id, lot_date, unit_cost, initial_qty
                FROM inventory_lots
                WHERE product_id = ?
                ORDER BY lot_date ASC, id ASC
                """,
                (pid,),
            ).fetchall()

            lots = [
                {
                    "id": int(r["id"]),
                    "lot_date": str(r["lot_date"]),
                    "unit_cost": to_decimal(r["unit_cost"]),
                    "initial_qty": int(r["initial_qty"]),
                    "remaining_qty": int(r["initial_qty"]),
                }
                for r in lot_rows
            ]

            sale_rows = conn.execute(
                """
                SELECT id, sale_date, qty, status
                FROM sales
                WHERE product_id = ?
                ORDER BY sale_date ASC, id ASC
                """,
                (pid,),
            ).fetchall()

            new_allocations: list[tuple[int, int, int, float, float]] = []
            sale_cogs_updates: list[tuple[float, int]] = []

            for sale in sale_rows:
                sid = int(sale["id"])
                if sale["status"] != "completed":
                    sale_cogs_updates.append((0.0, sid))
                    continue

                sale_date = str(sale["sale_date"])
                needed = int(sale["qty"])

                available_qty = sum(
                    lot["remaining_qty"]
                    for lot in lots
                    if lot["lot_date"] <= sale_date and lot["remaining_qty"] > 0
                )
                if available_qty < needed:
                    raise InsufficientStockError(
                        product_id=pid,
                        product_name=pname,
                        date=sale_date,
                        requested_qty=needed,
                        available_qty=available_qty,
                        deficit_qty=needed - available_qty,
                    )

                sale_cogs = Decimal("0.00")
                for lot in lots:
                    if needed == 0:
                        break
                    if lot["lot_date"] > sale_date or lot["remaining_qty"] <= 0:
                        continue

                    take = min(needed, lot["remaining_qty"])
                    lot["remaining_qty"] -= take
                    needed -= take

                    alloc_cost = round_money(Decimal(take) * lot["unit_cost"])
                    sale_cogs += alloc_cost
                    new_allocations.append(
                        (
                            sid,
                            lot["id"],
                            take,
                            money_float(lot["unit_cost"]),
                            money_float(alloc_cost),
                        )
                    )

                sale_cogs_updates.append((money_float(round_money(sale_cogs)), sid))

            conn.execute(
                "DELETE FROM fifo_allocations WHERE sale_id IN (SELECT id FROM sales WHERE product_id = ?)",
                (pid,),
            )

            if new_allocations:
                conn.executemany(
                    """
                    INSERT INTO fifo_allocations (sale_id, lot_id, qty, unit_cost, total_cost)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    new_allocations,
                )

            if sale_cogs_updates:
                conn.executemany(
                    "UPDATE sales SET cogs_total = ? WHERE id = ?",
                    sale_cogs_updates,
                )

            if lots:
                conn.executemany(
                    "UPDATE inventory_lots SET remaining_qty = ? WHERE id = ?",
                    [(lot["remaining_qty"], lot["id"]) for lot in lots],
                )

            _rebuild_ledger_for_product(conn, pid, pname)

            total_allocations += len(new_allocations)
            recalculated_products.append(pid)

        _rebuild_unallocated_expenses_ledger(conn)

        return {
            "recalculated_products": recalculated_products,
            "allocations_count": total_allocations,
        }


def _create_new_product(
    conn: sqlite3.Connection,
    *,
    name: str,
    sku: str | None = None,
    category: str = "Основной ассортимент",
) -> tuple[int, str, str]:
    clean_name = name.strip()
    if not clean_name:
        raise ValidationError("Название нового товара не может быть пустым")

    if sku is not None and not isinstance(sku, str):
        raise ValidationError("Поле 'sku' должно быть строкой")

    if sku is not None and sku.strip():
        clean_sku = sku.strip().upper()
        existing = conn.execute("SELECT id FROM products WHERE sku = ?", (clean_sku,)).fetchone()
        if existing is not None:
            raise ValidationError(f"Товар с артикулом SKU '{clean_sku}' уже существует")
    else:
        next_num = int(conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM products").fetchone()[0])
        clean_sku = f"SKU-{next_num:03d}"
        while conn.execute("SELECT 1 FROM products WHERE sku = ?", (clean_sku,)).fetchone() is not None:
            next_num += 1
            clean_sku = f"SKU-{next_num:03d}"

    cur = conn.execute(
        "INSERT INTO products (sku, name, category) VALUES (?, ?, ?)",
        (clean_sku, clean_name, category.strip() or "Основной ассортимент"),
    )
    pid = int(cur.lastrowid)

    # Автоматически создаём активные листинги на обоих маркетплейсах,
    # чтобы новый SKU был сразу готов к продажам на Ozon и WB.
    conn.executemany(
        """
        INSERT INTO marketplace_listings
            (product_id, marketplace, external_product_id, external_offer_id, is_active)
        VALUES (?, ?, ?, ?, 1)
        """,
        [
            (pid, "OZON", f"OZN-{1000 + pid}", f"{clean_sku}-OZN"),
            (pid, "WB", f"WB-{2000 + pid}", f"{clean_sku}-WB"),
        ],
    )
    return pid, clean_sku, clean_name


def add_receipt(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    """Добавить новое поступление товара (партию закупки) и пересчитать FIFO.

    Поддерживает либо существующий `product_id`, либо создание нового товара через
    `new_product_name` (опционально с `sku` и `category`).
    При ошибке откатывает транзакцию.
    """
    if not isinstance(payload, dict):
        raise ValidationError("Тело запроса должно быть JSON-объектом")

    lot_date = parse_iso_date(payload.get("lot_date") or payload.get("date"), field="lot_date")
    qty = _parse_positive_int(
        payload.get("qty") if payload.get("qty") is not None else payload.get("initial_qty"),
        field="qty",
    )
    unit_cost = _parse_non_negative_money(payload.get("unit_cost"), field="unit_cost")
    supplier_name = str(payload.get("supplier_name") or "").strip()
    document_ref = str(payload.get("document_ref") or "").strip()
    external_id = _normalize_optional_id(payload.get("external_id"))

    new_product_name = str(payload.get("new_product_name") or "").strip()
    raw_product_id = payload.get("product_id")
    is_new_marker = raw_product_id is None or str(raw_product_id).strip().lower() in (
        "",
        "new",
        "__new__",
        "none",
        "null",
    )

    with atomic(conn):
        created_product = False
        if new_product_name and is_new_marker:
            product_id, sku, product_name = _create_new_product(
                conn,
                name=new_product_name,
                sku=payload.get("sku"),
                category=str(payload.get("category") or "Основной ассортимент"),
            )
            created_product = True
        elif not is_new_marker:
            product_id = _parse_positive_int(raw_product_id, field="product_id")
            prod_row = conn.execute(
                "SELECT id, sku, name FROM products WHERE id = ?",
                (product_id,),
            ).fetchone()
            if prod_row is None:
                raise ValidationError(f"Товар с product_id={product_id} не найден")
            sku = str(prod_row["sku"])
            product_name = str(prod_row["name"])
        else:
            raise ValidationError("Укажите 'product_id' или 'new_product_name'")

        if external_id is not None:
            dup = conn.execute(
                "SELECT id FROM inventory_lots WHERE external_id = ?",
                (external_id,),
            ).fetchone()
            if dup is not None:
                raise ValidationError(f"Поступление с external_id={external_id!r} уже существует")

        # Определяем, введено ли поступление задним числом относительно уже имеющихся операций.
        retro_row = conn.execute(
            """
            SELECT (
                EXISTS(
                    SELECT 1 FROM sales
                    WHERE product_id = ? AND status = 'completed' AND sale_date > ?
                )
                OR EXISTS(
                    SELECT 1 FROM inventory_lots
                    WHERE product_id = ? AND lot_date > ?
                )
            ) AS is_retro
            """,
            (product_id, lot_date, product_id, lot_date),
        ).fetchone()
        retroactive = bool(retro_row["is_retro"]) if retro_row is not None else False

        before_cogs = {
            int(r["id"]): round_money(r["cogs_total"])
            for r in conn.execute(
                "SELECT id, cogs_total FROM sales WHERE product_id = ? AND status = 'completed'",
                (product_id,),
            ).fetchall()
        }

        cur = conn.execute(
            """
            INSERT INTO inventory_lots
                (product_id, lot_date, unit_cost, initial_qty, remaining_qty, supplier_name, document_ref, external_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                product_id,
                lot_date,
                money_float(unit_cost),
                qty,
                qty,
                supplier_name,
                document_ref,
                external_id,
            ),
        )
        lot_id = int(cur.lastrowid)

        recalculate_fifo(conn, product_id=product_id)

        after_cogs = {
            int(r["id"]): round_money(r["cogs_total"])
            for r in conn.execute(
                "SELECT id, cogs_total FROM sales WHERE product_id = ? AND status = 'completed'",
                (product_id,),
            ).fetchall()
        }
        affected_sales_count = sum(
            1 for sid, old_cogs in before_cogs.items() if after_cogs.get(sid) != old_cogs
        )
        retroactive = retroactive or affected_sales_count > 0

        updated_lot = conn.execute(
            "SELECT remaining_qty FROM inventory_lots WHERE id = ?",
            (lot_id,),
        ).fetchone()

        return {
            "lot_id": lot_id,
            "product_id": product_id,
            "sku": sku,
            "product_name": product_name,
            "created_product": created_product,
            "lot_date": lot_date,
            "qty": qty,
            "remaining_qty": int(updated_lot["remaining_qty"]),
            "unit_cost": money_float(unit_cost),
            "total_cost": money_float(Decimal(qty) * unit_cost),
            "supplier_name": supplier_name,
            "document_ref": document_ref,
            "external_id": external_id,
            "retroactive": retroactive,
            "affected_sales_count": affected_sales_count,
        }


def _extract_sale_expenses(payload: dict[str, Any]) -> list[tuple[str, Decimal, str]]:
    """Извлечь и провалидировать расходы к продаже из плоских полей или объекта `expenses`."""
    raw_expenses = payload.get("expenses")
    parsed: list[tuple[str, Decimal, str]] = []

    if isinstance(raw_expenses, list):
        for idx, item in enumerate(raw_expenses):
            if not isinstance(item, dict):
                raise ValidationError(f"Элемент expenses[{idx}] должен быть объектом")
            cat = str(item.get("category") or "").strip().lower()
            if cat not in _EXPENSE_CATEGORIES:
                raise ValidationError(f"Неизвестная категория расхода: {cat!r}")
            amount = _parse_optional_money(item.get("amount"), field=f"expenses[{idx}].amount")
            note = str(item.get("note") or _CATEGORY_LABELS_RU[cat]).strip()
            if amount > Decimal("0.00"):
                parsed.append((cat, amount, note))
        return parsed

    if isinstance(raw_expenses, dict):
        for cat in _EXPENSE_CATEGORIES:
            if cat in raw_expenses:
                amount = _parse_optional_money(raw_expenses.get(cat), field=f"expenses.{cat}")
                if amount > Decimal("0.00"):
                    parsed.append((cat, amount, _CATEGORY_LABELS_RU[cat]))
        for unknown_key in raw_expenses:
            if unknown_key not in _EXPENSE_CATEGORIES:
                raise ValidationError(f"Неизвестная категория расхода: {unknown_key!r}")
        return parsed

    if raw_expenses is not None:
        raise ValidationError("Поле 'expenses' должно быть объектом или массивом")

    for cat in _EXPENSE_CATEGORIES:
        if cat in payload:
            amount = _parse_optional_money(payload.get(cat), field=cat)
            if amount > Decimal("0.00"):
                parsed.append((cat, amount, _CATEGORY_LABELS_RU[cat]))
    return parsed


def add_sale(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    """Добавить продажу и связанные расходы с проверкой остатка FIFO на дату продажи.

    При нехватке остатка выбрасывает `InsufficientStockError` и полностью откатывает транзакцию.
    """
    if not isinstance(payload, dict):
        raise ValidationError("Тело запроса должно быть JSON-объектом")

    product_id = _parse_positive_int(payload.get("product_id"), field="product_id")
    marketplace = normalize_marketplace(payload.get("marketplace"))
    sale_date = parse_iso_date(payload.get("sale_date") or payload.get("date"), field="sale_date")
    qty = _parse_positive_int(payload.get("qty"), field="qty")
    unit_price = _parse_non_negative_money(payload.get("unit_price"), field="unit_price")
    status = str(payload.get("status") or "completed").strip().lower()
    if status not in _VALID_SALE_STATUSES:
        raise ValidationError(f"Недопустимый статус продажи: {status!r}")
    external_order_id = _normalize_optional_id(payload.get("external_order_id"))
    expense_items = _extract_sale_expenses(payload)

    with atomic(conn):
        prod_row = conn.execute(
            "SELECT id, sku, name FROM products WHERE id = ?",
            (product_id,),
        ).fetchone()
        if prod_row is None:
            raise ValidationError(f"Товар с product_id={product_id} не найден")

        if external_order_id is not None:
            dup = conn.execute(
                "SELECT id FROM sales WHERE external_order_id = ?",
                (external_order_id,),
            ).fetchone()
            if dup is not None:
                raise ValidationError(f"Продажа с external_order_id={external_order_id!r} уже существует")

        listing_row = conn.execute(
            """
            SELECT id FROM marketplace_listings
            WHERE product_id = ? AND marketplace = ? AND is_active = 1
            ORDER BY id ASC LIMIT 1
            """,
            (product_id, marketplace),
        ).fetchone()
        listing_id = int(listing_row["id"]) if listing_row is not None else None

        retro_row = conn.execute(
            """
            SELECT (
                EXISTS(SELECT 1 FROM sales WHERE product_id = ? AND status = 'completed' AND sale_date > ?)
                OR EXISTS(SELECT 1 FROM inventory_lots WHERE product_id = ? AND lot_date > ?)
            ) AS is_retro
            """,
            (product_id, sale_date, product_id, sale_date),
        ).fetchone()
        retroactive = bool(retro_row["is_retro"]) if retro_row is not None else False

        revenue_total = round_money(Decimal(qty) * unit_price)

        cur = conn.execute(
            """
            INSERT INTO sales
                (product_id, listing_id, marketplace, sale_date, qty, unit_price, revenue_total, cogs_total, status, external_order_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?)
            """,
            (
                product_id,
                listing_id,
                marketplace,
                sale_date,
                qty,
                money_float(unit_price),
                money_float(revenue_total),
                status,
                external_order_id,
            ),
        )
        sale_id = int(cur.lastrowid)

        for idx, (cat, amount, note) in enumerate(expense_items, start=1):
            exp_ext_id = f"{external_order_id}-EXP-{idx}" if external_order_id else None
            conn.execute(
                """
                INSERT INTO marketplace_expenses
                    (sale_id, product_id, marketplace, expense_date, category, amount, external_id, note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sale_id,
                    product_id,
                    marketplace,
                    sale_date,
                    cat,
                    money_float(amount),
                    exp_ext_id,
                    note,
                ),
            )

        try:
            recalculate_fifo(conn, product_id=product_id)
        except InsufficientStockError as exc:
            if exc.date > sale_date:
                raise InsufficientStockError(
                    product_id=exc.product_id,
                    product_name=exc.product_name,
                    date=exc.date,
                    requested_qty=exc.requested_qty,
                    available_qty=exc.available_qty,
                    deficit_qty=exc.deficit_qty,
                    message=(
                        f"Добавление продажи от {sale_date} создаёт дефицит для уже проведённой "
                        f"продажи от {exc.date} ({exc.product_name}): "
                        f"запрошено {exc.requested_qty} шт., доступно {exc.available_qty} шт. "
                        f"(дефицит {exc.deficit_qty} шт.)."
                    ),
                ) from exc
            raise

        sale_row = conn.execute("SELECT * FROM sales WHERE id = ?", (sale_id,)).fetchone()
        alloc_rows = conn.execute(
            """
            SELECT fa.id, fa.lot_id, il.lot_date, fa.qty, fa.unit_cost, fa.total_cost,
                   il.supplier_name, il.document_ref
            FROM fifo_allocations fa
            JOIN inventory_lots il ON il.id = fa.lot_id
            WHERE fa.sale_id = ?
            ORDER BY il.lot_date ASC, fa.lot_id ASC, fa.id ASC
            """,
            (sale_id,),
        ).fetchall()

        expenses_dec = sum((amt for _, amt, _ in expense_items), Decimal("0.00"))
        if status == "completed":
            effective_revenue = revenue_total
            cogs_dec = to_decimal(sale_row["cogs_total"])
            effective_expenses = expenses_dec
            gross_profit = round_money(effective_revenue - cogs_dec)
            net_profit = round_money(gross_profit - effective_expenses)
            margin_pct = round_pct(net_profit, effective_revenue)
            excluded_from_pnl = False
        elif status == "returned":
            effective_revenue = Decimal("0.00")
            cogs_dec = Decimal("0.00")
            effective_expenses = expenses_dec
            gross_profit = Decimal("0.00")
            net_profit = round_money(Decimal("0.00") - effective_expenses)
            margin_pct = 0.0
            excluded_from_pnl = True
        else:  # cancelled
            effective_revenue = Decimal("0.00")
            cogs_dec = Decimal("0.00")
            effective_expenses = Decimal("0.00")
            gross_profit = Decimal("0.00")
            net_profit = Decimal("0.00")
            margin_pct = 0.0
            excluded_from_pnl = True

        result: dict[str, Any] = {
            "id": sale_id,
            "product_id": product_id,
            "sku": str(prod_row["sku"]),
            "product_name": str(prod_row["name"]),
            "listing_id": listing_id,
            "marketplace": marketplace,
            "sale_date": sale_date,
            "qty": qty,
            "unit_price": money_float(unit_price),
            "revenue_total": money_float(effective_revenue),
            "cogs_total": money_float(cogs_dec),
            "gross_profit": money_float(gross_profit),
            "expenses_total": money_float(effective_expenses),
            "net_profit": money_float(net_profit),
            "margin_pct": margin_pct,
            "status": status,
            "excluded_from_pnl": excluded_from_pnl,
            "external_order_id": external_order_id,
            "retroactive": retroactive,
            "allocations": [dict(r) for r in alloc_rows],
            "expenses": [
                {"category": cat, "amount": money_float(amt), "note": note}
                for cat, amt, note in expense_items
            ],
        }
        if excluded_from_pnl:
            result["original_revenue_total"] = money_float(revenue_total)
        return result


def _max_available_qty_on_date(conn: sqlite3.Connection, product_id: int, sale_date: str) -> int:
    """Вычислить максимум штук товара, доступных к продаже на дату `sale_date` без нарушения FIFO.

    Равно `max(0, min_{t >= sale_date}(cum_lots(t) - cum_completed_sales(t)))`.
    """
    events_by_date: dict[str, int] = {}

    for row in conn.execute(
        "SELECT lot_date, initial_qty FROM inventory_lots WHERE product_id = ?",
        (product_id,),
    ).fetchall():
        dt = str(row["lot_date"])
        events_by_date[dt] = events_by_date.get(dt, 0) + int(row["initial_qty"])

    for row in conn.execute(
        "SELECT sale_date, qty FROM sales WHERE product_id = ? AND status = 'completed'",
        (product_id,),
    ).fetchall():
        dt = str(row["sale_date"])
        events_by_date[dt] = events_by_date.get(dt, 0) - int(row["qty"])

    all_dates = sorted(set(events_by_date.keys()) | {sale_date})
    running_balance = 0
    min_balance: int | None = None
    for dt in all_dates:
        running_balance += events_by_date.get(dt, 0)
        if dt >= sale_date:
            if min_balance is None or running_balance < min_balance:
                min_balance = running_balance

    return max(0, min_balance if min_balance is not None else 0)


def preview_sale(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    """Выполнить dry-run расчёт FIFO для продажи в SAVEPOINT с гарантированным ROLLBACK (0 мутаций БД)."""
    if not isinstance(payload, dict):
        raise ValidationError("Тело запроса должно быть JSON-объектом")

    product_id = _parse_positive_int(payload.get("product_id"), field="product_id")
    normalize_marketplace(payload.get("marketplace"))
    sale_date = parse_iso_date(payload.get("sale_date") or payload.get("date"), field="sale_date")
    qty = _parse_positive_int(payload.get("qty"), field="qty")
    unit_price = _parse_non_negative_money(payload.get("unit_price"), field="unit_price")
    status = str(payload.get("status") or "completed").strip().lower()
    if status not in _VALID_SALE_STATUSES:
        raise ValidationError(f"Недопустимый статус продажи: {status!r}")
    expense_items = _extract_sale_expenses(payload)

    revenue_total = round_money(Decimal(qty) * unit_price)
    expenses_dec = sum((amt for _, amt, _ in expense_items), Decimal("0.00"))

    started_outer_tx = not conn.in_transaction
    if started_outer_tx:
        conn.execute("BEGIN IMMEDIATE")

    try:
        prod_row = conn.execute(
            "SELECT id, sku, name FROM products WHERE id = ?",
            (product_id,),
        ).fetchone()
        if prod_row is None:
            raise ValidationError(f"Товар с product_id={product_id} не найден")

        max_avail = _max_available_qty_on_date(conn, product_id, sale_date)
        before_cogs = {
            int(r["id"]): round_money(r["cogs_total"])
            for r in conn.execute(
                "SELECT id, cogs_total FROM sales WHERE product_id = ? AND status = 'completed'",
                (product_id,),
            ).fetchall()
        }

        conn.execute("SAVEPOINT expim_sale_preview")
        try:
            try:
                sale_res = add_sale(conn, payload)
            except InsufficientStockError as exc:
                deficit_qty = max(1, qty - max_avail)
                return {
                    "can_sell": False,
                    "error": "insufficient_stock",
                    "available_qty": max_avail,
                    "requested_qty": qty,
                    "deficit_qty": deficit_qty,
                    "conflict_date": exc.date,
                    "is_retro_conflict": exc.date > sale_date,
                    "message": str(exc),
                    "revenue_total": money_float(revenue_total),
                    "expenses_total": money_float(expenses_dec),
                }

            after_cogs = {
                int(r["id"]): round_money(r["cogs_total"])
                for r in conn.execute(
                    "SELECT id, cogs_total FROM sales WHERE product_id = ? AND status = 'completed'",
                    (product_id,),
                ).fetchall()
            }
            affected_sales_count = sum(
                1 for sid, old_cogs in before_cogs.items() if after_cogs.get(sid) != old_cogs
            )
            retroactive = bool(sale_res["retroactive"] or affected_sales_count > 0)

            allocations = [
                {
                    "lot_id": int(a["lot_id"]),
                    "lot_date": str(a["lot_date"]),
                    "qty": int(a["qty"]),
                    "unit_cost": money_float(a["unit_cost"]),
                    "total_cost": money_float(a["total_cost"]),
                }
                for a in sale_res["allocations"]
            ]

            if retroactive and affected_sales_count > 0:
                message = (
                    f"Ретро-продажа пройдёт по FIFO: доступно {max_avail} шт., "
                    f"списание FIFO {sale_res['cogs_total']:.2f} ₽; "
                    f"пересчитается себестоимость у {affected_sales_count} существующих продаж."
                )
            elif retroactive:
                message = (
                    f"Ретро-продажа пройдёт по FIFO: доступно {max_avail} шт., "
                    f"списание FIFO {sale_res['cogs_total']:.2f} ₽."
                )
            else:
                message = (
                    f"Остатка достаточно: доступно {max_avail} шт., "
                    f"списание FIFO составит {sale_res['cogs_total']:.2f} ₽."
                )

            return {
                "can_sell": True,
                "available_qty": max_avail,
                "revenue_total": sale_res["revenue_total"],
                "cogs_fifo": sale_res["cogs_total"],
                "gross_profit": sale_res["gross_profit"],
                "expenses_total": sale_res["expenses_total"],
                "net_profit": sale_res["net_profit"],
                "net_margin_pct": sale_res["margin_pct"],
                "retroactive": retroactive,
                "affected_sales_count": affected_sales_count,
                "allocations": allocations,
                "message": message,
            }
        finally:
            conn.execute("ROLLBACK TO SAVEPOINT expim_sale_preview")
            conn.execute("RELEASE SAVEPOINT expim_sale_preview")
    finally:
        if started_outer_tx and conn.in_transaction:
            conn.rollback()
