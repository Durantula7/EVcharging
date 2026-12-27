import { format, timeLabel, type Heat, type Value } from '@/api/models';
import { deviation, predictionOnly, type Sample } from './forecast';

export function signed(value: Value) {
  return (value != null && value > 0 ? '+' : '') + format(value, '', 2);
}

export function chartData(points: Sample[]) {
  const bySlot = new Map(points.map((p) => [p.slot, p]));
  const cells = Array.from({ length: 96 }, (_, i) => {
    const p = bySlot.get(i + 1);
    const delta = deviation(p).signed;
    const predicted = p?.predicted_kw ?? null;
    const actual = p && !predictionOnly(p) ? p.actual_kw : null;
    const status =
      predicted == null
        ? '数据不可用'
        : delta == null
          ? '仅预测，实测缺失'
          : `实测 ${format(actual, '', 2)} · 偏差 ${signed(delta)} kW`;
    return {
      slot: i + 1,
      predicted,
      actual,
      delta,
      label: `${timeLabel(i + 1)}　预测 ${format(predicted, '', 2)}　${status}`,
    };
  });
  const hours = Array.from({ length: 24 }, (_, h) => {
    const group = cells.slice(h * 4, h * 4 + 4);
    const paired = group.filter((c) => c.delta != null);
    const available = paired.length ? paired : group.filter((c) => c.predicted != null);
    // Use the identical quarters for both means. A wholly unobserved hour has only a forecast.
    const predicted = available.length
      ? available.reduce((sum, c) => sum + c.predicted!, 0) / available.length
      : null;
    const actual = paired.length ? paired.reduce((sum, c) => sum + c.actual!, 0) / paired.length : null;
    const hour = String(h).padStart(2, '0');
    const label =
      predicted == null
        ? `${hour} 时　数据不可用`
        : `${hour} 时均值　预测 ${format(predicted, '', 2)} kW　` +
          (actual == null ? '仅预测' : `实测 ${format(actual, '', 2)} kW　配对 ${paired.length}/4 个时段`);
    return { hour, predicted, actual, count: paired.length, label, slot: h * 4 + 1 };
  });
  const peak = Math.max(...hours.flatMap((h) => [h.predicted ?? 0, h.actual ?? 0]));
  const step = 10 ** Math.floor(Math.log10((peak || 1) / 4));
  const max = Math.ceil((peak || 1) / (4 * step)) * 4 * step;
  const valid = cells.filter((c) => c.delta != null).sort((a, b) => Math.abs(a.delta!) - Math.abs(b.delta!));
  // Limit the colour scale, never the displayed numbers. A single extreme error
  // should not turn the other 95 intervals white.
  const worst = valid.at(-1);
  const scale = Math.abs(valid[Math.floor((valid.length - 1) * 0.95)]?.delta || worst?.delta || 0);
  return { hours, cells, max, scale, worst };
}

export function errorColor(delta: Value, scale: number) {
  if (delta == null) return undefined;
  const factor = scale ? Math.sqrt(Math.min(1, Math.abs(delta) / scale)) : 0;
  const end = delta > 0 ? [194, 75, 38] : [48, 102, 166];
  return 'rgb(' + [237, 241, 236].map((v, i) => Math.round(v + (end[i] - v) * factor)).join(',') + ')';
}

export const mapLabels = { load: '预测负荷', actual: '实测负荷', error: '绝对误差' };
export type Layer = keyof typeof mapLabels;

function percentile99(values: number[]) {
  if (!values.length) return 0;
  values.sort((a, b) => a - b);
  const idx = (values.length - 1) * 0.99;
  const low = values[Math.floor(idx)];
  return low + (values[Math.ceil(idx)] - low) * (idx % 1);
}

export function heatLayer(heat: Heat, layer: Layer): Heat {
  const points =
    layer === 'load'
      ? heat.points
      : heat.points.map((p) => {
          const value =
            p.prediction_only || p.actual_kw == null || p.value == null
              ? null
              : layer === 'actual'
                ? p.actual_kw
                : Math.abs(p.value - p.actual_kw);
          return { ...p, value, quality: value == null ? ('missing' as const) : ('ok' as const) };
        });
  // One kW scale for both load layers. A separate scale keeps small errors visible.
  const p99 =
    layer === 'error'
      ? percentile99(points.flatMap((p) => (p.value == null ? [] : [p.value])))
      : Math.max(
          heat.color_domain.max,
          percentile99(
            heat.points.flatMap((p) => (p.prediction_only || p.actual_kw == null ? [] : [p.actual_kw])),
          ),
        );
  return {
    ...heat,
    points,
    metric: layer === 'load' ? heat.metric : layer === 'error' ? 'absolute_error_kw' : 'actual_kw',
    color_domain: { max: p99 },
  };
}
