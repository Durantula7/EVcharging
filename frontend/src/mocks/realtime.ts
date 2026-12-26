import type { Query } from '@/api/request';
import type { LiveAlert, Rule, LiveWindow } from '@/api/live';
import type { Value } from '@/api/models';
import type { Day, Frame } from './index';

const rules: Rule[] = [
  {
    rule_id: 'R-OVERLOAD',
    description: '网格负载率',
    level: 'p0',
    threshold: 0.05,
    unit: 'ratio',
    adjustable: false,
    enabled: true,
  },
  {
    rule_id: 'R-MISSING',
    description: '网侧缺测率',
    level: 'p1',
    threshold: 0.05,
    unit: 'ratio',
    adjustable: true,
    enabled: true,
  },
  {
    rule_id: 'R-CITY-PEAK',
    description: '全市充电负荷',
    level: 'p1',
    threshold: 230000,
    unit: 'kW',
    adjustable: true,
    enabled: true,
  },
];
const acknowledged = new Set<string>();
function stamp(date: string, step: number) {
  return new Date(Date.parse(date + 'T00:00:00Z') + step * 900000).toISOString().slice(0, 19) + '+08:00';
}
function windowOf(date: string, slot: number): LiveWindow {
  return { start: stamp(date, slot - 1), end: stamp(date, slot), slot, phase: 'final' };
}
function sum(frame: Frame, index: number) {
  let total = 0,
    hasValue = false;
  for (const row of Object.values(frame)) {
    const value = row[index];
    if (value != null) {
      total += value;
      hasValue = true;
    }
  }
  return hasValue ? Number(total.toFixed(3)) : null;
}
function metric(value: Value, unit: string) {
  return { value, unit, quality: value == null ? 'missing' : 'ok' };
}
export function localWindow(
  day: Day,
  frame: Frame,
  slot: number,
  path: string,
  p: Query,
  method: string,
  body: unknown,
) {
  const date = day.date;
  const window = windowOf(date, slot);
  if (path === '/realtime/timeseries') {
    // Keep the latest 12 completed windows visible while reviewing an earlier slot.
    const end = Math.max(69, slot);
    return {
      points: day.curves.city
        .slice(0, end)
        .map((pair, i) => ({ ...windowOf(date, i + 1), value: pair[0] }))
        .slice(-Number(p.limit || 12)),
    };
  }
  if (path === '/realtime/rules') return { rules: structuredClone(rules) };
  if (method === 'PUT') {
    const rule = rules.find((r) => r.rule_id === path.split('/').pop());
    const t = Number((body as { threshold: number }).threshold);
    if (!rule?.adjustable || !Number.isFinite(t) || t <= 0 || (rule.unit === 'ratio' && t > 1))
      throw Error('请检查规则和阈值范围');
    rule.threshold = t;
    return { ...rule };
  }
  const metrics = {
    charge_load_kw: metric(sum(frame, 0), 'kW'),
    veh_count: metric(sum(frame, 3), '辆'),
    charging_veh_count: metric(sum(frame, 4), '辆'),
    online_pile_count: metric(sum(frame, 5), '根'),
  };
  const alerts: LiveAlert[] = [];
  function add(rule: Rule, title: string, message: string, value: number, grid?: Day['grids'][number]) {
    const id = [date, slot, rule.rule_id, grid?.grid_id || 'city'].join('-');
    alerts.push({
      alert_id: id,
      rule_id: rule.rule_id,
      level: rule.level,
      title,
      message,
      unit: rule.unit,
      value,
      district: grid?.district || null,
      street: grid?.street || null,
      grid_id: grid?.grid_id || null,
      window_start: window.start,
      state: acknowledged.has(id) ? 'acknowledged' : 'open',
    });
  }
  const rows = day.grids.filter((g) => g.pile_count);
  const missing = rows.filter((g) => frame[g.grid_id]?.[0] == null).length / rows.length;
  if (missing > rules[1].threshold) add(rules[1], '网侧数据缺测', '有桩网格缺测率超过阈值', missing);
  const total = metrics.charge_load_kw.value;
  if (total != null && total > rules[2].threshold) add(rules[2], '全市负荷超限', '窗口负荷超过阈值', total);
  const overloaded = rows
    .map((g) => ({ g, ratio: (frame[g.grid_id]?.[0] ?? 0) / g.capacity_kw }))
    .filter((x) => x.ratio > rules[0].threshold)
    .sort((a, b) => b.ratio - a.ratio);
  for (const { g, ratio } of overloaded) add(rules[0], '网格负载率超限', '窗口负载率超过设定值', ratio, g);
  if (method === 'POST') {
    const id = decodeURIComponent(path.split('/').at(-2)!);
    acknowledged.add(id);
    return { alert_id: id, state: 'acknowledged' };
  }
  if (path === '/realtime/alerts') {
    const list = alerts.filter((a) => !p.state || p.state === 'all' || a.state === p.state);
    return { items: list.slice(0, Number(p.limit || 50)), total: list.length };
  }
  const comparison = (['charge_load_kw', 'veh_count', 'charging_veh_count'] as const).map((key) => {
    const v = metrics[key];
    return { metric: key, realtime_value: v.value, offline_value: null, difference: null, unit: v.unit };
  });
  return {
    date,
    window,
    connection: { state: 'running', last_update: window.end, message: '课程数据回放' },
    metrics: { ...metrics, alert_count: metric(alerts.length, '条') },
    comparison,
  };
}
