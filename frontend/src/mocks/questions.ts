import {
  format,
  timeLabel,
  type Answer,
  type ChatMode,
  type ChatResume,
  type ChatTurnData,
  type StageStep,
} from '@/api/models';
import { questions } from '@/pages/chat/questions';
import type { Day, Frame } from './index';

export type ChatInput = {
  message: string;
  session_id: string;
  context?: {
    date?: string;
    grid_id?: string;
    slot?: number;
    district?: string;
    street?: string;
    metric?: string;
    page?: string;
  };
  parent_turn_id?: string | null;
  mode?: ChatMode;
  resume?: ChatResume | null;
};

type Load = <T>(date: string, key: string | number) => Promise<T>;

const sessionContext = new Map<string, { date: string; grid?: string; slot?: number }>();

function makeDemoSteps(detailPrefix: string): StageStep[] {
  return [
    { stage: 'understand', status: 'ok', elapsed_ms: 5, detail: `解析问题与上下文（${detailPrefix}）` },
    { stage: 'compile', status: 'ok', elapsed_ms: 4, detail: '匹配本地受控演示路径' },
    { stage: 'guard', status: 'skipped', elapsed_ms: 1, detail: '本地 CSV 演示模式无需 SQL 护栏' },
    { stage: 'query', status: 'ok', elapsed_ms: 10, detail: '读取本地课程 CSV 快照' },
    { stage: 'analyze', status: 'ok', elapsed_ms: 4, detail: '汇总指标与声明式图表规范' },
    { stage: 'verify', status: 'ok', elapsed_ms: 2, detail: '数值、单位与空值校验通过' },
    { stage: 'present', status: 'ok', elapsed_ms: 2, detail: '生成结论与大屏联动定位' },
  ];
}

function buildClarifyYangpu(input: ChatInput, date: string): ChatTurnData {
  return {
    session_id: input.session_id,
    intent: 'clarify',
    parent_turn_id: input.parent_turn_id ?? null,
    mode: 'mock',
    status: 'clarify',
    answer: '“杨浦区的负荷”可能指全天日均充电功率，或某一特定时段的瞬时负荷，请先确认统计口径。',
    link: null,
    sources: [{ name: `课程 CSV · ${date}`, mode: 'mock' }],
    chart_type: 'none',
    chart: null,
    table: null,
    chart_spec: null,
    semantic: null,
    plan: [],
    trace: [],
    sql: null,
    clarify: {
      question: '您想查看杨浦区的哪种负荷指标？',
      reason: '“负荷”在历史库中可对应全天日均功率（avg_charge_load_kw）或指定时段瞬时负荷（charge_load_kw）。',
      slot: 'metric',
      options: [
        { id: 'daily_avg', label: '日均功率', hint: '杨浦区全天 96 时段日均充电负荷（kW）' },
        { id: 'slot_18', label: '某时段负荷', hint: '查看 18:00 晚高峰时段负荷（slot 73）' },
      ],
      allow_free_text: true,
    },
    steps: [
      { stage: 'understand', status: 'ok', elapsed_ms: 7, detail: '识别区域：杨浦区；指标“负荷”存在口径歧义' },
      { stage: 'clarify', status: 'ok', elapsed_ms: 3, detail: '等待用户确认日均功率或具体时段' },
    ],
    checks: [{ name: '歧义检测', passed: true, detail: '“负荷”需区分日均功率与分时瞬时负荷' }],
  };
}

