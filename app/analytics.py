"""Аналитический сервис: дашборд P&L, drill-down, SQL-превью и симулятор синхронизации API."""

from __future__ import annotations

from decimal import Decimal
import hashlib
import json
import sqlite3
import time
from typing import Any

from app.db import (
    atomic,
    get_reporting_query,
    money_float,
    round_money,
    round_pct,
    run_reporting_query,
    to_decimal,
)
from app.fifo_engine import (
    ValidationError,
    add_receipt,
    add_sale,
    normalize_marketplace,
    parse_iso_date,
    recalculate_fifo,
)


def _normalize_filters(
    date_from: str | None = None,
    date_to: str | None = None,
    marketplace: str | None = "ALL",
) -> tuple[str | None, str | None, str]:
    df = parse_iso_date(date_from, field="from") if date_from and str(date_from).strip() else None
    dt = parse_iso_date(date_to, field="to") if date_to and str(date_to).strip() else None
    if df and dt and df > dt:
        raise ValidationError("Дата начала периода ('from') не может быть позже даты окончания ('to')")
    if marketplace is None or not str(marketplace).strip() or str(marketplace).strip().upper() == "ALL":
        mkt = "ALL"
    else:
        mkt = normalize_marketplace(marketplace)
    return df, dt, mkt


def _enrich_sales_rows(
    conn: sqlite3.Connection,
    sale_rows: list[sqlite3.Row],
) -> list[dict[str, Any]]:
    if not sale_rows:
        return []

    sale_ids = [int(r["id"]) for r in sale_rows]
    placeholders = ",".join("?" for _ in sale_ids)

    alloc_rows = conn.execute(
        f"""
        SELECT fa.id, fa.sale_id, fa.lot_id, il.lot_date, fa.qty,
               ROUND(fa.unit_cost, 2) AS unit_cost,
               ROUND(fa.total_cost, 2) AS total_cost,
               il.supplier_name, il.document_ref
        FROM fifo_allocations fa
        JOIN inventory_lots il ON il.id = fa.lot_id
        WHERE fa.sale_id IN ({placeholders})
        ORDER BY il.lot_date ASC, fa.lot_id ASC, fa.id ASC
        """,
        sale_ids,
    ).fetchall()

    allocs_by_sale: dict[int, list[dict[str, Any]]] = {sid: [] for sid in sale_ids}
    for row in alloc_rows:
        allocs_by_sale[int(row["sale_id"])].append(dict(row))

    exp_rows = conn.execute(
        f"""
        SELECT id, sale_id, category, ROUND(amount, 2) AS amount, expense_date, note
        FROM marketplace_expenses
        WHERE sale_id IN ({placeholders})
        ORDER BY expense_date ASC, id ASC
        """,
        sale_ids,
    ).fetchall()

    exp_items_by_sale: dict[int, list[dict[str, Any]]] = {sid: [] for sid in sale_ids}
    exp_sums_by_sale: dict[int, dict[str, Decimal]] = {
        sid: {
            "commission": Decimal("0.00"),
            "logistics": Decimal("0.00"),
            "advertising": Decimal("0.00"),
            "other": Decimal("0.00"),
            "total": Decimal("0.00"),
        }
        for sid in sale_ids
    }
    for row in exp_rows:
        sid = int(row["sale_id"])
        amt = to_decimal(row["amount"])
        cat = str(row["category"])
        bucket = cat if cat in ("commission", "logistics", "advertising") else "other"
        exp_items_by_sale[sid].append(dict(row))
        exp_sums_by_sale[sid][bucket] += amt
        exp_sums_by_sale[sid]["total"] += amt

    result: list[dict[str, Any]] = []
    for row in sale_rows:
        sid = int(row["id"])
        revenue = to_decimal(row["revenue_total"])
        allocs = allocs_by_sale[sid]
        cogs = sum((to_decimal(a["total_cost"]) for a in allocs), Decimal("0.00")) if allocs else to_decimal(row["cogs_total"])
        exp_sums = exp_sums_by_sale[sid]
        gross_profit = round_money(revenue - cogs)
        net_profit = round_money(gross_profit - exp_sums["total"])

        result.append(
            {
                "id": sid,
                "product_id": int(row["product_id"]),
                "sku": str(row["sku"]),
                "product_name": str(row["product_name"]),
                "listing_id": row["listing_id"],
                "marketplace": str(row["marketplace"]),
                "sale_date": str(row["sale_date"]),
                "qty": int(row["qty"]),
                "unit_price": money_float(row["unit_price"]),
                "revenue_total": money_float(revenue),
                "cogs_total": money_float(cogs),
                "gross_profit": money_float(gross_profit),
                "commission_expense": money_float(exp_sums["commission"]),
                "logistics_expense": money_float(exp_sums["logistics"]),
                "advertising_expense": money_float(exp_sums["advertising"]),
                "other_expense": money_float(exp_sums["other"]),
                "expenses_total": money_float(exp_sums["total"]),
                "net_profit": money_float(net_profit),
                "margin_pct": round_pct(net_profit, revenue),
                "status": str(row["status"]),
                "external_order_id": row["external_order_id"],
                "created_at": str(row["created_at"]),
                "allocations": allocs,
                "expenses": {
                    "commission": money_float(exp_sums["commission"]),
                    "logistics": money_float(exp_sums["logistics"]),
                    "advertising": money_float(exp_sums["advertising"]),
                    "other": money_float(exp_sums["other"]),
                    "total": money_float(exp_sums["total"]),
                },
                "expense_items": exp_items_by_sale[sid],
            }
        )
    return result


