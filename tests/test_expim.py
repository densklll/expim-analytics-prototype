"""Комплекс автотестов SQL-слоя, FIFO-ядра, аналитики, синхронизации и HTTP API."""

from __future__ import annotations

from http.client import HTTPConnection
import json
from pathlib import Path
import random
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.analytics import (
    get_dashboard,
    get_lot_drilldown,
    get_product_drilldown,
    get_products,
    get_sale_drilldown,
    get_sql_preview,
    simulate_sync,
)
from app.db import (
    get_connection,
    init_db,
    load_reporting_queries,
    reset_to_tz_seed,
    run_reporting_query,
)
from app.fifo_engine import (
    InsufficientStockError,
    ValidationError,
    add_receipt,
    add_sale,
    preview_sale,
    recalculate_fifo,
)
from app.server import _MAX_BODY_BYTES, create_server


class IsolatedDBTestCase(unittest.TestCase):
    """Базовый класс тестов с изолированной временной SQLite-базой."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_expim.db"
        self.conn = get_connection(self.db_path)
        init_db(self.conn)
        reset_to_tz_seed(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmpdir.cleanup()


class TestExpimBusinessLogic(IsolatedDBTestCase):
    """Тесты контрольных цифр ТЗ, FIFO-логики, инвариантов и SQL-отчётности."""

    def test_01_tz_company_control_figures(self) -> None:
        """1) Проверка контрольных цифр компании из ТЗ."""
        dash = get_dashboard(self.conn)
        kpi = dash["kpi"]

        self.assertEqual(kpi["sales_count"], 3)
        self.assertEqual(kpi["sold_qty"], 5)
        self.assertEqual(kpi["revenue"], 6900.0)
        self.assertEqual(kpi["cogs"], 4000.0)
        self.assertEqual(kpi["gross_profit"], 2900.0)
        self.assertEqual(kpi["commission_expense"], 690.0)
        self.assertEqual(kpi["logistics_expense"], 270.0)
        self.assertEqual(kpi["advertising_expense"], 330.0)
        self.assertEqual(kpi["expenses_total"], 1290.0)
        self.assertEqual(kpi["net_profit"], 1610.0)
        self.assertEqual(kpi["margin_pct"], 23.33)

        by_prod = {row["sku"]: row for row in dash["by_product"]}
        self.assertEqual(by_prod["SKU-A"]["revenue"], 4500.0)
        self.assertEqual(by_prod["SKU-A"]["cogs"], 2800.0)
        self.assertEqual(by_prod["SKU-A"]["expenses_total"], 850.0)
        self.assertEqual(by_prod["SKU-A"]["net_profit"], 850.0)
        self.assertEqual(by_prod["SKU-B"]["revenue"], 2400.0)
        self.assertEqual(by_prod["SKU-B"]["cogs"], 1200.0)
        self.assertEqual(by_prod["SKU-B"]["expenses_total"], 440.0)
        self.assertEqual(by_prod["SKU-B"]["net_profit"], 760.0)

        by_mkt = {row["marketplace"]: row for row in dash["by_marketplace"]}
        self.assertEqual(by_mkt["OZON"]["revenue"], 5400.0)
        self.assertEqual(by_mkt["OZON"]["net_profit"], 1410.0)
        self.assertEqual(by_mkt["WB"]["revenue"], 1500.0)
        self.assertEqual(by_mkt["WB"]["net_profit"], 200.0)

    def test_02_tz_sales_itemized_profit_and_fifo_allocations(self) -> None:
        """2) Попозиционный расчёт 3 продаж из ТЗ (650 / 200 / 760) и FIFO-аллокации."""
        dash = get_dashboard(self.conn)
        sales = dash["sales"]
        self.assertEqual(len(sales), 3)

        # Продажа 1: 05.12 Ozon Товар А 2 × 1500 (списывает 1×800 и 1×1000)
        s1 = sales[0]
        self.assertEqual(s1["sale_date"], "2026-12-05")
        self.assertEqual(s1["marketplace"], "OZON")
        self.assertEqual(s1["revenue_total"], 3000.0)
        self.assertEqual(s1["cogs_total"], 1800.0)
        self.assertEqual(s1["expenses_total"], 550.0)
        self.assertEqual(s1["net_profit"], 650.0)
        self.assertEqual([(a["qty"], a["unit_cost"], a["total_cost"]) for a in s1["allocations"]], [
            (1, 800.0, 800.0),
            (1, 1000.0, 1000.0),
        ])

        # Продажа 2: 06.12 WB Товар А 1 × 1500 (списывает 1×1000)
        s2 = sales[1]
        self.assertEqual(s2["sale_date"], "2026-12-06")
        self.assertEqual(s2["marketplace"], "WB")
        self.assertEqual(s2["revenue_total"], 1500.0)
        self.assertEqual(s2["cogs_total"], 1000.0)
        self.assertEqual(s2["expenses_total"], 300.0)
        self.assertEqual(s2["net_profit"], 200.0)
        self.assertEqual([(a["qty"], a["unit_cost"], a["total_cost"]) for a in s2["allocations"]], [
            (1, 1000.0, 1000.0),
        ])

        # Продажа 3: 07.12 Ozon Товар Б 2 × 1200 (списывает 2×600)
        s3 = sales[2]
        self.assertEqual(s3["sale_date"], "2026-12-07")
        self.assertEqual(s3["marketplace"], "OZON")
        self.assertEqual(s3["revenue_total"], 2400.0)
        self.assertEqual(s3["cogs_total"], 1200.0)
        self.assertEqual(s3["expenses_total"], 440.0)
        self.assertEqual(s3["net_profit"], 760.0)
        self.assertEqual([(a["qty"], a["unit_cost"], a["total_cost"]) for a in s3["allocations"]], [
            (2, 600.0, 1200.0),
        ])

        # Проверка drill-down продажи
        drill = get_sale_drilldown(self.conn, s1["id"])
        self.assertIsNotNone(drill)
        self.assertEqual(drill["formula"]["net_profit"], 650.0)
        self.assertEqual(len(drill["ledger_entries"]), 5)  # revenue + cogs + 3 expenses

    def test_03_tz_inventory_balances(self) -> None:
        """3) Остатки по ТЗ: Товар А 1×1000=1000, Товар Б 3×600=1800, всего 2800."""
        dash = get_dashboard(self.conn)
        kpi = dash["kpi"]
        self.assertEqual(kpi["stock_qty"], 4)
        self.assertEqual(kpi["stock_value"], 2800.0)

        by_prod = {row["sku"]: row for row in dash["by_product"]}
        self.assertEqual(by_prod["SKU-A"]["stock_qty"], 1)
        self.assertEqual(by_prod["SKU-A"]["stock_value"], 1000.0)
        self.assertEqual(by_prod["SKU-B"]["stock_qty"], 3)
        self.assertEqual(by_prod["SKU-B"]["stock_value"], 1800.0)

        lots = dash["inventory_lots"]
        self.assertEqual([(l["lot_date"], l["remaining_qty"], l["remaining_value"]) for l in lots], [
            ("2026-12-01", 0, 0.0),
            ("2026-12-03", 1, 1000.0),
            ("2026-12-04", 3, 1800.0),
        ])

    def test_04_stock_balance_invariant_across_operations(self) -> None:
        """4) Бухгалтерский инвариант Σ закупок == Σ FIFO + Σ остатков на seed и после операций."""
        inv_seed = run_reporting_query(self.conn, "stock_balance_invariant")[0]
        self.assertEqual(inv_seed["purchased_qty"], 9)
        self.assertEqual(inv_seed["allocated_qty"], 5)
        self.assertEqual(inv_seed["remaining_qty"], 4)
        self.assertEqual(inv_seed["purchased_value"], 6800.0)
        self.assertEqual(inv_seed["allocated_value"], 4000.0)
        self.assertEqual(inv_seed["remaining_value"], 2800.0)
        self.assertEqual(inv_seed["is_balanced"], 1)

        # Серия новых операций (новое поступление, ретро-поступление, продажа)
        add_receipt(self.conn, {"product_id": 2, "lot_date": "2026-12-08", "qty": 4, "unit_cost": 650.0})
        add_receipt(self.conn, {"product_id": 1, "lot_date": "2026-12-02", "qty": 1, "unit_cost": 750.0})
        add_sale(
            self.conn,
            {
                "product_id": 2,
                "marketplace": "WB",
                "sale_date": "2026-12-09",
                "qty": 5,
                "unit_price": 1300.0,
                "commission": 195.0,
            },
        )

        inv_after = run_reporting_query(self.conn, "stock_balance_invariant")[0]
        self.assertEqual(inv_after["qty_diff"], 0)
        self.assertEqual(inv_after["value_diff"], 0.0)
        self.assertEqual(inv_after["is_balanced"], 1)

    def test_05_retroactive_receipt_recalculates_fifo(self) -> None:
        """5) Поступление задним числом (2026-12-02, Товар А, 2×500) пересчитывает FIFO."""
        receipt = add_receipt(
            self.conn,
            {
                "product_id": 1,
                "lot_date": "2026-12-02",
                "qty": 2,
                "unit_cost": 500.0,
                "supplier_name": "Ретро-поставщик",
                "document_ref": "ПН-RETRO-02",
            },
        )
        self.assertTrue(receipt["retroactive"])
        self.assertEqual(receipt["affected_sales_count"], 2)

        dash = get_dashboard(self.conn)
        sales = dash["sales"]

        # Продажа 05.12 теперь берёт 1×800 + 1×500 = 1300 ₽
        s1 = sales[0]
        self.assertEqual(s1["cogs_total"], 1300.0)
        self.assertEqual([(a["lot_date"], a["qty"], a["unit_cost"]) for a in s1["allocations"]], [
            ("2026-12-01", 1, 800.0),
            ("2026-12-02", 1, 500.0),
        ])

        # Продажа 06.12 теперь берёт 1×500 = 500 ₽
        s2 = sales[1]
        self.assertEqual(s2["cogs_total"], 500.0)
        self.assertEqual([(a["lot_date"], a["qty"], a["unit_cost"]) for a in s2["allocations"]], [
            ("2026-12-02", 1, 500.0),
        ])

        # Партия от 03.12 (3 шт × 1000 ₽) остаётся нетронутой!
        prod_a_drill = get_product_drilldown(self.conn, 1)
        lot_03 = next(l for l in prod_a_drill["lots"] if l["lot_date"] == "2026-12-03")
        self.assertEqual(lot_03["remaining_qty"], 3)
        self.assertEqual(lot_03["remaining_value"], 3000.0)

        # Инвариант сохраняется: закупки 7800 == списано 3000 + остатки 4800
        self.assertTrue(dash["invariant"]["is_balanced"])
        self.assertEqual(dash["invariant"]["purchased_value"], 7800.0)
        self.assertEqual(dash["invariant"]["allocated_value"], 3000.0)
        self.assertEqual(dash["invariant"]["remaining_value"], 4800.0)

    def test_06_single_sale_splits_across_three_lots(self) -> None:
        """6) Сплит одной продажи сразу через 3 партии закупки."""
        r1 = add_receipt(
            self.conn,
            {
                "new_product_name": "Товар В",
                "sku": "SKU-C",
                "lot_date": "2026-12-01",
                "qty": 2,
                "unit_cost": 100.0,
            },
        )
        pid = r1["product_id"]
        add_receipt(self.conn, {"product_id": pid, "lot_date": "2026-12-02", "qty": 3, "unit_cost": 150.0})
        add_receipt(self.conn, {"product_id": pid, "lot_date": "2026-12-03", "qty": 4, "unit_cost": 200.0})

        sale = add_sale(
            self.conn,
            {
                "product_id": pid,
                "marketplace": "OZON",
                "sale_date": "2026-12-05",
                "qty": 7,
                "unit_price": 400.0,
                "commission": 280.0,
                "logistics": 120.0,
            },
        )

        # Ожидаем списание: 2×100 + 3×150 + 2×200 = 200 + 450 + 400 = 1050 ₽
        self.assertEqual(sale["cogs_total"], 1050.0)
        self.assertEqual(sale["revenue_total"], 2800.0)
        self.assertEqual(sale["gross_profit"], 1750.0)
        self.assertEqual(sale["expenses_total"], 400.0)
        self.assertEqual(sale["net_profit"], 1350.0)
        self.assertEqual([(a["qty"], a["unit_cost"], a["total_cost"]) for a in sale["allocations"]], [
            (2, 100.0, 200.0),
            (3, 150.0, 450.0),
            (2, 200.0, 400.0),
        ])

        drill = get_product_drilldown(self.conn, pid)
        self.assertEqual([l["remaining_qty"] for l in drill["lots"]], [0, 0, 2])
        inv = run_reporting_query(self.conn, "stock_balance_invariant")[0]
        self.assertEqual(inv["is_balanced"], 1)

    def test_07_insufficient_stock_validation_and_rollback(self) -> None:
        """7) Отклонение продажи сверх остатка и продажи задним числом ДО поступления."""
        before_dash = get_dashboard(self.conn)

        # Сценарий A: продажа сверх остатка (у Товара А остался 1 шт, просим 2)
        with self.assertRaises(InsufficientStockError) as ctx_over:
            add_sale(
                self.conn,
                {
                    "product_id": 1,
                    "marketplace": "OZON",
                    "sale_date": "2026-12-08",
                    "qty": 2,
                    "unit_price": 1500.0,
                    "commission": 100.0,
                },
            )
        self.assertEqual(ctx_over.exception.product_id, 1)
        self.assertEqual(ctx_over.exception.requested_qty, 2)
        self.assertEqual(ctx_over.exception.available_qty, 1)
        self.assertEqual(ctx_over.exception.deficit_qty, 1)

        # Сценарий B: продажа датой ДО первого поступления (2026-11-30 < 2026-12-01)
        with self.assertRaises(InsufficientStockError) as ctx_early:
            add_sale(
                self.conn,
                {
                    "product_id": 1,
                    "marketplace": "WB",
                    "sale_date": "2026-11-30",
                    "qty": 1,
                    "unit_price": 1500.0,
                },
            )
        self.assertEqual(ctx_early.exception.available_qty, 0)
        self.assertEqual(ctx_early.exception.deficit_qty, 1)

        # База данных не должна измениться (полный rollback обеих транзакций)
        after_dash = get_dashboard(self.conn)
        self.assertEqual(after_dash["kpi"], before_dash["kpi"])
        self.assertEqual(len(after_dash["sales"]), 3)
        exp_count = self.conn.execute("SELECT COUNT(*) FROM marketplace_expenses").fetchone()[0]
        self.assertEqual(exp_count, 9)

    def test_08_period_and_marketplace_filtering(self) -> None:
        """8) Фильтрация по периоду (05.12–06.12) и маркетплейсу (WB)."""
        period_dash = get_dashboard(self.conn, date_from="2026-12-05", date_to="2026-12-06")
        self.assertEqual(period_dash["kpi"]["sales_count"], 2)
        self.assertEqual(period_dash["kpi"]["revenue"], 4500.0)
        self.assertEqual(period_dash["kpi"]["cogs"], 2800.0)
        self.assertEqual(period_dash["kpi"]["gross_profit"], 1700.0)
        self.assertEqual(period_dash["kpi"]["expenses_total"], 850.0)
        self.assertEqual(period_dash["kpi"]["net_profit"], 850.0)
        # Складские остатки отображают текущее состояние склада
        self.assertEqual(period_dash["kpi"]["stock_value"], 2800.0)

        wb_dash = get_dashboard(self.conn, marketplace="WB")
        self.assertEqual(wb_dash["kpi"]["sales_count"], 1)
        self.assertEqual(wb_dash["kpi"]["revenue"], 1500.0)
        self.assertEqual(wb_dash["kpi"]["cogs"], 1000.0)
        self.assertEqual(wb_dash["kpi"]["expenses_total"], 300.0)
        self.assertEqual(wb_dash["kpi"]["net_profit"], 200.0)
        self.assertEqual(wb_dash["kpi"]["margin_pct"], 13.33)
        self.assertEqual(len(wb_dash["by_marketplace"]), 1)
        self.assertEqual(wb_dash["by_marketplace"][0]["marketplace"], "WB")

    def test_09_simulate_sync_idempotency_and_retro_scenarios(self) -> None:
        """9) Идемпотентность симуляции API (Ozon sale + WB retro receipt + WB retro expense)."""
        # Первый вызов ozon_batch -> применяется
        res1 = simulate_sync(self.conn, "ozon_batch")
        self.assertEqual(res1["status"], "applied")
        self.assertFalse(res1["duplicate"])
        self.assertEqual(res1["external_event_id"], "SYNC-OZON-20261208-01")

        dash1 = get_dashboard(self.conn)
        self.assertEqual(dash1["kpi"]["sales_count"], 4)
        self.assertEqual(dash1["kpi"]["revenue"], 8150.0)  # 6900 + 1250
        self.assertEqual(dash1["kpi"]["cogs"], 4600.0)     # 4000 + 600
        self.assertEqual(dash1["kpi"]["expenses_total"], 1520.0)  # 1290 + 230
        self.assertEqual(dash1["kpi"]["net_profit"], 2030.0)      # 1610 + 420

        # Повторный вызов -> duplicate_skipped без создания дублей
        res2 = simulate_sync(self.conn, "ozon_sale")
        self.assertEqual(res2["status"], "duplicate_skipped")
        self.assertTrue(res2["duplicate"])
        self.assertEqual(get_dashboard(self.conn)["kpi"]["sales_count"], 4)

        # Ретро-корректировка логистики WB (+40 ₽ на продажу 06.12)
        res_adj = simulate_sync(self.conn, "wb_retro_expense")
        self.assertEqual(res_adj["status"], "retro_recalculated")
        self.assertEqual(get_dashboard(self.conn)["kpi"]["net_profit"], 1990.0)
        self.assertEqual(simulate_sync(self.conn, "wb_retro_expense")["status"], "duplicate_skipped")

        # Ретро-поступление WB от 02.12 (Товар А 1 × 700 ₽) -> пересчёт FIFO
        res_retro = simulate_sync(self.conn, "wb_retro_receipt")
        self.assertEqual(res_retro["status"], "retro_recalculated")
        # Старая продажа 06.12 (1×1000) заменяется на 1×700 -> экономия COGS +300 ₽
        dash_final = get_dashboard(self.conn)
        self.assertEqual(dash_final["kpi"]["cogs"], 4300.0)
        self.assertEqual(dash_final["kpi"]["net_profit"], 2290.0)
        self.assertTrue(dash_final["invariant"]["is_balanced"])
        self.assertEqual(simulate_sync(self.conn, "wb_retro_receipt")["status"], "duplicate_skipped")

    def test_10_sql_reporting_queries_and_http_integration(self) -> None:
        """10) Прямое выполнение SQL-запросов и HTTP-интеграция полного цикла."""
        queries = load_reporting_queries()
        self.assertEqual(
            set(queries.keys()),
            {"pnl_by_product", "pnl_by_marketplace", "inventory_balances", "stock_balance_invariant"},
        )

        # Прямой запуск SQL-превью без декартова произведения между 3 расходами и продажами
        preview = get_sql_preview(self.conn)
        self.assertEqual(preview["query_name"], "pnl_by_product")
        self.assertEqual(preview["row_count"], 2)
        self.assertEqual(sum(r["revenue"] for r in preview["rows"]), 6900.0)
        self.assertEqual(sum(r["expenses_total"] for r in preview["rows"]), 1290.0)
        self.assertIn("WITH fifo_per_sale AS", preview["sql"])

        # Интеграционный тест поднятого ThreadingHTTPServer
        server = create_server("127.0.0.1", 0, db_path=self.db_path, quiet=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{server.server_address[1]}"

        def _request(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
            data = json.dumps(body).encode("utf-8") if body is not None else None
            headers = {"Content-Type": "application/json"} if body is not None else {}
            req = Request(f"{base_url}{path}", data=data, headers=headers, method=method)
            try:
                with urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except HTTPError as err:
                with err:
                    return err.code, json.loads(err.read().decode("utf-8"))

        def _request_raw(path: str) -> tuple[int, str, str]:
            try:
                with urlopen(f"{base_url}{path}", timeout=5) as resp:
                    return resp.status, resp.headers.get("Content-Type", ""), resp.read().decode("utf-8")
            except HTTPError as err:
                with err:
                    return err.code, err.headers.get("Content-Type", ""), err.read().decode("utf-8")

        try:
            st, health = _request("GET", "/api/health")
            self.assertEqual(st, 200)
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["products_count"], 2)

            st, dash = _request("GET", "/api/dashboard")
            self.assertEqual(st, 200)
            self.assertEqual(dash["kpi"]["net_profit"], 1610.0)
            self.assertEqual(dash["kpi"]["cogs_fifo"], 4000.0)
            self.assertEqual(dash["kpi"]["net_margin_pct"], 23.33)
            self.assertEqual(dash["kpi"]["inventory_value"], 2800.0)
            self.assertEqual(dash["kpi"]["inventory_units"], 4)
            self.assertEqual(dash["kpi"]["expenses_breakdown"]["commission"], 690.0)
            self.assertEqual(dash["invariant"]["total_purchased_value"], 6800.0)
            self.assertEqual(dash["invariant"]["total_allocated_cogs"], 4000.0)
            self.assertEqual(dash["invariant"]["total_remaining_inventory_value"], 2800.0)

            st, products_resp = _request("GET", "/api/products")
            self.assertEqual(st, 200)
            self.assertEqual(len(products_resp["products"]), 2)

            st, drill = _request("GET", "/api/sales/1/drilldown")
            self.assertEqual(st, 200)
            self.assertEqual(drill["sale"]["net_profit"], 650.0)

            st, _ = _request("GET", "/api/sales/999/drilldown")
            self.assertEqual(st, 404)

            st, p_drill = _request("GET", "/api/products/1/drilldown")
            self.assertEqual(st, 200)
            self.assertEqual(p_drill["product"]["sku"], "SKU-A")

            st, sql_resp = _request("GET", "/api/sql-preview?marketplace=OZON")
            self.assertEqual(st, 200)
            self.assertEqual(sum(r["revenue"] for r in sql_resp["rows"]), 5400.0)

            # Продажа сверх остатка -> 422
            st, err_resp = _request(
                "POST",
                "/api/sales",
                {
                    "product_id": 1,
                    "marketplace": "WB",
                    "sale_date": "2026-12-08",
                    "qty": 10,
                    "unit_price": 1500,
                },
            )
            self.assertEqual(st, 422)
            self.assertEqual(err_resp["error"], "insufficient_stock")
            self.assertEqual(err_resp["details"]["deficit_qty"], 9)

            # Новое поступление (создание нового SKU прямо через POST /api/receipts) -> 201
            st, rec_resp = _request(
                "POST",
                "/api/receipts",
                {
                    "new_product_name": "Товар Г",
                    "lot_date": "2026-12-08",
                    "qty": 4,
                    "unit_cost": 450,
                    "supplier_name": "Новый поставщик",
                },
            )
            self.assertEqual(st, 201)
            self.assertEqual(rec_resp["receipt"]["product_name"], "Товар Г")
            self.assertEqual(rec_resp["dashboard"]["kpi"]["stock_qty"], 8)

            # Симуляция синхронизации и повтор (идемпотентность) -> 200
            st, sync1 = _request("POST", "/api/simulate-sync", {"scenario": "ozon_batch"})
            self.assertEqual(st, 200)
            self.assertEqual(sync1["status"], "applied")
            st, sync2 = _request("POST", "/api/simulate-sync", {"scenario": "ozon_batch"})
            self.assertEqual(st, 200)
            self.assertEqual(sync2["status"], "duplicate_skipped")

            # Валидация некорректных запросов -> 400
            st, bad_resp = _request("POST", "/api/sales", {"product_id": 1, "marketplace": "OZON", "sale_date": "bad-date", "qty": 1, "unit_price": 100})
            self.assertEqual(st, 400)
            self.assertEqual(bad_resp["error"], "validation_error")

            # Раздача реальной статики из app/static/ (включая /static/*) и защита от path traversal
            st_html, ct_html, body_html = _request_raw("/")
            self.assertEqual(st_html, 200)
            self.assertIn("text/html", ct_html)
            self.assertIn("EXPIM", body_html)

            st_css, ct_css, _ = _request_raw("/static/styles.css")
            self.assertEqual(st_css, 200)
            self.assertIn("text/css", ct_css)

            st_js, ct_js, _ = _request_raw("/static/app.js")
            self.assertEqual(st_js, 200)
            self.assertIn("javascript", ct_js)

            st_trav, _, _ = _request_raw("/../TZ.md")
            self.assertIn(st_trav, (403, 404))
            st_trav2, _, _ = _request_raw("/static/../TZ.md")
            self.assertIn(st_trav2, (403, 404))

            # Сброс к контрольным данным ТЗ -> 200
            st, reset_resp = _request("POST", "/api/reset", {})
            self.assertEqual(st, 200)
            self.assertEqual(reset_resp["dashboard"]["kpi"]["revenue"], 6900.0)
            self.assertEqual(reset_resp["dashboard"]["kpi"]["net_profit"], 1610.0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def _start_http_server(self):
        server = create_server("127.0.0.1", 0, db_path=self.db_path, quiet=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        host, port = server.server_address
        return server, thread, host, port

    @staticmethod
    def _http_json(host: str, port: int, method: str, path: str, body: dict | None = None) -> tuple[int, dict, dict]:
        conn = HTTPConnection(host, port, timeout=5)
        try:
            headers = {"Content-Type": "application/json"} if body is not None else {}
            payload = json.dumps(body).encode("utf-8") if body is not None else None
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, json.loads(raw), resp_headers
        finally:
            conn.close()

    def test_11_sale_preview_fifo_retro_and_zero_mutation(self) -> None:
        """11) POST /api/sales/preview: расчёт FIFO, ретро-конфликт и гарантия 0 мутаций БД."""
        def _db_snapshot() -> tuple[int, int, int, int]:
            return (
                int(self.conn.execute("SELECT COUNT(*) FROM sales").fetchone()[0]),
                int(self.conn.execute("SELECT COUNT(*) FROM fifo_allocations").fetchone()[0]),
                int(self.conn.execute("SELECT COUNT(*) FROM marketplace_expenses").fetchone()[0]),
                int(self.conn.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0]),
            )

        before_counts = _db_snapshot()
        before_dash = get_dashboard(self.conn)

        server, thread, host, port = self._start_http_server()
        try:
            # 1) Ретро-продажа от 2026-12-02: доступна 1 шт из партии 01.12 (800 ₽), затрагивает продажу 05.12
            st, prev_02, _ = self._http_json(
                host,
                port,
                "POST",
                "/api/sales/preview",
                {
                    "product_id": 1,
                    "marketplace": "OZON",
                    "sale_date": "2026-12-02",
                    "qty": 1,
                    "unit_price": 1500.0,
                    "commission": 150.0,
                    "logistics": 50.0,
                    "advertising": 50.0,
                },
            )
            self.assertEqual(st, 200)
            self.assertTrue(prev_02["can_sell"])
            self.assertEqual(prev_02["available_qty"], 1)
            self.assertEqual(prev_02["revenue_total"], 1500.0)
            self.assertEqual(prev_02["cogs_fifo"], 800.0)
            self.assertEqual(prev_02["gross_profit"], 700.0)
            self.assertEqual(prev_02["expenses_total"], 250.0)
            self.assertEqual(prev_02["net_profit"], 450.0)
            self.assertEqual(prev_02["net_margin_pct"], 30.0)
            self.assertTrue(prev_02["retroactive"])
            self.assertEqual(prev_02["affected_sales_count"], 1)
            self.assertEqual(
                prev_02["allocations"],
                [{"lot_id": 1, "lot_date": "2026-12-01", "qty": 1, "unit_cost": 800.0, "total_cost": 800.0}],
            )
            self.assertIsInstance(prev_02["message"], str)

            # 2) Продажа ДО первого поступления (2026-11-30) -> 200 OK с can_sell=False
            st, prev_early, _ = self._http_json(
                host,
                port,
                "POST",
                "/api/sales/preview",
                {
                    "product_id": 1,
                    "marketplace": "WB",
                    "sale_date": "2026-11-30",
                    "qty": 1,
                    "unit_price": 1500.0,
                    "commission": 100.0,
                },
            )
            self.assertEqual(st, 200)
            self.assertFalse(prev_early["can_sell"])
            self.assertEqual(prev_early["error"], "insufficient_stock")
            self.assertEqual(prev_early["available_qty"], 0)
            self.assertEqual(prev_early["requested_qty"], 1)
            self.assertEqual(prev_early["deficit_qty"], 1)
            self.assertEqual(prev_early["conflict_date"], "2026-11-30")
            self.assertFalse(prev_early["is_retro_conflict"])
            self.assertEqual(prev_early["revenue_total"], 1500.0)
            self.assertEqual(prev_early["expenses_total"], 100.0)

            # 3) Ретро-конфликт: 2026-12-03 qty=2 (на 03.12 остаток 4, но ломает продажу от 06.12!)
            st, prev_retro_err, _ = self._http_json(
                host,
                port,
                "POST",
                "/api/sales/preview",
                {
                    "product_id": 1,
                    "marketplace": "WB",
                    "sale_date": "2026-12-03",
                    "qty": 2,
                    "unit_price": 1500.0,
                },
            )
            self.assertEqual(st, 200)
            self.assertFalse(prev_retro_err["can_sell"])
            self.assertEqual(prev_retro_err["error"], "insufficient_stock")
            self.assertEqual(prev_retro_err["available_qty"], 1)
            self.assertEqual(prev_retro_err["requested_qty"], 2)
            self.assertEqual(prev_retro_err["deficit_qty"], 1)
            self.assertEqual(prev_retro_err["conflict_date"], "2026-12-06")
            self.assertTrue(prev_retro_err["is_retro_conflict"])
            self.assertIn("2026-12-03", prev_retro_err["message"])
            self.assertIn("2026-12-06", prev_retro_err["message"])

            # 4) Превью на 2026-12-04 (qty=1) -> cogs_fifo=800, 100% совпадение с реальным add_sale
            payload_04 = {
                "product_id": 1,
                "marketplace": "OZON",
                "sale_date": "2026-12-04",
                "qty": 1,
                "unit_price": 1500.0,
                "commission": 150.0,
                "logistics": 50.0,
                "advertising": 25.0,
            }
            st, prev_04, _ = self._http_json(host, port, "POST", "/api/sales/preview", payload_04)
            self.assertEqual(st, 200)
            self.assertTrue(prev_04["can_sell"])
            self.assertEqual(prev_04["available_qty"], 1)
            self.assertEqual(prev_04["cogs_fifo"], 800.0)
            self.assertEqual(prev_04["net_profit"], 475.0)
            self.assertTrue(prev_04["retroactive"])
            self.assertEqual(prev_04["affected_sales_count"], 1)

            # Гарантия 0 мутаций после всех 4 превью
            self.assertEqual(_db_snapshot(), before_counts)
            self.assertEqual(get_dashboard(self.conn)["kpi"], before_dash["kpi"])

            # Реальное проведение той же продажи даёт идентичный расчёт
            actual_sale = add_sale(self.conn, payload_04)
            self.assertEqual(actual_sale["cogs_total"], prev_04["cogs_fifo"])
            self.assertEqual(actual_sale["gross_profit"], prev_04["gross_profit"])
            self.assertEqual(actual_sale["net_profit"], prev_04["net_profit"])
            self.assertEqual(actual_sale["margin_pct"], prev_04["net_margin_pct"])
            self.assertEqual(
                [(a["lot_id"], a["qty"], a["total_cost"]) for a in actual_sale["allocations"]],
                [(a["lot_id"], a["qty"], a["total_cost"]) for a in prev_04["allocations"]],
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_12_lot_drilldown_endpoint_and_contract(self) -> None:
        """12) GET /api/lots/2/drilldown: партия 03.12 (initial=3, remaining=1), 2 аллокации и проводки."""
        server, thread, host, port = self._start_http_server()
        try:
            st, data, _ = self._http_json(host, port, "GET", "/api/lots/2/drilldown")
            self.assertEqual(st, 200)

            lot = data["lot"]
            self.assertEqual(lot["lot_id"], 2)
            self.assertEqual(lot["id"], 2)
            self.assertEqual(lot["product_id"], 1)
            self.assertEqual(lot["sku"], "SKU-A")
            self.assertEqual(lot["product_name"], "Товар А")
            self.assertEqual(lot["lot_date"], "2026-12-03")
            self.assertEqual(lot["unit_cost"], 1000.0)
            self.assertEqual(lot["initial_qty"], 3)
            self.assertEqual(lot["remaining_qty"], 1)
            self.assertEqual(lot["allocated_qty"], 2)
            self.assertEqual(lot["initial_value"], 3000.0)
            self.assertEqual(lot["remaining_value"], 1000.0)
            self.assertEqual(lot["allocated_value"], 2000.0)
            self.assertEqual(lot["supplier_name"], "Поставщик №1")
            self.assertEqual(lot["document_ref"], "ПН-2026-002")
            self.assertEqual(lot["external_id"], "SEED-LOT-02")

            allocs = data["allocations"]
            self.assertEqual(len(allocs), 2)
            self.assertEqual(allocs[0]["sale_id"], 1)
            self.assertEqual(allocs[0]["sale_date"], "2026-12-05")
            self.assertEqual(allocs[0]["marketplace"], "OZON")
            self.assertEqual(allocs[0]["qty"], 1)
            self.assertEqual(allocs[0]["unit_cost"], 1000.0)
            self.assertEqual(allocs[0]["total_cost"], 1000.0)
            self.assertEqual(allocs[0]["unit_price"], 1500.0)
            self.assertEqual(allocs[0]["sale_revenue"], 3000.0)
            self.assertEqual(allocs[0]["sale_net_profit"], 650.0)
            self.assertEqual(allocs[0]["sale_margin_pct"], 21.67)

            self.assertEqual(allocs[1]["sale_id"], 2)
            self.assertEqual(allocs[1]["sale_date"], "2026-12-06")
            self.assertEqual(allocs[1]["marketplace"], "WB")
            self.assertEqual(allocs[1]["qty"], 1)
            self.assertEqual(allocs[1]["total_cost"], 1000.0)
            self.assertEqual(allocs[1]["sale_revenue"], 1500.0)
            self.assertEqual(allocs[1]["sale_net_profit"], 200.0)
            self.assertEqual(allocs[1]["sale_margin_pct"], 13.33)

            ledger = data["ledger_entries"]
            self.assertGreaterEqual(len(ledger), 3)
            entry_types = [e["entry_type"] for e in ledger]
            self.assertIn("purchase", entry_types)
            self.assertIn("cogs", entry_types)
            purchase_entry = next(e for e in ledger if e["entry_type"] == "purchase")
            self.assertEqual(purchase_entry["amount"], 3000.0)
            self.assertIsNone(purchase_entry["marketplace"])

            st_404, err_404, _ = self._http_json(host, port, "GET", "/api/lots/999/drilldown")
            self.assertEqual(st_404, 404)
            self.assertEqual(err_404["error"], "not_found")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_13_sql_preview_all_four_queries_and_unknown_400(self) -> None:
        """13) GET /api/sql-preview поддерживает все 4 запроса из reporting_queries.sql и 400 на неизвестный."""
        expected_queries = [
            "pnl_by_product",
            "pnl_by_marketplace",
            "inventory_balances",
            "stock_balance_invariant",
        ]
        server, thread, host, port = self._start_http_server()
        try:
            st, r_prod, _ = self._http_json(host, port, "GET", "/api/sql-preview?query=pnl_by_product")
            self.assertEqual(st, 200)
            self.assertEqual(r_prod["query_name"], "pnl_by_product")
            self.assertEqual(r_prod["available_queries"], expected_queries)
            self.assertEqual(r_prod["row_count"], 2)

            st, r_mkt, _ = self._http_json(host, port, "GET", "/api/sql-preview?query=pnl_by_marketplace&marketplace=WB")
            self.assertEqual(st, 200)
            self.assertEqual(r_mkt["query_name"], "pnl_by_marketplace")
            self.assertEqual(r_mkt["row_count"], 1)
            self.assertEqual(r_mkt["rows"][0]["marketplace"], "WB")
            self.assertEqual(r_mkt["rows"][0]["revenue"], 1500.0)

            # Проверка алиаса `name=`
            st, r_bal, _ = self._http_json(host, port, "GET", "/api/sql-preview?name=inventory_balances")
            self.assertEqual(st, 200)
            self.assertEqual(r_bal["query_name"], "inventory_balances")
            self.assertEqual(r_bal["row_count"], 3)

            st, r_inv, _ = self._http_json(host, port, "GET", "/api/sql-preview?query=stock_balance_invariant")
            self.assertEqual(st, 200)
            self.assertEqual(r_inv["query_name"], "stock_balance_invariant")
            self.assertEqual(r_inv["row_count"], 1)
            self.assertEqual(r_inv["rows"][0]["is_balanced"], 1)

            st_bad, err_bad, _ = self._http_json(host, port, "GET", "/api/sql-preview?query=unknown_sql")
            self.assertEqual(st_bad, 400)
            self.assertEqual(err_bad["error"], "validation_error")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_14_dashboard_by_marketplace_all_and_filtered_drilldowns(self) -> None:
        """14) GET /api/dashboard?marketplace=WB сохраняет by_marketplace_all (Ozon 5400/1410, WB 1500/200)."""
        server, thread, host, port = self._start_http_server()
        try:
            st, dash, _ = self._http_json(host, port, "GET", "/api/dashboard?marketplace=WB")
            self.assertEqual(st, 200)
            self.assertEqual(len(dash["by_marketplace"]), 1)
            self.assertEqual(dash["by_marketplace"][0]["marketplace"], "WB")

            all_map = {row["marketplace"]: row for row in dash["by_marketplace_all"]}
            self.assertEqual(set(all_map.keys()), {"OZON", "WB"})
            self.assertEqual(all_map["OZON"]["revenue"], 5400.0)
            self.assertEqual(all_map["OZON"]["net_profit"], 1410.0)
            self.assertEqual(all_map["OZON"]["cogs_fifo"], 3000.0)
            self.assertEqual(all_map["OZON"]["units_sold"], 4)
            self.assertEqual(all_map["OZON"]["revenue_share_pct"], 78.26)
            self.assertEqual(all_map["WB"]["revenue"], 1500.0)
            self.assertEqual(all_map["WB"]["net_profit"], 200.0)
            self.assertEqual(all_map["WB"]["cogs_fifo"], 1000.0)
            self.assertEqual(all_map["WB"]["units_sold"], 1)
            self.assertEqual(all_map["WB"]["revenue_share_pct"], 21.74)

            # Проверка фильтрации ledger_entries в get_product_drilldown
            p_drill = get_product_drilldown(
                self.conn, 1, date_from="2026-12-06", date_to="2026-12-06", marketplace="WB"
            )
            self.assertIsNotNone(p_drill)
            for entry in p_drill["ledger_entries"]:
                self.assertEqual(entry["entry_date"], "2026-12-06")
                self.assertIn(entry["marketplace"], (None, "WB"))

            # Точный affected_sales_count в add_receipt: партия по той же цене 1000 ₽ не меняет COGS продаж
            rec_same_cost = add_receipt(
                self.conn,
                {"product_id": 1, "lot_date": "2026-12-02", "qty": 1, "unit_cost": 1000.0},
            )
            self.assertTrue(rec_same_cost["retroactive"])
            self.assertEqual(rec_same_cost["affected_sales_count"], 0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_15_security_edge_inputs_methods_and_payload_limit(self) -> None:
        """15) Безопасность и граничные вводы: /%00, qty='+-1', sku=12345, from>to, 405, 413."""
        server, thread, host, port = self._start_http_server()
        try:
            st, err, _ = self._http_json(host, port, "GET", "/%00")
            self.assertEqual(st, 400)
            self.assertEqual(err["error"], "validation_error")

            st, err, _ = self._http_json(host, port, "GET", "/api/%00")
            self.assertEqual(st, 400)
            self.assertEqual(err["error"], "validation_error")

            for bad_qty in ("+-1", "--1"):
                st, err, _ = self._http_json(
                    host,
                    port,
                    "POST",
                    "/api/sales",
                    {
                        "product_id": 1,
                        "marketplace": "OZON",
                        "sale_date": "2026-12-08",
                        "qty": bad_qty,
                        "unit_price": 1500.0,
                    },
                )
                self.assertEqual(st, 400)
                self.assertEqual(err["error"], "validation_error")

            st, err, _ = self._http_json(
                host,
                port,
                "POST",
                "/api/receipts",
                {
                    "new_product_name": "Товар Числовой SKU",
                    "sku": 12345,
                    "lot_date": "2026-12-08",
                    "qty": 2,
                    "unit_cost": 500.0,
                },
            )
            self.assertEqual(st, 400)
            self.assertEqual(err["error"], "validation_error")

            st, err, _ = self._http_json(host, port, "GET", "/api/dashboard?from=2026-12-10&to=2026-12-01")
            self.assertEqual(st, 400)
            self.assertEqual(err["error"], "validation_error")

            for method in ("DELETE", "PUT", "PATCH"):
                st, err, hdrs = self._http_json(host, port, method, "/api/sales")
                self.assertEqual(st, 405)
                self.assertEqual(err["error"], "method_not_allowed")
                self.assertEqual(hdrs.get("allow"), "GET, POST")

            # 413 Payload Too Large при превышении _MAX_BODY_BYTES
            raw_conn = HTTPConnection(host, port, timeout=5)
            try:
                raw_conn.putrequest("POST", "/api/sales")
                raw_conn.putheader("Content-Type", "application/json")
                raw_conn.putheader("Content-Length", str(_MAX_BODY_BYTES + 100))
                raw_conn.endheaders()
                resp = raw_conn.getresponse()
                body_413 = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 413)
                self.assertEqual(body_413["error"], "payload_too_large")
            finally:
                raw_conn.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_16_concurrent_sqlite_connections_begin_immediate(self) -> None:
        """16) 8 параллельных прямых SQLite-соединений на последний 1 шт: 1 успех, 7 отказов, 0 locked."""
        workers = 8
        barrier = threading.Barrier(workers)
        results_lock = threading.Lock()
        successes: list[int] = []
        insufficient: list[str] = []
        unexpected: list[Exception] = []

        def _worker(idx: int) -> None:
            local_conn = get_connection(self.db_path)
            try:
                barrier.wait(timeout=5)
                sale = add_sale(
                    local_conn,
                    {
                        "product_id": 1,
                        "marketplace": "OZON",
                        "sale_date": "2026-12-08",
                        "qty": 1,
                        "unit_price": 1500.0,
                        "external_order_id": f"CONCURRENT-ORD-{idx}",
                    },
                )
                with results_lock:
                    successes.append(sale["id"])
            except InsufficientStockError as exc:
                with results_lock:
                    insufficient.append(str(exc))
            except Exception as exc:
                with results_lock:
                    unexpected.append(exc)
            finally:
                local_conn.close()

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        self.assertEqual(unexpected, [], f"Неожиданные ошибки конкурентного доступа: {unexpected!r}")
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(insufficient), 7)

        inv = run_reporting_query(self.conn, "stock_balance_invariant")[0]
        self.assertEqual(inv["qty_diff"], 0)
        self.assertEqual(inv["value_diff"], 0.0)
        self.assertEqual(inv["is_balanced"], 1)
        prod_a = next(p for p in get_products(self.conn) if p["id"] == 1)
        self.assertEqual(prod_a["stock_qty"], 0)

    def test_17_unallocated_expenses_and_returned_cancelled_sales_pnl(self) -> None:
        """17) Общекабинетный расход + возврат с обратной логистикой + отмена: консистентность P&L и журнала."""
        # 1) Общекабинетный штраф WB без привязки к sale_id и product_id
        self.conn.execute(
            """
            INSERT INTO marketplace_expenses
                (sale_id, product_id, marketplace, expense_date, category, amount, external_id, note)
            VALUES (NULL, NULL, 'WB', '2026-12-06', 'penalty', 250.0, 'UNALLOC-WB-01', 'Штраф за хранение WB')
            """
        )
        self.conn.commit()

        # 2) Возврат с обратной логистикой 120 ₽
        ret_sale = add_sale(
            self.conn,
            {
                "product_id": 1,
                "marketplace": "WB",
                "sale_date": "2026-12-07",
                "qty": 1,
                "unit_price": 1500.0,
                "logistics": 120.0,
                "status": "returned",
            },
        )
        self.assertEqual(ret_sale["revenue_total"], 0.0)
        self.assertEqual(ret_sale["cogs_total"], 0.0)
        self.assertEqual(ret_sale["expenses_total"], 120.0)
        self.assertEqual(ret_sale["net_profit"], -120.0)
        self.assertEqual(ret_sale["margin_pct"], 0.0)
        self.assertTrue(ret_sale["excluded_from_pnl"])
        self.assertEqual(ret_sale["original_revenue_total"], 1500.0)

        ret_drill = get_sale_drilldown(self.conn, ret_sale["id"])
        self.assertIsNotNone(ret_drill)
        self.assertEqual(ret_drill["sale"]["revenue_total"], 0.0)
        self.assertEqual(ret_drill["sale"]["cogs_total"], 0.0)
        self.assertEqual(ret_drill["sale"]["net_profit"], -120.0)
        self.assertTrue(ret_drill["sale"]["excluded_from_pnl"])
        self.assertEqual(ret_drill["sale"]["original_revenue_total"], 1500.0)

        # 3) Отменённая продажа от 2026-12-20 с комиссией 300 ₽ (полностью исключена из P&L и bounds)
        canc_sale = add_sale(
            self.conn,
            {
                "product_id": 1,
                "marketplace": "OZON",
                "sale_date": "2026-12-20",
                "qty": 1,
                "unit_price": 1500.0,
                "commission": 300.0,
                "status": "cancelled",
            },
        )
        self.assertEqual(canc_sale["revenue_total"], 0.0)
        self.assertEqual(canc_sale["cogs_total"], 0.0)
        self.assertEqual(canc_sale["expenses_total"], 0.0)
        self.assertEqual(canc_sale["net_profit"], 0.0)
        self.assertTrue(canc_sale["excluded_from_pnl"])

        canc_drill = get_sale_drilldown(self.conn, canc_sale["id"])
        self.assertIsNotNone(canc_drill)
        self.assertEqual(canc_drill["sale"]["revenue_total"], 0.0)
        self.assertEqual(canc_drill["sale"]["expenses_total"], 0.0)
        self.assertEqual(canc_drill["sale"]["net_profit"], 0.0)
        self.assertTrue(canc_drill["sale"]["excluded_from_pnl"])
        self.assertEqual(canc_drill["ledger_entries"], [])

        # Повторный пересчёт FIFO не плодит дубли в ledger_entries
        recalculate_fifo(self.conn)
        recalculate_fifo(self.conn)
        unalloc_ledger = self.conn.execute(
            """
            SELECT amount, marketplace, entry_type
            FROM ledger_entries
            WHERE reference_table = 'marketplace_expenses' AND product_id IS NULL
            """
        ).fetchall()
        self.assertEqual(len(unalloc_ledger), 1)
        self.assertEqual(unalloc_ledger[0]["amount"], 250.0)
        self.assertEqual(unalloc_ledger[0]["marketplace"], "WB")

        # Сверка P&L: SUM(by_product.net_profit) == KPI.net_profit
        dash = get_dashboard(self.conn)
        self.assertEqual(dash["kpi"]["net_profit"], 1240.0)  # 1610 - 250 - 120
        self.assertEqual(dash["kpi"]["expenses_total"], 1660.0)  # 1290 + 250 + 120
        self.assertEqual(round(sum(r["net_profit"] for r in dash["by_product"]), 2), dash["kpi"]["net_profit"])
        self.assertEqual(round(sum(r["expenses_total"] for r in dash["by_product"]), 2), dash["kpi"]["expenses_total"])

        unalloc_row = next((r for r in dash["by_product"] if r["sku"] == "UNALLOCATED"), None)
        self.assertIsNotNone(unalloc_row)
        self.assertEqual(unalloc_row["product_id"], 0)
        self.assertEqual(unalloc_row["expenses_total"], 250.0)
        self.assertEqual(unalloc_row["net_profit"], -250.0)
        self.assertEqual(unalloc_row["stock_qty"], 0)

        # Отменённая продажа от 2026-12-20 не должна сдвигать max_date
        self.assertEqual(dash["filters"]["max_date"], "2026-12-07")

        # На срезе OZON общекабинетных расходов WB нет -> строки UNALLOCATED быть не должно
        ozon_dash = get_dashboard(self.conn, marketplace="OZON")
        self.assertFalse(any(r["sku"] == "UNALLOCATED" for r in ozon_dash["by_product"]))
        self.assertEqual(
            round(sum(r["net_profit"] for r in ozon_dash["by_product"]), 2),
            ozon_dash["kpi"]["net_profit"],
        )

    def test_18_property_based_fuzzer_100_random_ops_fifo_invariant(self) -> None:
        """18) Property-based фаззер: 100 случайных операций (копейки, ретро, дефицит) -> value_diff == 0.0."""
        rng = random.Random(202612)
        product_ids = [1, 2]
        created = add_receipt(
            self.conn,
            {
                "new_product_name": "Товар Фаззер",
                "sku": "SKU-FUZZ",
                "lot_date": "2026-12-01",
                "qty": 5,
                "unit_cost": 333.33,
            },
        )
        product_ids.append(created["product_id"])

        receipt_ops = 0
        sale_ok_ops = 0
        sale_deficit_ops = 0

        for step in range(100):
            pid = rng.choice(product_ids)
            day = rng.randint(1, 28)
            op_date = f"2026-12-{day:02d}"
            op_kind = rng.choices(["receipt", "sale"], weights=[45, 55], k=1)[0]

            if op_kind == "receipt":
                qty = rng.randint(1, 8)
                unit_cost = round(rng.uniform(0.01, 2500.99), 2)
                add_receipt(
                    self.conn,
                    {
                        "product_id": pid,
                        "lot_date": op_date,
                        "qty": qty,
                        "unit_cost": unit_cost,
                        "document_ref": f"FUZZ-R-{step}",
                    },
                )
                receipt_ops += 1
            else:
                qty = rng.randint(1, 6)
                unit_price = round(rng.uniform(50.01, 4999.99), 2)
                payload = {
                    "product_id": pid,
                    "marketplace": rng.choice(["OZON", "WB"]),
                    "sale_date": op_date,
                    "qty": qty,
                    "unit_price": unit_price,
                    "commission": round(rng.uniform(0.0, 250.99), 2),
                    "logistics": round(rng.uniform(0.0, 120.55), 2),
                    "advertising": round(rng.uniform(0.0, 99.95), 2),
                }
                preview = preview_sale(self.conn, payload)
                if preview["can_sell"]:
                    sale = add_sale(self.conn, payload)
                    self.assertEqual(sale["cogs_total"], preview["cogs_fifo"])
                    self.assertEqual(sale["net_profit"], preview["net_profit"])
                    sale_ok_ops += 1
                else:
                    with self.assertRaises(InsufficientStockError):
                        add_sale(self.conn, payload)
                    sale_deficit_ops += 1

            # Бухгалтерский инвариант обязан держаться на каждом шаге без копеечного дрейфа
            inv = run_reporting_query(self.conn, "stock_balance_invariant")[0]
            self.assertEqual(inv["qty_diff"], 0, f"qty_diff != 0 на шаге {step}: {inv}")
            self.assertEqual(inv["value_diff"], 0.0, f"value_diff != 0.0 на шаге {step}: {inv}")
            self.assertEqual(inv["is_balanced"], 1, f"is_balanced != 1 на шаге {step}: {inv}")

        self.assertGreater(receipt_ops, 20)
        self.assertGreater(sale_ok_ops, 15)
        self.assertGreater(sale_deficit_ops, 0)

        dash = get_dashboard(self.conn)
        self.assertTrue(dash["invariant"]["is_balanced"])
        self.assertEqual(
            round(sum(r["net_profit"] for r in dash["by_product"]), 2),
            dash["kpi"]["net_profit"],
        )
        self.assertEqual(
            round(sum(r["net_profit"] for r in dash["by_marketplace"]), 2),
            dash["kpi"]["net_profit"],
        )


if __name__ == "__main__":
    unittest.main()
