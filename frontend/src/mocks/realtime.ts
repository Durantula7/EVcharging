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
function selectedRows(day: Day, p: Query) {
  const key = p.scope === 'grid' ? 'grid_id' : p.scope;
  return day.grids.filter(g => g.pile_count && (!key || key === 'city' || g[String(key)] === p.id));
}
function sum(frame: Frame, index: number, rows: Day['grids']) {
  let total = 0,
    hasValue = false;
  for (const row of rows) {
    const value = frame[row.grid_id]?.[index];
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
export async function localSeries(day: Day, end: number, p: Query, read: (slot: number) => Promise<Frame>) {
  const rows = selectedRows(day, p);
  const curve = day.curves[String(p.id || 'city')];
  const metric = String(p.metric || 'charge_load_kw');
  const index = { charge_load_kw: 0, veh_count: 3, charging_veh_count: 4, online_pile_count: 5 }[metric] ?? 0;
  const length = Math.min(end, Number(p.limit || 12));
  const points = await Promise.all(Array.from({ length }, async (_, i) => {
    const slot = end - length + i + 1;
    const window = windowOf(day.date, slot);
    if (curve && (metric === 'charge_load_kw' || metric === 'veh_count')) {
      return { ...window, value: curve[slot - 1][index === 0 ? 0 : 1] };
    }
    const frame = await read(slot);
    const value = sum(frame, index, rows);
    if (metric !== 'load_ratio') return { ...window, value };
    const capacity = rows.reduce((n, g) => n + (frame[g.grid_id]?.[0] == null ? 0 : g.capacity_kw), 0);
    return { ...window, value: capacity && value != null ? value / capacity : null };
  }));
  return { points };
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
  if (path === '/realtime/rules') return { rules: structuredClone(rules) };
  if (method === 'PUT') {
    const rule = rules.find((r) => r.rule_id === path.split('/').pop());
    const t = Number((body as { threshold: number }).threshold);
    if (!rule?.adjustable || !Number.isFinite(t) || t <= 0 || (rule.unit === 'ratio' && t > 1))
      throw Error('请检查规则和阈值范围');
    rule.threshold = t;
    return { ...rule };
  }
  const rows = selectedRows(day, p);
  const metrics = {
    charge_load_kw: metric(sum(frame, 0, rows), 'kW'),
    veh_count: metric(sum(frame, 3, rows), '辆'),
    charging_veh_count: metric(sum(frame, 4, rows), '辆'),
    online_pile_count: metric(sum(frame, 5, rows), '根'),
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
  const city = !p.scope || p.scope === 'city';
  const missing = rows.filter((g) => frame[g.grid_id]?.[0] == null).length / rows.length;
  if (city && missing > rules[1].threshold) add(rules[1], '网侧数据缺测', '有桩网格缺测率超过阈值', missing);
  const total = metrics.charge_load_kw.value;
  if (city && total != null && total > rules[2].threshold) add(rules[2], '全市负荷超限', '窗口负荷超过阈值', total);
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
    return { window, items: list.slice(0, Number(p.limit || 50)), total: list.length };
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
