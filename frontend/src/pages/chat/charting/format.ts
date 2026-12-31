import { isRatioUnit } from './compat';

// Intl's default halfExpand rounds decimal ties away from zero, like ROUND_HALF_UP.
// Normalize SUM noise only for display. Tables, sorting and CSV retain the raw values.
export function formatDecimal(value: number, digits = 2, fixed = false): string {
  if (!Number.isFinite(value)) return '—';
  const amount = Number(value.toFixed(8));
  const normalized = Math.abs(amount) < 0.5 / 10 ** digits ? 0 : amount;
  return normalized.toLocaleString('zh-CN', {
    minimumFractionDigits: fixed ? digits : 0,
    maximumFractionDigits: digits,
  });
}

export function formatMeasure(value: number | null | undefined, unit = '', digits = 2): string {
  if (value == null || !Number.isFinite(value)) return '—';
  if (isRatioUnit(unit)) {
    const pct = unit.trim().toLowerCase() === 'ratio' ? value * 100 : value;
    return formatDecimal(pct, 2, true) + '%';
  }
  return formatDecimal(value, digits);
}
