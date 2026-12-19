const MONTHS_SHORT = ['янв', 'фев', 'мар', 'апр', 'мая', 'июн', 'июл', 'авг', 'сен', 'окт', 'ноя', 'дек'];

export function escapeHtml(value) {
  if (value === null || value === undefined) return '';
  return String(value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

export function formatNumber(value, decimals = 0) {
  const num = Number(value);
  if (!Number.isFinite(num)) return '0';
  return new Intl.NumberFormat('ru-RU', {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals
  }).format(num);
}

export function formatMoney(value, { signed = false, showCurrency = true } = {}) {
  const num = Number(value);
  if (!Number.isFinite(num)) return showCurrency ? '0\u00A0₽' : '0';

  const rounded = Math.round(num * 100) / 100;
  const isWhole = Math.abs(rounded - Math.round(rounded)) < 0.001;
  const absVal = Math.abs(rounded);

  const formatted = new Intl.NumberFormat('ru-RU', {
    minimumFractionDigits: isWhole ? 0 : 2,
    maximumFractionDigits: isWhole ? 0 : 2
  }).format(absVal);

  let prefix = '';
  if (rounded < -0.0001) prefix = '−';
  else if (signed && rounded > 0.0001) prefix = '+';

  return showCurrency ? `${prefix}${formatted}\u00A0₽` : `${prefix}${formatted}`;
}

export function formatPercent(value) {
  const num = Number(value);
  if (!Number.isFinite(num) || Object.is(num, -0) || Math.abs(num) < 0.005) {
    return '0,00\u00A0%';
  }
  const absVal = Math.abs(num);
  const formatted = new Intl.NumberFormat('ru-RU', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2
  }).format(absVal);
  const prefix = num < 0 ? '−' : '';
  return `${prefix}${formatted}\u00A0%`;
}

export function formatShortDate(iso) {
  if (!iso) return '—';
  const match = String(iso).match(/^(\d{4})-(\d{2})-(\d{2})/);
  if (!match) return String(iso);
  return `${match[3]}.${match[2]}`;
}

export function formatFullDate(iso) {
  if (!iso) return '—';
  const raw = String(iso).trim();

  // Pure YYYY-MM-DD date: keep strictly without timezone shift
  const dateOnly = raw.match(/^(\d{4})-(\d{2})-(\d{2})$/);
  if (dateOnly) {
    return `${dateOnly[3]}.${dateOnly[2]}.${dateOnly[1]}`;
  }

  // SQLite UTC timestamp (YYYY-MM-DD HH:MM:SS) or ISO datetime -> local browser time
  const dtMatch = raw.match(/^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)(Z|[+-]\d{2}:?\d{2})?$/);
  if (dtMatch) {
    const normalized = dtMatch[5]
      ? `${dtMatch[1]}-${dtMatch[2]}-${dtMatch[3]}T${dtMatch[4]}${dtMatch[5]}`
      : `${dtMatch[1]}-${dtMatch[2]}-${dtMatch[3]}T${dtMatch[4]}Z`;
    const parsed = new Date(normalized);
    if (!Number.isNaN(parsed.getTime())) {
      const dd = String(parsed.getDate()).padStart(2, '0');
      const mm = String(parsed.getMonth() + 1).padStart(2, '0');
      const yyyy = parsed.getFullYear();
      const hh = String(parsed.getHours()).padStart(2, '0');
      const min = String(parsed.getMinutes()).padStart(2, '0');
      return `${dd}.${mm}.${yyyy} ${hh}:${min}`;
    }
    return `${dtMatch[3]}.${dtMatch[2]}.${dtMatch[1]} ${dtMatch[4].slice(0, 5)}`;
  }

  const match = raw.match(/^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}:\d{2}))?/);
  if (!match) return raw;
  const datePart = `${match[3]}.${match[2]}.${match[1]}`;
  return match[4] ? `${datePart} ${match[4]}` : datePart;
}

export function formatPeriodTitle(fromIso, toIso) {
  if (!fromIso || !toIso) return 'Весь период';
  const f = String(fromIso).match(/^(\d{4})-(\d{2})-(\d{2})/);
  const t = String(toIso).match(/^(\d{4})-(\d{2})-(\d{2})/);
  if (!f || !t) return `${fromIso} — ${toIso}`;

  const fMonth = MONTHS_SHORT[Number(f[2]) - 1] || f[2];
  const tMonth = MONTHS_SHORT[Number(t[2]) - 1] || t[2];

  if (fromIso === toIso) {
    return `${f[3]} ${fMonth} ${f[1]}`;
  }
  if (f[1] === t[1] && f[2] === t[2]) {
    return `${f[3]}–${t[3]} ${fMonth} ${f[1]}`;
  }
  if (f[1] === t[1]) {
    return `${f[3]} ${fMonth} – ${t[3]} ${tMonth} ${f[1]}`;
  }
  return `${f[3]} ${fMonth} ${f[1]} – ${t[3]} ${tMonth} ${t[1]}`;
}

export function marketplaceLabel(code) {
  const norm = String(code || '').toUpperCase();
  if (norm === 'OZON') return 'Ozon';
  if (norm === 'WB' || norm === 'WILDBERRIES') return 'WB';
  if (norm === 'ALL' || !norm) return 'Все площадки';
  return String(code);
}

const SQL_KEYWORDS = new Set([
  'SELECT', 'FROM', 'WHERE', 'JOIN', 'LEFT', 'RIGHT', 'INNER', 'ON', 'AS',
  'GROUP', 'BY', 'ORDER', 'HAVING', 'LIMIT', 'OFFSET', 'WITH', 'UNION', 'ALL',
  'AND', 'OR', 'NOT', 'IN', 'IS', 'NULL', 'CASE', 'WHEN', 'THEN', 'ELSE', 'END',
  'COALESCE', 'SUM', 'COUNT', 'ROUND', 'NULLIF', 'CAST', 'ASC', 'DESC', 'DISTINCT'
]);

export function highlightSql(rawSql) {
  const src = String(rawSql || '');
  const tokenRegex = /(--[^\n]*|\/\*[\s\S]*?\*\/|'(?:''|[^'])*'|:[A-Za-z_][A-Za-z0-9_]*|\b\d+(?:\.\d+)?\b|\b[A-Za-z_][A-Za-z0-9_]*\b)/g;
  let result = '';
  let lastIndex = 0;

  for (const match of src.matchAll(tokenRegex)) {
    const idx = match.index;
    if (idx > lastIndex) {
      result += escapeHtml(src.slice(lastIndex, idx));
    }
    const token = match[0];
    if (token.startsWith('--') || token.startsWith('/*')) {
      result += `<span class="sql-cmt">${escapeHtml(token)}</span>`;
    } else if (token.startsWith("'")) {
      result += `<span class="sql-str">${escapeHtml(token)}</span>`;
    } else if (token.startsWith(':')) {
      result += `<span class="sql-param">${escapeHtml(token)}</span>`;
    } else if (/^\d/.test(token)) {
      result += `<span class="sql-num">${escapeHtml(token)}</span>`;
    } else if (SQL_KEYWORDS.has(token.toUpperCase())) {
      result += `<span class="sql-kw">${escapeHtml(token)}</span>`;
    } else {
      result += escapeHtml(token);
    }
    lastIndex = idx + token.length;
  }

  if (lastIndex < src.length) {
    result += escapeHtml(src.slice(lastIndex));
  }
  return result;
}
