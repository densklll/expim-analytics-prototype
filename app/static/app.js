import { hydrateIcons, iconSvg } from './icons.js';
import { renderWaterfallChart } from './charts.js';
import {
  escapeHtml,
  formatFullDate,
  formatMoney,
  formatNumber,
  formatPercent,
  formatPeriodTitle,
  formatShortDate,
  highlightSql,
  marketplaceLabel
} from './format.js';

const DEFAULT_FROM = '2026-12-01';
const DEFAULT_TO = '2026-12-07';

const state = {
  view: 'overview',
  filters: {
    from: '',
    to: '',
    marketplace: 'ALL'
  },
  activePreset: 'all',
  lotsFilter: 'all',
  minKnownDate: DEFAULT_FROM,
  maxKnownDate: DEFAULT_TO,
  sqlQuery: 'pnl_by_product',
  dashboard: null,
  products: [],
  sqlPreview: null,
  lastSyncResult: null,
  lastDrawerFocus: null,
  lastModalFocus: null,
  drawer: {
    open: false,
    mode: null,
    selectedSaleId: null,
    selectedProductId: null,
    selectedLotId: null
  }
};

let salePreviewSeq = 0;
let salePreviewTimer = null;

// ---------------- Field Adapters ----------------

function getProductId(p) {
  return p?.product_id ?? p?.id;
}

function getProductName(p) {
  return p?.product_name ?? p?.name ?? p?.title ?? 'Товар';
}

function getProductExtMeta(p) {
  const parts = [];
  const sku = p?.sku ?? p?.internal_sku ?? '';
  if (sku) parts.push(sku);

  let ozonId = p?.ozon_id ?? p?.external_ozon_id ?? p?.ozon_sku ?? '';
  let wbId = p?.wb_id ?? p?.external_wb_id ?? p?.wb_nm_id ?? '';

  if (Array.isArray(p?.listings)) {
    for (const item of p.listings) {
      const mp = String(item?.marketplace || '').toUpperCase();
      const extVal = item?.external_product_id || item?.external_offer_id || '';
      if (mp === 'OZON' && !ozonId && extVal) ozonId = extVal;
      if ((mp === 'WB' || mp === 'WILDBERRIES') && !wbId && extVal) wbId = extVal;
    }
  }

  if (p?.external_ids) {
    if (Array.isArray(p.external_ids)) {
      for (const item of p.external_ids) {
        const mp = String(item?.marketplace || '').toUpperCase();
        if (mp === 'OZON' && !ozonId) ozonId = item.external_id || item.id || '';
        if ((mp === 'WB' || mp === 'WILDBERRIES') && !wbId) wbId = item.external_id || item.id || '';
      }
    } else if (typeof p.external_ids === 'object') {
      ozonId = ozonId || p.external_ids.OZON || p.external_ids.ozon || '';
      wbId = wbId || p.external_ids.WB || p.external_ids.wb || '';
    }
  }

  if (ozonId) parts.push(`Ozon: ${ozonId}`);
  if (wbId) parts.push(`WB: ${wbId}`);
  return parts.join(' · ');
}

function getLotFields(l) {
  const initialQty = Number(l?.initial_qty ?? l?.qty_initial ?? l?.qty ?? l?.received_qty ?? 0);
  const remainingQty = Number(l?.remaining_qty ?? l?.qty_remaining ?? l?.available_qty ?? 0);
  const unitCost = Number(l?.unit_cost ?? l?.cost ?? 0);
  return {
    id: l?.id ?? l?.lot_id ?? '—',
    date: l?.lot_date ?? l?.receipt_date ?? l?.date ?? '',
    product_id: l?.product_id,
    product_name: l?.product_name ?? l?.product ?? 'Товар',
    sku: l?.sku ?? '',
    initial_qty: initialQty,
    remaining_qty: remainingQty,
    unit_cost: unitCost,
    initial_value: Number(l?.initial_value ?? initialQty * unitCost),
    remaining_value: Number(l?.remaining_value ?? remainingQty * unitCost),
    supplier_name: l?.supplier_name ?? l?.supplier ?? '',
    document_ref: l?.document_ref ?? l?.doc_ref ?? ''
  };
}

function getSaleFields(s) {
  const qty = Number(s?.qty ?? s?.quantity ?? 0);
  const unitPrice = Number(s?.unit_price ?? s?.price ?? 0);
  const revenue = Number(s?.revenue_total ?? s?.revenue ?? qty * unitPrice);
  const cogs = Number(s?.cogs_total ?? s?.cogs_fifo ?? s?.cogs ?? 0);
  const expObj = s?.expenses_breakdown || s?.expenses || {};
  const commission = Number(s?.commission_expense ?? s?.commission ?? expObj.commission ?? 0);
  const logistics = Number(s?.logistics_expense ?? s?.logistics ?? expObj.logistics ?? 0);
  const advertising = Number(s?.advertising_expense ?? s?.advertising ?? expObj.advertising ?? 0);
  const other = Number(s?.other_expense ?? s?.other ?? s?.other_expenses ?? expObj.other ?? 0);
  const expensesTotal = Number(
    s?.expenses_total ??
    (typeof s?.expenses === 'number' ? s.expenses : expObj.total) ??
    (commission + logistics + advertising + other)
  );
  const netProfit = Number(s?.net_profit ?? s?.profit ?? (revenue - cogs - expensesTotal));
  const netMargin = Number(s?.net_margin_pct ?? s?.margin_pct ?? (revenue > 0 ? (netProfit / revenue) * 100 : 0));

  return {
    id: s?.id ?? s?.sale_id,
    date: s?.sale_date ?? s?.date ?? '',
    marketplace: String(s?.marketplace ?? s?.channel ?? '').toUpperCase(),
    product_id: s?.product_id,
    product_name: s?.product_name ?? s?.product ?? 'Товар',
    sku: s?.sku ?? '',
    qty,
    unit_price: unitPrice,
    revenue,
    cogs_fifo: cogs,
    gross_profit: Number(s?.gross_profit ?? (revenue - cogs)),
    commission,
    logistics,
    advertising,
    other,
    expenses_total: expensesTotal,
    net_profit: netProfit,
    net_margin_pct: netMargin,
    allocations: Array.isArray(s?.allocations) ? s.allocations : []
  };
}

function getAllocationFields(a) {
  const qty = Number(a?.qty ?? a?.allocated_qty ?? 0);
  const unitCost = Number(a?.unit_cost ?? a?.cost ?? 0);
  return {
    lot_id: a?.lot_id ?? a?.receipt_lot_id ?? a?.id ?? '—',
    lot_date: a?.lot_date ?? a?.receipt_date ?? a?.date ?? '',
    qty,
    unit_cost: unitCost,
    total_cost: Number(a?.total_cost ?? a?.cogs ?? a?.amount ?? qty * unitCost),
    supplier_name: a?.supplier_name ?? a?.supplier ?? '',
    document_ref: a?.document_ref ?? a?.doc_ref ?? ''
  };
}

// ---------------- Network Helpers ----------------

async function apiJson(url, options = {}) {
  const res = await fetch(url, {
    headers: {
      'Content-Type': 'application/json',
      ...(options.headers || {})
    },
    ...options
  });

  const contentType = res.headers.get('content-type') || '';
  let data = null;
  if (contentType.includes('application/json')) {
    data = await res.json();
  } else {
    const txt = await res.text();
    data = txt ? { detail: txt } : null;
  }

  if (!res.ok) {
    const errMsg =
      data?.message ||
      (typeof data?.detail === 'string' ? data.detail : null) ||
      (Array.isArray(data?.detail) ? data.detail.map((d) => d.msg).join('; ') : null) ||
      data?.error ||
      `Ошибка сервера (${res.status})`;
    const err = new Error(errMsg);
    err.status = res.status;
    err.payload = data;
    throw err;
  }

  return data;
}

function buildFilterQuery(filters = state.filters) {
  const params = new URLSearchParams();
  if (filters.from) params.set('from', filters.from);
  if (filters.to) params.set('to', filters.to);
  if (filters.marketplace) params.set('marketplace', filters.marketplace);
  return params.toString();
}

function buildSqlQueryString(filters = state.filters) {
  const params = new URLSearchParams();
  params.set('query', state.sqlQuery || 'pnl_by_product');
  if (filters.from) params.set('from', filters.from);
  if (filters.to) params.set('to', filters.to);
  if (filters.marketplace) params.set('marketplace', filters.marketplace);
  return params.toString();
}

function isIsoDate(val) {
  return typeof val === 'string' && /^\d{4}-\d{2}-\d{2}/.test(val);
}

function trackMaxDateFromDashboard(dash) {
  if (!dash) return;
  const f = dash.filters || {};

  // Authoritative DB date bounds from backend filters
  if (isIsoDate(f.min_date)) {
    state.minKnownDate = f.min_date.slice(0, 10);
  }
  if (isIsoDate(f.max_date)) {
    state.maxKnownDate = f.max_date.slice(0, 10);
  }

  let minDate = state.minKnownDate || '';
  let maxDate = state.maxKnownDate || '';

  const checkDate = (d) => {
    if (isIsoDate(d)) {
      const iso = d.slice(0, 10);
      if (!minDate || iso < minDate) minDate = iso;
      if (!maxDate || iso > maxDate) maxDate = iso;
    }
  };
  for (const s of dash.sales || []) checkDate(s.sale_date ?? s.date);
  for (const l of dash.inventory_lots || []) checkDate(l.lot_date ?? l.receipt_date ?? l.date);

  if (minDate) state.minKnownDate = minDate;
  if (maxDate) state.maxKnownDate = maxDate;

  // On initial load / reset (empty filters), populate active range from server bounds
  if (!state.filters.from) {
    state.filters.from = isIsoDate(f.min_date)
      ? f.min_date.slice(0, 10)
      : (isIsoDate(f.date_from) ? f.date_from.slice(0, 10) : (state.minKnownDate || DEFAULT_FROM));
  }
  if (!state.filters.to) {
    state.filters.to = isIsoDate(f.max_date)
      ? f.max_date.slice(0, 10)
      : (isIsoDate(f.date_to) ? f.date_to.slice(0, 10) : (state.maxKnownDate || DEFAULT_TO));
  }
}

async function refreshAll({ includeSql = state.view === 'sql-sync' } = {}) {
  const globalErr = document.getElementById('global-error');
  try {
    const qs = buildFilterQuery();
    const requests = [
      apiJson(`/api/dashboard?${qs}`),
      apiJson('/api/products')
    ];
    if (includeSql) {
      requests.push(apiJson(`/api/sql-preview?${buildSqlQueryString()}`));
    }

    const [dashData, productsData, sqlData] = await Promise.all(requests);
    state.dashboard = dashData;
    state.products = Array.isArray(productsData) ? productsData : (productsData?.products || []);
    if (includeSql && sqlData) {
      state.sqlPreview = sqlData;
    }

    trackMaxDateFromDashboard(dashData);
    globalErr.hidden = true;
    renderAll();
  } catch (err) {
    document.getElementById('global-error-text').textContent = err.message || 'Не удалось загрузить данные отчёта';
    globalErr.hidden = false;
  }
}

async function refreshSqlPreview() {
  try {
    state.sqlPreview = await apiJson(`/api/sql-preview?${buildSqlQueryString()}`);
    renderSqlView();
  } catch (err) {
    showToast(err.message || 'Не удалось выполнить SQL-запрос', 'error');
  }
}

// ---------------- Toasts ----------------

function showToast(message, type = 'info') {
  const stack = document.getElementById('toast-stack');
  if (!stack) return;

  while (stack.children.length >= 2) {
    stack.firstElementChild?.remove();
  }

  const toast = document.createElement('div');
  toast.className = `toast ${type === 'error' ? 'is-error' : ''}`;
  toast.innerHTML = `${iconSvg(type === 'error' ? 'alert-circle' : 'check-circle', 16)}<span>${escapeHtml(message)}</span>`;
  stack.appendChild(toast);

  window.setTimeout(() => {
    toast.remove();
  }, 3600);
}

// ---------------- Rendering: Chrome & Context ----------------