async function buildYangpuLoadAnswer(
  input: ChatInput,
  date: string,
  day: Day,
  load: Load,
  examples: string[],
): Promise<Answer> {
  const resumeText = `${input.resume?.choice_id ?? ''} ${input.resume?.text ?? ''} ${input.message}`;
  const explicitHour = resumeText.replace(/\s+/g, '').match(/(\d{1,2})(?:点|:|：)(\d{1,2})?/);
  const wantsSlot =
    !/日均/.test(resumeText) &&
    (/slot_18|某时段|时段|晚高峰/.test(resumeText) || Boolean(explicitHour));

  const sources = [{ name: `课程 CSV · ${date}`, mode: 'mock' }];

  if (wantsSlot) {
    const slot = explicitHour
      ? Number(explicitHour[1]) * 4 + Math.floor(Number(explicitHour[2] || 0) / 15) + 1
      : 73;
    if (!Number.isInteger(slot) || slot < 1 || slot > 96 || Number(explicitHour?.[2] || 0) > 59) {
      throw Error('时段超出 1..96 有效范围，请检查输入。');
    }
    const frame = await load<Frame>(date, slot);
    const yangpuGrids = day.grids.filter((g) => g.district === '杨浦区' && g.pile_count > 0);
    let totalKw = 0;
    let validCount = 0;
    for (const g of yangpuGrids) {
      const val = frame[g.grid_id]?.[0];
      if (typeof val === 'number' && Number.isFinite(val)) {
        totalKw += val;
        validCount += 1;
      }
    }
    const value = validCount > 0 ? Number(totalKw.toFixed(2)) : null;
    const label = `杨浦区 ${timeLabel(slot)} 充电负荷`;
    sessionContext.set(input.session_id, { date, slot });

    return {
      session_id: input.session_id,
      intent: 'aggregate',
      parent_turn_id: input.parent_turn_id ?? null,
      mode: 'mock',
      status: 'answered',
      answer:
        value == null
          ? `${date} ${label}暂无有效观测数据。`
          : `${date} ${label}为 ${format(value)} kW。`,
      chart_type: 'single',
      chart: { title: label, unit: 'kW', rows: [{ label: '杨浦区', value }] },
      table: {
        columns: [
          { key: 'district', label: '行政区', role: 'dimension' },
          { key: 'slot', label: '时段', role: 'time' },
          { key: 'charge_load_kw', label: '充电负荷', unit: 'kW', role: 'measure' },
        ],
        rows: [{ district: '杨浦区', slot, charge_load_kw: value }],
        row_count: 1,
        truncated: false,
      },
      chart_spec: {
        mark: 'kpi',
        encoding: { x: 'district', y: 'charge_load_kw', color: null },
        sort: 'none',
        top_n: null,
        unit: 'kW',
        title: label,
        highlights: [],
        alternatives: ['kpi', 'table'],
      },
      semantic: {
        metrics: [
          { key: 'charge_load_kw', label: '充电负荷', formula: 'SUM(charge_load_kw)', unit: 'kW' },
        ],
        filters: { date, district: '杨浦区', slot },
        grain: 'district_slot',
        tables: ['dws_panel', 'dim_grid'],
        certified: true,
      },
      link: { date, page: 'history', slot, focus: '杨浦区', metric: 'charge_load_kw' },
      sources,
      plan: [{ step: 1, tool: 'hive_query', status: 'ok', summary: `查询 ${label}` }],
      trace: [
        {
          step: 1,
          tool: 'hive_query',
          strategy: 'demo_csv',
          status: 'ok',
          elapsed_ms: 9,
          row_count: 1,
          source: `课程 CSV · ${date}`,
          summary: `汇总杨浦区 slot=${slot}（${timeLabel(slot)}）有桩网格充电负荷`,
        },
      ],
      sql: null,
      follow_up_questions: [examples[0], examples[1]],
      steps: makeDemoSteps(`杨浦区 ${timeLabel(slot)} 负荷`),
      checks: [
        { name: '时段范围', passed: true, detail: `slot=${slot} (${timeLabel(slot)}) 在 1..96 有效范围内` },
        { name: '空值与精度', passed: true, detail: `有效有桩网格 ${validCount} 个` },
      ],
    };
  }

  const yangpuGrids = day.grids.filter((g) => g.district === '杨浦区');
  let totalAvg = 0;
  let validCount = 0;
  for (const g of yangpuGrids) {
    const val = g.avg_charge_load_kw;
    if (typeof val === 'number' && Number.isFinite(val)) {
      totalAvg += val;
      validCount += 1;
    }
  }
  const value = validCount > 0 ? Number(totalAvg.toFixed(2)) : null;
  const label = '杨浦区日均充电负荷';
  sessionContext.set(input.session_id, { date });

  return {
    session_id: input.session_id,
    intent: 'aggregate',
    parent_turn_id: input.parent_turn_id ?? null,
    mode: 'mock',
    status: 'answered',
    answer:
      value == null
        ? `${date} ${label}暂无有效观测数据。`
        : `${date} ${label}为 ${format(value)} kW。`,
    chart_type: 'single',
    chart: { title: label, unit: 'kW', rows: [{ label: '杨浦区', value }] },
    table: {
      columns: [
        { key: 'district', label: '行政区', role: 'dimension' },
        { key: 'avg_charge_load_kw', label: '日均功率', unit: 'kW', role: 'measure' },
      ],
      rows: [{ district: '杨浦区', avg_charge_load_kw: value }],
      row_count: 1,
      truncated: false,
    },
    chart_spec: {
      mark: 'kpi',
      encoding: { x: 'district', y: 'avg_charge_load_kw', color: null },
      sort: 'none',
      top_n: null,
      unit: 'kW',
      title: label,
      highlights: [],
      alternatives: ['kpi', 'table'],
    },
    semantic: {
      metrics: [
        { key: 'avg_charge_load_kw', label: '日均功率', formula: 'SUM(avg_charge_load_kw)', unit: 'kW' },
      ],
      filters: { date, district: '杨浦区' },
      grain: 'district_daily',
      tables: ['ads_grid_heatmap', 'dim_grid'],
      certified: true,
    },
    link: { date, page: 'history', slot: 0, focus: '杨浦区', metric: 'avg_charge_load_kw' },
    sources,
    plan: [{ step: 1, tool: 'hive_query', status: 'ok', summary: `查询 ${label}` }],
    trace: [
      {
        step: 1,
        tool: 'hive_query',
        strategy: 'demo_csv',
        status: 'ok',
        elapsed_ms: 8,
        row_count: 1,
        source: `课程 CSV · ${date}`,
        summary: '按全天日均功率汇总杨浦区各网格负荷',
      },
    ],
    sql: null,
    follow_up_questions: [examples[1], examples[0]],
    steps: makeDemoSteps('杨浦区日均功率'),
    checks: [{ name: '日均口径核验', passed: true, detail: `汇总杨浦区 ${validCount} 个有效网格` }],
  };
}

