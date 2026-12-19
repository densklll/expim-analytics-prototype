-- Именованные SQL-запросы управленческой отчётности ООО «Экспим-Консалт»
-- Формат блоков `-- name: <query_name>` позволяет Python-слою загружать и исполнять
-- эти же запросы напрямую без дублирования SQL в коде приложения.

-- name: pnl_by_product
-- Отчёт P&L и товарные остатки в разрезе товаров за период :date_from .. :date_to
-- с фильтром по маркетплейсу :marketplace ('ALL', 'OZON', 'WB').
-- Продажи (включая FIFO-аллокации) и расходы агрегируются в независимых CTE,
-- что полностью исключает декартово произведение (раздувание выручки/расходов).
WITH fifo_per_sale AS (
    SELECT
        fa.sale_id,
        ROUND(COALESCE(SUM(fa.total_cost), 0.0), 2) AS fifo_cogs
    FROM fifo_allocations fa
    GROUP BY fa.sale_id
),
sales_agg AS (
    SELECT
        s.product_id,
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
    GROUP BY s.product_id
),
expenses_agg AS (
    SELECT
        COALESCE(e.product_id, s.product_id) AS product_id,
        ROUND(COALESCE(SUM(CASE WHEN e.category = 'commission' THEN e.amount ELSE 0.0 END), 0.0), 2) AS commission_expense,
        ROUND(COALESCE(SUM(CASE WHEN e.category = 'logistics' THEN e.amount ELSE 0.0 END), 0.0), 2) AS logistics_expense,
        ROUND(COALESCE(SUM(CASE WHEN e.category = 'advertising' THEN e.amount ELSE 0.0 END), 0.0), 2) AS advertising_expense,
        ROUND(COALESCE(SUM(CASE WHEN e.category IN ('storage', 'penalty', 'other') THEN e.amount ELSE 0.0 END), 0.0), 2) AS other_expense,
        ROUND(COALESCE(SUM(e.amount), 0.0), 2) AS expenses_total
    FROM marketplace_expenses e
    LEFT JOIN sales s ON s.id = e.sale_id
    WHERE (e.sale_id IS NULL OR s.status != 'cancelled')
      AND COALESCE(e.product_id, s.product_id) IS NOT NULL
      AND (:date_from IS NULL OR :date_from = '' OR e.expense_date >= :date_from)
      AND (:date_to IS NULL OR :date_to = '' OR e.expense_date <= :date_to)
      AND (:marketplace IS NULL OR :marketplace = '' OR :marketplace = 'ALL' OR e.marketplace = :marketplace)
    GROUP BY COALESCE(e.product_id, s.product_id)
),
unallocated_expenses AS (
    SELECT
        ROUND(COALESCE(SUM(CASE WHEN e.category = 'commission' THEN e.amount ELSE 0.0 END), 0.0), 2) AS commission_expense,
        ROUND(COALESCE(SUM(CASE WHEN e.category = 'logistics' THEN e.amount ELSE 0.0 END), 0.0), 2) AS logistics_expense,
        ROUND(COALESCE(SUM(CASE WHEN e.category = 'advertising' THEN e.amount ELSE 0.0 END), 0.0), 2) AS advertising_expense,
        ROUND(COALESCE(SUM(CASE WHEN e.category IN ('storage', 'penalty', 'other') THEN e.amount ELSE 0.0 END), 0.0), 2) AS other_expense,
        ROUND(COALESCE(SUM(e.amount), 0.0), 2) AS expenses_total
    FROM marketplace_expenses e
    WHERE e.sale_id IS NULL
      AND e.product_id IS NULL
      AND (:date_from IS NULL OR :date_from = '' OR e.expense_date >= :date_from)
      AND (:date_to IS NULL OR :date_to = '' OR e.expense_date <= :date_to)
      AND (:marketplace IS NULL OR :marketplace = '' OR :marketplace = 'ALL' OR e.marketplace = :marketplace)
),
inventory_agg AS (
    SELECT
        l.product_id,
        COALESCE(SUM(l.initial_qty), 0) AS purchased_qty,
        ROUND(COALESCE(SUM(l.initial_qty * l.unit_cost), 0.0), 2) AS purchased_value,
        COALESCE(SUM(l.remaining_qty), 0) AS stock_qty,
        ROUND(COALESCE(SUM(l.remaining_qty * l.unit_cost), 0.0), 2) AS stock_value
    FROM inventory_lots l
    GROUP BY l.product_id
),
combined AS (
    SELECT
        p.id AS product_id,
        p.sku,
        p.name AS product_name,
        p.category,
        COALESCE(sa.sales_count, 0) AS sales_count,
        COALESCE(sa.sold_qty, 0) AS sold_qty,
        ROUND(COALESCE(sa.revenue, 0.0), 2) AS revenue,
        ROUND(COALESCE(sa.cogs, 0.0), 2) AS cogs,
        ROUND(COALESCE(sa.revenue, 0.0) - COALESCE(sa.cogs, 0.0), 2) AS gross_profit,
        ROUND(COALESCE(ea.commission_expense, 0.0), 2) AS commission_expense,
        ROUND(COALESCE(ea.logistics_expense, 0.0), 2) AS logistics_expense,
        ROUND(COALESCE(ea.advertising_expense, 0.0), 2) AS advertising_expense,
        ROUND(COALESCE(ea.other_expense, 0.0), 2) AS other_expense,
        ROUND(COALESCE(ea.expenses_total, 0.0), 2) AS expenses_total,
        ROUND(COALESCE(sa.revenue, 0.0) - COALESCE(sa.cogs, 0.0) - COALESCE(ea.expenses_total, 0.0), 2) AS net_profit,
        CASE
            WHEN COALESCE(sa.revenue, 0.0) > 0
            THEN ROUND((COALESCE(sa.revenue, 0.0) - COALESCE(sa.cogs, 0.0) - COALESCE(ea.expenses_total, 0.0)) * 100.0 / sa.revenue, 2)
            ELSE 0.0
        END AS margin_pct,
        COALESCE(ia.purchased_qty, 0) AS purchased_qty,
        ROUND(COALESCE(ia.purchased_value, 0.0), 2) AS purchased_value,
        COALESCE(ia.stock_qty, 0) AS stock_qty,
        ROUND(COALESCE(ia.stock_value, 0.0), 2) AS stock_value
    FROM products p
    LEFT JOIN sales_agg sa ON sa.product_id = p.id
    LEFT JOIN expenses_agg ea ON ea.product_id = p.id
    LEFT JOIN inventory_agg ia ON ia.product_id = p.id
    UNION ALL
    SELECT
        0 AS product_id,
        'UNALLOCATED' AS sku,
        'Общекабинетные расходы МП' AS product_name,
        'Кабинет МП' AS category,
        0 AS sales_count,
        0 AS sold_qty,
        0.0 AS revenue,
        0.0 AS cogs,
        0.0 AS gross_profit,
        ua.commission_expense,
        ua.logistics_expense,
        ua.advertising_expense,
        ua.other_expense,
        ua.expenses_total,
        ROUND(-ua.expenses_total, 2) AS net_profit,
        0.0 AS margin_pct,
        0 AS purchased_qty,
        0.0 AS purchased_value,
        0 AS stock_qty,
        0.0 AS stock_value
    FROM unallocated_expenses ua
    WHERE ua.expenses_total > 0
)
SELECT *
FROM combined
ORDER BY CASE WHEN product_id = 0 THEN 1 ELSE 0 END ASC, product_id ASC;