function pluralizeRu(n, one, few, many) {
  const abs = Math.abs(Math.trunc(Number(n) || 0));
  const mod100 = abs % 100;
  const mod10 = abs % 10;
  if (mod100 >= 11 && mod100 <= 19) return many;
  if (mod10 === 1) return one;
  if (mod10 >= 2 && mod10 <= 4) return few;
  return many;
}

function renderChrome() {
  const { from, to, marketplace } = state.filters;
  const periodText = formatPeriodTitle(from, to);
  const titleEl = document.getElementById('page-title');
  const subtitleEl = document.getElementById('page-subtitle');

  const viewTitles = {
    'overview': `Управленческий отчёт · ${periodText}`,
    'ledger': `Движение и FIFO-партии · ${periodText}`,
    'sql-sync': 'SQL-отчётность и синхронизация API'
  };
  titleEl.textContent = viewTitles[state.view] || viewTitles.overview;

  const mpText = marketplace === 'ALL' ? 'Все площадки' : `Площадка ${marketplaceLabel(marketplace)}`;
  if (state.view === 'overview') {
    subtitleEl.textContent = `${mpText} · Себестоимость рассчитана по партиям FIFO`;
  } else if (state.view === 'ledger') {
    subtitleEl.textContent = `${mpText} · Журнал поступлений и списаний партий`;
  } else {
    subtitleEl.textContent = `${mpText} · Живая выборка SQLite и проверка идемпотентности`;
  }

  // Sync filter inputs and segmented buttons
  document.getElementById('filter-from').value = from;
  document.getElementById('filter-to').value = to;

  document.querySelectorAll('[data-mp]').forEach((btn) => {
    btn.classList.toggle('is-active', btn.getAttribute('data-mp') === marketplace);
  });

  document.querySelectorAll('[data-preset]').forEach((btn) => {
    btn.classList.toggle('is-active', btn.getAttribute('data-preset') === state.activePreset);
  });

  document.querySelectorAll('[data-nav]').forEach((btn) => {
    btn.classList.toggle('is-active', btn.getAttribute('data-nav') === state.view);
  });

  document.getElementById('view-overview').hidden = state.view !== 'overview';
  document.getElementById('view-ledger').hidden = state.view !== 'ledger';
  document.getElementById('view-sql-sync').hidden = state.view !== 'sql-sync';

  // Invariant footer
  const inv = state.dashboard?.invariant;
  const dot = document.getElementById('invariant-dot');
  const label = document.getElementById('invariant-label');
  const formula = document.getElementById('invariant-formula');

  if (inv) {
    const balanced = Boolean(inv.is_balanced);
    dot.classList.toggle('is-error', !balanced);
    label.textContent = balanced ? 'Баланс FIFO сходится' : `Расхождение FIFO (${formatMoney(inv.delta)})`;
    formula.textContent = `${formatMoney(inv.total_purchased_value, { showCurrency: false })} = ${formatMoney(inv.total_allocated_cogs, { showCurrency: false })} + ${formatMoney(inv.total_remaining_inventory_value)}`;
  }
}

// ---------------- Rendering: Overview ----------------

function renderOverview() {
  const dash = state.dashboard;
  if (!dash) return;

  const kpi = dash.kpi || {};
  const inv = dash.invariant || {};
  const exp = kpi.expenses_breakdown || {};

  // Row 1: KPI Cards
  const netValEl = document.getElementById('kpi-val-net');
  const netProfit = Number(kpi.net_profit || 0);
  netValEl.textContent = formatMoney(netProfit);
  netValEl.classList.toggle('text-profit', netProfit > 0);
  netValEl.classList.toggle('text-expense', netProfit < 0);
  document.getElementById('kpi-meta-net').textContent = `Маржинальность ${formatPercent(kpi.net_margin_pct || 0)} · после расходов МП`;

  const salesCount = Number(kpi.sales_count || 0);
  const salesWord = pluralizeRu(salesCount, 'продажа', 'продажи', 'продаж');
  document.getElementById('kpi-val-revenue').textContent = formatMoney(kpi.revenue || 0);
  document.getElementById('kpi-meta-revenue').textContent = `${formatNumber(kpi.units_sold || 0)} ед. · ${formatNumber(salesCount)} ${salesWord} · Валовая ${formatMoney(kpi.gross_profit || 0)}`;

  const rev = Number(kpi.revenue || 0);
  const expTotal = Number(kpi.expenses_total || 0);
  const expShare = rev > 0 ? (expTotal / rev) * 100 : 0;
  document.getElementById('kpi-val-expenses').textContent = formatMoney(expTotal);
  document.getElementById('kpi-meta-expenses').textContent = `${formatPercent(expShare)} от выручки · FIFO списано ${formatMoney(kpi.cogs_fifo || 0)}`;

  document.getElementById('kpi-val-inventory').textContent = formatMoney(kpi.inventory_value || 0);
  const invStatus = inv.is_balanced === false ? 'требует сверки' : 'баланс сходится';
  document.getElementById('kpi-meta-inventory').textContent = `${formatNumber(kpi.inventory_units || 0)} ед. · текущий склад · ${invStatus}`;

  // Row 2 Left: Waterfall
  renderWaterfall();

  // Row 2 Right Top: Expense breakdown
  document.getElementById('expenses-share-desc').textContent = `${formatMoney(expTotal)} · ${formatPercent(expShare)} от выручки`;
  const expenseItems = [
    { key: 'commission', label: 'Комиссия', amount: Number(exp.commission || 0) },
    { key: 'advertising', label: 'Реклама', amount: Number(exp.advertising || 0) },
    { key: 'logistics', label: 'Логистика', amount: Number(exp.logistics || 0) }
  ];
  if (Number(exp.other || 0) > 0) {
    expenseItems.push({ key: 'other', label: 'Прочее', amount: Number(exp.other || 0) });
  }
  expenseItems.sort((a, b) => b.amount - a.amount);
  const maxExp = Math.max(1, ...expenseItems.map((e) => e.amount));

  const expListEl = document.getElementById('expenses-breakdown-list');
  if (expTotal === 0 && rev === 0) {
    expListEl.innerHTML = `<div class="table-empty">Нет расходов за выбранный период</div>`;
  } else {
    expListEl.innerHTML = expenseItems.map((item, idx) => {
      const shareRev = rev > 0 ? (item.amount / rev) * 100 : 0;
      const barWidth = item.amount > 0 ? Math.max(4, Math.round((item.amount / maxExp) * 100)) : 0;
      return `
        <div class="expense-row">
          <div class="expense-row-top">
            <span class="expense-name">${escapeHtml(item.label)}</span>
            <span class="expense-figures">
              <span class="expense-share">${escapeHtml(formatPercent(shareRev))}</span>
              <span class="expense-amount mono">${escapeHtml(formatMoney(item.amount))}</span>
            </span>
          </div>
          <div class="bar-track">
            <div class="bar-fill ${idx === 0 && item.amount > 0 ? 'is-top' : ''}" style="width: ${barWidth}%"></div>
          </div>
        </div>
      `;
    }).join('');
  }

  // Row 2 Right Bottom: Marketplaces comparison
  const mpListEl = document.getElementById('marketplace-compare-list');
  const byMpRaw = dash.by_marketplace_all || dash.by_marketplace || [];
  const mpMap = new Map();
  for (const m of byMpRaw) {
    const code = String(m.marketplace || m.channel || '').toUpperCase();
    if (code) mpMap.set(code, m);
  }

  const channels = ['OZON', 'WB'].map((code) => {
    const row = mpMap.get(code) || {};
    const mpRev = Number(row.revenue || 0);
    const mpProfit = Number(row.net_profit ?? row.profit ?? 0);
    const mpMargin = Number(row.net_margin_pct ?? row.margin_pct ?? (mpRev > 0 ? (mpProfit / mpRev) * 100 : 0));
    return {
      code,
      label: code === 'OZON' ? 'Ozon' : 'Wildberries',
      salesCount: Number(row.sales_count || 0),
      unitsSold: Number(row.units_sold || 0),
      revenue: mpRev,
      profit: mpProfit,
      margin: mpMargin
    };
  });

  mpListEl.innerHTML = channels.map((ch) => {
    const active = state.filters.marketplace === ch.code;
    const dimmed = state.filters.marketplace !== 'ALL' && !active;
    const profitCls = ch.profit > 0 ? 'text-profit' : (ch.profit < 0 ? 'text-expense' : '');
    return `
      <button type="button" class="mp-row ${active ? 'is-active' : ''} ${dimmed ? 'is-dimmed' : ''}" data-toggle-mp="${ch.code}">
        <div class="mp-left">
          <div class="mp-title-line">
            <span class="mp-dot ${ch.code === 'OZON' ? 'is-ozon' : ''}"></span>
            <span>${escapeHtml(ch.label)}</span>
          </div>
          <div class="mp-meta">${escapeHtml(formatNumber(ch.salesCount))} прод. · ${escapeHtml(formatNumber(ch.unitsSold))} ед. · маржа ${escapeHtml(formatPercent(ch.margin))}</div>
        </div>
        <div class="mp-right">
          <div class="mp-profit mono ${profitCls}">${escapeHtml(formatMoney(ch.profit, { signed: ch.profit !== 0 }))}</div>
          <div class="mp-rev mono">Выручка ${escapeHtml(formatMoney(ch.revenue))}</div>
        </div>
      </button>
    `;
  }).join('');

  // Row 3A: Products Table
  renderProductsTable(dash);

  // Row 3B: FIFO Lots Table
  renderLotsTable(dash.inventory_lots || [], document.getElementById('lots-tbody'), {
    onlyOpen: state.lotsFilter === 'open',
    compact: true
  });

  // Row 4: Sales Table
  renderSalesTable(dash.sales || [], document.getElementById('sales-tbody'), { compact: true });
}

function renderWaterfall() {
  if (!state.dashboard) return;
  renderWaterfallChart({
    host: document.getElementById('waterfall-svg-host'),
    tooltip: document.getElementById('waterfall-tooltip'),
    stage: document.getElementById('waterfall-stage'),
    kpi: state.dashboard.kpi || {},
    onStepClick: (step) => {
      openPnlDrilldown(step?.drill || 'pnl');
    }
  });
}

