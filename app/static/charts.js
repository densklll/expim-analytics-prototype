import { escapeHtml, formatMoney, formatPercent } from './format.js';

function niceStep(range, targetTicks = 4) {
  if (range <= 0) return 1000;
  const rough = range / targetTicks;
  const pow = Math.pow(10, Math.floor(Math.log10(rough)));
  const frac = rough / pow;
  let niceFrac = 1;
  if (frac <= 1) niceFrac = 1;
  else if (frac <= 2) niceFrac = 2;
  else if (frac <= 2.5) niceFrac = 2.5;
  else if (frac <= 5) niceFrac = 5;
  else niceFrac = 10;
  return niceFrac * pow;
}

function formatAxisTick(value) {
  const abs = Math.abs(value);
  if (abs < 0.001) return '0 ₽';
  const sign = value < 0 ? '−' : '';
  if (abs >= 1_000_000) {
    const formatted = new Intl.NumberFormat('ru-RU', {
      minimumFractionDigits: 1,
      maximumFractionDigits: 1
    }).format(abs / 1_000_000);
    return `${sign}${formatted} млн`;
  }
  if (abs >= 100_000) {
    const formatted = new Intl.NumberFormat('ru-RU', {
      maximumFractionDigits: 0
    }).format(Math.round(abs / 1000));
    return `${sign}${formatted} тыс`;
  }
  return `${sign}${new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 0 }).format(Math.round(abs))} ₽`;
}

function formatCompactAmount(value, slotWidth = 96) {
  const num = Number(value);
  if (!Number.isFinite(num) || Math.abs(num) < 0.005) return '0';
  const abs = Math.abs(num);
  const sign = num < 0 ? '−' : '';

  if (abs >= 1_000_000) {
    const maxDec = abs < 10_000_000 ? 2 : 1;
    const formatted = new Intl.NumberFormat('ru-RU', {
      minimumFractionDigits: 1,
      maximumFractionDigits: maxDec
    }).format(abs / 1_000_000);
    return `${sign}${formatted} млн`;
  }

  if (abs >= 100_000 && slotWidth < 96) {
    const formatted = new Intl.NumberFormat('ru-RU', {
      maximumFractionDigits: 0
    }).format(Math.round(abs / 1000));
    return `${sign}${formatted} тыс`;
  }

  const rounded = Math.round(abs);
  if (rounded === 0) return '0';
  const formatted = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 0 }).format(rounded);
  return `${sign}${formatted}`;
}

export function buildWaterfallSteps(kpi) {
  const rev = Number(kpi?.revenue || 0);
  const cogs = Number(kpi?.cogs_fifo || 0);
  const gross = Number(kpi?.gross_profit ?? (rev - cogs));
  const exp = kpi?.expenses_breakdown || {};
  const comm = Number(exp.commission || 0);
  const logi = Number(exp.logistics || 0);
  const adv = Number(exp.advertising || 0);
  const other = Number(exp.other || 0);
  const net = Number(kpi?.net_profit ?? (gross - comm - logi - adv - other));

  const steps = [
    {
      key: 'revenue',
      label: 'Выручка',
      type: 'total',
      start: 0,
      end: rev,
      delta: rev,
      color: '#1E40AF',
      desc: 'Сумма продаж по выбранным площадкам',
      drill: 'pnl'
    },
    {
      key: 'cogs',
      label: 'FIFO COGS',
      type: 'delta',
      start: rev,
      end: rev - cogs,
      delta: -cogs,
      color: '#B91C1C',
      desc: 'Себестоимость реализованных товаров по FIFO',
      drill: 'fifo'
    },
    {
      key: 'gross',
      label: 'Валовая',
      type: 'subtotal',
      start: 0,
      end: gross,
      delta: gross,
      color: '#404040',
      desc: 'Валовая прибыль до удержаний маркетплейсов',
      drill: 'pnl'
    },
    {
      key: 'commission',
      label: 'Комиссия',
      type: 'delta',
      start: gross,
      end: gross - comm,
      delta: -comm,
      color: '#B91C1C',
      desc: 'Комиссия маркетплейсов за реализацию',
      drill: 'expenses'
    },
    {
      key: 'logistics',
      label: 'Логистика',
      type: 'delta',
      start: gross - comm,
      end: gross - comm - logi,
      delta: -logi,
      color: '#B91C1C',
      desc: 'Доставка до покупателя, приёмка и возвраты',
      drill: 'expenses'
    },
    {
      key: 'advertising',
      label: 'Реклама',
      type: 'delta',
      start: gross - comm - logi,
      end: gross - comm - logi - adv,
      delta: -adv,
      color: '#B91C1C',
      desc: 'Расходы на продвижение внутри площадок',
      drill: 'expenses'
    }
  ];

  if (other > 0) {
    const afterAdv = gross - comm - logi - adv;
    steps.push({
      key: 'other',
      label: 'Прочее',
      type: 'delta',
      start: afterAdv,
      end: afterAdv - other,
      delta: -other,
      color: '#B91C1C',
      desc: 'Прочие удержания и услуги площадок',
      drill: 'expenses'
    });
  }

  steps.push({
    key: 'net',
    label: 'Чистая',
    type: 'total',
    start: 0,
    end: net,
    delta: net,
    color: net >= 0 ? '#15803D' : '#B91C1C',
    desc: 'Итоговая чистая прибыль за период',
    drill: 'pnl'
  });

  return steps;
}

