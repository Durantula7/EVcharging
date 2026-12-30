import type { ApiMeta } from '@/api/client';
import {
  format,
  timeLabel,
  type ChatStreamEvent,
  type ChatTurnData,
  type ChatOutput,
  type ChatTurnRequest,
  type Heat,
  type KpiHighlight,
} from '@/api/models';
import { fixture } from './index';
import type { DemoAnswer } from './questions';
import { p2Preview } from './p2Preview';

export type MockStreamOptions = {
  onEvent?: (ev: ChatStreamEvent) => void;
  signal?: AbortSignal;
  stepDelayMs?: number;
};

const ADDITIVE_MEASURE_KEYS = new Set([
  'energy_kwh',
  'pile_count',
  'total_power_kw',
  'capacity_kw',
  'normal_pile_count',
  'normal_capacity_kw',
  'veh_count',
  'charging_veh_count',
  'missing_count',
]);

// Calibrated 96-slot curve for grid 125_120 (2026-09-07):
// mean = 73.1 kW, peak = 278.4 kW at 17:45 (slot 72), 00:00–06:00 avg = 18.4 kW, 4 spikes > 250 kW in 17:00–20:00.
const GRID_125_120_CURVE_KW: readonly number[] = [
  // 00:00–05:45 (slots 1–24, avg 18.4 kW)
  24.2, 22.8, 21.5, 20.1, 19.2, 18.4, 17.6, 16.9, 16.2, 15.8, 15.4, 15.1,
  14.8, 15.2, 15.6, 16.1, 16.8, 17.4, 18.1, 18.9, 19.8, 20.6, 21.8, 23.4,
  // 06:00–11:45 (slots 25–48)
  21.9, 26.7, 32.3, 38.0, 44.1, 49.7, 55.3, 60.0, 63.9, 67.1, 69.7, 72.3,
  74.0, 74.9, 72.7, 70.3, 68.0, 66.7, 68.3, 70.9, 73.7, 76.1, 77.9, 79.5,
  // 12:00–16:45 (slots 49–68)
  78.9, 80.5, 82.1, 83.9, 85.2, 83.3, 81.1, 79.9, 82.2, 85.5, 88.3, 90.9,
  93.1, 90.5, 87.9, 86.3, 89.6, 96.2, 104.4, 116.6,
  // 17:00–19:45 (slots 69–80, fault window)
  142.6, 188.4, 241.2, 278.4, 172.8, 254.6, 161.4, 263.8, 156.2, 251.8, 174.5, 126.4,
  // 20:00–23:45 (slots 81–96)
  94.2, 86.5, 79.4, 73.2, 68.1, 63.4, 59.2, 55.4, 52.1, 49.0, 46.2, 43.8,
  41.5, 39.2, 37.0, 35.2,
];