function renderProductsTable(dash) {
  const tbody = document.getElementById('products-tbody');
  const tfoot = document.getElementById('products-tfoot');
  const rows = dash.by_product || [];

  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="8" class="table-empty">Нет товаров за выбранный период</td></tr>`;
    tfoot.innerHTML = '';
    return;
  }

  // Build product lookup from /api/products for any extra external IDs
  const productCatalog = new Map();
  for (const p of state.products) {
    productCatalog.set(String(getProductId(p)), p);
  }

  let totSold = 0;
  let totRev = 0;
  let totCogs = 0;
  let totExp = 0;
  let totProfit = 0;
  let totInvUnits = 0;
  let totInvVal = 0;

  tbody.innerHTML = rows.map((row) => {
    const pid = getProductId(row);
    const catalogRow = productCatalog.get(String(pid)) || {};
    const merged = { ...catalogRow, ...row };
    const name = getProductName(merged);
    const extMeta = getProductExtMeta(merged);

    const sold = Number(row.units_sold ?? row.qty_sold ?? row.sold_qty ?? 0);
    const rev = Number(row.revenue || 0);
    const cogs = Number(row.cogs_fifo ?? row.cogs ?? 0);
    const exp = Number(row.expenses_total ?? row.expenses ?? 0);
    const profit = Number(row.net_profit ?? row.profit ?? 0);
    const margin = Number(row.net_margin_pct ?? row.margin_pct ?? (rev > 0 ? (profit / rev) * 100 : 0));
    const stockUnits = Number(row.inventory_units ?? row.stock_qty ?? row.remaining_units ?? 0);
    const stockVal = Number(row.inventory_value ?? row.stock_value ?? row.remaining_value ?? 0);

    totSold += sold;
    totRev += rev;
    totCogs += cogs;
    totExp += exp;
    totProfit += profit;
    totInvUnits += stockUnits;
    totInvVal += stockVal;

    const profitCls = profit > 0 ? 'text-profit' : (profit < 0 ? 'text-expense' : '');
    const selected = state.drawer.open && state.drawer.mode === 'product' && String(state.drawer.selectedProductId) === String(pid);

    return `
      <tr class="row-clickable ${selected ? 'is-selected' : ''}" data-product-id="${escapeHtml(pid)}" tabindex="0">
        <td class="cell-wrap">
          <div class="cell-main">${escapeHtml(name)}</div>
          ${extMeta ? `<div class="cell-sub mono">${escapeHtml(extMeta)}</div>` : ''}
        </td>
        <td class="num mono">${escapeHtml(formatNumber(sold))} шт</td>
        <td class="num mono">${escapeHtml(formatMoney(rev))}</td>
        <td class="num mono">${escapeHtml(formatMoney(cogs))}</td>
        <td class="num mono">${escapeHtml(formatMoney(exp))}</td>
        <td class="num mono ${profitCls}">${escapeHtml(formatMoney(profit, { signed: profit !== 0 }))}</td>
        <td class="num mono">${escapeHtml(formatPercent(margin))}</td>
        <td class="num mono">
          <div>${escapeHtml(formatMoney(stockVal))}</div>
          <div class="cell-sub">${escapeHtml(formatNumber(stockUnits))} шт</div>
        </td>
      </tr>
    `;
  }).join('');

  const totMargin = totRev > 0 ? (totProfit / totRev) * 100 : 0;
  const totProfitCls = totProfit > 0 ? 'text-profit' : (totProfit < 0 ? 'text-expense' : '');

  tfoot.innerHTML = `
    <tr>
      <td>Итого по товарам</td>
      <td class="num mono">${escapeHtml(formatNumber(totSold))} шт</td>
      <td class="num mono">${escapeHtml(formatMoney(totRev))}</td>
      <td class="num mono">${escapeHtml(formatMoney(totCogs))}</td>
      <td class="num mono">${escapeHtml(formatMoney(totExp))}</td>
      <td class="num mono ${totProfitCls}">${escapeHtml(formatMoney(totProfit, { signed: totProfit !== 0 }))}</td>
      <td class="num mono">${escapeHtml(formatPercent(totMargin))}</td>
      <td class="num mono">${escapeHtml(formatMoney(totInvVal))} · ${escapeHtml(formatNumber(totInvUnits))} шт</td>
    </tr>
  `;
}

function lotStatusInfo(lot) {
  if (lot.remaining_qty <= 0) {
    return { label: 'Закрыта', cls: 'is-closed' };
  }
  if (lot.remaining_qty < lot.initial_qty) {
    return { label: 'Частично', cls: 'is-partial' };
  }
  return { label: 'Открыта', cls: 'is-open' };
}

function renderLotsTable(rawLots, tbody, { onlyOpen = false, compact = true } = {}) {
  if (!tbody) return;
  let lots = (rawLots || []).map(getLotFields);
  if (onlyOpen) {
    lots = lots.filter((l) => l.remaining_qty > 0);
  }

  const colCount = compact ? 7 : 10;
  if (!lots.length) {
    tbody.innerHTML = `<tr><td colspan="${colCount}" class="table-empty">${onlyOpen ? 'Открытых партий с остатком нет' : 'Поступлений пока нет'}</td></tr>`;
    return;
  }

  tbody.innerHTML = lots.map((lot) => {
    const status = lotStatusInfo(lot);
    const pctLeft = lot.initial_qty > 0 ? Math.round((lot.remaining_qty / lot.initial_qty) * 100) : 0;
    const supplierMeta = [lot.supplier_name, lot.document_ref].filter(Boolean).join(' · ') || '—';
    const selected = state.drawer.open && state.drawer.mode === 'lot' && String(state.drawer.selectedLotId) === String(lot.id);

    if (compact) {
      return `
        <tr class="row-clickable ${selected ? 'is-selected' : ''}" data-lot-id="${escapeHtml(lot.id)}" tabindex="0">
          <td class="mono">${escapeHtml(formatFullDate(lot.date))}</td>
          <td class="cell-wrap">
            <div class="cell-main">${escapeHtml(lot.product_name)}</div>
            ${lot.sku ? `<div class="cell-sub mono">${escapeHtml(lot.sku)}</div>` : ''}
          </td>
          <td class="cell-wrap">${escapeHtml(supplierMeta)}</td>
          <td class="num">
            <div class="lot-depletion">
              <span class="mono">${escapeHtml(formatNumber(lot.initial_qty))} → ${escapeHtml(formatNumber(lot.remaining_qty))} шт</span>
              <span class="mini-progress"><span class="mini-progress-fill" style="width:${pctLeft}%"></span></span>
            </div>
          </td>
          <td class="num mono">${escapeHtml(formatMoney(lot.unit_cost))}</td>
          <td class="num mono">${escapeHtml(formatMoney(lot.remaining_value))}</td>
          <td>
            <span class="status-tag ${status.cls}">
              <span class="status-tag-dot"></span>
              <span>${escapeHtml(status.label)}</span>
            </span>
          </td>
        </tr>
      `;
    }

    return `
      <tr class="row-clickable ${selected ? 'is-selected' : ''}" data-lot-id="${escapeHtml(lot.id)}" tabindex="0">
        <td class="mono">#${escapeHtml(lot.id)}</td>
        <td class="mono">${escapeHtml(formatFullDate(lot.date))}</td>
        <td class="cell-wrap">
          <div class="cell-main">${escapeHtml(lot.product_name)}</div>
          ${lot.sku ? `<div class="cell-sub mono">${escapeHtml(lot.sku)}</div>` : ''}
        </td>
        <td class="cell-wrap">${escapeHtml(supplierMeta)}</td>
        <td class="num mono">${escapeHtml(formatNumber(lot.initial_qty))} шт</td>
        <td class="num mono">${escapeHtml(formatNumber(lot.remaining_qty))} шт</td>
        <td class="num mono">${escapeHtml(formatMoney(lot.unit_cost))}</td>
        <td class="num mono">${escapeHtml(formatMoney(lot.initial_value))}</td>
        <td class="num mono">${escapeHtml(formatMoney(lot.remaining_value))}</td>
        <td>
          <span class="status-tag ${status.cls}">
            <span class="status-tag-dot"></span>
            <span>${escapeHtml(status.label)}</span>
          </span>
        </td>
      </tr>
    `;
  }).join('');
}

function renderSalesTable(rawSales, tbody, { compact = true } = {}) {
  if (!tbody) return;
  const sales = (rawSales || []).map(getSaleFields);
  const colCount = compact ? 8 : 9;

  if (!sales.length) {
    tbody.innerHTML = `<tr><td colspan="${colCount}" class="table-empty">Продаж за выбранный период не найдено</td></tr>`;
    return;
  }

  tbody.innerHTML = sales.map((sale) => {
    const mpCls = sale.marketplace === 'OZON' ? 'mp-ozon' : 'mp-wb';
    const mpText = marketplaceLabel(sale.marketplace);
    const profitCls = sale.net_profit > 0 ? 'text-profit' : (sale.net_profit < 0 ? 'text-expense' : '');
    const selected = state.drawer.open && state.drawer.mode === 'sale' && String(state.drawer.selectedSaleId) === String(sale.id);

    const chips = sale.allocations.map((rawAlloc) => {
      const a = getAllocationFields(rawAlloc);
      const lotDate = a.lot_date ? formatShortDate(a.lot_date) : `#${a.lot_id}`;
      return `<span class="lot-chip">${escapeHtml(lotDate)} · ${escapeHtml(formatNumber(a.qty))}×${escapeHtml(formatMoney(a.unit_cost, { showCurrency: false }))}</span>`;
    }).join('');

    const expSub = `${formatMoney(sale.commission, { showCurrency: false })} / ${formatMoney(sale.logistics, { showCurrency: false })} / ${formatMoney(sale.advertising, { showCurrency: false })}`;

    if (compact) {
      return `
        <tr class="row-clickable ${selected ? 'is-selected' : ''}" data-sale-id="${escapeHtml(sale.id)}" tabindex="0">
          <td class="mono">${escapeHtml(formatFullDate(sale.date))}</td>
          <td><span class="mp-badge ${mpCls}">${escapeHtml(mpText)}</span></td>
          <td class="cell-wrap">
            <div class="cell-main">${escapeHtml(sale.product_name)}</div>
            ${sale.sku ? `<div class="cell-sub mono">${escapeHtml(sale.sku)}</div>` : ''}
          </td>
          <td class="num mono">${escapeHtml(formatNumber(sale.qty))} × ${escapeHtml(formatMoney(sale.unit_price))}</td>
          <td class="num mono">${escapeHtml(formatMoney(sale.revenue))}</td>
          <td>
            <div class="mono">${escapeHtml(formatMoney(sale.cogs_fifo))}</div>
            ${chips ? `<div class="lot-chips">${chips}</div>` : ''}
          </td>
          <td class="num">
            <div class="mono">${escapeHtml(formatMoney(sale.expenses_total))}</div>
            <div class="cell-sub mono">${escapeHtml(expSub)}</div>
          </td>
          <td class="num">
            <div class="mono ${profitCls}">${escapeHtml(formatMoney(sale.net_profit, { signed: sale.net_profit !== 0 }))}</div>
            <div class="cell-sub mono">${escapeHtml(formatPercent(sale.net_margin_pct))}</div>
          </td>
        </tr>
      `;
    }

    return `
      <tr class="row-clickable ${selected ? 'is-selected' : ''}" data-sale-id="${escapeHtml(sale.id)}" tabindex="0">
        <td class="mono">${escapeHtml(formatFullDate(sale.date))}</td>
        <td><span class="mp-badge ${mpCls}">${escapeHtml(mpText)}</span></td>
        <td class="cell-wrap">
          <div class="cell-main">${escapeHtml(sale.product_name)}</div>
          ${sale.sku ? `<div class="cell-sub mono">${escapeHtml(sale.sku)}</div>` : ''}
        </td>
        <td class="num mono">${escapeHtml(formatNumber(sale.qty))} × ${escapeHtml(formatMoney(sale.unit_price))}</td>
        <td class="num mono">${escapeHtml(formatMoney(sale.revenue))}</td>
        <td>
          <div class="mono">${escapeHtml(formatMoney(sale.cogs_fifo))}</div>
          ${chips ? `<div class="lot-chips">${chips}</div>` : ''}
        </td>
        <td class="num">
          <div class="mono">${escapeHtml(formatMoney(sale.expenses_total))}</div>
          <div class="cell-sub mono">${escapeHtml(expSub)}</div>
        </td>
        <td class="num mono ${profitCls}">${escapeHtml(formatMoney(sale.net_profit, { signed: sale.net_profit !== 0 }))}</td>
        <td class="num mono">${escapeHtml(formatPercent(sale.net_margin_pct))}</td>
      </tr>
    `;
  }).join('');
}

// ---------------- Rendering: View 2 (Ledger) ----------------

function renderLedgerView() {
  if (!state.dashboard) return;
  renderLotsTable(state.dashboard.inventory_lots || [], document.getElementById('ledger-lots-tbody'), {
    onlyOpen: false,
    compact: false
  });
  renderSalesTable(state.dashboard.sales || [], document.getElementById('ledger-sales-tbody'), {
    compact: false
  });
}

// ---------------- Rendering: View 3 (SQL & Sync) ----------------

function formatSqlCellValue(val) {
  if (val === null || val === undefined) return 'NULL';
  if (typeof val === 'number') {
    return Number.isInteger(val) ? formatNumber(val) : formatNumber(val, 2);
  }
  return String(val);
}