export function renderWaterfallChart({ host, tooltip, stage, kpi, onStepClick }) {
  if (!host) return;

  const rev = Number(kpi?.revenue || 0);
  const cogs = Number(kpi?.cogs_fifo || 0);
  const expTotal = Number(kpi?.expenses_total || 0);

  if (rev === 0 && cogs === 0 && expTotal === 0) {
    host.innerHTML = `
      <div class="chart-empty">
        <div class="chart-empty-title">За выбранный период нет операций продажи</div>
        <div class="chart-empty-sub">Измените фильтр периода или проведите новую продажу</div>
      </div>
    `;
    if (tooltip) tooltip.hidden = true;
    return;
  }

  const steps = buildWaterfallSteps(kpi);
  const containerWidth = host.clientWidth || 680;
  const width = Math.max(480, containerWidth);
  const height = 296;

  const padLeft = 72;
  const padRight = 16;
  const padTop = 32;
  const padBottom = 48;
  const plotW = width - padLeft - padRight;
  const plotH = height - padTop - padBottom;

  const allValues = [0];
  for (const s of steps) {
    allValues.push(s.start, s.end);
  }
  const rawMin = Math.min(...allValues);
  const rawMax = Math.max(...allValues, 100);

  const stepSize = niceStep(rawMax - rawMin, 4);
  const yMin = rawMin < 0 ? Math.floor(rawMin / stepSize) * stepSize - stepSize * 0.35 : 0;
  const yMax = Math.ceil((rawMax * 1.1) / stepSize) * stepSize;
  const ySpan = Math.max(1, yMax - yMin);

  const yToPx = (val) => padTop + ((yMax - val) / ySpan) * plotH;
  const yZero = yToPx(0);

  const ticks = [];
  const firstTick = Math.ceil(yMin / stepSize) * stepSize;
  for (let v = firstTick; v <= yMax + 0.001; v += stepSize) {
    ticks.push(v);
  }

  const slotW = plotW / steps.length;
  const barW = Math.min(52, Math.max(30, Math.round(slotW * 0.56)));

  const gridMarkup = ticks.map((t) => {
    const y = Math.round(yToPx(t)) + 0.5;
    const isZero = Math.abs(t) < 0.001;
    const stroke = isZero ? 'rgba(23, 23, 23, 0.22)' : 'rgba(23, 23, 23, 0.07)';
    return `
      <line x1="${padLeft}" y1="${y}" x2="${width - padRight}" y2="${y}" stroke="${stroke}" stroke-width="1"/>
      <text x="${padLeft - 10}" y="${y + 4}" text-anchor="end" class="wf-axis-text">${escapeHtml(formatAxisTick(t))}</text>
    `;
  }).join('');

  const connectorsMarkup = steps.slice(0, -1).map((step, i) => {
    const x1 = padLeft + i * slotW + slotW / 2 + barW / 2;
    const x2 = padLeft + (i + 1) * slotW + slotW / 2 - barW / 2;
    const y = Math.round(yToPx(step.end)) + 0.5;
    if (x2 <= x1) return '';
    return `<line x1="${x1}" y1="${y}" x2="${x2}" y2="${y}" stroke="rgba(23, 23, 23, 0.22)" stroke-width="1" stroke-dasharray="3 3"/>`;
  }).join('');

  const barsMarkup = steps.map((step, i) => {
    const colX = padLeft + i * slotW;
    const cx = colX + slotW / 2;
    const bx = cx - barW / 2;

    const topVal = Math.max(step.start, step.end);
    const botVal = Math.min(step.start, step.end);
    const yTop = yToPx(topVal);
    const yBot = yToPx(botVal);
    const rawH = Math.max(2, yBot - yTop);

    const isNegativeBelow = (step.end < 0 && step.type !== 'delta') || (step.type === 'delta' && topVal <= 0);
    const labelY = isNegativeBelow ? Math.min(height - 30, yBot + 14) : Math.max(14, yTop - 8);
    const rawAmount = step.type === 'delta' ? step.delta : step.end;
    const valueText = formatCompactAmount(rawAmount, slotW);
    const labelColor = step.type === 'delta'
      ? (Math.abs(rawAmount) < 0.005 ? '#737373' : '#B91C1C')
      : (step.key === 'net' ? step.color : '#171717');

    const radius = rawH >= 6 ? 4 : 1;

    return `
      <g class="wf-col" data-wf-idx="${i}" tabindex="0" role="button" aria-label="${escapeHtml(step.label)}: ${escapeHtml(formatMoney(step.type === 'delta' ? step.delta : step.end))}">
        <rect x="${colX + 2}" y="${padTop - 16}" width="${Math.max(10, slotW - 4)}" height="${plotH + 20}" rx="8" class="wf-hover-band"/>
        <rect x="${bx}" y="${yTop}" width="${barW}" height="${rawH}" rx="${radius}" fill="${step.color}" class="wf-bar"/>
        <text x="${cx}" y="${labelY}" text-anchor="middle" fill="${labelColor}" class="wf-val-text">${escapeHtml(valueText)}</text>
        <text x="${cx}" y="${height - 12}" text-anchor="middle" class="wf-x-text">${escapeHtml(step.label)}</text>
      </g>
    `;
  }).join('');

  host.innerHTML = `
    <svg class="wf-svg" viewBox="0 0 ${width} ${height}" width="${width}" height="${height}" role="img" aria-label="Каскад формирования чистой прибыли">
      ${gridMarkup}
      ${connectorsMarkup}
      ${barsMarkup}
    </svg>
  `;

  const svg = host.querySelector('.wf-svg');
  if (!svg) return;

  const showTip = (idx, clientAnchorEl) => {
    if (!tooltip || !stage) return;
    const step = steps[idx];
    if (!step) return;

    const amount = step.type === 'delta' ? step.delta : step.end;
    const sharePct = rev > 0 ? (Math.abs(amount) / rev) * 100 : 0;
    const shareLabel = step.key === 'revenue' ? '100,00 % база' : `${formatPercent(sharePct)} от выручки`;

    tooltip.innerHTML = `
      <div class="tt-head">
        <span class="tt-dot" style="background:${step.color}"></span>
        <span class="tt-title">${escapeHtml(step.label)}</span>
      </div>
      <div class="tt-val mono">${escapeHtml(formatMoney(amount, { signed: step.type === 'delta' && Math.abs(amount) >= 0.005 }))}</div>
      <div class="tt-meta">${escapeHtml(shareLabel)}</div>
      <div class="tt-desc">${escapeHtml(step.desc)}</div>
    `;
    tooltip.hidden = false;

    const stageRect = stage.getBoundingClientRect();
    const elRect = clientAnchorEl.getBoundingClientRect();
    const tipRect = tooltip.getBoundingClientRect();

    let left = elRect.left - stageRect.left + elRect.width / 2 - tipRect.width / 2;
    left = Math.max(8, Math.min(stageRect.width - tipRect.width - 8, left));
    let top = elRect.top - stageRect.top - tipRect.height - 8;
    if (top < 8) {
      top = Math.min(stageRect.height - tipRect.height - 8, elRect.top - stageRect.top + 36);
    }

    tooltip.style.transform = `translate3d(${Math.round(left)}px, ${Math.round(top)}px, 0)`;
  };

  const hideTip = () => {
    if (tooltip) tooltip.hidden = true;
  };

  const cols = svg.querySelectorAll('.wf-col');
  for (const col of cols) {
    const idx = Number(col.getAttribute('data-wf-idx'));
    const barRect = col.querySelector('.wf-bar') || col;

    col.addEventListener('mouseenter', () => showTip(idx, barRect));
    col.addEventListener('mouseleave', hideTip);
    col.addEventListener('focus', () => showTip(idx, barRect));
    col.addEventListener('blur', hideTip);
    col.addEventListener('click', () => {
      if (typeof onStepClick === 'function') {
        onStepClick(steps[idx]);
      }
    });
    col.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        if (typeof onStepClick === 'function') {
          onStepClick(steps[idx]);
        }
      }
    });
  }
}