def get_products(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Получить каталог товаров с текущими остатками, стоимостью и листингами Ozon/WB."""
    prod_rows = conn.execute(
        """
        SELECT
            p.id,
            p.sku,
            p.name,
            p.category,
            p.created_at,
            COALESCE(SUM(l.remaining_qty), 0) AS stock_qty,
            ROUND(COALESCE(SUM(l.remaining_qty * l.unit_cost), 0.0), 2) AS stock_value
        FROM products p
        LEFT JOIN inventory_lots l ON l.product_id = p.id
        GROUP BY p.id
        ORDER BY p.id ASC
        """
    ).fetchall()

    listing_rows = conn.execute(
        """
        SELECT id, product_id, marketplace, external_product_id, external_offer_id, is_active
        FROM marketplace_listings
        ORDER BY product_id ASC, marketplace ASC, id ASC
        """
    ).fetchall()

    listings_by_product: dict[int, list[dict[str, Any]]] = {}
    for lr in listing_rows:
        pid = int(lr["product_id"])
        item = dict(lr)
        item["is_active"] = bool(item["is_active"])
        listings_by_product.setdefault(pid, []).append(item)

    products: list[dict[str, Any]] = []
    for pr in prod_rows:
        pid = int(pr["id"])
        stock_qty = int(pr["stock_qty"])
        stock_val = to_decimal(pr["stock_value"])
        avg_cost = money_float(stock_val / Decimal(stock_qty)) if stock_qty > 0 else 0.0
        products.append(
            {
                "id": pid,
                "sku": str(pr["sku"]),
                "name": str(pr["name"]),
                "category": str(pr["category"]),
                "created_at": str(pr["created_at"]),
                "stock_qty": stock_qty,
                "stock_value": money_float(stock_val),
                "avg_unit_cost": avg_cost,
                "listings": listings_by_product.get(pid, []),
            }
        )
    return products


def _build_daily_series(
    conn: sqlite3.Connection,
    *,
    date_from: str | None,
    date_to: str | None,
    marketplace: str,
) -> list[dict[str, Any]]:
    params = {"date_from": date_from, "date_to": date_to, "marketplace": marketplace}

    sales_by_day = conn.execute(
        """
        WITH fifo_per_sale AS (
            SELECT sale_id, COALESCE(SUM(total_cost), 0.0) AS fifo_cogs
            FROM fifo_allocations
            GROUP BY sale_id
        )
        SELECT
            s.sale_date AS dt,
            COUNT(s.id) AS sales_count,
            COALESCE(SUM(s.qty), 0) AS sold_qty,
            ROUND(COALESCE(SUM(s.revenue_total), 0.0), 2) AS revenue,
            ROUND(COALESCE(SUM(COALESCE(f.fifo_cogs, s.cogs_total)), 0.0), 2) AS cogs
        FROM sales s
        LEFT JOIN fifo_per_sale f ON f.sale_id = s.id
        WHERE s.status = 'completed'
          AND (:date_from IS NULL OR :date_from = '' OR s.sale_date >= :date_from)
          AND (:date_to IS NULL OR :date_to = '' OR s.sale_date <= :date_to)
          AND (:marketplace IS NULL OR :marketplace = '' OR :marketplace = 'ALL' OR s.marketplace = :marketplace)
        GROUP BY s.sale_date
        ORDER BY s.sale_date ASC
        """,
        params,
    ).fetchall()

    exp_by_day = conn.execute(
        """
        SELECT
            e.expense_date AS dt,
            ROUND(COALESCE(SUM(e.amount), 0.0), 2) AS expenses
        FROM marketplace_expenses e
        LEFT JOIN sales s ON s.id = e.sale_id
        WHERE (e.sale_id IS NULL OR s.status != 'cancelled')
          AND (:date_from IS NULL OR :date_from = '' OR e.expense_date >= :date_from)
          AND (:date_to IS NULL OR :date_to = '' OR e.expense_date <= :date_to)
          AND (:marketplace IS NULL OR :marketplace = '' OR :marketplace = 'ALL' OR e.marketplace = :marketplace)
        GROUP BY e.expense_date
        ORDER BY e.expense_date ASC
        """,
        params,
    ).fetchall()

    by_date: dict[str, dict[str, Any]] = {}
    for row in sales_by_day:
        dt = str(row["dt"])
        by_date[dt] = {
            "date": dt,
            "sales_count": int(row["sales_count"]),
            "sold_qty": int(row["sold_qty"]),
            "revenue": to_decimal(row["revenue"]),
            "cogs": to_decimal(row["cogs"]),
            "expenses": Decimal("0.00"),
        }

    for row in exp_by_day:
        dt = str(row["dt"])
        entry = by_date.setdefault(
            dt,
            {
                "date": dt,
                "sales_count": 0,
                "sold_qty": 0,
                "revenue": Decimal("0.00"),
                "cogs": Decimal("0.00"),
                "expenses": Decimal("0.00"),
            },
        )
        entry["expenses"] += to_decimal(row["expenses"])

    series: list[dict[str, Any]] = []
    for dt in sorted(by_date):
        entry = by_date[dt]
        rev = entry["revenue"]
        cogs = entry["cogs"]
        exp = entry["expenses"]
        gross = round_money(rev - cogs)
        net = round_money(gross - exp)
        series.append(
            {
                "date": dt,
                "sales_count": entry["sales_count"],
                "sold_qty": entry["sold_qty"],
                "revenue": money_float(rev),
                "cogs": money_float(cogs),
                "gross_profit": money_float(gross),
                "expenses": money_float(exp),
                "net_profit": money_float(net),
                "margin_pct": round_pct(net, rev),
            }
        )
    return series


def get_dashboard(
    conn: sqlite3.Connection,
    date_from: str | None = None,
    date_to: str | None = None,
    marketplace: str | None = "ALL",
) -> dict[str, Any]:
    """Сформировать полную сводку управленческой аналитики для дашборда."""
    df, dt, mkt = _normalize_filters(date_from, date_to, marketplace)
    sql_params = {
        "date_from": df,
        "date_to": dt,
        "marketplace": mkt,
    }

    by_product = run_reporting_query(conn, "pnl_by_product", sql_params)
    by_marketplace = run_reporting_query(conn, "pnl_by_marketplace", sql_params)
    by_marketplace_all = run_reporting_query(
        conn,
        "pnl_by_marketplace",
        {"date_from": df, "date_to": dt, "marketplace": "ALL"},
    )
    inventory_lots = run_reporting_query(conn, "inventory_balances", {})
    invariant_rows = run_reporting_query(conn, "stock_balance_invariant", {})
    invariant_raw = invariant_rows[0] if invariant_rows else {
        "purchased_qty": 0,
        "allocated_qty": 0,
        "remaining_qty": 0,
        "qty_diff": 0,
        "purchased_value": 0.0,
        "allocated_value": 0.0,
        "remaining_value": 0.0,
        "value_diff": 0.0,
        "is_balanced": 1,
    }
    invariant = {
        **invariant_raw,
        "is_balanced": bool(invariant_raw.get("is_balanced")),
        "total_purchased_units": int(invariant_raw.get("purchased_qty", 0)),
        "total_sold_units": int(invariant_raw.get("allocated_qty", 0)),
        "total_remaining_units": int(invariant_raw.get("remaining_qty", 0)),
        "total_purchased_value": float(invariant_raw.get("purchased_value", 0.0)),
        "total_allocated_cogs": float(invariant_raw.get("allocated_value", 0.0)),
        "total_remaining_inventory_value": float(invariant_raw.get("remaining_value", 0.0)),
        "delta": float(invariant_raw.get("value_diff", 0.0)),
    }

    # Агрегация KPI компании с коммерческой точностью Decimal на основе SQL-витрин
    revenue = sum((to_decimal(r["revenue"]) for r in by_marketplace), Decimal("0.00"))
    cogs = sum((to_decimal(r["cogs"]) for r in by_marketplace), Decimal("0.00"))
    commission_exp = sum((to_decimal(r["commission_expense"]) for r in by_marketplace), Decimal("0.00"))
    logistics_exp = sum((to_decimal(r["logistics_expense"]) for r in by_marketplace), Decimal("0.00"))
    advertising_exp = sum((to_decimal(r["advertising_expense"]) for r in by_marketplace), Decimal("0.00"))
    other_exp = sum((to_decimal(r["other_expense"]) for r in by_marketplace), Decimal("0.00"))
    expenses_total = sum((to_decimal(r["expenses_total"]) for r in by_marketplace), Decimal("0.00"))
    gross_profit = round_money(revenue - cogs)
    net_profit = round_money(gross_profit - expenses_total)
    sales_count = sum(int(r["sales_count"]) for r in by_marketplace)
    sold_qty = sum(int(r["sold_qty"]) for r in by_marketplace)

    stock_qty = sum(int(lot["remaining_qty"]) for lot in inventory_lots)
    stock_value = sum((to_decimal(lot["remaining_value"]) for lot in inventory_lots), Decimal("0.00"))
    purchased_qty = sum(int(lot["initial_qty"]) for lot in inventory_lots)
    purchased_value = sum((to_decimal(lot["initial_value"]) for lot in inventory_lots), Decimal("0.00"))

    expenses_breakdown = {
        "commission": money_float(commission_exp),
        "logistics": money_float(logistics_exp),
        "advertising": money_float(advertising_exp),
        "other": money_float(other_exp),
        "total": money_float(expenses_total),
    }

    kpi = {
        "sales_count": sales_count,
        "sold_qty": sold_qty,
        "units_sold": sold_qty,
        "revenue": money_float(revenue),
        "cogs": money_float(cogs),
        "cogs_fifo": money_float(cogs),
        "gross_profit": money_float(gross_profit),
        "gross_margin_pct": round_pct(gross_profit, revenue),
        "commission_expense": money_float(commission_exp),
        "logistics_expense": money_float(logistics_exp),
        "advertising_expense": money_float(advertising_exp),
        "other_expense": money_float(other_exp),
        "expenses_total": money_float(expenses_total),
        "expenses_breakdown": expenses_breakdown,
        "net_profit": money_float(net_profit),
        "margin_pct": round_pct(net_profit, revenue),
        "net_margin_pct": round_pct(net_profit, revenue),
        "stock_qty": stock_qty,
        "inventory_units": stock_qty,
        "stock_value": money_float(stock_value),
        "inventory_value": money_float(stock_value),
        "purchased_qty": purchased_qty,
        "purchased_value": money_float(purchased_value),
    }

    products_catalog = get_products(conn)
    listings_map = {int(p["id"]): p.get("listings", []) for p in products_catalog}
    for row in by_product:
        pid = int(row["product_id"])
        row["cogs_fifo"] = row["cogs"]
        row["units_sold"] = row["sold_qty"]
        row["net_margin_pct"] = row["margin_pct"]
        row["inventory_units"] = row["stock_qty"]
        row["inventory_value"] = row["stock_value"]
        row["listings"] = listings_map.get(pid, [])

    for row in by_marketplace:
        mp_rev = to_decimal(row["revenue"])
        row["cogs_fifo"] = row["cogs"]
        row["units_sold"] = row["sold_qty"]
        row["net_margin_pct"] = row["margin_pct"]
        row["revenue_share_pct"] = round_pct(mp_rev, revenue)

    all_mp_revenue = sum((to_decimal(r["revenue"]) for r in by_marketplace_all), Decimal("0.00"))
    for row in by_marketplace_all:
        mp_rev = to_decimal(row["revenue"])
        row["cogs_fifo"] = row["cogs"]
        row["units_sold"] = row["sold_qty"]
        row["net_margin_pct"] = row["margin_pct"]
        row["revenue_share_pct"] = round_pct(mp_rev, all_mp_revenue)

    sale_rows = conn.execute(
        """
        SELECT s.*, p.sku, p.name AS product_name
        FROM sales s
        JOIN products p ON p.id = s.product_id
        WHERE s.status = 'completed'
          AND (:date_from IS NULL OR :date_from = '' OR s.sale_date >= :date_from)
          AND (:date_to IS NULL OR :date_to = '' OR s.sale_date <= :date_to)
          AND (:marketplace IS NULL OR :marketplace = '' OR :marketplace = 'ALL' OR s.marketplace = :marketplace)
        ORDER BY s.sale_date ASC, s.id ASC
        """,
        sql_params,
    ).fetchall()
    sales = _enrich_sales_rows(conn, sale_rows)

    daily_series = _build_daily_series(conn, date_from=df, date_to=dt, marketplace=mkt)

    sync_rows = conn.execute(
        """
        SELECT id, source, external_event_id, event_type, payload_hash, status, details, processed_at
        FROM sync_events
        ORDER BY id DESC
        LIMIT 30
        """
    ).fetchall()

    bounds = conn.execute(
        """
        SELECT MIN(d) AS min_date, MAX(d) AS max_date
        FROM (
            SELECT lot_date AS d FROM inventory_lots
            UNION ALL
            SELECT sale_date AS d FROM sales WHERE status = 'completed'
            UNION ALL
            SELECT expense_date AS d
            FROM marketplace_expenses
            WHERE sale_id IS NULL OR sale_id IN (SELECT id FROM sales WHERE status != 'cancelled')
        )
        """
    ).fetchone()

    sales_bounds = conn.execute(
        "SELECT MIN(sale_date) AS min_date, MAX(sale_date) AS max_date FROM sales WHERE status = 'completed'"
    ).fetchone()

    return {
        "kpi": kpi,
        "expenses_breakdown": expenses_breakdown,
        "by_product": by_product,
        "by_marketplace": by_marketplace,
        "by_marketplace_all": by_marketplace_all,
        "inventory_lots": inventory_lots,
        "sales": sales,
        "daily_series": daily_series,
        "invariant": invariant,
        "sync_events": [dict(r) for r in sync_rows],
        "products": products_catalog,
        "filters": {
            "date_from": df,
            "date_to": dt,
            "marketplace": mkt,
            "min_date": bounds["min_date"] if bounds else None,
            "max_date": bounds["max_date"] if bounds else None,
            "sales_min_date": sales_bounds["min_date"] if sales_bounds else None,
            "sales_max_date": sales_bounds["max_date"] if sales_bounds else None,
        },
    }


def get_sale_drilldown(conn: sqlite3.Connection, sale_id: int) -> dict[str, Any] | None:
    """Получить полную детализацию расчёта по конкретной продаже (FIFO + расходы + проводки)."""
    sale_row = conn.execute(
        """
        SELECT s.*, p.sku, p.name AS product_name,
               ml.external_product_id, ml.external_offer_id
        FROM sales s
        JOIN products p ON p.id = s.product_id
        LEFT JOIN marketplace_listings ml ON ml.id = s.listing_id
        WHERE s.id = ?
        """,
        (sale_id,),
    ).fetchone()
    if sale_row is None:
        return None

    alloc_rows = conn.execute(
        """
        SELECT fa.id, fa.lot_id, il.lot_date, fa.qty,
               ROUND(fa.unit_cost, 2) AS unit_cost,
               ROUND(fa.total_cost, 2) AS total_cost,
               il.initial_qty AS lot_initial_qty,
               il.remaining_qty AS lot_remaining_qty,
               il.supplier_name,
               il.document_ref
        FROM fifo_allocations fa
        JOIN inventory_lots il ON il.id = fa.lot_id
        WHERE fa.sale_id = ?
        ORDER BY il.lot_date ASC, fa.lot_id ASC, fa.id ASC
        """,
        (sale_id,),
    ).fetchall()

    exp_rows = conn.execute(
        """
        SELECT id, category, ROUND(amount, 2) AS amount, expense_date, external_id, note
        FROM marketplace_expenses
        WHERE sale_id = ?
        ORDER BY expense_date ASC, id ASC
        """,
        (sale_id,),
    ).fetchall()
    exp_ids = [int(r["id"]) for r in exp_rows]

    if exp_ids:
        exp_placeholders = ",".join("?" for _ in exp_ids)
        ledger_rows = conn.execute(
            f"""
            SELECT id, entry_date, entry_type, reference_table, reference_id, marketplace,
                   ROUND(amount, 2) AS amount, description, created_at
            FROM ledger_entries
            WHERE (reference_table = 'sales' AND reference_id = ?)
               OR (reference_table = 'marketplace_expenses' AND reference_id IN ({exp_placeholders}))
            ORDER BY entry_date ASC, id ASC
            """,
            [sale_id, *exp_ids],
        ).fetchall()
    else:
        ledger_rows = conn.execute(
            """
            SELECT id, entry_date, entry_type, reference_table, reference_id, marketplace,
                   ROUND(amount, 2) AS amount, description, created_at
            FROM ledger_entries
            WHERE reference_table = 'sales' AND reference_id = ?
            ORDER BY entry_date ASC, id ASC
            """,
            (sale_id,),
        ).fetchall()

    status = str(sale_row["status"])
    original_revenue = to_decimal(sale_row["revenue_total"])
    allocs = [dict(r) for r in alloc_rows]

    exp_summary = {
        "commission": Decimal("0.00"),
        "logistics": Decimal("0.00"),
        "advertising": Decimal("0.00"),
        "other": Decimal("0.00"),
        "total": Decimal("0.00"),
    }
    for er in exp_rows:
        amt = to_decimal(er["amount"])
        cat = str(er["category"])
        bucket = cat if cat in ("commission", "logistics", "advertising") else "other"
        exp_summary[bucket] += amt
        exp_summary["total"] += amt

    if status == "completed":
        revenue = original_revenue
        cogs = sum((to_decimal(a["total_cost"]) for a in allocs), Decimal("0.00")) if allocs else to_decimal(sale_row["cogs_total"])
        pnl_exp = exp_summary
        gross_profit = round_money(revenue - cogs)
        net_profit = round_money(gross_profit - pnl_exp["total"])
        margin_pct = round_pct(net_profit, revenue)
        excluded_from_pnl = False
    elif status == "returned":
        revenue = Decimal("0.00")
        cogs = Decimal("0.00")
        pnl_exp = exp_summary
        gross_profit = Decimal("0.00")
        net_profit = round_money(Decimal("0.00") - pnl_exp["total"])
        margin_pct = 0.0
        excluded_from_pnl = True
    else:  # cancelled
        revenue = Decimal("0.00")
        cogs = Decimal("0.00")
        pnl_exp = {k: Decimal("0.00") for k in exp_summary}
        gross_profit = Decimal("0.00")
        net_profit = Decimal("0.00")
        margin_pct = 0.0
        excluded_from_pnl = True

    return {
        "sale": {
            "id": int(sale_row["id"]),
            "product_id": int(sale_row["product_id"]),
            "sku": str(sale_row["sku"]),
            "product_name": str(sale_row["product_name"]),
            "marketplace": str(sale_row["marketplace"]),
            "external_product_id": sale_row["external_product_id"],
            "external_offer_id": sale_row["external_offer_id"],
            "sale_date": str(sale_row["sale_date"]),
            "qty": int(sale_row["qty"]),
            "unit_price": money_float(sale_row["unit_price"]),
            "revenue_total": money_float(revenue),
            "original_revenue_total": money_float(original_revenue),
            "cogs_total": money_float(cogs),
            "cogs_fifo": money_float(cogs),
            "gross_profit": money_float(gross_profit),
            "commission_expense": money_float(pnl_exp["commission"]),
            "logistics_expense": money_float(pnl_exp["logistics"]),
            "advertising_expense": money_float(pnl_exp["advertising"]),
            "other_expense": money_float(pnl_exp["other"]),
            "expenses_total": money_float(pnl_exp["total"]),
            "expenses_breakdown": {k: money_float(v) for k, v in pnl_exp.items()},
            "net_profit": money_float(net_profit),
            "margin_pct": margin_pct,
            "status": status,
            "excluded_from_pnl": excluded_from_pnl,
            "external_order_id": sale_row["external_order_id"],
        },
        "allocations": allocs,
        "expenses": [dict(r) for r in exp_rows],
        "expenses_summary": {k: money_float(v) for k, v in pnl_exp.items()},
        "ledger_entries": [dict(r) for r in ledger_rows],
        "formula": {
            "revenue": money_float(revenue),
            "cogs": money_float(cogs),
            "gross_profit": money_float(gross_profit),
            "expenses": money_float(pnl_exp["total"]),
            "net_profit": money_float(net_profit),
            "margin_pct": margin_pct,
            "expression": (
                f"{money_float(revenue):.2f} ₽ (выручка) - "
                f"{money_float(cogs):.2f} ₽ (FIFO) - "
                f"{money_float(pnl_exp['total']):.2f} ₽ (расходы) = "
                f"{money_float(net_profit):.2f} ₽"
            ),
        },
    }


def get_product_drilldown(
    conn: sqlite3.Connection,
    product_id: int,
    date_from: str | None = None,
    date_to: str | None = None,
    marketplace: str | None = "ALL",
) -> dict[str, Any] | None:
    """Получить детальную карточку товара: листинги, партии FIFO, продажи, расходы и проводки."""
    prod_row = conn.execute(
        "SELECT id, sku, name, category, created_at FROM products WHERE id = ?",
        (product_id,),
    ).fetchone()
    if prod_row is None:
        return None

    df, dt, mkt = _normalize_filters(date_from, date_to, marketplace)
    sql_params = {"date_from": df, "date_to": dt, "marketplace": mkt}

    summary_rows = run_reporting_query(conn, "pnl_by_product", sql_params)
    summary = next((r for r in summary_rows if int(r["product_id"]) == product_id), None)

    listings = [
        dict(r)
        for r in conn.execute(
            """
            SELECT id, marketplace, external_product_id, external_offer_id, is_active
            FROM marketplace_listings
            WHERE product_id = ?
            ORDER BY marketplace ASC, id ASC
            """,
            (product_id,),
        ).fetchall()
    ]
    for item in listings:
        item["is_active"] = bool(item["is_active"])

    lots = [
        dict(r)
        for r in conn.execute(
            """
            SELECT id AS lot_id, lot_date, ROUND(unit_cost, 2) AS unit_cost,
                   initial_qty, remaining_qty,
                   (initial_qty - remaining_qty) AS allocated_qty,
                   ROUND(initial_qty * unit_cost, 2) AS initial_value,
                   ROUND(remaining_qty * unit_cost, 2) AS remaining_value,
                   supplier_name, document_ref, external_id
            FROM inventory_lots
            WHERE product_id = ?
            ORDER BY lot_date ASC, id ASC
            """,
            (product_id,),
        ).fetchall()
    ]

    sale_rows = conn.execute(
        """
        SELECT s.*, p.sku, p.name AS product_name
        FROM sales s
        JOIN products p ON p.id = s.product_id
        WHERE s.product_id = :product_id
          AND s.status = 'completed'
          AND (:date_from IS NULL OR :date_from = '' OR s.sale_date >= :date_from)
          AND (:date_to IS NULL OR :date_to = '' OR s.sale_date <= :date_to)
          AND (:marketplace IS NULL OR :marketplace = '' OR :marketplace = 'ALL' OR s.marketplace = :marketplace)
        ORDER BY s.sale_date ASC, s.id ASC
        """,
        {"product_id": product_id, **sql_params},
    ).fetchall()
    sales = _enrich_sales_rows(conn, sale_rows)

    expenses = [
        dict(r)
        for r in conn.execute(
            """
            SELECT e.id, e.sale_id, e.marketplace, e.expense_date, e.category,
                   ROUND(e.amount, 2) AS amount, e.external_id, e.note
            FROM marketplace_expenses e
            LEFT JOIN sales s ON s.id = e.sale_id
            WHERE COALESCE(e.product_id, s.product_id) = :product_id
              AND (e.sale_id IS NULL OR s.status != 'cancelled')
              AND (:date_from IS NULL OR :date_from = '' OR e.expense_date >= :date_from)
              AND (:date_to IS NULL OR :date_to = '' OR e.expense_date <= :date_to)
              AND (:marketplace IS NULL OR :marketplace = '' OR :marketplace = 'ALL' OR e.marketplace = :marketplace)
            ORDER BY e.expense_date ASC, e.id ASC
            """,
            {"product_id": product_id, **sql_params},
        ).fetchall()
    ]

    ledger_entries = [
        dict(r)
        for r in conn.execute(
            """
            SELECT id, entry_date, entry_type, reference_table, reference_id, marketplace,
                   ROUND(amount, 2) AS amount, description, created_at
            FROM ledger_entries
            WHERE product_id = :product_id
              AND (:date_from IS NULL OR :date_from = '' OR entry_date >= :date_from)
              AND (:date_to IS NULL OR :date_to = '' OR entry_date <= :date_to)
              AND (:marketplace IS NULL OR :marketplace = '' OR :marketplace = 'ALL' OR marketplace IS NULL OR marketplace = :marketplace)
            ORDER BY entry_date ASC, id ASC
            """,
            {"product_id": product_id, **sql_params},
        ).fetchall()
    ]

    return {
        "product": {
            "id": int(prod_row["id"]),
            "sku": str(prod_row["sku"]),
            "name": str(prod_row["name"]),
            "category": str(prod_row["category"]),
            "created_at": str(prod_row["created_at"]),
            "listings": listings,
        },
        "summary": summary,
        "lots": lots,
        "sales": sales,
        "expenses": expenses,
        "ledger_entries": ledger_entries,
        "filters": {"date_from": df, "date_to": dt, "marketplace": mkt},
    }


def get_lot_drilldown(conn: sqlite3.Connection, lot_id: int) -> dict[str, Any] | None:
    """Получить детализацию партии FIFO: списания по продажам и проводки журнала."""
    lot_row = conn.execute(
        """
        SELECT l.id, l.product_id, p.sku, p.name AS product_name,
               l.lot_date, l.unit_cost, l.initial_qty, l.remaining_qty,
               l.supplier_name, l.document_ref, l.external_id
        FROM inventory_lots l
        JOIN products p ON p.id = l.product_id
        WHERE l.id = ?
        """,
        (lot_id,),
    ).fetchone()
    if lot_row is None:
        return None

    unit_cost_dec = to_decimal(lot_row["unit_cost"])
    initial_qty = int(lot_row["initial_qty"])
    remaining_qty = int(lot_row["remaining_qty"])
    allocated_qty = initial_qty - remaining_qty

    lot_info = {
        "lot_id": int(lot_row["id"]),
        "id": int(lot_row["id"]),
        "product_id": int(lot_row["product_id"]),
        "sku": str(lot_row["sku"]),
        "product_name": str(lot_row["product_name"]),
        "lot_date": str(lot_row["lot_date"]),
        "unit_cost": money_float(unit_cost_dec),
        "initial_qty": initial_qty,
        "remaining_qty": remaining_qty,
        "allocated_qty": allocated_qty,
        "initial_value": money_float(Decimal(initial_qty) * unit_cost_dec),
        "remaining_value": money_float(Decimal(remaining_qty) * unit_cost_dec),
        "allocated_value": money_float(Decimal(allocated_qty) * unit_cost_dec),
        "supplier_name": str(lot_row["supplier_name"]),
        "document_ref": str(lot_row["document_ref"]),
        "external_id": lot_row["external_id"],
    }

    alloc_rows = conn.execute(
        """
        SELECT fa.id, fa.sale_id, s.sale_date, s.marketplace,
               fa.qty, fa.unit_cost, fa.total_cost,
               s.unit_price, s.revenue_total, s.cogs_total,
               COALESCE(
                   (SELECT SUM(e.amount) FROM marketplace_expenses e WHERE e.sale_id = s.id),
                   0.0
               ) AS sale_expenses_total,
               COALESCE(
                   (SELECT SUM(fa2.total_cost) FROM fifo_allocations fa2 WHERE fa2.sale_id = s.id),
                   s.cogs_total
               ) AS sale_fifo_cogs
        FROM fifo_allocations fa
        JOIN sales s ON s.id = fa.sale_id
        WHERE fa.lot_id = ?
        ORDER BY s.sale_date ASC, fa.sale_id ASC, fa.id ASC
        """,
        (lot_id,),
    ).fetchall()

    allocations: list[dict[str, Any]] = []
    sale_ids: list[int] = []
    for row in alloc_rows:
        sid = int(row["sale_id"])
        sale_ids.append(sid)
        sale_rev = to_decimal(row["revenue_total"])
        sale_cogs = to_decimal(row["sale_fifo_cogs"])
        sale_exp = to_decimal(row["sale_expenses_total"])
        sale_net = round_money(sale_rev - sale_cogs - sale_exp)
        allocations.append(
            {
                "id": int(row["id"]),
                "sale_id": sid,
                "sale_date": str(row["sale_date"]),
                "marketplace": str(row["marketplace"]),
                "qty": int(row["qty"]),
                "unit_cost": money_float(row["unit_cost"]),
                "total_cost": money_float(row["total_cost"]),
                "unit_price": money_float(row["unit_price"]),
                "sale_revenue": money_float(sale_rev),
                "sale_net_profit": money_float(sale_net),
                "sale_margin_pct": round_pct(sale_net, sale_rev),
            }
        )

    unique_sale_ids = list(dict.fromkeys(sale_ids))
    if unique_sale_ids:
        placeholders = ",".join("?" for _ in unique_sale_ids)
        ledger_rows = conn.execute(
            f"""
            SELECT id, entry_date, entry_type, ROUND(amount, 2) AS amount, description, marketplace
            FROM ledger_entries
            WHERE (reference_table = 'inventory_lots' AND reference_id = ?)
               OR (reference_table = 'sales' AND entry_type = 'cogs' AND reference_id IN ({placeholders}))
            ORDER BY entry_date ASC, id ASC
            """,
            [lot_id, *unique_sale_ids],
        ).fetchall()
    else:
        ledger_rows = conn.execute(
            """
            SELECT id, entry_date, entry_type, ROUND(amount, 2) AS amount, description, marketplace
            FROM ledger_entries
            WHERE reference_table = 'inventory_lots' AND reference_id = ?
            ORDER BY entry_date ASC, id ASC
            """,
            (lot_id,),
        ).fetchall()

    return {
        "lot": lot_info,
        "allocations": allocations,
        "ledger_entries": [dict(r) for r in ledger_rows],
    }


_AVAILABLE_SQL_PREVIEW_QUERIES = [
    "pnl_by_product",
    "pnl_by_marketplace",
    "inventory_balances",
    "stock_balance_invariant",
]
_PARAMETERIZED_SQL_PREVIEW_QUERIES = {"pnl_by_product", "pnl_by_marketplace"}


def get_sql_preview(
    conn: sqlite3.Connection,
    date_from: str | None = None,
    date_to: str | None = None,
    marketplace: str | None = "ALL",
    query_name: str | None = "pnl_by_product",
) -> dict[str, Any]:
    """Исполнить живой именованный SQL-запрос из sql/reporting_queries.sql и вернуть результат."""
    if query_name is None:
        qname = "pnl_by_product"
    elif isinstance(query_name, str):
        qname = query_name.strip() or "pnl_by_product"
    else:
        raise ValidationError("Параметр 'query' должен быть строкой")

    if qname not in _AVAILABLE_SQL_PREVIEW_QUERIES:
        raise ValidationError(
            f"Неизвестный SQL-запрос {query_name!r}. "
            f"Доступны: {', '.join(_AVAILABLE_SQL_PREVIEW_QUERIES)}"
        )

    df, dt, mkt = _normalize_filters(date_from, date_to, marketplace)
    params = {"date_from": df, "date_to": dt, "marketplace": mkt}
    sql_text = get_reporting_query(qname)
    exec_params = params if qname in _PARAMETERIZED_SQL_PREVIEW_QUERIES else {}

    started = time.perf_counter()
    rows = [dict(r) for r in conn.execute(sql_text, exec_params).fetchall()]
    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)

    return {
        "query_name": qname,
        "source_file": "sql/reporting_queries.sql",
        "available_queries": list(_AVAILABLE_SQL_PREVIEW_QUERIES),
        "params": params,
        "execution_ms": elapsed_ms,
        "row_count": len(rows),
        "rows": rows,
        "sql": sql_text,
    }


def _hash_payload(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _record_sync_event(
    conn: sqlite3.Connection,
    *,
    source: str,
    external_event_id: str,
    event_type: str,
    payload_hash: str,
    status: str,
    details: str,
) -> None:
    conn.execute(
        """
        INSERT INTO sync_events (source, external_event_id, event_type, payload_hash, status, details)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(source, external_event_id) DO UPDATE SET
            payload_hash = excluded.payload_hash,
            status = excluded.status,
            details = excluded.details,
            processed_at = datetime('now')
        """,
        (source, external_event_id, event_type, payload_hash, status, details),
    )


def simulate_sync(conn: sqlite3.Connection, scenario: str = "ozon_batch") -> dict[str, Any]:
    """Имитировать получение входящего JSON-события от API Ozon/WB с идемпотентностью.

    Сценарии:
    - 'ozon_batch' / 'ozon_sale': продажа Ozon Товар Б 1 шт × 1250 ₽ с расходами (125/60/45).
    - 'wb_retro_receipt': ретро-поступление Товара А от 2026-12-02 (1 шт × 700 ₽) с пересчётом FIFO.
    - 'wb_retro_expense': ретро-корректировка логистики WB на продажу 06.12 (+40 ₽).
    """
    scenario_key = (scenario or "ozon_batch").strip().lower()

    if scenario_key in ("ozon_batch", "ozon_sale"):
        source = "OZON"
        external_event_id = "SYNC-OZON-20261208-01"
        event_type = "marketplace_sale"
        raw_payload = {
            "event_id": external_event_id,
            "marketplace": "OZON",
            "posting_number": external_event_id,
            "sale_date": "2026-12-08",
            "items": [{"offer_id": "SKU-B-OZN", "sku": "SKU-B", "qty": 1, "unit_price": 1250.0}],
            "expenses": {"commission": 125.0, "logistics": 60.0, "advertising": 45.0},
        }
        payload_hash = _hash_payload(raw_payload)

        existing = conn.execute(
            "SELECT status, processed_at FROM sync_events WHERE source = ? AND external_event_id = ?",
            (source, external_event_id),
        ).fetchone()
        if existing is not None and existing["status"] != "rejected":
            return {
                "status": "duplicate_skipped",
                "duplicate": True,
                "scenario": scenario_key,
                "source": source,
                "external_event_id": external_event_id,
                "original_status": existing["status"],
                "message": (
                    f"Событие {external_event_id} уже обработано ранее "
                    f"(идемпотентная защита предотвратила дубль)."
                ),
                "raw_payload": raw_payload,
            }

        prod_b = conn.execute("SELECT id FROM products WHERE sku = 'SKU-B'").fetchone()
        if prod_b is None:
            raise ValidationError("Не найден товар SKU-B для сценария симуляции Ozon")

        with atomic(conn):
            sale_result = add_sale(
                conn,
                {
                    "product_id": int(prod_b["id"]),
                    "marketplace": "OZON",
                    "sale_date": "2026-12-08",
                    "qty": 1,
                    "unit_price": 1250.0,
                    "external_order_id": external_event_id,
                    "commission": 125.0,
                    "logistics": 60.0,
                    "advertising": 45.0,
                },
            )
            _record_sync_event(
                conn,
                source=source,
                external_event_id=external_event_id,
                event_type=event_type,
                payload_hash=payload_hash,
                status="applied",
                details="Ozon API: продажа SKU-B 1 шт × 1250 ₽, расходы 230 ₽",
            )

        return {
            "status": "applied",
            "duplicate": False,
            "scenario": scenario_key,
            "source": source,
            "external_event_id": external_event_id,
            "sale": sale_result,
            "message": "Импортирована продажа Ozon (Товар Б 1 × 1250 ₽) с расчётом FIFO.",
            "raw_payload": raw_payload,
        }

    if scenario_key == "wb_retro_receipt":
        source = "WB"
        external_event_id = "SYNC-RETRO-20261202-01"
        event_type = "retro_receipt"
        raw_payload = {
            "event_id": external_event_id,
            "source": "WB",
            "lot_date": "2026-12-02",
            "sku": "SKU-A",
            "qty": 1,
            "unit_cost": 700.0,
            "supplier_name": "Склад-поставщик (ретро-синхронизация)",
            "document_ref": "УПД-RETRO-0212",
        }
        payload_hash = _hash_payload(raw_payload)

        existing = conn.execute(
            "SELECT status, processed_at FROM sync_events WHERE source = ? AND external_event_id = ?",
            (source, external_event_id),
        ).fetchone()
        if existing is not None and existing["status"] != "rejected":
            return {
                "status": "duplicate_skipped",
                "duplicate": True,
                "scenario": scenario_key,
                "source": source,
                "external_event_id": external_event_id,
                "original_status": existing["status"],
                "message": f"Ретро-поступление {external_event_id} уже применено ранее (пропущено).",
                "raw_payload": raw_payload,
            }

        prod_a = conn.execute("SELECT id FROM products WHERE sku = 'SKU-A'").fetchone()
        if prod_a is None:
            raise ValidationError("Не найден товар SKU-A для сценария ретро-поступления")

        with atomic(conn):
            receipt_result = add_receipt(
                conn,
                {
                    "product_id": int(prod_a["id"]),
                    "lot_date": "2026-12-02",
                    "qty": 1,
                    "unit_cost": 700.0,
                    "supplier_name": "Склад-поставщик (ретро-синхронизация)",
                    "document_ref": "УПД-RETRO-0212",
                    "external_id": external_event_id,
                },
            )
            _record_sync_event(
                conn,
                source=source,
                external_event_id=external_event_id,
                event_type=event_type,
                payload_hash=payload_hash,
                status="retro_recalculated",
                details="Ретро-поступление SKU-A 2026-12-02 (1 шт × 700 ₽), выполнен пересчёт FIFO",
            )

        return {
            "status": "retro_recalculated",
            "duplicate": False,
            "scenario": scenario_key,
            "source": source,
            "external_event_id": external_event_id,
            "receipt": receipt_result,
            "message": "Ретро-поступление от 02.12 (Товар А 1 × 700 ₽) применено; FIFO пересчитан.",
            "raw_payload": raw_payload,
        }

    if scenario_key == "wb_retro_expense":
        source = "WB"
        external_event_id = "SYNC-WB-ADJ-20261206-01"
        event_type = "retro_expense_adjustment"
        raw_payload = {
            "event_id": external_event_id,
            "marketplace": "WB",
            "target_order": "SEED-ORD-02",
            "expense_date": "2026-12-06",
            "category": "logistics",
            "amount": 40.0,
            "note": "Ретро-корректировка логистики WB (+40 ₽)",
        }
        payload_hash = _hash_payload(raw_payload)

        existing = conn.execute(
            "SELECT status, processed_at FROM sync_events WHERE source = ? AND external_event_id = ?",
            (source, external_event_id),
        ).fetchone()
        if existing is not None and existing["status"] != "rejected":
            return {
                "status": "duplicate_skipped",
                "duplicate": True,
                "scenario": scenario_key,
                "source": source,
                "external_event_id": external_event_id,
                "original_status": existing["status"],
                "message": f"Корректировка {external_event_id} уже применена ранее (пропущена).",
                "raw_payload": raw_payload,
            }

        target_sale = conn.execute(
            """
            SELECT id, product_id, sale_date
            FROM sales
            WHERE external_order_id = 'SEED-ORD-02'
               OR (marketplace = 'WB' AND sale_date = '2026-12-06' AND status = 'completed')
            ORDER BY CASE WHEN external_order_id = 'SEED-ORD-02' THEN 0 ELSE 1 END, id ASC
            LIMIT 1
            """
        ).fetchone()
        if target_sale is None:
            raise ValidationError("Не найдена продажа WB за 2026-12-06 для применения корректировки")

        with atomic(conn):
            cur = conn.execute(
                """
                INSERT INTO marketplace_expenses
                    (sale_id, product_id, marketplace, expense_date, category, amount, external_id, note)
                VALUES (?, ?, 'WB', ?, 'logistics', 40.0, ?, ?)
                """,
                (
                    int(target_sale["id"]),
                    int(target_sale["product_id"]),
                    str(target_sale["sale_date"]),
                    external_event_id,
                    "Ретро-корректировка логистики WB (+40 ₽)",
                ),
            )
            expense_id = int(cur.lastrowid)
            recalculate_fifo(conn, product_id=int(target_sale["product_id"]))
            _record_sync_event(
                conn,
                source=source,
                external_event_id=external_event_id,
                event_type=event_type,
                payload_hash=payload_hash,
                status="retro_recalculated",
                details=f"WB API: доначислена логистика +40 ₽ на продажу #{target_sale['id']} от {target_sale['sale_date']}",
            )

        return {
            "status": "retro_recalculated",
            "duplicate": False,
            "scenario": scenario_key,
            "source": source,
            "external_event_id": external_event_id,
            "expense": {
                "id": expense_id,
                "sale_id": int(target_sale["id"]),
                "product_id": int(target_sale["product_id"]),
                "marketplace": "WB",
                "expense_date": str(target_sale["sale_date"]),
                "category": "logistics",
                "amount": 40.0,
            },
            "message": "Ретро-корректировка логистики WB (+40 ₽ за 06.12) применена.",
            "raw_payload": raw_payload,
        }

    raise ValidationError(
        f"Неизвестный сценарий синхронизации: {scenario!r}. "
        "Доступны: 'ozon_batch', 'ozon_sale', 'wb_retro_receipt', 'wb_retro_expense'."
    )