function renderSqlView() {
  const sqlData = state.sqlPreview;
  const queryTitleEl = document.getElementById('sql-query-name');
  const execEl = document.getElementById('sql-exec-meta');
  const codeEl = document.getElementById('sql-code-block');
  const paramsEl = document.getElementById('sql-params-line');
  const countEl = document.getElementById('sql-rows-count');
  const thead = document.getElementById('sql-result-thead');
  const tbody = document.getElementById('sql-result-tbody');

  // Sync SQL query tab selection
  document.querySelectorAll('[data-sql-query]').forEach((btn) => {
    const active = btn.getAttribute('data-sql-query') === state.sqlQuery;
    btn.classList.toggle('is-active', active);
    btn.setAttribute('aria-selected', active ? 'true' : 'false');
  });

  if (sqlData) {
    queryTitleEl.textContent = sqlData.query_name ? `SQL: ${sqlData.query_name}` : 'SQL-запрос отчётности';
    const ms = Number(sqlData.execution_ms ?? 0);
    execEl.textContent = `${ms.toFixed(2).replace('.', ',')} мс`;
    codeEl.innerHTML = highlightSql(sqlData.sql || '');

    const p = sqlData.params || {};
    const pFrom = p.date_from || state.filters.from || '—';
    const pTo = p.date_to || state.filters.to || '—';
    const pMp = p.marketplace || state.filters.marketplace || 'ALL';
    const srcMeta = sqlData.source_file ? ` · ${sqlData.source_file}` : '';
    if (paramsEl) {
      paramsEl.textContent = `:date_from = '${pFrom}' · :date_to = '${pTo}' · :marketplace = '${pMp}'${srcMeta}`;
    }

    const rows = Array.isArray(sqlData.rows) ? sqlData.rows : [];
    const rowsWord = pluralizeRu(rows.length, 'строка', 'строки', 'строк');
    countEl.textContent = `${formatNumber(rows.length)} ${rowsWord}`;

    if (!rows.length) {
      thead.innerHTML = '';
      tbody.innerHTML = `<tr><td class="table-empty">Запрос выполнен · 0 строк возвращено для выбранного фильтра</td></tr>`;
    } else {
      const cols = Object.keys(rows[0]);
      thead.innerHTML = `<tr>${cols.map((c) => {
        const isNum = typeof rows[0][c] === 'number';
        return `<th class="${isNum ? 'num' : ''}">${escapeHtml(c)}</th>`;
      }).join('')}</tr>`;

      tbody.innerHTML = rows.map((row) => `
        <tr>${cols.map((c) => {
          const val = row[c];
          const isNum = typeof val === 'number';
          return `<td class="${isNum ? 'num mono' : 'mono'}">${escapeHtml(formatSqlCellValue(val))}</td>`;
        }).join('')}</tr>
      `).join('');
    }
  } else if (paramsEl) {
    paramsEl.textContent = `:date_from = '${state.filters.from || '—'}' · :date_to = '${state.filters.to || '—'}' · :marketplace = '${state.filters.marketplace || 'ALL'}'`;
  }

  // Sync Events
  const events = state.dashboard?.sync_events || [];
  const eventsWord = pluralizeRu(events.length, 'событие', 'события', 'событий');
  document.getElementById('sync-events-count').textContent = `${formatNumber(events.length)} ${eventsWord}`;
  const syncBody = document.getElementById('sync-events-tbody');

  if (!events.length) {
    syncBody.innerHTML = `<tr><td colspan="6" class="table-empty">Событий синхронизации пока нет. Запустите один из сценариев выше</td></tr>`;
  } else {
    syncBody.innerHTML = events.map((ev) => {
      const createdAt = ev.processed_at ?? ev.created_at ?? ev.timestamp ?? ev.event_time ?? '';
      const source = String(ev.source ?? ev.marketplace ?? 'API').toUpperCase();
      const evType = ev.event_type ?? ev.type ?? ev.scenario ?? 'sync';
      const idemKey = ev.external_event_id ?? ev.idempotency_key ?? ev.external_id ?? ev.key ?? '—';
      const status = String(ev.status ?? 'applied');
      const details = ev.details ?? ev.message ?? ev.payload_summary ?? ev.summary ?? '—';

      const statusNorm = status.toLowerCase();
      let statusCls = 'is-applied';
      const statusText = status;
      if (statusNorm.includes('retro')) {
        statusCls = 'is-retro';
      } else if (statusNorm.includes('duplicate') || statusNorm.includes('skip')) {
        statusCls = 'is-duplicate';
      } else if (statusNorm.includes('error') || statusNorm.includes('fail') || statusNorm.includes('reject')) {
        statusCls = 'is-error';
      }

      const mpCls = source === 'OZON' ? 'mp-ozon' : (source === 'WB' ? 'mp-wb' : '');

      return `
        <tr>
          <td class="mono">${escapeHtml(formatFullDate(createdAt))}</td>
          <td><span class="mp-badge ${mpCls}">${escapeHtml(marketplaceLabel(source))}</span></td>
          <td class="mono">${escapeHtml(evType)}</td>
          <td class="mono">${escapeHtml(idemKey)}</td>
          <td>
            <span class="status-tag ${statusCls}">
              <span class="status-tag-dot"></span>
              <span>${escapeHtml(statusText)}</span>
            </span>
          </td>
          <td class="cell-wrap">${escapeHtml(details)}</td>
        </tr>
      `;
    }).join('');
  }
}

function renderAll() {
  renderChrome();
  if (state.view === 'overview') {
    renderOverview();
  } else if (state.view === 'ledger') {
    renderLedgerView();
  } else if (state.view === 'sql-sync') {
    renderSqlView();
  }
}

// ---------------- Drill-Down Drawer ----------------

function formatOutflowCell(amount, suffixHtml = '') {
  const val = Math.abs(Number(amount) || 0);
  if (val < 0.005) {
    return `<span class="mono text-muted">${escapeHtml(formatMoney(0))}${suffixHtml}</span>`;
  }
  return `<span class="mono text-expense">−${escapeHtml(formatMoney(val))}${suffixHtml}</span>`;
}

function renderDrawerLedgerSection(ledgerEntries) {
  if (!Array.isArray(ledgerEntries) || !ledgerEntries.length) return '';
  const typeLabels = {
    revenue: 'Выручка',
    cogs: 'Себестоимость FIFO',
    expense: 'Расход МП',
    purchase: 'Закупка',
    adjustment: 'Корректировка'
  };

  return `
    <div>
      <div class="drawer-section-title">Проводки финансового журнала</div>
      <div class="table-scroll">
        <table class="ledger-table">
          <thead>
            <tr>
              <th>Статья / Счёт</th>
              <th class="num">Сумма</th>
              <th>Основание</th>
            </tr>
          </thead>
          <tbody>
            ${ledgerEntries.map((entry) => {
              const rawType = String(entry.entry_type ?? entry.account ?? entry.category ?? entry.name ?? 'Операция');
              const account = typeLabels[rawType] || rawType;
              const entryDate = entry.entry_date ? formatFullDate(entry.entry_date) : '';
              const rawAmt = Number(entry.amount ?? entry.delta ?? 0);
              const isPurchase = rawType === 'purchase';
              const isOutflow = rawType === 'cogs' || rawType === 'expense';
              const displayAmt = isOutflow && rawAmt > 0 ? -rawAmt : rawAmt;
              const desc = entry.description ?? entry.memo ?? entry.comment ?? '—';
              const cls = isPurchase
                ? ''
                : (displayAmt > 0 ? 'text-profit' : (displayAmt < 0 ? 'text-expense' : 'text-muted'));
              return `
                <tr>
                  <td>
                    <div>${escapeHtml(account)}</div>
                    ${entryDate ? `<div class="cell-sub mono">${escapeHtml(entryDate)}</div>` : ''}
                  </td>
                  <td class="num mono ${cls}">${escapeHtml(formatMoney(displayAmt, { signed: !isPurchase && displayAmt !== 0 }))}</td>
                  <td class="text-muted cell-wrap">${escapeHtml(desc)}</td>
                </tr>
              `;
            }).join('')}
          </tbody>
        </table>
      </div>
    </div>
  `;
}

function saveLastDrawerFocus() {
  const active = document.activeElement;
  if (!active || active === document.body) {
    state.lastDrawerFocus = null;
    return;
  }
  let selector = null;
  const esc = typeof CSS !== 'undefined' && typeof CSS.escape === 'function' ? CSS.escape : (s) => s;
  if (active.id) {
    selector = `#${esc(active.id)}`;
  } else if (active.hasAttribute('data-product-id')) {
    selector = `[data-product-id="${esc(active.getAttribute('data-product-id'))}"]`;
  } else if (active.hasAttribute('data-lot-id')) {
    const tbodyId = active.closest('tbody')?.id;
    selector = `${tbodyId ? `#${esc(tbodyId)} ` : ''}[data-lot-id="${esc(active.getAttribute('data-lot-id'))}"]`;
  } else if (active.hasAttribute('data-sale-id')) {
    const tbodyId = active.closest('tbody')?.id;
    selector = `${tbodyId ? `#${esc(tbodyId)} ` : ''}[data-sale-id="${esc(active.getAttribute('data-sale-id'))}"]`;
  }
  state.lastDrawerFocus = { el: active, selector };
}

function syncSelectedRowHighlight() {
  const { open, mode, selectedProductId, selectedLotId, selectedSaleId } = state.drawer;

  document.querySelectorAll('#products-tbody [data-product-id]').forEach((tr) => {
    const on = open && mode === 'product' && String(tr.getAttribute('data-product-id')) === String(selectedProductId);
    tr.classList.toggle('is-selected', on);
  });

  document.querySelectorAll('#lots-tbody [data-lot-id], #ledger-lots-tbody [data-lot-id]').forEach((tr) => {
    const on = open && mode === 'lot' && String(tr.getAttribute('data-lot-id')) === String(selectedLotId);
    tr.classList.toggle('is-selected', on);
  });

  document.querySelectorAll('#sales-tbody [data-sale-id], #ledger-sales-tbody [data-sale-id]').forEach((tr) => {
    const on = open && mode === 'sale' && String(tr.getAttribute('data-sale-id')) === String(selectedSaleId);
    tr.classList.toggle('is-selected', on);
  });
}

function openDrawer({ eyebrow, title, html, mode, selectedSaleId = null, selectedProductId = null, selectedLotId = null }) {
  const wasOpen = state.drawer.open;
  if (!wasOpen) {
    saveLastDrawerFocus();
  }

  state.drawer = { open: true, mode, selectedSaleId, selectedProductId, selectedLotId };
  document.getElementById('drawer-eyebrow').textContent = eyebrow;
  document.getElementById('drawer-title').textContent = title;
  const body = document.getElementById('drawer-body');
  body.innerHTML = html;
  body.scrollTop = 0;

  document.getElementById('drawer-backdrop').hidden = false;
  const drawerEl = document.getElementById('drilldown-drawer');
  drawerEl.classList.add('is-open');
  drawerEl.setAttribute('aria-hidden', 'false');
  hydrateIcons(body);
  syncSelectedRowHighlight();
  drawerEl.focus({ preventScroll: true });
}

function closeDrawer({ restoreFocus = true } = {}) {
  const wasOpen = state.drawer.open;
  state.drawer = { open: false, mode: null, selectedSaleId: null, selectedProductId: null, selectedLotId: null };
  document.getElementById('drawer-backdrop').hidden = true;
  const drawerEl = document.getElementById('drilldown-drawer');
  drawerEl.classList.remove('is-open');
  drawerEl.setAttribute('aria-hidden', 'true');
  syncSelectedRowHighlight();

  if (wasOpen && restoreFocus) {
    const saved = state.lastDrawerFocus;
    state.lastDrawerFocus = null;
    if (saved) {
      const target = saved.el?.isConnected
        ? saved.el
        : (saved.selector ? document.querySelector(saved.selector) : null);
      if (target && typeof target.focus === 'function') {
        target.focus();
      }
    }
  } else {
    state.lastDrawerFocus = null;
  }
}

