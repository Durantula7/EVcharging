import { sampleAnswer, type ChatInput } from './questions';
import type { ApiEnvelope, QualityFlag } from '@/api/client';
import { timeLabel, type Grid, type Structure, type Value } from '@/api/models';
import type { Query } from '@/api/request';
import { localSeries, localWindow } from './realtime';
import samples from './v12.json';

type DailyGrid = Grid & {
  pile_count: number;
  capacity_kw: number;
  energy_kwh: Value;
  valid_slots: number;
  [key: string]: Value | string;
};
export type Day = {
  date: string;
  grids: DailyGrid[];
  curves: Record<string, Value[][]>;
  groups: Structure[];
  quality: { missing: Value; all_missing: Value };
};
export type Frame = Record<string, Value[]>;
const labels: Record<string, [string, string]> = {
  energy_kwh: ['日充电量', 'kWh'],
  avg_charge_load_kw: ['日均功率', 'kW'],
  load_ratio: ['负载率', 'ratio'],
  avg_veh_count: ['日均车流', '辆'],
  avg_charging_veh_count: ['日均充电车', '辆'],
  pile_count: ['充电桩', '根'],
  charge_load_kw: ['充电负荷', 'kW'],
  veh_count: ['车流量', '辆'],
  charging_veh_count: ['充电车', '辆'],
  online_pile_count: ['在线桩数', '根'],
  station_load_kw: ['台区负荷', 'kW'],
  pv_gen_kw: ['光伏出力', 'kW'],
  capacity_kw: ['额定容量', 'kW'],
  vehicle_pile_ratio: ['车桩比', '辆/根'],
  grid_count: ['网格总数', '个'],
  grid_with_pile_count: ['有桩网格', '个'],
  normal_capacity_kw: ['正常桩容量', 'kW'],
  normal_pile_count: ['正常桩', '根'],
  peak_load_ratio: ['峰值负载率', 'ratio'],
  outage_missing_rate_piled: ['有桩网格缺测率', 'ratio'],
  outage_missing_rate_all: ['有桩缺测占全量', 'ratio'],
  outage_missing_rate_all_observed: ['全量网格缺测率', 'ratio'],
};
const cache = new Map<string, Promise<unknown>>();
function load<T>(date: string, key: string | number): Promise<T> {
  if (!/^2026-09-0[1-7]$/.test(date)) throw Error('可选日期为 9 月 1 日至 7 日');
  const url = '/tmp/demo/' + date + '/' + key + '.data';
  if (!cache.has(url)) {
    if (cache.size > 12) cache.delete(cache.keys().next().value!);
    cache.set(
      url,
      fetch(url)
        .then((res) => res.json())
        .catch(() => {
          cache.delete(url);
          throw Error('本地样例未生成。请在 frontend 下运行 npm run demo:data');
        }),
    );
  }
  const pending = cache.get(url) as Promise<T>;
  cache.delete(url);
  cache.set(url, pending);
  return pending;
}
function card(
  key: string,
  value: Value,
  formula = '',
  source_table = 'power_15min.csv',
  quality: QualityFlag = value == null ? 'missing' : 'ok',
) {
  const [label, unit] = labels[key];
  return { key, value, label, unit, quality, source_table, formula };
}
function total(rows: DailyGrid[], key: string) {
  return rows.reduce((sum, g) => sum + Number(g[key] ?? 0), 0);
}
function reading(g: DailyGrid, key: string, frame?: Frame): Value {
  if (!frame) return g[key] as Value;
  const v = frame[g.grid_id];
  if (!v) return null;
  if (key === 'load_ratio') return v[0] != null && g.capacity_kw ? v[0] / g.capacity_kw : null;
  return (
    v[
      [
        'charge_load_kw',
        'station_load_kw',
        'pv_gen_kw',
        'veh_count',
        'charging_veh_count',
        'online_pile_count',
      ].indexOf(key)
    ] ?? null
  );
}
const dailyCards = new WeakMap<Day, ReturnType<typeof calculateCards>>();
function overview(day: Day, slot: number) {
  if (!dailyCards.has(day)) dailyCards.set(day, calculateCards(day));
  const kpis = dailyCards.get(day)!;
  return {
    date: day.date,
    slot,
    kpis,
    grids_with_pile: kpis[1].value,
    slot_metrics: slot ? { charge_load_kw: card('charge_load_kw', day.curves.city[slot - 1][0]) } : {},
  };
}
function calculateCards(day: Day) {
  const rows = day.grids,
    capacity = total(rows, 'capacity_kw'),
    energy = total(rows, 'energy_kwh');
  const peak = Math.max(...day.curves.city.map((v) => v[0] ?? 0));
  const missed = day.quality.missing;
  const kpis = [
    card('grid_count', rows.length, '全量网格去重', 'sh_grid_500m.csv'),
    card(
      'grid_with_pile_count',
      rows.filter((g) => g.pile_count > 0).length,
      '存在充电桩的网格数',
      'pile_info.csv',
    ),
    card('pile_count', total(rows, 'pile_count'), '全量充电桩计数', 'pile_info.csv'),
    card('normal_pile_count', total(rows, 'normal_pile_count'), '状态为正常的桩数', 'pile_info.csv'),
    card('capacity_kw', capacity, '全量单桩额定功率之和', 'pile_info.csv'),
    card('normal_capacity_kw', total(rows, 'normal_capacity_kw'), '正常桩额定功率之和', 'pile_info.csv'),
    card('energy_kwh', energy, '各时段实测功率之和 × 0.25 小时'),
    card('load_ratio', energy / 24 / capacity, '日充电量 ÷ 24 小时 ÷ 总容量'),
    card('peak_load_ratio', peak / capacity, '最大同时段功率 ÷ 总容量'),
    card(
      'outage_missing_rate_piled',
      missed == null ? null : missed / 60000,
      '9 月 7 日 17:00–20:00 有桩缺测格次 ÷ 60,000',
    ),
    card('outage_missing_rate_all', missed == null ? null : missed / 337320, '有桩缺测格次 ÷ 337,320'),
    card(
      'outage_missing_rate_all_observed',
      day.quality.all_missing == null ? null : day.quality.all_missing / 337320,
      '全量网格缺测格次 ÷ 337,320',
    ),
  ];
  return kpis;
}
async function history(path: string, p: Query) {
  const date = String(p.date),
    slot = Number(p.slot || 0),
    metric = String(p.metric || 'energy_kwh');
  const day = await load<Day>(date, 'day');
  if (path === '/history/supply') {
    const piled = day.grids.filter((g) => g.pile_count);
    const percentile = (rows: DailyGrid[], key: string, fraction: number) => {
      const values = rows
        .filter((g) => g[key] != null)
        .map((g) => Number(g[key]))
        .sort((a, b) => a - b);
      return values[Math.floor((values.length - 1) * fraction)] || 1;
    };
    const peak = percentile(day.grids, 'avg_veh_count', 0.99),
      base = percentile(piled, 'pile_count', 0.5),
      pressure = percentile(piled, 'load_ratio', 0.99);
    const norm = (x: number) => Math.max(0, Math.min(x, 1)) * 100;
    const gap = p.kind === 'gap';
    const rows = (gap ? day.grids : piled).filter((g) =>
      gap ? g.avg_veh_count != null && (!g.pile_count || g.load_ratio != null) : g.load_ratio != null,
    );
    const items = rows
      .map((g) => {
        const d = norm(Number(g.avg_veh_count) / peak),
          s = norm(g.pile_count / base),
          v = norm(Number(g.load_ratio || 0) / pressure);
        return { ...g, score: gap ? 0.45 * d + 0.25 * (100 - s) + 0.3 * v : 100 - v, quality: 'ok' };
      })
      .sort(
        (a, b) =>
          b.score - a.score || (gap ? 0 : b.pile_count - a.pile_count) || a.grid_id.localeCompare(b.grid_id),
      )
      .slice(0, Number(p.limit || 50));
    return {
      items,
      formula: gap ? '需求 × 0.45 + (100 − 供给) × 0.25 + 压力 × 0.30' : '100 − 负载率归一化得分',
      scope_note: gap
        ? '无桩格充电车数恒为零，改用车流衡量需求，压力按 0 计。'
        : '仅含负载率有效的有桩网格，按相对闲置程度排序。',
    };
  }
  if (path === '/history/quality') {
    return { items: overview(day, 0).kpis, pending_verification: [] };
  }
  if (path === '/history/overview') return overview(day, slot);
  if (path === '/history/pile-structure') return { groups: day.groups };
  if (path === '/history/rankings') {
    const buckets = new Map<string, { name: string; district: string; value: number }>();
    for (const g of day.grids) {
      if (p.district && p.district !== g.district) continue;
      const name = p.kind === 'street' ? g.street : g.district;
      const row = buckets.get(name) ?? { name, district: g.district, value: 0 };
      row.value += Number(g[metric] || 0);
      buckets.set(name, row);
    }
    return { items: [...buckets.values()].sort((a, b) => b.value - a.value).slice(0, Number(p.limit || 16)) };
  }
  if (path === '/history/timeseries') {
    const curve = day.curves[String(p.id || 'city')];
    if (!curve) return { points: [] };
    return {
      points: curve.map((pair, i) => ({
        slot: i + 1,
        time_label: timeLabel(i + 1),
        value: pair[metric === 'veh_count' ? 1 : 0],
      })),
    };
  }
  const frame = slot ? await load<Frame>(date, slot) : undefined;
  if (slot && path === '/history/heatmap') void load<Frame>(date, slot === 96 ? 1 : slot + 1).catch(() => {});
  if (path.startsWith('/history/grid/')) {
    const grid = day.grids.find((g) => g.grid_id === path.split('/').pop());
    if (!grid) throw Error('未找到该网格');
    const metrics = [
      'energy_kwh',
      'avg_charge_load_kw',
      'capacity_kw',
      'load_ratio',
      'pile_count',
      'avg_veh_count',
      'avg_charging_veh_count',
      'vehicle_pile_ratio',
    ].map((k) =>
      card(
        k,
        reading(grid, k),
        '',
        '课程 CSV',
        !grid.pile_count && ['load_ratio', 'vehicle_pile_ratio'].includes(k) ? 'undefined' : undefined,
      ),
    );
    const slot_metrics = frame
      ? Object.fromEntries(
          ['charge_load_kw', 'veh_count', 'charging_veh_count'].map((k) => [
            k,
            card(k, reading(grid, k, frame)),
          ]),
        )
      : {};
    return { grid, metrics, slot_metrics };
  }
  if (path === '/history/heatmap') {
    const fromDate = typeof p.from_date === 'string' && p.from_date ? p.from_date : '';
    const toDate = typeof p.to_date === 'string' && p.to_date ? p.to_date : '';
    const dateRange: [string, string] | null =
      !slot && fromDate && toDate && fromDate <= toDate ? [fromDate, toDate] : null;
    const unit = labels[metric][1];
    let rows: DailyGrid[];
    let points: Array<{
      grid_id: string;
      lng: number;
      lat: number;
      street: string;
      district: string;
      value: Value;
      unit: string;
      quality: QualityFlag;
    }>;
    if (dateRange) {
      const startDay = Number(dateRange[0].slice(-2));
      const endDay = Number(dateRange[1].slice(-2));
      const rangeDates: string[] = [];
      for (let d = startDay; d <= endDay; d++) {
        rangeDates.push(`2026-09-0${d}`);
      }
      const loadedDays = await Promise.all(rangeDates.map((d) => load<Day>(d, 'day')));
      const agg = new Map<
        string,
        { grid: DailyGrid; sum: number; loadSum: number; capSum: number; maxVal: number; count: number; validSlots: number }
      >();
      for (const d of loadedDays) {
        for (const g of d.grids) {
          const val = reading(g, metric);
          const cur = agg.get(g.grid_id) ?? {
            grid: g,
            sum: 0,
            loadSum: 0,
            capSum: 0,
            maxVal: -Infinity,
            count: 0,
            validSlots: 0,
          };
          if (val != null) {
            cur.sum += val;
            cur.count += 1;
            if (val > cur.maxVal) cur.maxVal = val;
          }
          if (g.capacity_kw > 0 && g.valid_slots > 0) {
            const avgLoad = reading(g, 'avg_charge_load_kw');
            if (avgLoad != null) {
              cur.loadSum += avgLoad;
              cur.capSum += g.capacity_kw;
            }
          }
          cur.validSlots += g.valid_slots || 0;
          agg.set(g.grid_id, cur);
        }
      }
      rows = [...agg.values()].map((item) => item.grid);
      points = [...agg.values()].map((item) => {
        const g = item.grid;
        let value: Value = null;
        if (metric === 'load_ratio') {
          value = item.capSum > 0 ? item.loadSum / item.capSum : null;
        } else if (metric === 'pile_count') {
          value = item.count > 0 ? item.maxVal : null;
        } else if (metric.startsWith('avg_')) {
          value = item.count > 0 ? item.sum / item.count : null;
        } else {
          value = item.count > 0 ? item.sum : null;
        }
        const quality: QualityFlag =
          value == null ? (g.capacity_kw ? 'missing' : 'undefined') : 'ok';
        return {
          grid_id: g.grid_id,
          lng: g.lng,
          lat: g.lat,
          street: g.street,
          district: g.district,
          value,
          unit,
          quality,
        };
      });
    } else {
      rows = slot ? day.grids.filter((g) => g.pile_count) : day.grids;
      points = rows.map((g) => {
        const { grid_id, lng, lat, street, district } = g;
        const value = reading(g, metric, frame);
        const quality: QualityFlag =
          value == null
            ? g.capacity_kw
              ? 'missing'
              : 'undefined'
            : !slot &&
                g.capacity_kw &&
                g.valid_slots < 96 &&
                ['energy_kwh', 'avg_charge_load_kw', 'load_ratio'].includes(metric)
              ? 'partial'
              : 'ok';
        return { grid_id, lng, lat, street, district, value, unit, quality };
      });
    }
    if (p.mode === 'district') {
      const sums = new Map<string, { sum: number; cap: number; count: number }>();
      for (const [i, pt] of points.entries()) {
        const val = sums.get(pt.district) || { sum: 0, cap: 0, count: 0 };
        if (pt.value != null) {
          val.sum += pt.value * (metric === 'load_ratio' ? rows[i].capacity_kw : 1);
          val.cap += rows[i].capacity_kw;
          val.count++;
        }
        sums.set(pt.district, val);
      }
      points = [...sums].map(([district, v]) => ({
        district,
        grid_id: '',
        lng: 0,
        lat: 0,
        street: '',
        unit,
        quality: v.count ? 'ok' : 'missing',
        value: v.count ? v.sum / (metric === 'load_ratio' ? v.cap : 1) : null,
      }));
    }
    const vs = points.flatMap((v) => (v.value == null ? [] : [v.value])).sort((a, b) => a - b);
    const max = vs[Math.floor(vs.length * 0.99)] || vs[vs.length - 1] || 0;
    return {
      date: dateRange ? dateRange[1] : date,
      date_range: dateRange,
      slot,
      metric,
      unit,
      points,
      mode: p.mode,
      color_domain: { min: 0, max, method: 'p99_sqrt' },
    };
  }
  throw Error('该样例尚未配置');
}
export async function fixture<T>(
  method: string,
  path: string,
  p: Query,
  body?: unknown,
): Promise<ApiEnvelope<T>> {
  const slot = Number(p.slot || 0);
  let data: unknown;
  if (path === '/meta/metrics') {
    data = {
      ...samples['GET /meta/metrics'],
      definitions: Object.entries(labels).map(([key, [label, unit]]) => ({ key, label, unit })),
    };
  } else if (path.startsWith('/history/')) {
    data = await history(path, p);
  } else if (path.startsWith('/realtime/')) {
    const date = String(p.date || '2026-09-07');
    const step = slot || 69;
    if (!Number.isInteger(step) || step < 1 || step > 96) throw Error('时段超出范围');
    if (path === '/realtime/heatmap') data = await history('/history/heatmap', { ...p, date, slot: step });
    else if (path === '/realtime/timeseries') {
      data = await localSeries(await load<Day>(date, 'day'), Math.max(69, step), p, n => load<Frame>(date, n));
    } else
      data = localWindow(
        await load<Day>(date, 'day'),
        await load<Frame>(date, step),
        step,
        path,
        p,
        method,
        body,
      );
  } else if (['/forecast/overview', '/forecast/series', '/forecast/heatmap'].includes(path)) {
    const { forecastPreview } = await import('./forecast');
    data = await forecastPreview(path, p, load);
  } else if (path === '/chat/turn') {
    data = await sampleAnswer(body as ChatInput, load);
  } else {
    data = samples[(method + ' ' + path) as keyof typeof samples];
    if (data === undefined) throw Error('暂无对应的开发样例');
  }
  return {
    meta: {
      request_id: 'dev-fixture',
      status: 'ok',
      mode: 'mock',
      source: path.startsWith('/history/') || path.startsWith('/realtime/') ? 'mock.csv' : 'mock.v12',
      data_time:
        String(p.date || '2026-09-07') +
        'T' +
        timeLabel(slot || (path.startsWith('/realtime/') ? 69 : 96)) +
        ':00+08:00',
      generated_at: new Date().toISOString(),
      placeholder: path.startsWith('/forecast/'),
      stale: false,
    },
    data: data as T,
  };
}