async function buildFaultWindowPlaybook(input: ChatInput, load: Load, examples: string[]): Promise<Answer> {
  const targetDate = '2026-09-07';
  const baselineDates = ['2026-09-02', '2026-09-03', '2026-09-04', '2026-09-05', '2026-09-06'];
  const [targetDay, ...baselineDays] = await Promise.all([
    load<Day>(targetDate, 'day'),
    ...baselineDates.map((d) => load<Day>(d, 'day')),
  ]);

  const rows = targetDay.curves.city.map((pair, idx) => {
    const slot = idx + 1;
    const actualRaw = pair[0];
    const actual_kw = typeof actualRaw === 'number' && Number.isFinite(actualRaw) ? actualRaw : null;
    const baseVals = baselineDays
      .map((d) => d.curves.city[idx]?.[0])
      .filter((v): v is number => typeof v === 'number' && Number.isFinite(v));
    const baseline_kw =
      baseVals.length > 0
        ? Number((baseVals.reduce((sum, v) => sum + v, 0) / baseVals.length).toFixed(2))
        : null;
    return {
      slot,
      time_label: timeLabel(slot),
      actual_kw,
      baseline_kw,
    };
  });

  const windowRows = rows.filter((r) => r.slot >= 69 && r.slot <= 80);
  let maxDropSlot = 73;
  let maxDropKw = -Infinity;
  let sumActual = 0;
  let sumBase = 0;
  let pairCount = 0;

  for (const r of windowRows) {
    if (r.actual_kw != null && r.baseline_kw != null) {
      sumActual += r.actual_kw;
      sumBase += r.baseline_kw;
      pairCount += 1;
      const drop = r.baseline_kw - r.actual_kw;
      if (drop > maxDropKw) {
        maxDropKw = drop;
        maxDropSlot = r.slot;
      }
    }
  }

  const dropPct = sumBase > 0 ? ((sumBase - sumActual) / sumBase) * 100 : 0;
  const missingCount = targetDay.quality.missing;
  const missingNote =
    typeof missingCount === 'number'
      ? `同时段有桩网格缺测 ${missingCount.toLocaleString('zh-CN')} 格次`
      : '同时段存在数据缺测';

  sessionContext.set(input.session_id, { date: targetDate, slot: maxDropSlot });

  return {
    session_id: input.session_id,
    intent: 'playbook',
    parent_turn_id: input.parent_turn_id ?? null,
    mode: 'mock',
    status: 'answered',
    answer:
      pairCount > 0
        ? `9月7日 17:00–20:00（slot 69–80）全市充电负荷较 09-02~06 均值基线平均下降 ${dropPct.toFixed(1)}%，最大偏差出现在 ${timeLabel(maxDropSlot)}（偏低 ${format(maxDropKw)} kW）；${missingNote}，异常主要由傍晚故障窗口数据缺测导致。`
        : `9月7日 17:00–20:00（slot 69–80）存在异常，${missingNote}。`,
    chart_type: 'line',
    chart: {
      title: '9月7日实际负荷 vs 09-02~06均值基线',
      unit: 'kW',
      points: rows.map((r) => ({ slot: r.slot, time_label: r.time_label, value: r.actual_kw })),
    },
    table: {
      columns: [
        { key: 'slot', label: '时段', role: 'time' },
        { key: 'actual_kw', label: '实际负荷 (09-07)', unit: 'kW', role: 'measure' },
        { key: 'baseline_kw', label: '基线负荷 (09-02~06均值)', unit: 'kW', role: 'measure' },
      ],
      rows,
      row_count: rows.length,
      truncated: false,
    },
    chart_spec: {
      mark: 'line',
      encoding: { x: 'slot', y: null, color: null },
      sort: 'none',
      top_n: null,
      unit: 'kW',
      title: '9月7日实际负荷 vs 09-02~06均值基线',
      highlights: [{ field: 'slot', from: 69, to: 80, label: '故障窗口 17:00-20:00' }],
      alternatives: ['line', 'area', 'bar', 'scatter', 'table'],
    },
    semantic: {
      metrics: [
        { key: 'actual_kw', label: '实际负荷 (09-07)', formula: 'SUM(charge_load_kw)', unit: 'kW' },
        {
          key: 'baseline_kw',
          label: '基线负荷 (09-02~06均值)',
          formula: 'AVG(daily SUM(charge_load_kw))',
          unit: 'kW',
        },
      ],
      filters: { date: targetDate, baseline_dates: baselineDates, fault_window: 'slot 69-80' },
      grain: 'city_slot',
      tables: ['dws_panel'],
      playbook: 'fault_window',
      certified: true,
    },
    link: { date: targetDate, page: 'history', slot: maxDropSlot, metric: 'charge_load_kw' },
    sources: [{ name: '课程 CSV · 2026-09-07 & 09-02~06', mode: 'mock' }],
    plan: [
      { step: 1, tool: 'hive_query', status: 'ok', summary: '读取 2026-09-07 全市 96 时段曲线' },
      { step: 2, tool: 'hive_query', status: 'ok', summary: '计算 09-02~06 同时段均值基线' },
    ],
    trace: [
      {
        step: 1,
        tool: 'hive_query',
        strategy: 'playbook:fault_window',
        status: 'ok',
        elapsed_ms: 14,
        row_count: rows.length,
        source: '课程 CSV · 2026-09-07 & 09-02~06',
        summary: '对比 09-07 与前 5 日均值基线并标注 slot 69-80 故障窗口',
      },
    ],
    sql: null,
    follow_up_questions: ['数据缺测情况如何？', examples[0]],
    steps: [
      { stage: 'understand', status: 'ok', elapsed_ms: 5, detail: '命中剧本：故障窗口诊断（fault_window）' },
      { stage: 'playbook', status: 'ok', elapsed_ms: 4, detail: '编排 09-07 曲线与 09-02~06 基线对比' },
      { stage: 'guard', status: 'skipped', elapsed_ms: 1, detail: '本地 CSV 演示模式无需 SQL 护栏' },
      { stage: 'query', status: 'ok', elapsed_ms: 14, detail: '加载 6 日全市 96 时段负荷曲线' },
      { stage: 'analyze', status: 'ok', elapsed_ms: 5, detail: '计算 slot 69-80 偏差并生成双折线 spec' },
      { stage: 'verify', status: 'ok', elapsed_ms: 2, detail: '96 时段完整对齐，无 NaN/Infinity' },
      { stage: 'present', status: 'ok', elapsed_ms: 2, detail: '标注 slot 69-80 红色故障窗口' },
    ],
    checks: [
      { name: '基线窗口对齐', passed: true, detail: '09-02~06 共 5 日 96 时段逐槽位求均值' },
      { name: '故障窗口标注', passed: true, detail: '已标注 slot 69-80（17:00-20:00）' },
    ],
  };
}