async function openSaleDrilldown(saleId, nav = null) {
  const backProductId = nav && typeof nav === 'object' ? nav.backProductId : nav;
  const backLotId = nav && typeof nav === 'object' ? nav.backLotId : null;

  try {
    const data = await apiJson(`/api/sales/${encodeURIComponent(saleId)}/drilldown`);
    const rawSale = data.sale || data;
    const sale = getSaleFields({
      ...rawSale,
      expenses_breakdown: data.expenses_summary || rawSale.expenses_breakdown || rawSale.expenses
    });
    const allocs = (data.allocations || sale.allocations || []).map(getAllocationFields);
    const ledgerEntries = data.ledger_entries || data.journal_entries || data.financial_entries || data.entries || [];
    const lotWord = pluralizeRu(allocs.length, 'партия', 'партии', 'партий');

    const profitCls = sale.net_profit > 0 ? 'text-profit' : (sale.net_profit < 0 ? 'text-expense' : '');
    let backBtn = '';
    if (backLotId) {
      backBtn = `<button type="button" class="btn btn-secondary btn-sm drawer-back-btn" data-back-lot="${escapeHtml(backLotId)}">${iconSvg('arrow-left', 16)}<span>Назад к партии</span></button>`;
    } else if (backProductId) {
      backBtn = `<button type="button" class="btn btn-secondary btn-sm drawer-back-btn" data-back-product="${escapeHtml(backProductId)}">${iconSvg('arrow-left', 16)}<span>Назад к товару</span></button>`;
    }

    const allocRows = allocs.length
      ? allocs.map((a) => `
          <tr class="row-clickable" data-drawer-lot-id="${escapeHtml(a.lot_id)}" data-drawer-sale-back-id="${escapeHtml(sale.id)}" tabindex="0">
            <td class="mono">#${escapeHtml(a.lot_id)}</td>
            <td class="mono">${escapeHtml(formatFullDate(a.lot_date))}</td>
            <td class="num mono">${escapeHtml(formatNumber(a.qty))} шт</td>
            <td class="num mono">${escapeHtml(formatMoney(a.unit_cost))}</td>
            <td class="num mono">${escapeHtml(formatMoney(a.total_cost))}</td>
          </tr>
        `).join('')
      : `<tr><td colspan="5" class="table-empty">Данные по партиям отсутствуют</td></tr>`;

    const ledgerHtml = renderDrawerLedgerSection(ledgerEntries);

    openDrawer({
      eyebrow: `Продажа #${sale.id} · ${formatFullDate(sale.date)} · ${marketplaceLabel(sale.marketplace)}`,
      title: `${sale.product_name} (${formatNumber(sale.qty)} шт × ${formatMoney(sale.unit_price)})`,
      mode: 'sale',
      selectedSaleId: sale.id,
      html: `
        ${backBtn}
        <div class="formula-box">
          <div class="formula-line">
            <span>Выручка (${escapeHtml(formatNumber(sale.qty))} × ${escapeHtml(formatMoney(sale.unit_price))})</span>
            <span class="mono">${escapeHtml(formatMoney(sale.revenue))}</span>
          </div>
          <div class="formula-line">
            <span>Себестоимость FIFO (${escapeHtml(formatNumber(allocs.length))} ${escapeHtml(lotWord)})</span>
            ${formatOutflowCell(sale.cogs_fifo)}
          </div>
          <div class="formula-line is-total">
            <span>Валовая прибыль</span>
            <span class="mono">${escapeHtml(formatMoney(sale.gross_profit))}</span>
          </div>
          <div class="formula-line">
            <span>Комиссия маркетплейса</span>
            ${formatOutflowCell(sale.commission)}
          </div>
          <div class="formula-line">
            <span>Логистика</span>
            ${formatOutflowCell(sale.logistics)}
          </div>
          <div class="formula-line">
            <span>Реклама</span>
            ${formatOutflowCell(sale.advertising)}
          </div>
          ${sale.other > 0 ? `
            <div class="formula-line">
              <span>Прочие расходы</span>
              ${formatOutflowCell(sale.other)}
            </div>
          ` : ''}
          <div class="formula-line is-total">
            <span>Чистая прибыль (Маржа ${escapeHtml(formatPercent(sale.net_margin_pct))})</span>
            <span class="mono ${profitCls}">${escapeHtml(formatMoney(sale.net_profit, { signed: sale.net_profit !== 0 }))}</span>
          </div>
        </div>

        <div>
          <div class="drawer-section-title">Списание по FIFO-партиям</div>
          <div class="table-scroll">
            <table class="ledger-table">
              <thead>
                <tr>
                  <th>Лот</th>
                  <th>Дата партии</th>
                  <th class="num">Кол-во</th>
                  <th class="num">Цена</th>
                  <th class="num">COGS</th>
                </tr>
              </thead>
              <tbody>${allocRows}</tbody>
            </table>
          </div>
        </div>

        ${ledgerHtml}
      `
    });
  } catch (err) {
    showToast(err.message || 'Не удалось загрузить детализацию продажи', 'error');
  }
}

async function openLotDrilldown(lotId, nav = {}) {
  const backSaleId = nav && typeof nav === 'object' ? nav.backSaleId : null;
  const backProductId = nav && typeof nav === 'object' ? nav.backProductId : null;

  try {
    const data = await apiJson(`/api/lots/${encodeURIComponent(lotId)}/drilldown`);
    const rawLot = data.lot || data;
    const lot = getLotFields(rawLot);
    const allocatedQty = Number(rawLot.allocated_qty ?? Math.max(0, lot.initial_qty - lot.remaining_qty));
    const allocatedValue = Number(rawLot.allocated_value ?? Math.max(0, lot.initial_value - lot.remaining_value));
    const allocs = Array.isArray(data.allocations) ? data.allocations : [];
    const ledgerEntries = Array.isArray(data.ledger_entries) ? data.ledger_entries : [];
    const status = lotStatusInfo(lot);

    const salesWord = pluralizeRu(allocs.length, 'продажа', 'продажи', 'продаж');
    const supplierMeta = [lot.supplier_name, lot.document_ref].filter(Boolean).join(' · ') || 'FIFO-партия закупки';
    const costSub = [lot.sku, rawLot.external_id].filter(Boolean).join(' · ') || 'Себестоимость партии';

    let backBtn = '';
    if (backSaleId) {
      backBtn = `<button type="button" class="btn btn-secondary btn-sm drawer-back-btn" data-back-sale="${escapeHtml(backSaleId)}">${iconSvg('arrow-left', 16)}<span>Назад к продаже</span></button>`;
    } else if (backProductId) {
      backBtn = `<button type="button" class="btn btn-secondary btn-sm drawer-back-btn" data-back-product="${escapeHtml(backProductId)}">${iconSvg('arrow-left', 16)}<span>Назад к товару</span></button>`;
    }

    const allocRows = allocs.length
      ? allocs.map((a) => {
          const mp = String(a.marketplace || '').toUpperCase();
          const saleNet = Number(a.sale_net_profit ?? 0);
          const saleMargin = Number(a.sale_margin_pct ?? 0);
          const sCls = saleNet > 0 ? 'text-profit' : (saleNet < 0 ? 'text-expense' : '');
          return `
            <tr class="row-clickable" data-drawer-sale-id="${escapeHtml(a.sale_id)}" data-drawer-lot-id="${escapeHtml(lot.id)}" tabindex="0">
              <td class="mono">${escapeHtml(formatFullDate(a.sale_date))}</td>
              <td><span class="mp-badge ${mp === 'OZON' ? 'mp-ozon' : 'mp-wb'}">${escapeHtml(marketplaceLabel(mp))}</span></td>
              <td class="num mono">${escapeHtml(formatNumber(a.qty))} шт</td>
              <td class="num mono">${escapeHtml(formatMoney(a.total_cost))}</td>
              <td class="num">
                <div class="mono ${sCls}">${escapeHtml(formatMoney(saleNet, { signed: saleNet !== 0 }))}</div>
                <div class="cell-sub mono">${escapeHtml(formatPercent(saleMargin))}</div>
              </td>
            </tr>
          `;
        }).join('')
      : `<tr><td colspan="5" class="table-empty">Партия ещё не списывалась в продажи</td></tr>`;

    const ledgerHtml = renderDrawerLedgerSection(ledgerEntries);

    openDrawer({
      eyebrow: supplierMeta,
      title: `Партия #${lot.id} · ${formatFullDate(lot.date)} · ${lot.product_name}`,
      mode: 'lot',
      selectedLotId: lot.id,
      html: `
        ${backBtn}
        <div class="drawer-kv-grid">
          <div class="drawer-kv">
            <div class="drawer-kv-label">Закуплено</div>
            <div class="drawer-kv-val mono">${escapeHtml(formatMoney(lot.initial_value))}</div>
            <div class="cell-sub mono">${escapeHtml(formatNumber(lot.initial_qty))} шт</div>
          </div>
          <div class="drawer-kv">
            <div class="drawer-kv-label">Списано в продажи</div>
            <div class="drawer-kv-val mono">${escapeHtml(formatMoney(allocatedValue))}</div>
            <div class="cell-sub mono">${escapeHtml(formatNumber(allocatedQty))} шт · ${escapeHtml(formatNumber(allocs.length))} ${escapeHtml(salesWord)}</div>
          </div>
          <div class="drawer-kv">
            <div class="drawer-kv-label">Остаток</div>
            <div class="drawer-kv-val mono">${escapeHtml(formatMoney(lot.remaining_value))}</div>
            <div class="cell-sub mono">${escapeHtml(formatNumber(lot.remaining_qty))} шт · ${escapeHtml(status.label)}</div>
          </div>
          <div class="drawer-kv">
            <div class="drawer-kv-label">Цена закупки за ед.</div>
            <div class="drawer-kv-val mono">${escapeHtml(formatMoney(lot.unit_cost))}</div>
            <div class="cell-sub mono">${escapeHtml(costSub)}</div>
          </div>
        </div>

        <div>
          <div class="drawer-section-title">Продажи, в которые списана партия</div>
          <div class="table-scroll">
            <table class="ledger-table">
              <thead>
                <tr>
                  <th>Дата</th>
                  <th>Канал</th>
                  <th class="num">Списано</th>
                  <th class="num">COGS</th>
                  <th class="num">Прибыль</th>
                </tr>
              </thead>
              <tbody>${allocRows}</tbody>
            </table>
          </div>
        </div>

        ${ledgerHtml}
      `
    });
  } catch (err) {
    showToast(err.message || 'Не удалось загрузить детализацию партии', 'error');
  }
}