-- name: pnl_by_marketplace
-- Сводный отчёт эффективности в разрезе маркетплейсов за период :date_from .. :date_to
-- с опциональным фильтром :marketplace ('ALL', 'OZON', 'WB').
WITH marketplaces AS (
    SELECT 'OZON' AS marketplace
    UNION ALL
    SELECT 'WB' AS marketplace
),
fifo_per_sale AS (
    SELECT
        fa.sale_id,
        ROUND(COALESCE(SUM(fa.total_cost), 0.0), 2) AS fifo_cogs
    FROM fifo_allocations fa
    GROUP BY fa.sale_id
),
sales_agg AS (
    SELECT
        s.marketplace,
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
    GROUP BY s.marketplace
),
expenses_agg AS (
    SELECT
        e.marketplace,
        ROUND(COALESCE(SUM(CASE WHEN e.category = 'commission' THEN e.amount ELSE 0.0 END), 0.0), 2) AS commission_expense,
        ROUND(COALESCE(SUM(CASE WHEN e.category = 'logistics' THEN e.amount ELSE 0.0 END), 0.0), 2) AS logistics_expense,
        ROUND(COALESCE(SUM(CASE WHEN e.category = 'advertising' THEN e.amount ELSE 0.0 END), 0.0), 2) AS advertising_expense,
        ROUND(COALESCE(SUM(CASE WHEN e.category IN ('storage', 'penalty', 'other') THEN e.amount ELSE 0.0 END), 0.0), 2) AS other_expense,
        ROUND(COALESCE(SUM(e.amount), 0.0), 2) AS expenses_total
    FROM marketplace_expenses e
    LEFT JOIN sales s ON s.id = e.sale_id
    WHERE (e.sale_id IS NULL OR s.status != 'cancelled')
      AND (:date_from IS NULL OR :date_from = '' OR e.expense_date >= :date_from)
      AND (:date_to IS NULL OR :date_to = '' OR e.expense_date <= :date_to)
      AND (:marketplace IS NULL OR :marketplace = '' OR :marketplace = 'ALL' OR e.marketplace = :marketplace)
    GROUP BY e.marketplace
)
SELECT
    m.marketplace,
    COALESCE(sa.sales_count, 0) AS sales_count,
    COALESCE(sa.sold_qty, 0) AS sold_qty,
    ROUND(COALESCE(sa.revenue, 0.0), 2) AS revenue,
    ROUND(COALESCE(sa.cogs, 0.0), 2) AS cogs,
    ROUND(COALESCE(sa.revenue, 0.0) - COALESCE(sa.cogs, 0.0), 2) AS gross_profit,
    ROUND(COALESCE(ea.commission_expense, 0.0), 2) AS commission_expense,
    ROUND(COALESCE(ea.logistics_expense, 0.0), 2) AS logistics_expense,
    ROUND(COALESCE(ea.advertising_expense, 0.0), 2) AS advertising_expense,
    ROUND(COALESCE(ea.other_expense, 0.0), 2) AS other_expense,
    ROUND(COALESCE(ea.expenses_total, 0.0), 2) AS expenses_total,
    ROUND(COALESCE(sa.revenue, 0.0) - COALESCE(sa.cogs, 0.0) - COALESCE(ea.expenses_total, 0.0), 2) AS net_profit,
    CASE
        WHEN COALESCE(sa.revenue, 0.0) > 0
        THEN ROUND((COALESCE(sa.revenue, 0.0) - COALESCE(sa.cogs, 0.0) - COALESCE(ea.expenses_total, 0.0)) * 100.0 / sa.revenue, 2)
        ELSE 0.0
    END AS margin_pct