// Local demonstrations only. Always read values from the same fixtures as the map.
export async function sampleAnswer(input: ChatInput, load: Load): Promise<Answer> {
  const question = input.message.trim();
  const previous = sessionContext.get(input.session_id);
  const date = input.context?.date || previous?.date || '2026-09-07';
  const examples = questions.map((q) => q.text);

  // §4.5 Playbook demo: Fault-window diagnosis (09-07 vs 09-02..09-06)
  if (!input.resume && /9月7日.*负荷.*异常|故障窗口/.test(question)) {
    return buildFaultWindowPlaybook(input, load, examples);
  }

  const day = await load<Day>(date, 'day');

  // §4.5 Clarify & resume demo: Yangpu District load
  if (input.resume) {
    return buildYangpuLoadAnswer(input, date, day, load, examples);
  }

  if (/杨浦.*负荷/.test(question) && !/(\d{1,2})(?:点|:|：)|日均|slot/i.test(question)) {
    return buildClarifyYangpu(input, date);
  }

  if (/杨浦.*负荷/.test(question)) {
    return buildYangpuLoadAnswer(input, date, day, load, examples);
  }

  const sources = [{ name: '课程 CSV · ' + date, mode: 'mock' }];
  const link = { date, page: 'history' as const, slot: 0, metric: 'energy_kwh' };
  const sample = examples.findIndex((q) => q === question);
  const grid = question.match(/\d+_\d+/)?.[0] || input.context?.grid_id || previous?.grid;
  const hour = question.replace(/\s+/g, '').match(/(\d{1,2})(?:点|:|：)(\d{1,2})?/);
  const slot = hour
    ? Number(hour[1]) * 4 + Math.floor(Number(hour[2] || 0) / 15) + 1
    : previous?.slot || input.context?.slot;
  const number = question.match(/(?:前|最高的|最多的)\s*(\d+)/);
  const next = () => sessionContext.set(input.session_id, { date });

  // Demo 1: City-wide 96-slot charging load curve
  if (sample === 0 || /^(全市|上海市).*(负荷曲线|负荷趋势|负荷如何变化)/.test(question)) {
    next();
    const points = day.curves.city.map((v, i) => ({
      slot: i + 1,
      time_label: timeLabel(i + 1),
      value: v[0],
    }));
    const peak = points.reduce((best, p) => ((p.value ?? -1) > (best.value ?? -1) ? p : best));
    const tableRows = points.map((p) => ({
      slot: p.slot,
      time_label: p.time_label,
      charge_load_kw: p.value,
    }));
    const highlights =
      date === '2026-09-07'
        ? [{ field: 'slot', from: 69, to: 80, label: '故障窗口 17:00-20:00' }]
        : [];

    return {
      session_id: input.session_id,
      intent: 'time',
      parent_turn_id: input.parent_turn_id ?? null,
      mode: 'mock',
      status: 'answered',
      answer: '全市充电负荷在 ' + peak.time_label + ' 达到当日峰值 ' + format(peak.value) + ' kW。',
      chart_type: 'line',
      chart: { title: '全市日内充电负荷', unit: 'kW', points },
      table: {
        columns: [
          { key: 'slot', label: '时段', role: 'time' },
          { key: 'charge_load_kw', label: '充电负荷', unit: 'kW', role: 'measure' },
        ],
        rows: tableRows,
        row_count: tableRows.length,
        truncated: false,
      },
      chart_spec: {
        mark: 'area',
        encoding: { x: 'slot', y: 'charge_load_kw', color: null },
        sort: 'none',
        top_n: null,
        unit: 'kW',
        title: '全市日内充电负荷',
        highlights,
        alternatives: ['line', 'area', 'bar', 'table'],
      },
      semantic: {
        metrics: [{ key: 'charge_load_kw', label: '充电负荷', formula: 'SUM(charge_load_kw)', unit: 'kW' }],
        filters: { date },
        grain: 'city_slot',
        tables: ['dws_panel'],
        certified: true,
      },
      link: { ...link, slot: peak.slot, metric: 'charge_load_kw' },
      sources,
      plan: [{ step: 1, tool: 'hive_query', status: 'ok', summary: '查询全市 96 时段充电负荷曲线' }],
      trace: [
        {
          step: 1,
          tool: 'hive_query',
          strategy: 'demo_csv',
          status: 'ok',
          elapsed_ms: 8,
          row_count: tableRows.length,
          source: `课程 CSV · ${date}`,
          summary: `读取 ${date} 全市 96 时段负荷曲线`,
        },
      ],
      sql: null,
      follow_up_questions: [examples[1], examples[3]],
      steps: makeDemoSteps('全市日内充电负荷'),
      checks: [
        { name: '时段完整性', passed: true, detail: `共 ${tableRows.length} 个 15 分钟时段` },
        { name: '峰值核验', passed: true, detail: `峰值出现在 ${peak.time_label} (slot ${peak.slot})` },
      ],
    };
  }

  // Demo 2: Top districts by daily charging energy
  if (sample === 1 || /^(全市|上海市|日充电量).*(充电量|最高).*(区|排名)/.test(question)) {
    next();
    const sums = new Map<string, number>();
    for (const g of day.grids) sums.set(g.district, (sums.get(g.district) || 0) + (g.energy_kwh ?? 0));
    const topN = Math.max(1, Math.min(16, Number(number?.[1] || 5)));
    const rows = [...sums]
      .map(([label, value]) => ({ label, value }))
      .sort((a, b) => b.value - a.value)
      .slice(0, topN);
    const tableRows = rows.map((r) => ({ district: r.label, energy_kwh: r.value }));

    return {
      session_id: input.session_id,
      intent: 'ranking',
      parent_turn_id: input.parent_turn_id ?? null,
      mode: 'mock',
      status: 'answered',
      answer: rows[0].label + ' 的日充电量最高，达到 ' + format(rows[0].value) + ' kWh。',
      chart_type: 'bar_horizontal',
      chart: { title: '行政区日充电量排名', unit: 'kWh', rows },
      table: {
        columns: [
          { key: 'district', label: '行政区', role: 'dimension' },
          { key: 'energy_kwh', label: '日充电量', unit: 'kWh', role: 'measure' },
        ],
        rows: tableRows,
        row_count: tableRows.length,
        truncated: false,
      },
      chart_spec: {
        mark: 'bar_horizontal',
        encoding: { x: 'district', y: 'energy_kwh', color: null },
        sort: 'desc',
        top_n: topN,
        unit: 'kWh',
        title: '行政区日充电量排名',
        highlights: [],
        alternatives: ['bar_horizontal', 'bar', 'pie', 'table'],
      },
      semantic: {
        metrics: [{ key: 'energy_kwh', label: '日充电量', formula: 'SUM(energy_kwh)', unit: 'kWh' }],
        filters: { date },
        grain: 'district_daily',
        tables: ['ads_district_supply'],
        certified: true,
      },
      link: { ...link, focus: rows[0].label },
      sources,
      plan: [{ step: 1, tool: 'hive_query', status: 'ok', summary: `按行政区聚合日充电量并取前 ${topN}` }],
      trace: [
        {
          step: 1,
          tool: 'hive_query',
          strategy: 'demo_csv',
          status: 'ok',
          elapsed_ms: 7,
          row_count: tableRows.length,
          source: `课程 CSV · ${date}`,
          summary: `汇总 16 区日充电量，返回前 ${topN} 名`,
        },
      ],
      sql: null,
      follow_up_questions: [examples[0], examples[2]],
      steps: makeDemoSteps('行政区日充电量排名'),
      checks: [{ name: 'TopN 口径', passed: true, detail: `按降序返回前 ${topN} 个行政区` }],
    };
  }

  // Demo 3: City-wide total pile count
  if (sample === 2 || /^(全市|上海市).*(多少根充电桩|桩数|充电桩总数)/.test(question)) {
    next();
    const value = day.grids.reduce((sum, g) => sum + g.pile_count, 0);
    return {
      session_id: input.session_id,
      intent: 'aggregate',
      parent_turn_id: input.parent_turn_id ?? null,
      mode: 'mock',
      status: 'answered',
      answer: '上海市共有 ' + format(value) + ' 根充电桩。',
      chart_type: 'single',
      chart: { title: '全市充电桩总数', unit: '根', rows: [{ label: '全市', value }] },
      table: {
        columns: [
          { key: 'scope', label: '统计范围', role: 'dimension' },
          { key: 'pile_count', label: '充电桩数', unit: '根', role: 'measure' },
        ],
        rows: [{ scope: '全市', pile_count: value }],
        row_count: 1,
        truncated: false,
      },
      chart_spec: {
        mark: 'kpi',
        encoding: { x: 'scope', y: 'pile_count', color: null },
        sort: 'none',
        top_n: null,
        unit: '根',
        title: '全市充电桩总数',
        highlights: [],
        alternatives: ['kpi', 'table'],
      },
      semantic: {
        metrics: [{ key: 'pile_count', label: '充电桩数', formula: 'COUNT(*)', unit: '根' }],
        filters: {},
        grain: 'city',
        tables: ['dim_pile_info'],
        certified: true,
      },
      link: { ...link, metric: 'pile_count' },
      sources,
      plan: [{ step: 1, tool: 'hive_query', status: 'ok', summary: '统计上海市充电桩总数' }],
      trace: [
        {
          step: 1,
          tool: 'hive_query',
          strategy: 'demo_csv',
          status: 'ok',
          elapsed_ms: 5,
          row_count: 1,
          source: `课程 CSV · ${date}`,
          summary: '汇总全量网格充电桩数量',
        },
      ],
      sql: null,
      follow_up_questions: [examples[1], examples[3]],
      steps: makeDemoSteps('全市充电桩总数'),
      checks: [{ name: '资产去重计数', passed: true, detail: `合计 ${value} 根` }],
    };
  }

  // Demo 4 & 5: Grid + slot lookup and context-inherited follow-up (e.g. "18:15 呢？")
  if (grid && slot && (/负荷|功率/.test(question) || (hour && /呢/.test(question)))) {
    const row = day.grids.find((g) => g.grid_id === grid);
    if (!row || slot < 1 || slot > 96 || Number(hour?.[2] || 0) > 59)
      throw Error('没有找到对应的网格或时段，请检查输入。');
    const value = row.pile_count ? (await load<Frame>(date, slot))[grid]?.[0] : 0;
    sessionContext.set(input.session_id, { date, slot, grid });
    const title = row.district + ' · ' + row.street + ' · ' + timeLabel(slot);

    return {
      session_id: input.session_id,
      intent: 'lookup',
      parent_turn_id: input.parent_turn_id ?? null,
      mode: 'mock',
      status: 'answered',
      answer:
        value == null
          ? '该网格在此时段缺测。'
          : '网格 ' + grid + ' 在 ' + timeLabel(slot) + ' 的充电负荷为 ' + format(value) + ' kW。',
      chart_type: 'single',
      chart: { title, unit: 'kW', rows: [{ label: grid, value }] },
      table: {
        columns: [
          { key: 'grid_id', label: '网格', role: 'dimension' },
          { key: 'slot', label: '时段', role: 'time' },
          { key: 'charge_load_kw', label: '充电负荷', unit: 'kW', role: 'measure' },
        ],
        rows: [{ grid_id: grid, slot, charge_load_kw: value }],
        row_count: 1,
        truncated: false,
      },
      chart_spec: {
        mark: 'kpi',
        encoding: { x: 'grid_id', y: 'charge_load_kw', color: null },
        sort: 'none',
        top_n: null,
        unit: 'kW',
        title,
        highlights: [],
        alternatives: ['kpi', 'table'],
      },
      semantic: {
        metrics: [{ key: 'charge_load_kw', label: '充电负荷', formula: 'charge_load_kw', unit: 'kW' }],
        filters: { date, grid_id: grid, district: row.district, street: row.street, slot },
        grain: 'grid_slot',
        tables: ['dws_panel', 'dim_grid'],
        certified: true,
      },
      link: {
        ...link,
        focus: row.district,
        street: row.street,
        grid_id: grid,
        slot,
        metric: 'charge_load_kw',
      },
      sources,
      plan: [{ step: 1, tool: 'hbase_lookup', status: 'ok', summary: `点查网格 ${grid} 在 ${timeLabel(slot)} 的负荷` }],
      trace: [
        {
          step: 1,
          tool: 'hbase_lookup',
          strategy: 'demo_csv',
          status: 'ok',
          elapsed_ms: 6,
          row_count: 1,
          source: `课程 CSV · ${date}`,
          summary: `读取网格 ${grid} (${row.district}·${row.street}) slot=${slot}`,
        },
      ],
      sql: null,
      follow_up_questions: [timeLabel(slot === 96 ? 95 : slot + 1) + ' 呢？', examples[0]],
      steps: makeDemoSteps(`网格 ${grid} · ${timeLabel(slot)}`),
      checks: [
        { name: '时段范围', passed: true, detail: `slot=${slot} (${timeLabel(slot)})` },
        { name: '网格位置', passed: true, detail: `${row.district} · ${row.street}` },
      ],
    };
  }

  throw Error('本地演示支持下方推荐问题、故障窗口诊断、杨浦负荷澄清和网格分时查询。自由问数需要连接后端。');
}