async function openProductDrilldown(productId) {
  try {
    const qs = buildFilterQuery();
    const data = await apiJson(`/api/products/${encodeURIComponent(productId)}/drilldown?${qs}`);
    const prod = data.product || data;
    const summary = data.kpi || data.summary || data.metrics || prod;
    const lots = (data.lots || data.inventory_lots || []).map(getLotFields);
    const sales = (data.sales || []).map(getSaleFields);

    const rev = Number(summary.revenue || 0);
    const cogs = Number(summary.cogs_fifo ?? summary.cogs ?? 0);
    const exp = Number(summary.expenses_total ?? summary.expenses ?? 0);
    const profit = Number(summary.net_profit ?? summary.profit ?? 0);
    const margin = Number(summary.net_margin_pct ?? summary.margin_pct ?? (rev > 0 ? (profit / rev) * 100 : 0));
    const stockUnits = Number(summary.inventory_units ?? summary.remaining_units ?? summary.stock_qty ?? lots.reduce((acc, l) => acc + l.remaining_qty, 0));
    const stockVal = Number(summary.inventory_value ?? summary.remaining_value ?? lots.reduce((acc, l) => acc + l.remaining_value, 0));

    const extMeta = getProductExtMeta(prod) || `Товар #${productId}`;
    const profitCls = profit > 0 ? 'text-profit' : (profit < 0 ? 'text-expense' : '');
    const salesWord = pluralizeRu(sales.length, 'продажа', 'продажи', 'продаж');
    const lotsWord = pluralizeRu(lots.length, 'партия', 'партии', 'партий');

    const lotsHtml = lots.length
      ? lots.map((l) => {
          const st = lotStatusInfo(l);
          return `
            <tr class="row-clickable" data-drawer-lot-id="${escapeHtml(l.id)}" data-drawer-product-back-id="${escapeHtml(productId)}" tabindex="0">
              <td class="mono">${escapeHtml(formatFullDate(l.date))}</td>
              <td class="num mono">${escapeHtml(formatNumber(l.initial_qty))} → ${escapeHtml(formatNumber(l.remaining_qty))}</td>
              <td class="num mono">${escapeHtml(formatMoney(l.unit_cost))}</td>
              <td class="num mono">${escapeHtml(formatMoney(l.remaining_value))}</td>
              <td><span class="status-tag ${st.cls}"><span class="status-tag-dot"></span><span>${escapeHtml(st.label)}</span></span></td>
            </tr>
          `;
        }).join('')
      : `<tr><td colspan="5" class="table-empty">Партии не найдены</td></tr>`;

    const salesHtml = sales.length
      ? sales.map((s) => {
          const sCls = s.net_profit > 0 ? 'text-profit' : (s.net_profit < 0 ? 'text-expense' : '');
          return `
            <tr class="row-clickable" data-drawer-sale-id="${escapeHtml(s.id)}" data-drawer-product-id="${escapeHtml(productId)}" tabindex="0">
              <td class="mono">${escapeHtml(formatFullDate(s.date))}</td>
              <td><span class="mp-badge ${s.marketplace === 'OZON' ? 'mp-ozon' : 'mp-wb'}">${escapeHtml(marketplaceLabel(s.marketplace))}</span></td>
              <td class="num mono">${escapeHtml(formatNumber(s.qty))} шт</td>
              <td class="num mono">${escapeHtml(formatMoney(s.revenue))}</td>
              <td class="num mono ${sCls}">${escapeHtml(formatMoney(s.net_profit, { signed: s.net_profit !== 0 }))}</td>
            </tr>
          `;
        }).join('')
      : `<tr><td colspan="5" class="table-empty">Продаж за период не было</td></tr>`;

    openDrawer({
      eyebrow: extMeta,
      title: getProductName(prod),
      mode: 'product',
      selectedProductId: productId,
      html: `
        <div class="drawer-kv-grid">
          <div class="drawer-kv">
            <div class="drawer-kv-label">Чистая прибыль</div>
            <div class="drawer-kv-val mono ${profitCls}">${escapeHtml(formatMoney(profit, { signed: profit !== 0 }))}</div>
            <div class="cell-sub mono">Маржа ${escapeHtml(formatPercent(margin))}</div>
          </div>
          <div class="drawer-kv">
            <div class="drawer-kv-label">Выручка за период</div>
            <div class="drawer-kv-val mono">${escapeHtml(formatMoney(rev))}</div>
            <div class="cell-sub mono">COGS ${escapeHtml(formatMoney(cogs))} · МП ${escapeHtml(formatMoney(exp))}</div>
          </div>
          <div class="drawer-kv">
            <div class="drawer-kv-label">Заморожено в остатках</div>
            <div class="drawer-kv-val mono">${escapeHtml(formatMoney(stockVal))}</div>
            <div class="cell-sub mono">${escapeHtml(formatNumber(stockUnits))} шт на складе</div>
          </div>
          <div class="drawer-kv">
            <div class="drawer-kv-label">Операций за период</div>
            <div class="drawer-kv-val mono">${escapeHtml(formatNumber(sales.length))} ${escapeHtml(salesWord)}</div>
            <div class="cell-sub mono">${escapeHtml(formatNumber(lots.length))} ${escapeHtml(lotsWord)} закупки</div>
          </div>
        </div>

        <div>
          <div class="drawer-section-title">Партии закупок (FIFO)</div>
          <div class="table-scroll">
            <table class="ledger-table">
              <thead>
                <tr>
                  <th>Дата</th>
                  <th class="num">Было → Осталось</th>
                  <th class="num">Цена</th>
                  <th class="num">Остаток ₽</th>
                  <th>Статус</th>
                </tr>
              </thead>
              <tbody>${lotsHtml}</tbody>
            </table>
          </div>
        </div>

        <div>
          <div class="drawer-section-title">Продажи товара за период</div>
          <div class="table-scroll">
            <table class="ledger-table">
              <thead>
                <tr>
                  <th>Дата</th>
                  <th>Канал</th>
                  <th class="num">Кол-во</th>
                  <th class="num">Выручка</th>
                  <th class="num">Прибыль</th>
                </tr>
              </thead>
              <tbody>${salesHtml}</tbody>
            </table>
          </div>
        </div>
      `
    });
  } catch (err) {
    showToast(err.message || 'Не удалось загрузить карточку товара', 'error');
  }
}

function openPnlDrilldown(focus = 'pnl') {
  const dash = state.dashboard;
  if (!dash) return;
  const kpi = dash.kpi || {};
  const inv = dash.invariant || {};
  const exp = kpi.expenses_breakdown || {};
  const rev = Number(kpi.revenue || 0);
  const pct = (v) => (rev > 0 ? formatPercent((Math.abs(v) / rev) * 100) : '0,00\u00A0%');

  const focusTitle = focus === 'fifo'
    ? 'Расшифровка себестоимости FIFO'
    : (focus === 'expenses' ? 'Расшифровка расходов маркетплейсов' : 'Формула чистой прибыли (P&L)');

  const netProfit = Number(kpi.net_profit || 0);
  const profitCls = netProfit > 0 ? 'text-profit' : (netProfit < 0 ? 'text-expense' : '');

  openDrawer({
    eyebrow: `Управленческий P&L · ${formatPeriodTitle(state.filters.from, state.filters.to)}`,
    title: focusTitle,
    mode: 'pnl',
    html: `
      <div class="formula-box">
        <div class="formula-line">
          <span>Выручка (${escapeHtml(formatNumber(kpi.units_sold || 0))} ед.)</span>
          <span class="mono">${escapeHtml(formatMoney(rev))} <span class="text-muted">(${escapeHtml(pct(rev))})</span></span>
        </div>
        <div class="formula-line">
          <span>Себестоимость списанных партий FIFO</span>
          ${formatOutflowCell(kpi.cogs_fifo || 0, ` <span class="text-muted">(${escapeHtml(pct(kpi.cogs_fifo || 0))})</span>`)}
        </div>
        <div class="formula-line is-total">
          <span>Валовая прибыль</span>
          <span class="mono">${escapeHtml(formatMoney(kpi.gross_profit || 0))} <span class="text-muted">(${escapeHtml(formatPercent(kpi.gross_margin_pct || 0))})</span></span>
        </div>
        <div class="formula-line">
          <span>Комиссия маркетплейсов</span>
          ${formatOutflowCell(exp.commission || 0, ` <span class="text-muted">(${escapeHtml(pct(exp.commission || 0))})</span>`)}
        </div>
        <div class="formula-line">
          <span>Логистика и доставка</span>
          ${formatOutflowCell(exp.logistics || 0, ` <span class="text-muted">(${escapeHtml(pct(exp.logistics || 0))})</span>`)}
        </div>
        <div class="formula-line">
          <span>Реклама и продвижение</span>
          ${formatOutflowCell(exp.advertising || 0, ` <span class="text-muted">(${escapeHtml(pct(exp.advertising || 0))})</span>`)}
        </div>
        ${Number(exp.other || 0) > 0 ? `
          <div class="formula-line">
            <span>Прочие удержания</span>
            ${formatOutflowCell(exp.other, ` <span class="text-muted">(${escapeHtml(pct(exp.other))})</span>`)}
          </div>
        ` : ''}
        <div class="formula-line is-total">
          <span>Чистая прибыль собственника</span>
          <span class="mono ${profitCls}">${escapeHtml(formatMoney(netProfit, { signed: netProfit !== 0 }))} (${escapeHtml(formatPercent(kpi.net_margin_pct || 0))})</span>
        </div>
      </div>

      <div>
        <div class="drawer-section-title">Контрольный инвариант склада FIFO (за всё время)</div>
        <div class="formula-box">
          <div class="formula-line">
            <span>Всего закуплено (${escapeHtml(formatNumber(inv.total_purchased_units || 0))} ед.)</span>
            <span class="mono">${escapeHtml(formatMoney(inv.total_purchased_value || 0))}</span>
          </div>
          <div class="formula-line">
            <span>Списано в FIFO COGS (${escapeHtml(formatNumber(inv.total_sold_units || 0))} ед.)</span>
            <span class="mono">${escapeHtml(formatMoney(inv.total_allocated_cogs || 0))}</span>
          </div>
          <div class="formula-line">
            <span>Остаток на складе (${escapeHtml(formatNumber(inv.total_remaining_units || 0))} ед.)</span>
            <span class="mono">${escapeHtml(formatMoney(inv.total_remaining_inventory_value || 0))}</span>
          </div>
          <div class="formula-line is-total">
            <span>Расхождение баланса</span>
            <span class="mono ${inv.is_balanced ? 'text-profit' : 'text-expense'}">${escapeHtml(formatMoney(inv.delta || 0))} · ${inv.is_balanced ? 'Сходится' : 'Ошибка'}</span>
          </div>
        </div>
      </div>
    `
  });
}

// ---------------- Modals: Add Receipt & Add Sale ----------------

function getAvailableStockMap() {
  const map = new Map();
  const lots = state.dashboard?.inventory_lots || [];
  for (const raw of lots) {
    const l = getLotFields(raw);
    const key = String(l.product_id);
    map.set(key, (map.get(key) || 0) + l.remaining_qty);
  }
  return map;
}

function populateProductSelects() {
  const stockMap = getAvailableStockMap();
  const products = state.products || [];

  const receiptSel = document.getElementById('receipt-product-id');
  const prevReceiptVal = receiptSel.value;
  receiptSel.innerHTML = [
    ...products.map((p) => {
      const pid = getProductId(p);
      return `<option value="${escapeHtml(pid)}">${escapeHtml(getProductName(p))}</option>`;
    }),
    '<option value="__new__">+ Создать новый товар</option>'
  ].join('');
  if (prevReceiptVal && [...receiptSel.options].some((o) => o.value === prevReceiptVal)) {
    receiptSel.value = prevReceiptVal;
  }
  toggleNewProductField();

  const saleSel = document.getElementById('sale-product-id');
  const prevSaleVal = saleSel.value;
  saleSel.innerHTML = products.map((p) => {
    const pid = getProductId(p);
    const stock = stockMap.get(String(pid)) ?? p.stock_qty ?? p.remaining_units ?? p.inventory_units ?? 0;
    return `<option value="${escapeHtml(pid)}">${escapeHtml(getProductName(p))} (остаток: ${escapeHtml(formatNumber(stock))} шт)</option>`;
  }).join('');
  if (prevSaleVal && [...saleSel.options].some((o) => o.value === prevSaleVal)) {
    saleSel.value = prevSaleVal;
  }
}

function toggleNewProductField() {
  const val = document.getElementById('receipt-product-id').value;
  const wrap = document.getElementById('receipt-new-product-wrap');
  const input = document.getElementById('receipt-new-product-name');
  const isNew = val === '__new__';
  wrap.hidden = !isNew;
  input.required = isNew;
}

function updateReceiptPreview() {
  const qty = Math.max(0, Number(document.getElementById('receipt-qty').value || 0));
  const unitCost = Math.max(0, Number(document.getElementById('receipt-unit-cost').value || 0));
  document.getElementById('receipt-preview-total').textContent = formatMoney(qty * unitCost);
}

function formatPreviewExpenses(expenses, revenue) {
  const expShare = revenue > 0 ? (expenses / revenue) * 100 : 0;
  if (expenses < 0.005) {
    return `${formatMoney(0)} (${formatPercent(0)})`;
  }
  return `−${formatMoney(expenses)} (${formatPercent(expShare)})`;
}

