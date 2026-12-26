import type { Query } from '@/api/request';
import type { Value } from '@/api/models';
import type { Day } from './index';

type Preview = {
  risks: { risk: string; target_date: string; target_slot: number }[];
  points: unknown[];
  metrics: Record<string, number>;
};

export async function forecastPreview(
  path: string,
  p: Query,
  load: <T>(date: string, key: string | number) => Promise<T>,
) {
  const date = String(p.date);
  if (date !== '2026-09-07') throw Error('本地预览仅覆盖 9 月 7 日');
  const base = { date, placeholder: true, model_name: 'grid_slot_mean' };
  if (path === '/forecast/heatmap') {
    const [day, values] = await Promise.all([
      load<Day>(date, 'day'),
      load<Record<string, Value>>(date, 'preview-' + Number(p.target_slot)),
    ]);
    const points = day.grids
      .filter((g) => g.pile_count)
      .map(({ district, street, grid_id, lng, lat }) => ({
        district,
        street,
        grid_id,
        lng,
        lat,
        value: values[grid_id],
        quality: values[grid_id] == null ? 'missing' : 'ok',
        unit: 'kW',
      }));
    const vs = Object.values(values)
      .filter((v): v is number => v != null)
      .sort((a, b) => a - b);
    return {
      ...base,
      mode: 'grid',
      points,
      slot: p.target_slot,
      metric: 'predicted_charge_load_kw',
      unit: 'kW',
      color_domain: { max: vs[Math.floor(vs.length * 0.99)] ?? 0 },
    };
  }
  const preview = await load<Preview>(date, 'preview');
  if (path === '/forecast/series')
    return {
      ...base,
      points: preview.points,
      band_method: '误差带采用 9 月 5–6 日全市负荷残差的 5% 和 95% 分位数',
    };
  const slot = Number(p.slot || 72);
  const warnings = Array.from(
    { length: 4 },
    (_, i) =>
      preview.risks[slot + i] ?? {
        risk: 'missing',
        target_slot: slot + i - 95,
        target_date: '2026-09-08',
        placeholder: true,
        model_name: '无数据',
      },
  );
  return {
    ...base,
    slot,
    warnings,
    metrics: preview.metrics,
    evaluation_scope: '9 月 7 日有效网格时段 · 9 月 2–4 日同段均值基线',
  };
}