FROM marketplaces m
LEFT JOIN sales_agg sa ON sa.marketplace = m.marketplace
LEFT JOIN expenses_agg ea ON ea.marketplace = m.marketplace
WHERE (:marketplace IS NULL OR :marketplace = '' OR :marketplace = 'ALL' OR m.marketplace = :marketplace)
ORDER BY m.marketplace ASC;

-- name: inventory_balances
-- Остатки товаров и детализация открытых и закрытых партий FIFO.
SELECT
    l.id AS lot_id,
    l.product_id,
    p.sku,
    p.name AS product_name,
    l.lot_date,
    ROUND(l.unit_cost, 2) AS unit_cost,
    l.initial_qty,
    l.remaining_qty,
    (l.initial_qty - l.remaining_qty) AS allocated_qty,
    ROUND(l.initial_qty * l.unit_cost, 2) AS initial_value,
    ROUND(l.remaining_qty * l.unit_cost, 2) AS remaining_value,
    l.supplier_name,
    l.document_ref,
    l.external_id
FROM inventory_lots l
JOIN products p ON p.id = l.product_id
ORDER BY p.id ASC, l.lot_date ASC, l.id ASC;

-- name: stock_balance_invariant
-- Проверка бухгалтерского инварианта склада:
-- Σ закупок == Σ списанного FIFO + Σ текущих остатков (в штуках и в рублях).
WITH purchases AS (
    SELECT
        COALESCE(SUM(initial_qty), 0) AS purchased_qty,
        ROUND(COALESCE(SUM(initial_qty * unit_cost), 0.0), 2) AS purchased_value
    FROM inventory_lots
),
allocated AS (
    SELECT
        COALESCE(SUM(fa.qty), 0) AS allocated_qty,
        ROUND(COALESCE(SUM(fa.total_cost), 0.0), 2) AS allocated_value
    FROM fifo_allocations fa
    JOIN sales s ON s.id = fa.sale_id
    WHERE s.status = 'completed'
),
remaining AS (
    SELECT
        COALESCE(SUM(remaining_qty), 0) AS remaining_qty,
        ROUND(COALESCE(SUM(remaining_qty * unit_cost), 0.0), 2) AS remaining_value
    FROM inventory_lots
)
SELECT
    p.purchased_qty,
    a.allocated_qty,
    r.remaining_qty,
    (p.purchased_qty - (a.allocated_qty + r.remaining_qty)) AS qty_diff,
    p.purchased_value,
    a.allocated_value,
    r.remaining_value,
    ROUND(p.purchased_value - (a.allocated_value + r.remaining_value), 2) AS value_diff,
    CASE
        WHEN p.purchased_qty = (a.allocated_qty + r.remaining_qty)
         AND ABS(p.purchased_value - (a.allocated_value + r.remaining_value)) < 0.01
        THEN 1
        ELSE 0
    END AS is_balanced
FROM purchases p
CROSS JOIN allocated a
CROSS JOIN remaining r;