function updateSalePreview({ immediate = false } = {}) {
  const pid = Number(document.getElementById('sale-product-id').value);
  const marketplace = document.getElementById('sale-marketplace').value || 'OZON';
  const saleDate = document.getElementById('sale-date').value;
  const qty = Math.max(0, Math.floor(Number(document.getElementById('sale-qty').value || 0)));
  const unitPrice = Math.max(0, Number(document.getElementById('sale-unit-price').value || 0));
  const commission = Math.max(0, Number(document.getElementById('sale-commission').value || 0));
  const logistics = Math.max(0, Number(document.getElementById('sale-logistics').value || 0));
  const advertising = Math.max(0, Number(document.getElementById('sale-advertising').value || 0));

  const stockHintEl = document.getElementById('sale-stock-hint');
  const revEl = document.getElementById('sale-preview-revenue');
  const expEl = document.getElementById('sale-preview-expenses');
  const fifoEl = document.getElementById('sale-preview-fifo');
  const retroEl = document.getElementById('sale-preview-retro');
  const profitEl = document.getElementById('sale-preview-profit');

  const revenue = qty * unitPrice;
  const expenses = commission + logistics + advertising;
  revEl.textContent = formatMoney(revenue);
  expEl.textContent = formatPreviewExpenses(expenses, revenue);

  if (salePreviewTimer) {
    window.clearTimeout(salePreviewTimer);
    salePreviewTimer = null;
  }

  const seq = ++salePreviewSeq;

  if (!pid || !saleDate || qty <= 0) {
    if (!pid || !saleDate) {
      stockHintEl.textContent = 'Доступно: — шт';
      stockHintEl.classList.remove('text-expense');
    }
    fifoEl.textContent = '—';
    fifoEl.className = 'mono';
    profitEl.textContent = '—';
    profitEl.className = 'mono preview-strong';
    retroEl.hidden = true;
    return;
  }

  const runServerPreview = async () => {
    try {
      const res = await apiJson('/api/sales/preview', {
        method: 'POST',
        body: JSON.stringify({
          product_id: pid,
          marketplace,
          sale_date: saleDate,
          qty,
          unit_price: unitPrice,
          commission,
          logistics,
          advertising
        })
      });
      if (seq !== salePreviewSeq) return;

      const avail = Number(res.available_qty ?? 0);
      const srvRev = Number(res.revenue_total ?? revenue);
      const srvExp = Number(res.expenses_total ?? expenses);
      revEl.textContent = formatMoney(srvRev);
      expEl.textContent = formatPreviewExpenses(srvExp, srvRev);

      if (res.can_sell) {
        stockHintEl.textContent = `Доступно на дату: ${formatNumber(avail)} шт`;
        stockHintEl.classList.remove('text-expense');

        const cogs = Number(res.cogs_fifo ?? 0);
        if (cogs < 0.005) {
          fifoEl.textContent = formatMoney(0);
          fifoEl.className = 'mono text-muted';
        } else {
          fifoEl.textContent = `−${formatMoney(cogs)}`;
          fifoEl.className = 'mono text-expense';
        }

        const netProfit = Number(res.net_profit ?? (srvRev - cogs - srvExp));
        const netMargin = Number(res.net_margin_pct ?? (srvRev > 0 ? (netProfit / srvRev) * 100 : 0));
        profitEl.textContent = `${formatMoney(netProfit, { signed: netProfit !== 0 })} (${formatPercent(netMargin)})`;
        profitEl.className = `mono preview-strong ${netProfit > 0 ? 'text-profit' : (netProfit < 0 ? 'text-expense' : '')}`;

        if (res.retroactive) {
          const affected = Number(res.affected_sales_count || 0);
          retroEl.textContent = affected > 0
            ? `Ретро-дата: при проведении пересчитаются более поздние продажи (${formatNumber(affected)})`
            : 'Ретро-дата: хронология FIFO пересчитается автоматически';
          retroEl.hidden = false;
        } else {
          retroEl.hidden = true;
        }
      } else {
        stockHintEl.textContent = `Доступно на дату: ${formatNumber(avail)} шт`;
        stockHintEl.classList.add('text-expense');
        fifoEl.textContent = res.message || `Недостаточно остатка: доступно ${formatNumber(avail)} из ${formatNumber(qty)} шт`;
        fifoEl.className = 'mono text-expense preview-error-text';
        profitEl.textContent = '—';
        profitEl.className = 'mono preview-strong text-muted';
        retroEl.hidden = true;
      }
    } catch (err) {
      if (seq !== salePreviewSeq) return;
      fifoEl.textContent = err.message || 'Не удалось рассчитать FIFO';
      fifoEl.className = 'mono text-expense preview-error-text';
      profitEl.textContent = '—';
      profitEl.className = 'mono preview-strong text-muted';
      retroEl.hidden = true;
    }
  };

  if (immediate) {
    runServerPreview();
  } else {
    salePreviewTimer = window.setTimeout(runServerPreview, 120);
  }
}

function openModal(type) {
  const backdrop = document.getElementById(`modal-${type}-backdrop`);
  if (backdrop && backdrop.hidden) {
    state.lastModalFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  }

  populateProductSelects();
  if (type === 'receipt') {
    document.getElementById('receipt-form-error').hidden = true;
    updateReceiptPreview();
    backdrop.hidden = false;
    document.getElementById('receipt-product-id').focus();
  } else if (type === 'sale') {
    document.getElementById('sale-form-error').hidden = true;
    backdrop.hidden = false;
    updateSalePreview({ immediate: true });
    document.getElementById('sale-product-id').focus();
  }
}

function closeModal(type, { restoreFocus = true } = {}) {
  if (type === 'sale') {
    if (salePreviewTimer) {
      window.clearTimeout(salePreviewTimer);
      salePreviewTimer = null;
    }
    salePreviewSeq += 1;
  }

  const backdrop = document.getElementById(`modal-${type}-backdrop`);
  const wasOpen = backdrop && !backdrop.hidden;
  if (backdrop) {
    backdrop.hidden = true;
  }

  if (wasOpen && restoreFocus && state.lastModalFocus?.isConnected) {
    state.lastModalFocus.focus();
  }
  state.lastModalFocus = null;
}

// ---------------- Event Handlers ----------------

function setMobileSidebarOpen(open) {
  const sidebar = document.getElementById('sidebar');
  const backdrop = document.getElementById('sidebar-backdrop');
  sidebar.classList.toggle('is-open', open);
  backdrop.hidden = !open;
}