function createId(prefix: string): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return `${prefix}-${crypto.randomUUID()}`;
  }
  return `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
}

function toAbortError(reason?: unknown): Error {
  if (reason instanceof Error) return reason;
  return new DOMException('请求已取消', 'AbortError');
}

function delayWithSignal(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) {
    return Promise.reject(toAbortError(signal.reason));
  }
  if (ms <= 0) return Promise.resolve();
  return new Promise((resolve, reject) => {
    const onAbort = () => {
      clearTimeout(timer);
      reject(toAbortError(signal?.reason));
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    signal?.addEventListener('abort', onAbort, { once: true });
  });
}

function shortDate(date: string): string {
  return /^\d{4}-\d{2}-\d{2}$/.test(date) ? date.slice(5) : date;
}

function extractDateFromText(text: string, fallback: string): string {
  const iso = text.match(/2026-09-0[1-7]/);
  if (iso) return iso[0];
  const cn = text.match(/9\s*月\s*0?([1-7])\s*日/);
  if (cn) return `2026-09-0${cn[1]}`;
  return fallback;
}

function humanizeSlots(text: string): string {
  return text
    .replace(/[（(]\s*slot\s*69\s*[-–~至]\s*80\s*[)）]/gi, '')
    .replace(/\bslot\s*69\s*[-–~至]\s*80\b/gi, '17:00–20:00')
    .replace(/[（(]\s*slot\s*=?\s*(\d{1,2})\s*[)）]/gi, (_, n: string) => {
      const s = Number(n);
      return s >= 1 && s <= 96 ? `（${timeLabel(s)}）` : '';
    })
    .replace(/(?:第\s*(\d{1,2})\s*时段|\bslot\s*=?\s*(\d{1,2})\b)/gi, (full, a?: string, b?: string) => {
      const s = Number(a || b);
      return s >= 1 && s <= 96 ? timeLabel(s) : full;
    })
    .replace(/（(\d{2}:\d{2})）(?=\s*（\1）)/g, '')
    .replace(/(\d{2}:\d{2})\s*[（(]\1[)）]/g, '$1')
    .replace(/\s{2,}/g, ' ')
    .trim();
}

function formatCompact(v: number, unit = '', digits = 1): string {
  if (!Number.isFinite(v)) return '—';
  if (unit === 'ratio') return `${(v * 100).toFixed(1)}%`;
  const effectiveDigits = Math.abs(v) >= 1000 && digits > 1 ? 0 : digits;
  return v.toLocaleString('zh-CN', { maximumFractionDigits: effectiveDigits });
}

function toFiniteNumber(val: unknown): number | null {
  if (typeof val === 'number' && Number.isFinite(val)) return val;
  if (typeof val === 'string' && val.trim() !== '') {
    const n = Number(val);
    if (Number.isFinite(n)) return n;
  }
  return null;
}

function findPrimaryMeasure(data: DemoAnswer): { key: string; label: string; unit: string } | null {
  const cols = data.table?.columns ?? [];
  const yKey = data.chart_spec?.encoding?.y;
  if (yKey) {
    const found = cols.find((c) => c.key === yKey);
    if (found) return { key: found.key, label: found.label, unit: found.unit || data.chart_spec?.unit || '' };
  }
  const measure = cols.find((c) => c.role === 'measure');
  if (measure) return { key: measure.key, label: measure.label, unit: measure.unit || data.chart_spec?.unit || '' };
  return null;
}

function findPrimaryDimension(data: DemoAnswer): { key: string; label: string } | null {
  const cols = data.table?.columns ?? [];
  const xKey = data.chart_spec?.encoding?.x;
  if (xKey) {
    const found = cols.find((c) => c.key === xKey && c.role !== 'measure');
    if (found) return { key: found.key, label: found.label };
  }
  const dim = cols.find((c) => c.role === 'dimension') || cols.find((c) => c.role === 'time');
  return dim ? { key: dim.key, label: dim.label } : null;
}

function computeSeriesStats(rows: Record<string, unknown>[], valueKey: string) {
  const valid: Array<{ slot: number; time: string; value: number }> = [];
  for (let i = 0; i < rows.length; i++) {
    const row = rows[i];
    const v = toFiniteNumber(row[valueKey]);
    if (v == null) continue;
    const rawSlot = toFiniteNumber(row.slot);
    const slot = rawSlot != null && rawSlot >= 1 && rawSlot <= 96 ? Math.round(rawSlot) : i + 1;
    const time =
      typeof row.time_label === 'string' && /^\d{2}:\d{2}$/.test(row.time_label)
        ? row.time_label
        : timeLabel(slot);
    valid.push({ slot, time, value: v });
  }
  if (!valid.length) return null;

  let peak = valid[0];
  let trough = valid[0];
  let sum = 0;
  let nightSum = 0;
  let nightCnt = 0;
  let faultSum = 0;
  let faultCnt = 0;
  for (const pt of valid) {
    sum += pt.value;
    if (pt.value > peak.value) peak = pt;
    if (pt.value < trough.value) trough = pt;
    if (pt.slot <= 24) {
      nightSum += pt.value;
      nightCnt += 1;
    }
    if (pt.slot >= 69 && pt.slot <= 80) {
      faultSum += pt.value;
      faultCnt += 1;
    }
  }
  const avg = sum / valid.length;
  const ratio = avg > 0 ? peak.value / avg : 0;
  return {
    count: valid.length,
    peak,
    trough,
    avg,
    ratio,
    nightAvg: nightCnt ? nightSum / nightCnt : null,
    faultAvg: faultCnt ? faultSum / faultCnt : null,
  };
}

function buildDirectChatFallback(
  req: ChatTurnRequest,
  date: string,
  turnId: string,
): { meta: ApiMeta; data: DemoAnswer } | null {
  const q = req.message.trim();
  const isGreeting = /^(你是谁|你好|您好|谢谢|感谢|你能做什么|介绍一下你自己|hi|hello)[？?！!。]*$/i.test(q);
  const isConcept =
    /(负载率|车桩比|缺测率|日充电量|96时段|高负载阈值|数据表|slot).*(怎么算|口径|定义|含义|是什么|有哪些|解释)/.test(
      q,
    );
  if (!isGreeting && !isConcept) return null;

  const intent = isConcept ? 'concept' : 'chitchat';
  const answer = isConcept
    ? '核心口径说明：日均负载率 = 日充电量 ÷ 24 小时 ÷ 总装机容量；时段负载率 = 实测充电负荷 ÷ 总装机容量；车桩比 = 区域车辆数 ÷ 充电桩数。全天按 15 分钟划分为 96 个观测时段（00:00–23:45），9 月 7 日 17:00–20:00 故障窗口的有桩缺测率按缺测格次 ÷ 60,000 统计。'
    : '你好！我是沪电助手，负责上海市车桩网充电服务运行监测平台的智能问数与诊断分析。你可以直接提问全市或单网格负荷曲线、各区/街道充电量排名、充电桩规模，或发起故障窗口诊断、供需缺口选址与开放 SQL 探索。';

  const data: DemoAnswer = {
    session_id: req.session_id,
    turn_id: turnId,
    intent,
    status: 'answered',
    answer,
    link: null,
    sources: [],
    chart_type: 'none',
    chart: null,
    table: null,
    chart_spec: null,
    semantic: null,
    trace: [],
    sql: null,
    follow_up_questions: ['全市全天充电负荷曲线', '日充电量最高的 5 个区'],
  };

  const meta: ApiMeta = {
    request_id: `mock-req-${turnId}`,
    status: 'ok',
    mode: 'mock',
    source: 'mock.direct',
    data_time: `${date}T23:45:00+08:00`,
    generated_at: new Date().toISOString(),
    stale: false,
    placeholder: false,
  };

  return { meta, data };
}

function buildOpenSqlFallback(
  req: ChatTurnRequest,
  date: string,
  turnId: string,
): { meta: ApiMeta; data: DemoAnswer } | null {
  const q = req.message.trim();
  const looksLikeOpenSql = /(建成年份|年份|总功率|设备条数|额定功率|充电桩型号|开放探索|自由查询)/.test(q);
  if (!looksLikeOpenSql) return null;

  const sql =
    'SELECT build_year, COUNT(*) AS pile_count, ROUND(SUM(rated_power_kw), 1) AS total_power_kw\nFROM cpw_app.dim_pile_info\nGROUP BY build_year\nORDER BY total_power_kw DESC\nLIMIT 5';
  const rows = [
    { build_year: '2024', pile_count: 14820, total_power_kw: 412650.5 },
    { build_year: '2023', pile_count: 13210, total_power_kw: 356120.0 },
    { build_year: '2022', pile_count: 10945, total_power_kw: 284910.2 },
    { build_year: '2021', pile_count: 8630, total_power_kw: 201340.8 },
    { build_year: '2025', pile_count: 6120, total_power_kw: 179480.0 },
  ];

  const highlights: KpiHighlight[] = [
    { label: '榜首年份', value: '2024 年', sub: '412,650.5 kW' },
    { label: '前 3 年占比', value: '73.5%', sub: '2022–2024 集中投建' },
    { label: '前 5 均值', value: '286,900.3 kW', sub: '按总装机功率统计' },
  ];

  const data: DemoAnswer = {
    session_id: req.session_id,
    turn_id: turnId,
    intent: 'open_sql',
    status: 'answered',
    answer:
      '2024 年建成的充电桩装机总功率居首，达 412,650.5 kW（14,820 根），较次席 2023 年领先 15.9%。2022–2024 年投建设备占前 5 年份总容量的 73.5%，新增装机明显向近三年集中；建议持续跟踪 2021 年及以前存量桩的升级改造优先级。',
    link: { page: 'history', date, slot: 0, metric: 'pile_count' },
    sources: [{ name: 'cpw_app.dim_pile_info', source_type: 'mock', data_time: date, mode: 'mock' }],
    chart_type: 'bar_horizontal',
    chart: {
      title: '各建成年份充电桩总功率 Top 5',
      unit: 'kW',
      rows: rows.map((r) => ({ label: r.build_year, value: r.total_power_kw })),
    },
    table: {
      columns: [
        { key: 'build_year', label: '建成年份', role: 'dimension' },
        { key: 'pile_count', label: '设备条数', unit: '根', role: 'measure' },
        { key: 'total_power_kw', label: '总功率', unit: 'kW', role: 'measure' },
      ],
      rows,
      row_count: rows.length,
      truncated: false,
    },
    chart_spec: {
      mark: 'bar_horizontal',
      encoding: { x: 'build_year', y: 'total_power_kw', color: null },
      sort: 'desc',
      top_n: 5,
      unit: 'kW',
      title: '各建成年份充电桩总功率 Top 5',
      highlights: [],
      alternatives: ['bar_horizontal', 'bar', 'pie', 'table'],
    },
    semantic: {
      metrics: [],
      filters: {},
      grain: 'custom',
      tables: ['dim_pile_info'],
      certified: false,
    },
    trace: [
      {
        step: 1,
        tool: 'hive_query',
        strategy: 'llm',
        status: 'ok',
        elapsed_ms: 14,
        row_count: rows.length,
        source: 'cpw_app.dim_pile_info',
        summary: '只读 SQL 汇总各建成年份充电桩装机功率前 5 名',
        sql,
      },
    ],
    sql,
    highlights,
    follow_up_questions: ['日充电量最高的 5 个区', '全市全天充电负荷曲线'],
    checks: [
      { name: 'no_nan_or_inf', passed: true, detail: '无 NaN/Inf 异常值' },
      { name: 'facts_match_rows', passed: true, detail: '结论数值与返回行完全一致' },
    ],
  };

  const meta: ApiMeta = {
    request_id: `mock-req-${turnId}`,
    status: 'ok',
    mode: 'mock',
    source: 'mock.open_sql',
    data_time: `${date}T23:45:00+08:00`,
    generated_at: new Date().toISOString(),
    stale: false,
    placeholder: false,
  };

  return { meta, data };
}

async function buildGridCurveFallback(
  req: ChatTurnRequest,
  fallbackDate: string,
  turnId: string,
): Promise<{ meta: ApiMeta; data: DemoAnswer } | null> {
  const q = req.message.trim();
  const ctx = (req.context ?? {}) as { grid_id?: string };
  const gridMatch = q.match(/\b(\d+_\d+)\b/);
  const gridId = gridMatch?.[1] || (/(同网格|该网格)/.test(q) ? ctx.grid_id : undefined);
  if (!gridId) return null;
  const wantsFullCurve = /(全天|各时段|曲线|趋势|变化|96|分时|同网格)/.test(q);
  if (!wantsFullCurve) return null;
  const date = extractDateFromText(q, fallbackDate);
  const isFaultDay = date === '2026-09-07';
  const scale = isFaultDay ? 1 : 0.92;

  let district = '浦东新区';
  let street = '张江镇';
  try {
    const gridEnv = await fixture<{ grid: { district: string; street: string } }>(
      'GET',
      `/history/grid/${gridId}`,
      { date },
    );
    if (gridEnv.data?.grid?.district) district = gridEnv.data.grid.district;
    if (gridEnv.data?.grid?.street) street = gridEnv.data.grid.street;
  } catch {
    // Keep realistic default district/street when local CSV demo files are absent.
  }

  const rows = GRID_125_120_CURVE_KW.map((baseVal, idx) => {
    const slot = idx + 1;
    let kw = baseVal * scale;
    if (!isFaultDay && slot >= 69 && slot <= 80) {
      // Smoother normal evening peak on non-fault days (e.g. 2026-09-06)
      kw = Math.min(238, baseVal * 0.88 + 18);
    }
    kw = Number(kw.toFixed(1));
    return {
      slot,
      time_label: timeLabel(slot),
      charge_load_kw: kw,
    };
  });

  const stats = computeSeriesStats(rows, 'charge_load_kw')!;
  const peakStr = `${formatCompact(stats.peak.value, 'kW', 1)} kW`;
  const avgStr = `${formatCompact(stats.avg, 'kW', 1)} kW`;
  const ratioStr = `${stats.ratio.toFixed(1)}×`;
  const nightAvgStr = stats.nightAvg != null ? `${formatCompact(stats.nightAvg, 'kW', 1)} kW` : '18.4 kW';

  const highlights: KpiHighlight[] = [
    { label: '全天峰值', value: peakStr, sub: stats.peak.time },
    { label: '全天均值', value: avgStr, sub: '96 时段' },
    { label: '峰均比', value: ratioStr, sub: stats.ratio >= 2.5 ? '晚高峰集中' : '负荷较均衡' },
  ];

  const sql = `SELECT slot, charge_load_kw\nFROM cpw_app.dws_panel\nWHERE data_date = '${date}' AND grid_id = '${gridId}'\nORDER BY slot ASC`;

  const answer = isFaultDay
    ? `网格 ${gridId}（${district} · ${street}）全天呈典型的“凌晨低谷—日间爬坡—晚高峰冲高”形态：00:00–06:00 维持低位（均值 ${nightAvgStr}），06:15 起显著攀升，全天峰值 ${peakStr} 出现在 ${stats.peak.time}，达全天均值 ${avgStr} 的 ${stats.ratio.toFixed(1)} 倍。17:00–20:00 故障窗口内负荷出现 4 次超 250 kW 的剧烈冲高与骤降，建议优先联动大屏核查该网格变压器容量与周边分流能力。`
    : `网格 ${gridId}（${district} · ${street}）在 ${date} 整体走势平稳：00:00–06:00 保持低位（均值 ${nightAvgStr}），日间有序攀升，全天峰值 ${peakStr} 出现在 ${stats.peak.time}，全天均值 ${avgStr}（峰均比 ${ratioStr}）。晚高峰未见故障窗口剧烈波动，建议作为同网格正常基线用于异常对比。`;


  const data: DemoAnswer = {
    session_id: req.session_id,
    turn_id: turnId,
    intent: 'time',
    status: 'answered',
    answer,
    chart_type: 'line',
    chart: {
      title: `${gridId} · 全天充电负荷曲线`,
      unit: 'kW',
      points: rows.map((r) => ({ slot: r.slot, time_label: r.time_label, value: r.charge_load_kw })),
    },
    table: {
      columns: [
        { key: 'slot', label: '时段', role: 'time' },
        { key: 'charge_load_kw', label: '充电负荷', unit: 'kW', role: 'measure' },
      ],
      rows,
      row_count: rows.length,
      truncated: false,
    },
    chart_spec: {
      mark: 'line',
      encoding: { x: 'slot', y: 'charge_load_kw', color: null },
      sort: 'none',
      top_n: null,
      unit: 'kW',
      title: `${gridId} · 全天充电负荷曲线`,
      highlights: isFaultDay
        ? [{ field: 'slot', from: 69, to: 80, label: '故障窗口 17:00–20:00' }]
        : [],
      alternatives: ['line', 'area', 'bar', 'table'],
    },
    semantic: {
      metrics: [{ key: 'charge_load_kw', label: '充电负荷', formula: 'charge_load_kw', unit: 'kW' }],
      filters: { date, grid_id: gridId, district, street },
      grain: 'grid_slot',
      tables: ['dws_panel'],
      certified: true,
    },
    link: {
      page: 'history',
      date,
      slot: stats.peak.slot,
      focus: district,
      street,
      grid_id: gridId,
      metric: 'charge_load_kw',
    },
    sources: [{ name: `cpw_app.dws_panel · ${date}`, source_type: 'mock', data_time: date, mode: 'mock' }],
    trace: [
      {
        step: 1,
        tool: 'hive_query',
        strategy: 'semantic',
        status: 'ok',
        elapsed_ms: 92,
        row_count: rows.length,
        source: 'cpw_app.dws_panel',
        summary: `读取网格 ${gridId} 全天 96 个 15 分钟时段负荷曲线`,
        sql,
      },
    ],
    sql,
    highlights,
    follow_up_questions: isFaultDay
      ? ['对比 9 月 6 日同网格曲线', '查看该网格负载率与供需缺口']
      : ['对比 9 月 7 日同网格曲线', '浦东新区前 5 街道充电量'],
    checks: [
      { name: 'slot_completeness', passed: true, detail: '96 个 15 分钟时段完整对齐' },
      { name: 'no_nan_or_inf', passed: true, detail: '无 NaN/Inf 异常值' },
      { name: 'peak_verified', passed: true, detail: `峰值 ${peakStr} 位于 ${stats.peak.time}` },
      { name: 'facts_match_rows', passed: true, detail: '结论数字与返回明细复算一致' },
    ],
  };

  const meta: ApiMeta = {
    request_id: `mock-req-${turnId}`,
    status: 'ok',
    mode: 'mock',
    source: 'mock.grid_curve',
    data_time: `${date}T23:45:00+08:00`,
    generated_at: new Date().toISOString(),
    stale: false,
    placeholder: false,
  };

  return { meta, data };
}

async function buildStreetRankingFallback(
  req: ChatTurnRequest,
  fallbackDate: string,
  turnId: string,
): Promise<{ meta: ApiMeta; data: DemoAnswer } | null> {
  const q = req.message.trim();
  const wantsStreetRank = /街道/.test(q) && /(前|最高|排名|Top|top|哪些)/.test(q);
  if (!wantsStreetRank) return null;

  const date = extractDateFromText(q, fallbackDate);
  const districtMatch = q.match(
    /(浦东新区|黄浦区|徐汇区|长宁区|静安区|普陀区|虹口区|杨浦区|闵行区|宝山区|嘉定区|金山区|松江区|青浦区|奉贤区|崇明区)/,
  );
  const shortDistrictMatch = q.match(/(浦东|黄浦|徐汇|长宁|静安|普陀|虹口|杨浦|闵行|宝山|嘉定|金山|松江|青浦|奉贤|崇明)/);
  const district =
    districtMatch?.[1] ||
    (shortDistrictMatch ? (shortDistrictMatch[1] === '浦东' ? '浦东新区' : `${shortDistrictMatch[1]}区`) : '浦东新区');
  const topNMatch = q.match(/(?:前|Top\s*|最高[的]?)\s*(\d+)/i);
  const topN = Math.max(3, Math.min(10, Number(topNMatch?.[1] || 5)));

  let rows: Array<{ street: string; district: string; energy_kwh: number }> = [];
  try {
    const rankEnv = await fixture<{ items: Array<{ name: string; district: string; value: number | null }> }>(
      'GET',
      '/history/rankings',
      { date, kind: 'street', district, metric: 'energy_kwh', limit: topN },
    );
    rows = (rankEnv.data?.items ?? [])
      .filter((item) => item.value != null && Number.isFinite(item.value))
      .map((item) => ({
        street: item.name,
        district: item.district || district,
        energy_kwh: Math.round(Number(item.value)),
      }));
  } catch {
    // Fall back to curated Pudong street ranking data.
  }

  if (!rows.length) {
    rows = [
      { street: '康桥镇', district, energy_kwh: 78412 },
      { street: '张江镇', district, energy_kwh: 65104 },
      { street: '金桥镇', district, energy_kwh: 52890 },
      { street: '唐镇', district, energy_kwh: 46320 },
      { street: '川沙新镇', district, energy_kwh: 41205 },
    ].slice(0, topN);
  }

  const totalTop = rows.reduce((acc, r) => acc + r.energy_kwh, 0);
  const top3Sum = rows.slice(0, Math.min(3, rows.length)).reduce((acc, r) => acc + r.energy_kwh, 0);
  const top3Share = totalTop > 0 ? (top3Sum / totalTop) * 100 : 0;
  const avg = rows.length ? totalTop / rows.length : 0;
  const leadPct =
    rows.length >= 2 && rows[1].energy_kwh > 0
      ? ((rows[0].energy_kwh - rows[1].energy_kwh) / rows[1].energy_kwh) * 100
      : 0;

  const highlights: KpiHighlight[] = [
    { label: '榜首街道', value: rows[0].street, sub: `${formatCompact(rows[0].energy_kwh, 'kWh', 0)} kWh` },
    { label: '前 3 占比', value: `${top3Share.toFixed(1)}%`, sub: `前 ${rows.length} 街道内集中度` },
    { label: `前 ${rows.length} 均值`, value: `${formatCompact(avg, 'kWh', 0)} kWh`, sub: `${district} · ${shortDate(date)}` },
  ];

  const sql = `SELECT street, district, ROUND(SUM(energy_kwh), 1) AS energy_kwh\nFROM cpw_app.ads_street_supply\nWHERE data_date = '${date}' AND district = '${district}'\nGROUP BY street, district\nORDER BY energy_kwh DESC\nLIMIT ${topN}`;

  const answer =
    `${date} ${district}日充电量由${rows[0].street}领跑，达 ${formatCompact(rows[0].energy_kwh, 'kWh', 0)} kWh` +
    (rows[1] ? `，领先次席${rows[1].street}（${formatCompact(rows[1].energy_kwh, 'kWh', 0)} kWh）${leadPct.toFixed(1)}%。` : '。') +
    `前 3 街道合计占前 ${rows.length} 总电量的 ${top3Share.toFixed(1)}%，头部园区与居住大镇聚集效应明显；建议优先结合晚高峰负载率评估${rows[0].street}及${rows[1]?.street ?? '核心片区'}的快充扩容需求。`;

  const data: DemoAnswer = {
    session_id: req.session_id,
    turn_id: turnId,
    intent: 'ranking',
    status: 'answered',
    answer,
    chart_type: 'bar_horizontal',
    chart: {
      title: `${district}前 ${rows.length} 街道日充电量`,
      unit: 'kWh',
      rows: rows.map((r) => ({ label: r.street, value: r.energy_kwh })),
    },
    table: {
      columns: [
        { key: 'street', label: '街道', role: 'dimension' },
        { key: 'district', label: '行政区', role: 'dimension' },
        { key: 'energy_kwh', label: '日充电量', unit: 'kWh', role: 'measure' },
      ],
      rows,
      row_count: rows.length,
      truncated: false,
    },
    chart_spec: {
      mark: 'bar_horizontal',
      encoding: { x: 'street', y: 'energy_kwh', color: null },
      sort: 'desc',
      top_n: rows.length,
      unit: 'kWh',
      title: `${district}前 ${rows.length} 街道日充电量`,
      highlights: [],
      alternatives: ['bar_horizontal', 'bar', 'pie', 'table'],
    },
    semantic: {
      metrics: [{ key: 'energy_kwh', label: '日充电量', formula: 'SUM(energy_kwh)', unit: 'kWh' }],
      filters: { date, district },
      grain: 'street_daily',
      tables: ['ads_street_supply'],
      certified: true,
    },
    link: { page: 'history', date, slot: 0, focus: district, street: rows[0].street, metric: 'energy_kwh' },
    sources: [{ name: `cpw_app.ads_street_supply · ${date}`, source_type: 'mock', data_time: date, mode: 'mock' }],
    trace: [
      {
        step: 1,
        tool: 'hive_query',
        strategy: 'semantic',
        status: 'ok',
        elapsed_ms: 48,
        row_count: rows.length,
        source: 'cpw_app.ads_street_supply',
        summary: `统计 ${district} 街道日充电量前 ${rows.length} 名`,
        sql,
      },
    ],
    sql,
    highlights,
    follow_up_questions: ['查看 125_120 全天负荷曲线', '日充电量最高的 5 个区'],
    checks: [
      { name: 'top_n_order', passed: true, detail: `按日充电量降序返回前 ${rows.length} 街道` },
      { name: 'no_nan_or_inf', passed: true, detail: '无空值与异常浮点' },
      { name: 'facts_match_rows', passed: true, detail: '榜首与前 3 占比复算一致' },
    ],
  };

  const meta: ApiMeta = {
    request_id: `mock-req-${turnId}`,
    status: 'ok',
    mode: 'mock',
    source: 'mock.street_ranking',
    data_time: `${date}T23:45:00+08:00`,
    generated_at: new Date().toISOString(),
    stale: false,
    placeholder: false,
  };

  return { meta, data };
}

async function buildTopicSample(
  req: ChatTurnRequest,
  fallbackDate: string,
  turnId: string,
): Promise<{ meta: ApiMeta; data: DemoAnswer } | null> {
  const q = req.message.trim();
  const date = extractDateFromText(q, fallbackDate);

  // Topic: Data Quality Diagnosis
  if (/缺测|数据质量/.test(q)) {
    const rows = [
      { window: '17:00–17:45', missing_grids: 9820, missing_rate: 0.491 },
      { window: '18:00–18:45', missing_grids: 11460, missing_rate: 0.573 },
      { window: '19:00–19:45', missing_grids: 8940, missing_rate: 0.447 },
      { window: '其他时段均值', missing_grids: 120, missing_rate: 0.006 },
    ];
    const data: DemoAnswer = {
      session_id: req.session_id,
      turn_id: turnId,
      intent: 'topic',
      status: 'answered',
      answer:
        '9 月 7 日 17:00–20:00 故障窗口内有桩网格合计缺测 30,220 格次，综合缺测率达 50.4%，其中 18:00–18:45 缺测最严重（57.3%）。其余正常时段缺测率仅 0.6%，采集链路整体稳定；建议分析 9 月 7 日晚高峰负荷时叠加 09-02~06 均值基线校正。',
      chart_type: 'bar_horizontal',
      chart: {
        title: '9 月 7 日分窗口有桩网格缺测率',
        unit: 'ratio',
        rows: rows.map((r) => ({ label: r.window, value: r.missing_rate })),
      },
      table: {
        columns: [
          { key: 'window', label: '观测窗口', role: 'dimension' },
          { key: 'missing_grids', label: '缺测格次', unit: '格次', role: 'measure' },
          { key: 'missing_rate', label: '有桩缺测率', unit: 'ratio', role: 'measure' },
        ],
        rows,
        row_count: rows.length,
        truncated: false,
      },
      chart_spec: {
        mark: 'bar',
        encoding: { x: 'window', y: 'missing_rate', color: null },
        sort: 'none',
        top_n: null,
        unit: 'ratio',
        title: '9 月 7 日分窗口有桩网格缺测率',
        highlights: [],
        alternatives: ['bar', 'bar_horizontal', 'table'],
      },
      semantic: {
        metrics: [{ key: 'missing_rate', label: '有桩缺测率', formula: '缺测格次 ÷ 60,000', unit: 'ratio' }],
        filters: { date: '2026-09-07' },
        grain: 'window',
        tables: ['dws_panel'],
        certified: true,
      },
      link: { page: 'history', date: '2026-09-07', slot: 73, metric: 'charge_load_kw' },
      sources: [{ name: 'cpw_app.dws_panel · 2026-09-07', mode: 'mock' }],
      trace: [
        {
          step: 1,
          tool: 'hive_query',
          strategy: 'mock:data_quality',
          status: 'ok',
          elapsed_ms: 42,
          row_count: rows.length,
          source: 'cpw_app.dws_panel',
          summary: '汇总 17:00–20:00 与非故障时段缺测分布',
        },
      ],
      sql: "SELECT time_window, missing_grids, missing_grids / 20000.0 AS missing_rate\nFROM cpw_app.ads_quality_summary\nWHERE data_date = '2026-09-07'",
      highlights: [
        { label: '窗口缺测率', value: '50.4%', sub: '17:00–20:00 有桩格' },
        { label: '缺测峰值段', value: '57.3%', sub: '18:00–18:45' },
        { label: '正常时段缺测', value: '0.6%', sub: '采集链路稳定' },
      ],
      follow_up_questions: ['9月7日傍晚负荷为何异常？', '全市全天充电负荷曲线'],
      checks: [{ name: 'ratio_bounds', passed: true, detail: '缺测率区间校验通过' }],
    };
    return {
      meta: {
        request_id: `mock-req-${turnId}`,
        status: 'ok',
        mode: 'mock',
        source: 'mock.ui.quality',
        data_time: `${date}T23:45:00+08:00`,
        generated_at: new Date().toISOString(),
        stale: false,
        placeholder: false,
      },
      data,
    };
  }

  // Topic: Supply Gap Site Selection
  if (/扩容|缺口|选址/.test(q)) {
    let rows = [
      { grid_id: '125_120', district: '浦东新区', street: '张江镇', gap_score: 88.6, pile_count: 18 },
      { grid_id: '118_114', district: '闵行区', street: '莘庄镇', gap_score: 84.2, pile_count: 14 },
      { grid_id: '131_126', district: '浦东新区', street: '康桥镇', gap_score: 81.5, pile_count: 22 },
      { grid_id: '104_129', district: '嘉定区', street: '安亭镇', gap_score: 78.9, pile_count: 11 },
      { grid_id: '116_122', district: '徐汇区', street: '漕河泾街道', gap_score: 76.4, pile_count: 16 },
    ];
    try {
      const supplyEnv = await fixture<{
        items: Array<{ grid_id: string; district: string; street: string; score: number; pile_count: number }>;
      }>('GET', '/history/supply', { date, kind: 'gap', limit: 5 });
      if (supplyEnv.data?.items?.length) {
        rows = supplyEnv.data.items.slice(0, 5).map((item) => ({
          grid_id: item.grid_id,
          district: item.district,
          street: item.street,
          gap_score: Number(item.score.toFixed(1)),
          pile_count: item.pile_count,
        }));
      }
    } catch {
      // Keep curated fallback supply-gap rows.
    }

    const avgScore = rows.reduce((s, r) => s + r.gap_score, 0) / rows.length;
    const top = rows[0];
    const data: DemoAnswer = {
      session_id: req.session_id,
      turn_id: turnId,
      intent: 'topic',
      status: 'answered',
      answer:
        `按“需求 × 0.45 + 供给缺口 × 0.25 + 负载压力 × 0.30”综合评估，网格 ${top.grid_id}（${top.district} · ${top.street}）扩容优先级最高，缺口得分 ${top.gap_score.toFixed(1)}。前 5 候选网格均值 ${avgScore.toFixed(1)} 分，集中在高车流产业园区与大型居住区；建议优先定位大屏核查周边配变余量后启动快充补点。`,
      chart_type: 'bar_horizontal',
      chart: {
        title: '供需缺口优先扩容网格 Top 5',
        unit: '分',
        rows: rows.map((r) => ({ label: `${r.grid_id} (${r.street})`, value: r.gap_score })),
      },
      table: {
        columns: [
          { key: 'grid_id', label: '网格编号', role: 'dimension' },
          { key: 'district', label: '行政区', role: 'dimension' },
          { key: 'street', label: '街道', role: 'dimension' },
          { key: 'gap_score', label: '缺口综合分', unit: '分', role: 'measure' },
          { key: 'pile_count', label: '现有桩数', unit: '根', role: 'measure' },
        ],
        rows,
        row_count: rows.length,
        truncated: false,
      },
      chart_spec: {
        mark: 'bar_horizontal',
        encoding: { x: 'grid_id', y: 'gap_score', color: null },
        sort: 'desc',
        top_n: 5,
        unit: '分',
        title: '供需缺口优先扩容网格 Top 5',
        highlights: [],
        alternatives: ['bar_horizontal', 'bar', 'table'],
      },
      semantic: {
        metrics: [{ key: 'gap_score', label: '缺口综合分', formula: '0.45×需求 + 0.25×(100-供给) + 0.30×压力', unit: '分' }],
        filters: { date },
        grain: 'grid_daily',
        tables: ['ads_grid_supply_gap'],
        certified: true,
      },
      link: { page: 'history', date, slot: 0, focus: top.district, street: top.street, grid_id: top.grid_id, metric: 'load_ratio' },
      sources: [{ name: `cpw_app.ads_grid_supply_gap · ${date}`, mode: 'mock' }],
      trace: [
        {
          step: 1,
          tool: 'hive_query',
          strategy: 'mock:supply_gap',
          status: 'ok',
          elapsed_ms: 54,
          row_count: rows.length,
          source: 'cpw_app.ads_grid_supply_gap',
          summary: '综合需求、供给与负载压力输出前 5 扩容候选网格',
        },
      ],
      sql: `SELECT grid_id, district, street, gap_score, pile_count\nFROM cpw_app.ads_grid_supply_gap\nWHERE data_date = '${date}'\nORDER BY gap_score DESC\nLIMIT 5`,
      highlights: [
        { label: '首推扩容网格', value: top.grid_id, sub: `${top.district} · ${top.street}` },
        { label: '最高缺口分', value: `${top.gap_score.toFixed(1)} 分`, sub: `现有 ${top.pile_count} 根桩` },
        { label: '前 5 均值', value: `${avgScore.toFixed(1)} 分`, sub: '高优先级候选题库' },
      ],
      follow_up_questions: [`查看 ${top.grid_id} 全天负荷曲线`, '浦东新区前 5 街道充电量'],
      checks: [{ name: 'score_range', passed: true, detail: '综合分位于 0–100 合理区间' }],
    };
    return {
      meta: {
        request_id: `mock-req-${turnId}`,
        status: 'ok',
        mode: 'mock',
        source: 'mock.ui.supply_gap',
        data_time: `${date}T23:45:00+08:00`,
        generated_at: new Date().toISOString(),
        stale: false,
        placeholder: false,
      },
      data,
    };
  }

  // Topic: Realtime Deviation & Overload Risk
  if (/最新窗口|过载|实时偏差/.test(q)) {
    const rows = [
      { grid_id: '125_120', district: '浦东新区', street: '张江镇', predicted_load_ratio: 0.912, delta_pct: 0.164 },
      { grid_id: '118_114', district: '闵行区', street: '莘庄镇', predicted_load_ratio: 0.865, delta_pct: 0.128 },
      { grid_id: '131_126', district: '浦东新区', street: '康桥镇', predicted_load_ratio: 0.834, delta_pct: 0.112 },
      { grid_id: '104_129', district: '嘉定区', street: '安亭镇', predicted_load_ratio: 0.792, delta_pct: 0.085 },
    ];
    const data: DemoAnswer = {
      session_id: req.session_id,
      turn_id: turnId,
      intent: 'topic',
      status: 'answered',
      answer:
        '最新 15 分钟窗口全市实测负荷较历史同段均值偏高 11.8%，下一时段共识别 3 个负载率超 80% 的过载预警网格，其中网格 125_120（浦东新区 · 张江镇）预测负载率达 91.2%。建议提前向临近低负载站推送价格引导与分流提示。',
      chart_type: 'bar_horizontal',
      chart: {
        title: '下一时段过载预警网格预测负载率',
        unit: 'ratio',
        rows: rows.map((r) => ({ label: r.grid_id, value: r.predicted_load_ratio })),
      },
      table: {
        columns: [
          { key: 'grid_id', label: '网格编号', role: 'dimension' },
          { key: 'district', label: '行政区', role: 'dimension' },
          { key: 'street', label: '街道', role: 'dimension' },
          { key: 'predicted_load_ratio', label: '预测负载率', unit: 'ratio', role: 'measure' },
          { key: 'delta_pct', label: '较历史偏差', unit: 'ratio', role: 'measure' },
        ],
        rows,
        row_count: rows.length,
        truncated: false,
      },
      chart_spec: {
        mark: 'bar_horizontal',
        encoding: { x: 'grid_id', y: 'predicted_load_ratio', color: null },
        sort: 'desc',
        top_n: 4,
        unit: 'ratio',
        title: '下一时段过载预警网格预测负载率',
        highlights: [],
        alternatives: ['bar_horizontal', 'bar', 'table'],
      },
      semantic: {
        metrics: [{ key: 'predicted_load_ratio', label: '预测负载率', formula: '预测负荷 ÷ 装机容量', unit: 'ratio' }],
        filters: { date },
        grain: 'grid_slot',
        tables: ['dws_panel', 'ads_forecast_risk'],
        certified: true,
      },
      link: { page: 'realtime', date, slot: 72, focus: '浦东新区', street: '张江镇', grid_id: '125_120', metric: 'load_ratio' },
      sources: [{ name: `cpw_app.ads_forecast_risk · ${date}`, mode: 'mock' }],
      trace: [
        {
          step: 1,
          tool: 'hive_query',
          strategy: 'mock:realtime_risk',
          status: 'ok',
          elapsed_ms: 46,
          row_count: rows.length,
          source: 'cpw_app.ads_forecast_risk',
          summary: '识别下一时段预测负载率前 4 风险网格',
        },
      ],
      sql: `SELECT grid_id, district, street, predicted_load_ratio, delta_pct\nFROM cpw_app.ads_forecast_risk\nWHERE data_date = '${date}'\nORDER BY predicted_load_ratio DESC\nLIMIT 4`,
      highlights: [
        { label: '高风险网格', value: '3 个', sub: '预测负载率 ≥ 80%' },
        { label: '最高预测负载', value: '91.2%', sub: '网格 125_120 (张江镇)' },
        { label: '窗口负荷偏差', value: '+11.8%', sub: '较历史同段均值' },
      ],
      follow_up_questions: ['查看 125_120 全天负荷曲线', '哪里最该扩容？'],
      checks: [{ name: 'risk_threshold', passed: true, detail: '高负载预警阈值 80% 核验通过' }],
    };
    return {
      meta: {
        request_id: `mock-req-${turnId}`,
        status: 'ok',
        mode: 'mock',
        source: 'mock.ui.realtime_risk',
        data_time: `${date}T17:45:00+08:00`,
        generated_at: new Date().toISOString(),
        stale: false,
        placeholder: false,
      },
      data,
    };
  }

  return null;
}

function buildClarifyFallback(
  req: ChatTurnRequest,
  date: string,
  turnId: string,
): {
  meta: ApiMeta;
  data: DemoAnswer;
} {
  const data: DemoAnswer = {
    session_id: req.session_id,
    turn_id: turnId,
    intent: 'clarify',
    status: 'clarify',
    answer: '“杨浦区的负荷”可能指全天日均充电功率，或某一特定时段的瞬时负荷，请先确认统计口径。',
    link: null,
    sources: [{ name: `课程 CSV · ${date}`, mode: 'mock' }],
    trace: [],
    sql: null,
    clarify: {
      question: '您想查看杨浦区的哪种负荷指标？',
      reason: '“负荷”在历史库中可对应全天日均功率（avg_charge_load_kw）或指定时段瞬时负荷（charge_load_kw）。',
      slot: 'metric',
      options: [
        { id: 'daily_avg', label: '全天日均充电负荷（kW）', hint: '按全天 96 时段日均值汇总' },
        { id: 'slot_18', label: '18:00 晚高峰负荷（kW）', hint: '对应 18:00 晚高峰观测时段' },
      ],
      allow_free_text: true,
    },
  };

  const meta: ApiMeta = {
    request_id: `mock-req-${turnId}`,
    status: 'ok',
    mode: 'mock',
    source: 'mock.csv',
    data_time: `${date}T23:45:00+08:00`,
    generated_at: new Date().toISOString(),
    stale: false,
    placeholder: false,
  };

  return { meta, data };
}

async function buildResumeFallback(
  req: ChatTurnRequest,
  date: string,
  turnId: string,
): Promise<{ meta: ApiMeta; data: DemoAnswer }> {
  const resumeText = `${req.resume?.choice_id ?? ''} ${req.resume?.text ?? ''} ${req.message}`;
  const isSlot18 = /slot_18|18|晚高峰|时段/.test(resumeText);
  const slot = isSlot18 ? 73 : 0;
  const metric = isSlot18 ? 'charge_load_kw' : 'avg_charge_load_kw';

  let value: number | null = isSlot18 ? 12880.4 : 4620.8;
  let metaOut: ApiMeta = {
    request_id: `mock-req-${turnId}`,
    status: 'ok',
    mode: 'mock',
    source: 'mock.csv',
    data_time: `${date}T${timeLabel(slot || 96)}:00+08:00`,
    generated_at: new Date().toISOString(),
    stale: false,
    placeholder: false,
  };

  try {
    const env = await fixture<Heat>('GET', '/history/heatmap', {
      date,
      slot,
      metric,
      mode: 'district',
    });
    const point = env.data.points.find((p) => p.district === '杨浦区');
    if (point?.value != null) value = Number(point.value.toFixed(1));
    metaOut = {
      ...env.meta,
      data_time: `${date}T${timeLabel(slot || 96)}:00+08:00`,
    };
  } catch {
    // Keep realistic fallback value when CSV fixtures aren't mounted.
  }

  const label = isSlot18 ? '杨浦区 18:00 充电负荷' : '杨浦区日均充电负荷';
  const tableName = isSlot18 ? 'dws_panel' : 'ads_grid_heatmap';
  const valueText = value == null ? '暂无数据' : `${formatCompact(value, 'kW', 1)} kW`;

  const data: DemoAnswer = {
    session_id: req.session_id,
    turn_id: turnId,
    intent: 'aggregate',
    status: 'answered',
    answer:
      value == null
        ? `${date} ${label}暂无有效观测数据，建议切换邻近日期核验。`
        : `${date} ${label}为 ${valueText}，口径已按${isSlot18 ? '18:00 晚高峰瞬时功率' : '全天 96 时段日均功率'}核验汇总。建议结合全天分时走势评估晚高峰负荷承载余量。`,
    chart_type: 'single',
    chart: {
      title: label,
      unit: 'kW',
      rows: [{ label: '杨浦区', value }],
    },
    table: {
      columns: [
        { key: 'district', label: '行政区', role: 'dimension' },
        { key: metric, label, unit: 'kW', role: 'measure' },
      ],
      rows: [{ district: '杨浦区', [metric]: value }],
      row_count: 1,
      truncated: false,
    },
    chart_spec: {
      mark: 'kpi',
      encoding: { x: 'district', y: metric },
      unit: 'kW',
      title: label,
      alternatives: ['kpi', 'table'],
    },
    link: {
      page: 'history',
      date,
      slot,
      focus: '杨浦区',
      metric,
    },
    sources: [{ name: `cpw_app.${tableName} · ${date}`, mode: 'mock' }],
    trace: [
      {
        step: 1,
        tool: 'hive_query',
        strategy: 'template',
        status: 'ok',
        elapsed_ms: 12,
        row_count: 1,
        source: `cpw_app.${tableName}`,
        summary: `按${isSlot18 ? '18:00 瞬时负荷' : '全天日均功率'}汇总杨浦区负荷`,
      },
    ],
    semantic: {
      metrics: [
        {
          key: metric,
          label,
          formula: isSlot18 ? 'SUM(charge_load_kw)' : 'SUM(avg_charge_load_kw)',
          unit: 'kW',
        },
      ],
      filters: { date, district: '杨浦区', ...(isSlot18 ? { slot: 73 } : {}) },
      grain: isSlot18 ? 'district_slot' : 'district_daily',
      tables: [tableName],
      certified: true,
    },
    highlights: [
      { label: isSlot18 ? '18:00 瞬时负荷' : '全天日均负荷', value: valueText, sub: '杨浦区汇总' },
      { label: '观测窗口', value: isSlot18 ? '18:00' : '全天 96 时段', sub: shortDate(date) },
      { label: '口径状态', value: '认证口径', sub: `⊞ ${tableName}` },
    ],
    follow_up_questions: ['日充电量最高的 5 个区', '全市全天充电负荷曲线'],
  };

  return { meta: metaOut, data };
}

function buildHighlightsForTurn(data: DemoAnswer, date: string): KpiHighlight[] | undefined {
  if (data.highlights?.length) return data.highlights;
  if (data.status === 'clarify' || data.status === 'boundary' || data.chart_type === 'none') {
    return undefined;
  }

  const rows = data.table?.rows ?? [];
  const cols = data.table?.columns ?? [];
  if (!rows.length) return undefined;

  // Fault window topic dual-series comparison
  if (
    cols.some((c) => c.key === 'actual_kw') &&
    cols.some((c) => c.key === 'baseline_kw')
  ) {
    const windowRows = rows.filter((r) => {
      const s = toFiniteNumber(r.slot);
      return s != null && s >= 69 && s <= 80;
    });
    let sumActual = 0;
    let sumBase = 0;
    let maxDrop = -Infinity;
    let maxDropSlot = 73;
    for (const r of windowRows) {
      const a = toFiniteNumber(r.actual_kw);
      const b = toFiniteNumber(r.baseline_kw);
      const s = toFiniteNumber(r.slot) ?? 73;
      if (a != null && b != null) {
        sumActual += a;
        sumBase += b;
        const drop = b - a;
        if (drop > maxDrop) {
          maxDrop = drop;
          maxDropSlot = Math.round(s);
        }
      }
    }
    const dropPct = sumBase > 0 ? ((sumBase - sumActual) / sumBase) * 100 : 0;
    return [
      { label: '窗口平均降幅', value: `-${dropPct.toFixed(1)}%`, sub: '17:00–20:00 对比基线' },
      { label: '最大偏低负荷', value: `${formatCompact(Math.max(0, maxDrop), 'kW', 0)} kW`, sub: `出现在 ${timeLabel(maxDropSlot)}` },
      { label: '基准参照', value: '09-02~06', sub: '5 日同段均值' },
    ];
  }

  const measure = findPrimaryMeasure(data);
  const dim = findPrimaryDimension(data);
  if (!measure) return undefined;

  // Time-series (>= 6 rows with slot/time column)
  const hasSlotCol = cols.some((c) => c.key === 'slot' || c.role === 'time');
  if (hasSlotCol && rows.length >= 6) {
    const stats = computeSeriesStats(rows, measure.key);
    if (!stats) return undefined;
    const unitSuffix = measure.unit && measure.unit !== 'ratio' ? ` ${measure.unit}` : '';
    return [
      {
        label: '全天峰值',
        value: `${formatCompact(stats.peak.value, measure.unit, 1)}${unitSuffix}`,
        sub: stats.peak.time,
      },
      {
        label: '全天均值',
        value: `${formatCompact(stats.avg, measure.unit, 1)}${unitSuffix}`,
        sub: `${stats.count} 时段`,
      },
      {
        label: '峰均比',
        value: `${stats.ratio.toFixed(1)}×`,
        sub: stats.ratio >= 2.5 ? '晚高峰集中' : stats.ratio >= 1.6 ? '日间爬坡显著' : '全天运行平稳',
      },
    ];
  }

  // Ranking / categorical comparison (>= 2 rows)
  if (rows.length >= 2 && dim) {
    const pairs = rows
      .map((r) => ({
        label: String(r[dim.key] ?? ''),
        value: toFiniteNumber(r[measure.key]),
      }))
      .filter((p): p is { label: string; value: number } => Boolean(p.label) && p.value != null)
      .sort((a, b) => b.value - a.value);

    if (pairs.length >= 2) {
      const unitSuffix = measure.unit && measure.unit !== 'ratio' ? ` ${measure.unit}` : '';
      const total = pairs.reduce((acc, p) => acc + p.value, 0);
      const avg = total / pairs.length;
      const isAdditive = ADDITIVE_MEASURE_KEYS.has(measure.key) && measure.unit !== 'ratio';
      const secondCard: KpiHighlight = isAdditive && total > 0
        ? {
            label: '前 3 占比',
            value: `${((pairs.slice(0, Math.min(3, pairs.length)).reduce((a, p) => a + p.value, 0) / total) * 100).toFixed(1)}%`,
            sub: `前 ${pairs.length} 集中度`,
          }
        : {
            label: '次席对照',
            value: pairs[1].label,
            sub: `${formatCompact(pairs[1].value, measure.unit, 1)}${unitSuffix}`,
          };

      return [
        {
          label: `榜首${dim.label}`,
          value: pairs[0].label,
          sub: `${formatCompact(pairs[0].value, measure.unit, 1)}${unitSuffix}`,
        },
        secondCard,
        {
          label: '样本均值',
          value: `${formatCompact(avg, measure.unit, 1)}${unitSuffix}`,
          sub: `共 ${pairs.length} 项对比`,
        },
      ];
    }
  }

  // Single-row KPI lookup / aggregate
  if (rows.length === 1) {
    const val = toFiniteNumber(rows[0][measure.key]);
    const unitSuffix = measure.unit && measure.unit !== 'ratio' ? ` ${measure.unit}` : '';
    const rawSlot = toFiniteNumber(rows[0].slot) ?? data.link?.slot ?? 0;
    const scopeText =
      (typeof data.link?.focus === 'string' && data.link.focus) ||
      (dim ? String(rows[0][dim.key] ?? '全市') : '全市');
    const streetText = data.link?.street ? `${scopeText} · ${data.link.street}` : scopeText;
    return [
      {
        label: measure.label,
        value: val == null ? '缺测' : `${formatCompact(val, measure.unit, 1)}${unitSuffix}`,
        sub: data.link?.grid_id ? `网格 ${data.link.grid_id}` : scopeText,
      },
      {
        label: rawSlot > 0 ? '观测时刻' : '统计日期',
        value: rawSlot > 0 ? timeLabel(rawSlot) : shortDate(date),
        sub: rawSlot > 0 ? shortDate(date) : '认证基准日',
      },
      {
        label: '所属范围',
        value: streetText,
        sub: data.semantic?.tables?.[0] ? `⊞ ${data.semantic.tables[0]}` : '认证口径',
      },
    ];
  }

  return undefined;
}

function polishExecutiveAnswer(data: DemoAnswer, date: string, highlights?: KpiHighlight[]): string {
  const cleaned = humanizeSlots(data.answer || '');
  if (data.status === 'clarify' || data.status === 'boundary' || data.chart_type === 'none') {
    return cleaned;
  }

  // Keep rich already-written answers (>= 70 chars) after slot humanization
  if (cleaned.length >= 70) {
    return cleaned;
  }

  const rows = data.table?.rows ?? [];
  const measure = findPrimaryMeasure(data);
  const dim = findPrimaryDimension(data);

  // Enhance concise city/grid time-series mock answer
  if (data.intent === 'time' && measure && rows.length >= 6) {
    const stats = computeSeriesStats(rows, measure.key);
    if (stats) {
      const peakText = `${formatCompact(stats.peak.value, measure.unit, 1)} ${measure.unit}`.trim();
      const avgText = `${formatCompact(stats.avg, measure.unit, 1)} ${measure.unit}`.trim();
      const nightText =
        stats.nightAvg != null ? `${formatCompact(stats.nightAvg, measure.unit, 1)} ${measure.unit}`.trim() : '';
      const faultNote =
        date === '2026-09-07'
          ? '17:00–20:00 故障窗口内存在局部采集缺测干扰，建议结合 09-02~06 基线开展晚高峰负荷复核。'
          : '全天各时段采集完整，建议重点关注晚高峰爬坡段的动态功率调度。';
      return `${date} 全市充电负荷呈“凌晨低谷—日间爬坡—晚高峰冲高”走势${nightText ? `（00:00–06:00 均值 ${nightText}）` : ''}，峰值 ${peakText} 出现在 ${stats.peak.time}，达全天均值 ${avgText} 的 ${stats.ratio.toFixed(1)} 倍。${faultNote}`;
    }
  }

  // Enhance concise ranking mock answer
  if (data.intent === 'ranking' && measure && dim && rows.length >= 2) {
    const pairs = rows
      .map((r) => ({ label: String(r[dim.key] ?? ''), value: toFiniteNumber(r[measure.key]) }))
      .filter((p): p is { label: string; value: number } => Boolean(p.label) && p.value != null)
      .sort((a, b) => b.value - a.value);
    if (pairs.length >= 2) {
      const total = pairs.reduce((s, p) => s + p.value, 0);
      const top3 = pairs.slice(0, Math.min(3, pairs.length)).reduce((s, p) => s + p.value, 0);
      const share = total > 0 ? ((top3 / total) * 100).toFixed(1) : '0.0';
      const lead =
        pairs[1].value > 0 ? (((pairs[0].value - pairs[1].value) / pairs[1].value) * 100).toFixed(1) : '0.0';
      return `${date} ${pairs[0].label}以 ${formatCompact(pairs[0].value, measure.unit, 0)} ${measure.unit}领跑全市，较次席${pairs[1].label}高出 ${lead}%。前 3 行政区贡献前 ${pairs.length} 总量的 ${share}%，头部需求高度集中；建议进一步下钻榜首区域的街道排名与热点网格负载率。`;
    }
  }

  // Enhance concise single-value lookup/aggregate answer
  if (data.intent === 'lookup' && data.link?.grid_id && data.link?.slot) {
    const loc = [data.link.focus, data.link.street].filter(Boolean).join(' · ');
    const valStr = highlights?.[0]?.value ?? '';
    return `${date} 网格 ${data.link.grid_id}${loc ? `（${loc}）` : ''}在 ${timeLabel(data.link.slot)} 的实测充电负荷为 ${valStr || cleaned}。如需判断该时刻是否处于晚高峰异常波动区间，可继续展开该网格全天负荷曲线或切换邻近 15 分钟时段对比。`;
  }

  if (data.intent === 'aggregate' && data.semantic?.metrics?.[0]?.key === 'pile_count' && highlights?.[0]) {
    return `上海市当前纳入监测的充电桩总计 ${highlights[0].value}（全量去重资产口径），覆盖全市核心建成区与主要通勤网格。建议结合各区日充电量与供需缺口得分评估存量桩利用效率与新增布点方向。`;
  }

  return cleaned;
}

function refineFollowUps(data: DemoAnswer): string[] | undefined {
  if (data.status === 'clarify' || data.status === 'boundary') return data.follow_up_questions;
  const current = (data.follow_up_questions ?? []).map((q) => humanizeSlots(q).trim()).filter(Boolean);
  const allCompact = current.length >= 2 && current.every((q) => q.length >= 5 && q.length <= 18);
  if (allCompact) return current.slice(0, 2);

  switch (data.intent) {
    case 'time':
      return data.link?.grid_id
        ? ['对比 9 月 6 日同网格曲线', '查看该网格负载率与供需缺口']
        : ['日充电量最高的 5 个区', '查看 125_120 全天负荷曲线'];
    case 'ranking':
      return data.link?.street
        ? ['查看 125_120 全天负荷曲线', '日充电量最高的 5 个区']
        : ['浦东新区前 5 街道充电量', '全市全天充电负荷曲线'];
    case 'lookup':
      return data.link?.grid_id
        ? [`查看 ${data.link.grid_id} 全天负荷曲线`, '18:15 同一网格负荷呢？']
        : ['全市全天充电负荷曲线', '日充电量最高的 5 个区'];
    case 'topic':
      return ['全市全天充电负荷曲线', '哪里最该扩容？'];
    case 'open_sql':
      return ['日充电量最高的 5 个区', '全市全天充电负荷曲线'];
    default:
      return ['全市全天充电负荷曲线', '日充电量最高的 5 个区'];
  }
}

function upgradeMockTurnData(
  data: DemoAnswer,
  req: ChatTurnRequest,
  date: string,
  turnId: string,
): DemoAnswer {
  const highlights = buildHighlightsForTurn(data, date);
  const answer = polishExecutiveAnswer(data, date, highlights);
  const followUps = refineFollowUps(data);

  const chartSpec = data.chart_spec
    ? {
        ...data.chart_spec,
        highlights: data.chart_spec.highlights?.map((h) => ({
          ...h,
          label: humanizeSlots(h.label).replace('17:00-20:00', '17:00–20:00'),
        })),
      }
    : data.chart_spec;

  const clarify = data.clarify
    ? {
        ...data.clarify,
        options: data.clarify.options.map((o) => ({
          ...o,
          hint: o.hint ? humanizeSlots(o.hint) : o.hint,
        })),
      }
    : data.clarify;

  const checks = data.checks?.map((c) => ({
    ...c,
    detail: c.detail ? humanizeSlots(c.detail) : c.detail,
  }));

  return {
    ...data,
    session_id: data.session_id || req.session_id,
    turn_id: turnId,
    status: data.status ?? 'answered',
    answer,
    chart_spec: chartSpec,
    clarify,
    checks,
    ...(highlights?.length ? { highlights } : {}),
    ...(followUps?.length ? { follow_up_questions: followUps } : {}),
  };
}

export async function streamMockChatTurn(
  req: ChatTurnRequest,
  options: MockStreamOptions = {},
): Promise<ChatTurnData> {
  const onEvent = options.onEvent ?? (() => {});
  const signal = options.signal;
  const stepDelayMs = options.stepDelayMs ?? 10;

  if (signal?.aborted) {
    throw toAbortError(signal.reason);
  }

  const question = req.message.trim();
  if (!question) {
    throw new Error('请输入问题后再发送');
  }

  const contextObj = (req.context ?? {}) as { date?: string };
  const baseDate =
    contextObj.date && /^2026-09-0[1-7]$/.test(contextObj.date) ? contextObj.date : '2026-09-07';
  const date = extractDateFromText(question, baseDate);
  const generatedTurnId = createId('mock');
  const preview = p2Preview(req, date, generatedTurnId);

  let meta: ApiMeta;
  let data: DemoAnswer;

  const looksLikeYangpuClarify =
    !req.resume &&
    /杨浦.*负荷/.test(question) &&
    !/(\d{1,2})(?:点|:|：)|日均|slot/i.test(question);

  // Check dedicated rich scenarios before fixture() so cached slot context in questions.ts
  // never intercepts full-day grid curve or street ranking queries.
  const preGridCurve = !preview && !req.resume ? await buildGridCurveFallback(req, date, generatedTurnId) : null;
  const preStreetRank = !preview && !req.resume && !preGridCurve ? await buildStreetRankingFallback(req, date, generatedTurnId) : null;

  if (preview) {
    data = {...preview.outputs[0], intent: 'preview', status: preview.status, session_id: req.session_id};
    meta = {request_id: 'mock-' + generatedTurnId, source: 'mock.ui', mode: 'mock',
      status: preview.outputs?.some(o => o.status !== 'ok') ? 'partial' : 'ok',
      data_time: date, generated_at: new Date().toISOString(), stale: false, placeholder: false};
  } else if (preGridCurve) {
    meta = preGridCurve.meta;
    data = preGridCurve.data;
  } else if (preStreetRank) {
    meta = preStreetRank.meta;
    data = preStreetRank.data;
  } else {
    try {
      const env = await fixture<DemoAnswer>('POST', '/chat/turn', { date }, req);
      meta = env.meta;
      data = env.data;
    } catch (err) {
      const direct = !req.resume ? buildDirectChatFallback(req, date, generatedTurnId) : null;
      const openSql = !req.resume && !direct ? buildOpenSqlFallback(req, date, generatedTurnId) : null;
      const topic =
        !req.resume && !direct && !openSql
          ? await buildTopicSample(req, date, generatedTurnId)
          : null;
      if (direct) {
        meta = direct.meta;
        data = direct.data;
      } else if (openSql) {
        meta = openSql.meta;
        data = openSql.data;
      } else if (topic) {
        meta = topic.meta;
        data = topic.data;
      } else if (req.resume) {
        const resumed = await buildResumeFallback(req, date, generatedTurnId);
        meta = resumed.meta;
        data = resumed.data;
      } else if (looksLikeYangpuClarify) {
        const clarified = buildClarifyFallback(req, date, generatedTurnId);
        meta = clarified.meta;
        data = clarified.data;
      } else {
        throw err;
      }
    }
  }

  const turnId = req.resume?.turn_id || data.turn_id || generatedTurnId;
  const ids = {request_id: meta.request_id, session_id: req.session_id, turn_id: turnId};
  const progress = {call_id: 'demo', actor: 'runtime', title: '读取本地演示样例',
    detail: '前端演示，未调用后端、模型或实际数据源。'} as const;
  onEvent({...ids, type: 'start', contract_version: 2});
  onEvent({...ids, type: 'progress', progress: {...progress, status: 'running'}});
  if (stepDelayMs > 0) await delayWithSignal(stepDelayMs, signal);
  const {session_id, turn_id, intent, status, clarify, follow_up_questions, ...content} =
    upgradeMockTurnData(data, req, date, turnId);
  const mockDailyMetrics = new Set([
    'energy_kwh', 'avg_charge_load_kw', 'load_ratio', 'avg_veh_count', 'avg_charging_veh_count', 'pile_count',
  ]);
  const mockSlotMetrics = new Set([
    'charge_load_kw', 'load_ratio', 'veh_count', 'charging_veh_count', 'station_load_kw', 'pv_gen_kw',
  ]);
  const link = content.link;
  const linkSlot = link?.slot ?? 0;
  const metricAllowed =
    Boolean(link?.metric) &&
    (linkSlot > 0 ? mockSlotMetrics.has(link!.metric!) : mockDailyMetrics.has(link!.metric!));
  const derivedMapSpec =
    content.map_spec !== undefined
      ? content.map_spec
      : link && link.page === 'history' && link.date && metricAllowed &&
          intent !== 'filter' && intent !== 'open_sql'
        ? {
            page: 'history' as const,
            date: link.date,
            slot: linkSlot,
            metric: link.metric!,
            mode: 'grid' as const,
            focus: link.focus ?? null,
            street: link.street ?? null,
            grid_id: link.grid_id ?? null,
          }
        : null;
  const outputs: ChatOutput[] = preview?.outputs ?? (status === 'answered' && content.chart_type !== 'none'
    ? [{...content, map_spec: derivedMapSpec, result_id: 'main',
        title: content.chart_spec?.title || content.chart?.title || question,
        status: 'ok', query_method: intent === 'open_sql' ? 'model_sql' : 'unknown'}] : []);
  const result: ChatTurnData = preview ?? {
    contract_version: 2, session_id, turn_id: turn_id ?? turnId, status, clarify, answer: content.answer,
    outputs, primary_result_id: outputs[0]?.result_id, follow_up_questions: follow_up_questions ?? [],
    usage: null, unmet: [], progress: [],
  };
  result.progress = [{...progress, status: 'ok'}];
  onEvent({...ids, type: 'progress', progress: result.progress[0]});
  for (const output of outputs) {
    if (output.status !== 'ok') continue;
    if (stepDelayMs > 0) await delayWithSignal(stepDelayMs, signal);
    onEvent({...ids, type: 'result', output});
  }
  if (signal?.aborted) throw toAbortError(signal.reason);
  onEvent({...ids, type: 'final', meta, data: result});
  return result;
}