function bindEvents() {
  // Mobile menu toggle
  document.getElementById('mobile-menu-btn').addEventListener('click', () => setMobileSidebarOpen(true));
  document.getElementById('sidebar-close-btn').addEventListener('click', () => setMobileSidebarOpen(false));
  document.getElementById('sidebar-backdrop').addEventListener('click', () => setMobileSidebarOpen(false));

  // Navigation
  document.querySelectorAll('[data-nav]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const target = btn.getAttribute('data-nav');
      if (!target || target === state.view) {
        setMobileSidebarOpen(false);
        return;
      }
      state.view = target;
      setMobileSidebarOpen(false);
      renderChrome();
      if (state.view === 'sql-sync') {
        await refreshSqlPreview();
        renderSqlView();
      } else {
        renderAll();
      }
    });
  });

  // Date inputs (smart auto-adjust when from > to)
  const onDateChange = (changedField) => {
    const fromInput = document.getElementById('filter-from');
    const toInput = document.getElementById('filter-to');
    let fromVal = fromInput.value;
    let toVal = toInput.value;
    if (!fromVal || !toVal) return;

    let adjusted = false;
    if (fromVal > toVal) {
      if (changedField === 'from') {
        toVal = fromVal;
        toInput.value = toVal;
      } else {
        fromVal = toVal;
        fromInput.value = fromVal;
      }
      adjusted = true;
    }

    state.filters.from = fromVal;
    state.filters.to = toVal;
    state.activePreset = (fromVal === state.minKnownDate && toVal === state.maxKnownDate) ? 'all' : 'custom';

    if (adjusted) {
      showToast(`Период скорректирован: ${formatPeriodTitle(fromVal, toVal)}`);
    }
    refreshAll();
  };
  document.getElementById('filter-from').addEventListener('change', () => onDateChange('from'));
  document.getElementById('filter-to').addEventListener('change', () => onDateChange('to'));

  // Period presets
  document.querySelectorAll('[data-preset]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const preset = btn.getAttribute('data-preset');
      state.activePreset = preset;
      if (preset === 'all') {
        state.filters.from = state.minKnownDate || DEFAULT_FROM;
        state.filters.to = state.maxKnownDate || DEFAULT_TO;
      } else if (preset === '05-06') {
        state.filters.from = '2026-12-05';
        state.filters.to = '2026-12-06';
      } else if (preset === '07') {
        state.filters.from = '2026-12-07';
        state.filters.to = '2026-12-07';
      }
      setMobileSidebarOpen(false);
      refreshAll();
    });
  });

  // Marketplace filters (sidebar + header)
  document.querySelectorAll('[data-mp]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const mp = btn.getAttribute('data-mp');
      setMobileSidebarOpen(false);
      if (!mp || mp === state.filters.marketplace) return;
      state.filters.marketplace = mp;
      refreshAll();
    });
  });

  // Marketplace card click toggle
  document.getElementById('marketplace-compare-list').addEventListener('click', (e) => {
    const row = e.target.closest('[data-toggle-mp]');
    if (!row) return;
    const mp = row.getAttribute('data-toggle-mp');
    state.filters.marketplace = state.filters.marketplace === mp ? 'ALL' : mp;
    refreshAll();
  });

  // Lots filter toggle
  document.querySelectorAll('[data-lots-filter]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.lotsFilter = btn.getAttribute('data-lots-filter') || 'all';
      document.querySelectorAll('[data-lots-filter]').forEach((b) => {
        b.classList.toggle('is-active', b === btn);
      });
      if (state.dashboard) {
        renderLotsTable(state.dashboard.inventory_lots || [], document.getElementById('lots-tbody'), {
          onlyOpen: state.lotsFilter === 'open',
          compact: true
        });
      }
    });
  });

  // Retry button
  document.getElementById('btn-retry-load').addEventListener('click', () => refreshAll());

  // Reset to TZ baseline
  document.getElementById('btn-reset-data').addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      await apiJson('/api/reset', { method: 'POST', body: JSON.stringify({}) });
      state.minKnownDate = '';
      state.maxKnownDate = '';
      state.filters = { from: '', to: '', marketplace: 'ALL' };
      state.activePreset = 'all';
      state.lastSyncResult = null;
      document.getElementById('sync-last-result').hidden = true;
      closeDrawer({ restoreFocus: false });
      await refreshAll({ includeSql: state.view === 'sql-sync' });
      showToast('База восстановлена к исходным данным ТЗ');
    } catch (err) {
      showToast(err.message || 'Не удалось сбросить данные', 'error');
    } finally {
      btn.disabled = false;
    }
  });

  // Open / close modals
  document.querySelectorAll('[data-open-modal]').forEach((btn) => {
    btn.addEventListener('click', () => {
      setMobileSidebarOpen(false);
      openModal(btn.getAttribute('data-open-modal'));
    });
  });

  document.querySelectorAll('[data-close-modal]').forEach((btn) => {
    btn.addEventListener('click', () => closeModal(btn.getAttribute('data-close-modal')));
  });

  ['receipt', 'sale'].forEach((type) => {
    const backdrop = document.getElementById(`modal-${type}-backdrop`);
    backdrop.addEventListener('click', (e) => {
      if (e.target === backdrop) closeModal(type);
    });
  });

  // Receipt form live updates & submit
  document.getElementById('receipt-product-id').addEventListener('change', toggleNewProductField);
  document.getElementById('receipt-qty').addEventListener('input', updateReceiptPreview);
  document.getElementById('receipt-unit-cost').addEventListener('input', updateReceiptPreview);

  document.getElementById('form-receipt').addEventListener('submit', async (e) => {
    e.preventDefault();
    const errBox = document.getElementById('receipt-form-error');
    const errText = document.getElementById('receipt-form-error-text');
    const submitBtn = document.getElementById('receipt-submit-btn');
    errBox.hidden = true;

    const prodVal = document.getElementById('receipt-product-id').value;
    const isNewProd = prodVal === '__new__';
    const newName = document.getElementById('receipt-new-product-name').value.trim();
    const lotDate = document.getElementById('receipt-date').value;
    const qty = Number(document.getElementById('receipt-qty').value);
    const unitCost = Number(document.getElementById('receipt-unit-cost').value);
    const supplierName = document.getElementById('receipt-supplier').value.trim() || 'Поставщик';
    const documentRef = document.getElementById('receipt-doc-ref').value.trim() || `ПОСТ-${lotDate.replace(/-/g, '')}`;

    if (isNewProd && !newName) {
      errText.textContent = 'Укажите название нового товара';
      errBox.hidden = false;
      return;
    }
    if (!lotDate || !Number.isInteger(qty) || qty <= 0 || !Number.isFinite(unitCost) || unitCost < 0) {
      errText.textContent = 'Проверьте дату, целое количество (> 0) и цену закупки';
      errBox.hidden = false;
      return;
    }

    const payload = {
      product_id: isNewProd ? null : Number(prodVal),
      lot_date: lotDate,
      qty,
      unit_cost: unitCost,
      supplier_name: supplierName,
      document_ref: documentRef
    };
    if (isNewProd) {
      payload.new_product_name = newName;
    }

    submitBtn.disabled = true;
    try {
      await apiJson('/api/receipts', { method: 'POST', body: JSON.stringify(payload) });
      if (!state.minKnownDate || lotDate < state.minKnownDate) state.minKnownDate = lotDate;
      if (!state.maxKnownDate || lotDate > state.maxKnownDate) state.maxKnownDate = lotDate;
      if (lotDate < state.filters.from) {
        state.filters.from = lotDate;
      }
      if (lotDate > state.filters.to) {
        state.filters.to = lotDate;
      }
      state.activePreset = (state.filters.from === state.minKnownDate && state.filters.to === state.maxKnownDate) ? 'all' : 'custom';
      document.getElementById('receipt-new-product-name').value = '';
      document.getElementById('receipt-doc-ref').value = '';
      document.getElementById('receipt-supplier').value = '';
      closeModal('receipt');
      await refreshAll({ includeSql: state.view === 'sql-sync' });
      showToast('Поступление проведено, FIFO-партии пересчитаны');
    } catch (err) {
      errText.textContent = err.message || 'Не удалось провести поступление';
      errBox.hidden = false;
    } finally {
      submitBtn.disabled = false;
    }
  });

  // Sale form marketplace toggle, live preview & submit
  document.querySelectorAll('[data-sale-mp]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const mp = btn.getAttribute('data-sale-mp');
      document.getElementById('sale-marketplace').value = mp;
      document.querySelectorAll('[data-sale-mp]').forEach((b) => b.classList.toggle('is-active', b === btn));
      updateSalePreview();
    });
  });

  ['sale-product-id', 'sale-date', 'sale-qty', 'sale-unit-price', 'sale-commission', 'sale-logistics', 'sale-advertising'].forEach((id) => {
    document.getElementById(id).addEventListener('input', () => updateSalePreview());
    document.getElementById(id).addEventListener('change', () => updateSalePreview());
  });

  document.getElementById('form-sale').addEventListener('submit', async (e) => {
    e.preventDefault();
    const errBox = document.getElementById('sale-form-error');
    const errText = document.getElementById('sale-form-error-text');
    const submitBtn = document.getElementById('sale-submit-btn');
    errBox.hidden = true;

    const productId = Number(document.getElementById('sale-product-id').value);
    const marketplace = document.getElementById('sale-marketplace').value;
    const saleDate = document.getElementById('sale-date').value;
    const qty = Number(document.getElementById('sale-qty').value);
    const unitPrice = Number(document.getElementById('sale-unit-price').value);
    const commission = Number(document.getElementById('sale-commission').value || 0);
    const logistics = Number(document.getElementById('sale-logistics').value || 0);
    const advertising = Number(document.getElementById('sale-advertising').value || 0);

    if (!productId || !saleDate || !Number.isInteger(qty) || qty <= 0 || !Number.isFinite(unitPrice) || unitPrice < 0) {
      errText.textContent = 'Проверьте товар, дату, целое количество (> 0) и цену продажи';
      errBox.hidden = false;
      return;
    }

    const payload = {
      product_id: productId,
      marketplace,
      sale_date: saleDate,
      qty,
      unit_price: unitPrice,
      commission,
      logistics,
      advertising
    };

    submitBtn.disabled = true;
    try {
      await apiJson('/api/sales', { method: 'POST', body: JSON.stringify(payload) });
      if (!state.minKnownDate || saleDate < state.minKnownDate) state.minKnownDate = saleDate;
      if (!state.maxKnownDate || saleDate > state.maxKnownDate) state.maxKnownDate = saleDate;
      if (saleDate < state.filters.from) {
        state.filters.from = saleDate;
      }
      if (saleDate > state.filters.to) {
        state.filters.to = saleDate;
      }
      state.activePreset = (state.filters.from === state.minKnownDate && state.filters.to === state.maxKnownDate) ? 'all' : 'custom';
      if (state.filters.marketplace !== 'ALL' && state.filters.marketplace !== marketplace) {
        state.filters.marketplace = 'ALL';
      }
      closeModal('sale');
      await refreshAll({ includeSql: state.view === 'sql-sync' });
      showToast('Продажа проведена и списана по FIFO');
    } catch (err) {
      errText.textContent = err.message || 'Не удалось провести продажу';
      errBox.hidden = false;
    } finally {
      submitBtn.disabled = false;
    }
  });

  // Drill-down triggers (KPI, Waterfall button, Product rows, Lot rows, Sale rows)
  document.querySelectorAll('[data-drill]').forEach((btn) => {
    btn.addEventListener('click', () => openPnlDrilldown(btn.getAttribute('data-drill')));
  });

  const handleTableRowClick = (e) => {
    const productRow = e.target.closest('[data-product-id]');
    if (productRow) {
      openProductDrilldown(productRow.getAttribute('data-product-id'));
      return;
    }
    const lotRow = e.target.closest('[data-lot-id]');
    if (lotRow) {
      openLotDrilldown(lotRow.getAttribute('data-lot-id'));
      return;
    }
    const saleRow = e.target.closest('[data-sale-id]');
    if (saleRow) {
      openSaleDrilldown(saleRow.getAttribute('data-sale-id'));
    }
  };

  ['products-tbody', 'lots-tbody', 'sales-tbody', 'ledger-lots-tbody', 'ledger-sales-tbody'].forEach((id) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.addEventListener('click', handleTableRowClick);
    el.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        const row = e.target.closest('[data-product-id], [data-lot-id], [data-sale-id]');
        if (row) {
          e.preventDefault();
          handleTableRowClick(e);
        }
      }
    });
  });

  // Drawer interactions (close, bidirectional navigation via click + keyboard)
  document.getElementById('drawer-close-btn').addEventListener('click', () => closeDrawer());
  document.getElementById('drawer-backdrop').addEventListener('click', () => closeDrawer());

  const handleDrawerAction = (target) => {
    const backProductBtn = target.closest('[data-back-product]');
    if (backProductBtn) {
      openProductDrilldown(backProductBtn.getAttribute('data-back-product'));
      return true;
    }
    const backLotBtn = target.closest('[data-back-lot]');
    if (backLotBtn) {
      openLotDrilldown(backLotBtn.getAttribute('data-back-lot'));
      return true;
    }
    const backSaleBtn = target.closest('[data-back-sale]');
    if (backSaleBtn) {
      openSaleDrilldown(backSaleBtn.getAttribute('data-back-sale'));
      return true;
    }
    const saleInDrawer = target.closest('[data-drawer-sale-id]');
    if (saleInDrawer) {
      openSaleDrilldown(saleInDrawer.getAttribute('data-drawer-sale-id'), {
        backProductId: saleInDrawer.getAttribute('data-drawer-product-id'),
        backLotId: saleInDrawer.getAttribute('data-drawer-lot-id')
      });
      return true;
    }
    const lotInDrawer = target.closest('[data-drawer-lot-id]');
    if (lotInDrawer) {
      openLotDrilldown(lotInDrawer.getAttribute('data-drawer-lot-id'), {
        backSaleId: lotInDrawer.getAttribute('data-drawer-sale-back-id'),
        backProductId: lotInDrawer.getAttribute('data-drawer-product-back-id')
      });
      return true;
    }
    return false;
  };

  const drawerBody = document.getElementById('drawer-body');
  drawerBody.addEventListener('click', (e) => {
    handleDrawerAction(e.target);
  });
  drawerBody.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    const interactive = e.target.closest('[data-drawer-sale-id], [data-drawer-lot-id], [data-back-product], [data-back-lot], [data-back-sale]');
    if (!interactive) return;
    e.preventDefault();
    handleDrawerAction(interactive);
  });

  // SQL query tabs & buttons
  document.querySelectorAll('[data-sql-query]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const q = btn.getAttribute('data-sql-query');
      if (!q || q === state.sqlQuery) return;
      state.sqlQuery = q;
      await refreshSqlPreview();
    });
  });

  document.getElementById('btn-refresh-sql').addEventListener('click', refreshSqlPreview);
  document.getElementById('btn-copy-sql').addEventListener('click', async () => {
    const sql = state.sqlPreview?.sql || '';
    if (!sql) return;
    try {
      await navigator.clipboard.writeText(sql);
      showToast('SQL-запрос скопирован в буфер');
    } catch {
      showToast('Не удалось скопировать в буфер обмена', 'error');
    }
  });

  document.getElementById('sync-scenarios').addEventListener('click', async (e) => {
    const btn = e.target.closest('[data-scenario]');
    if (!btn) return;
    const scenario = btn.getAttribute('data-scenario');
    btn.disabled = true;
    try {
      const res = await apiJson('/api/simulate-sync', {
        method: 'POST',
        body: JSON.stringify({ scenario })
      });

      if (res?.dashboard) {
        trackMaxDateFromDashboard(res.dashboard);
        if (state.activePreset === 'all') {
          if (state.minKnownDate && state.minKnownDate < state.filters.from) {
            state.filters.from = state.minKnownDate;
          }
          if (state.maxKnownDate && state.maxKnownDate > state.filters.to) {
            state.filters.to = state.maxKnownDate;
          }
        }
      }

      await refreshAll({ includeSql: true });

      const status = String(res?.status || 'applied');
      const statusNorm = status.toLowerCase();
      const isDup = statusNorm.includes('duplicate') || statusNorm.includes('skip');
      const isRetro = statusNorm.includes('retro');
      const statusCls = isRetro ? 'is-retro' : (isDup ? 'is-duplicate' : 'is-applied');
      const msg = res?.message || res?.details || (isDup ? 'Повторная доставка отклонена ключом идемпотентности' : 'Событие синхронизации применено');

      const resultBox = document.getElementById('sync-last-result');
      resultBox.innerHTML = `
        <span class="status-tag ${statusCls}">
          <span class="status-tag-dot"></span>
          <span>${escapeHtml(status)}</span>
        </span>
        <span>${escapeHtml(msg)}</span>
      `;
      resultBox.hidden = false;

      showToast(
        isDup
          ? 'Дубликат события пропущен (идемпотентность)'
          : (isRetro ? 'Ретро-событие применено, FIFO пересчитан' : 'Синхронизация выполнена, данные обновлены')
      );
    } catch (err) {
      showToast(err.message || 'Ошибка имитации синхронизации', 'error');
    } finally {
      btn.disabled = false;
    }
  });

  // Escape key closes drawer or open modals
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    if (!document.getElementById('modal-sale-backdrop').hidden) {
      closeModal('sale');
    } else if (!document.getElementById('modal-receipt-backdrop').hidden) {
      closeModal('receipt');
    } else if (state.drawer.open) {
      closeDrawer();
    } else if (document.getElementById('sidebar').classList.contains('is-open')) {
      setMobileSidebarOpen(false);
    }
  });

  // Responsive Waterfall redraw
  const wfHost = document.getElementById('waterfall-svg-host');
  if (typeof ResizeObserver === 'function' && wfHost) {
    let rafId = 0;
    const ro = new ResizeObserver(() => {
      if (state.view !== 'overview' || !state.dashboard) return;
      window.cancelAnimationFrame(rafId);
      rafId = window.requestAnimationFrame(renderWaterfall);
    });
    ro.observe(wfHost);
  }
}

// ---------------- Bootstrap ----------------

async function init() {
  hydrateIcons(document);
  bindEvents();
  await refreshAll({ includeSql: false });
}

init();
