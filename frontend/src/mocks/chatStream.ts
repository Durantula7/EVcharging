import type { ApiMeta } from '@/api/client';
import {
  format,
  timeLabel,
  type ChartMark,
  type ChatStreamEvent,
  type ChatTurnData,
  type ChatTurnRequest,
  type Heat,
  type StageStep,
} from '@/api/models';
import { fixture } from './index';

export type MockStreamOptions = {
  onEvent?: (ev: ChatStreamEvent) => void;
  signal?: AbortSignal;
  stepDelayMs?: number;
};

const INTENT_LABELS: Record<string, string> = {
  ranking: '排名分析',
  time: '时序趋势',
  aggregate: '指标汇总',
  lookup: '网格点查',
  playbook: '专题剧本',
  clarify: '歧义澄清',
  chat: '闲聊直答',
  chitchat: '闲聊直答',
  concept: '概念口径',
  boundary: '边界拦截',
  explore: '开放探索 SQL',
  open_sql: '开放探索 SQL',
  realtime: '实时监测',
  forecast: '预测预警',
};

const PLAYBOOK_LABELS: Record<string, string> = {
  fault_window: '故障窗口诊断',
  data_quality: '缺测质量诊断',
  supply_gap: '供需缺口选址',
  realtime_risk: '实时偏差与风险',
};

const MARK_LABELS: Record<ChartMark, string> = {
  kpi: '指标卡',
  bar_horizontal: '条形图',
  bar: '柱状图',
  line: '折线图',
  area: '面积图',
  scatter: '散点图',
  pie: '饼环图',
  table: '数据表',
};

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

function uniqueTags(tags: (string | null | undefined)[]): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const raw of tags) {
    const t = raw?.trim();
    if (!t || seen.has(t)) continue;
    seen.add(t);
    out.push(t);
  }
  return out;
}

function collectSlotTags(data: ChatTurnData, fallbackDate: string): string[] {
  const filters = (data.semantic?.filters ?? {}) as Record<string, unknown>;
  const link = data.link;
  const tags: string[] = [];

  const dateVal =
    (typeof filters.date === 'string' && filters.date) ||
    (typeof filters.data_date === 'string' && filters.data_date) ||
    link?.date ||
    fallbackDate;
  if (dateVal) tags.push(dateVal);

  const district =
    (typeof filters.district === 'string' && filters.district) || link?.focus || '';
  if (district) tags.push(district);

  const street =
    (typeof filters.street === 'string' && filters.street) || link?.street || '';
  if (street) tags.push(street);

  const gridId =
    (typeof filters.grid_id === 'string' && filters.grid_id) || link?.grid_id || '';
  if (gridId) tags.push(`网格 ${gridId}`);

  const rawSlot =
    typeof filters.slot === 'number'
      ? filters.slot
      : typeof link?.slot === 'number'
        ? link.slot
        : 0;
  if (rawSlot > 0 && rawSlot <= 96) {
    tags.push(timeLabel(rawSlot));
  }

  return uniqueTags(tags).slice(0, 4);
}

function buildDirectChatFallback(
  req: ChatTurnRequest,
  date: string,
  turnId: string,
): { meta: ApiMeta; data: ChatTurnData } | null {
  const q = req.message.trim();
  const isGreeting = /^(你是谁|你好|您好|谢谢|感谢|你能做什么|介绍一下你自己|hi|hello)[？?！!。]*$/i.test(q);
  const isConcept =
    /(负载率|车桩比|缺测率|日充电量|96时段|高负载阈值|数据表|slot).*(怎么算|口径|定义|含义|是什么|有哪些|解释)/.test(
      q,
    );
  if (!isGreeting && !isConcept) return null;

  const intent = isConcept ? 'concept' : 'chitchat';
  const answer = isConcept
    ? '口径说明：日均负载率 = 日充电量 ÷ 24 小时 ÷ 总装机容量；时段负载率 = 实测充电负荷 ÷ 总装机容量；车桩比 = 区域车辆数 ÷ 充电桩数；全天划分为 96 个 15 分钟时段（slot 1=00:00，slot 73=18:00）；9月7日傍晚 17:00–20:00（slot 69–80）的缺测率按有桩网格缺测格次 ÷ 60,000 计算。'
    : '你好！我是沪电助手，负责上海市车桩网充电服务运行监测平台的智能问数与诊断分析。你可以直接向我提问全市日内负荷曲线、各区/街道充电量排名、充电桩规模、单网格分时点查，或触发故障窗口、缺测质量、扩容选址与开放 SQL 探索。';

  const data: ChatTurnData = {
    session_id: req.session_id,
    turn_id: turnId,
    intent,
    parent_turn_id: req.parent_turn_id ?? null,
    mode: 'mock',
    status: 'answered',
    answer,
    link: null,
    sources: [],
    chart_type: 'none',
    chart: null,
    table: null,
    chart_spec: null,
    semantic: null,
    plan: [],
    trace: [],
    sql: null,
    follow_up_questions: ['全市一天的充电负荷如何变化？', '日充电量最高的五个区是哪些？'],
    steps: [
      {
        stage: 'understand',
        status: 'ok',
        elapsed_ms: 6,
        title: '意图识别与规划',
        tags: [isConcept ? '概念口径' : '闲聊直答', '0 查库', '独立新问'],
        detail: isConcept ? '命中平台指标口径说明，无需查库' : '识别为助手介绍/闲聊，直接自然回复',
      },
      {
        stage: 'route',
        status: 'ok',
        elapsed_ms: 2,
        title: '路由与数据源',
        tags: ['0 查库直出'],
        detail: '跳过取数与 SQL 护栏，直接输出中文说明',
      },
      {
        stage: 'present',
        status: 'ok',
        elapsed_ms: 3,
        title: '深度解读生成',
        tags: [isConcept ? '口径卡片直答' : '自然回复', '0 查库'],
        detail: '生成自然语言回答',
      },
    ],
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
): { meta: ApiMeta; data: ChatTurnData } | null {
  const q = req.message.trim();
  const looksLikeOpenSql = /(建成年份|年份|总功率|设备条数|额定功率|充电桩型号|开放探索|自由查询)/.test(q);
  if (!looksLikeOpenSql) return null;

  const sql =
    'SELECT build_year, COUNT(*) AS pile_count, ROUND(SUM(rated_power_kw), 2) AS total_power_kw FROM cpw_app.dim_pile_info GROUP BY build_year ORDER BY total_power_kw DESC LIMIT 5';
  const rows = [
    { build_year: '2024', pile_count: 14820, total_power_kw: 412650.5 },
    { build_year: '2023', pile_count: 13210, total_power_kw: 356120.0 },
    { build_year: '2022', pile_count: 10945, total_power_kw: 284910.2 },
    { build_year: '2021', pile_count: 8630, total_power_kw: 201340.8 },
    { build_year: '2025', pile_count: 6120, total_power_kw: 179480.0 },
  ];

  const data: ChatTurnData = {
    session_id: req.session_id,
    turn_id: turnId,
    intent: 'open_sql',
    parent_turn_id: req.parent_turn_id ?? null,
    mode: 'mock',
    status: 'answered',
    answer:
      '自动路由至开放探索 SQL（经 6 关 AST 安全护栏只读校验）：2024 年建成充电桩的总装机功率最大，达 412,650.5 kW（14,820 根），其次为 2023 年（356,120 kW）与 2022 年（284,910.2 kW）。',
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
      playbook: null,
      certified: false,
    },
    plan: [{ step: 1, tool: 'hive_query', status: 'ok', summary: '开放探索 SQL：按建成年份汇总总功率与设备条数' }],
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
    follow_up_questions: ['日充电量最高的五个区是哪些？', '上海市有多少根充电桩？'],
    steps: [
      {
        stage: 'understand',
        status: 'ok',
        elapsed_ms: 18,
        title: '意图识别与规划',
        tags: ['开放探索 SQL', '独立新问'],
        detail: '自动识别为开放探索分析，无需手动切换模式',
      },
      {
        stage: 'route',
        status: 'ok',
        elapsed_ms: 5,
        title: '路由与数据源',
        tags: ['开放探索 SQL', 'AI 生成 SQL', '⊞ dim_pile_info'],
        detail: '自动生成受控只读探索 SQL',
      },
      {
        stage: 'guard',
        status: 'ok',
        elapsed_ms: 4,
        title: '6 关 AST 安全护栏',
        tags: ['只读 SELECT', '白名单表校验', '已通过'],
        detail: '通过 6 关 AST 只读安全核验',
      },
      {
        stage: 'query',
        status: 'ok',
        elapsed_ms: 14,
        title: '只读查询执行',
        tags: ['课程 CSV 演示', '5 行'],
        detail: '返回 5 行聚合结果',
      },
      {
        stage: 'analyze',
        status: 'ok',
        elapsed_ms: 4,
        title: '特征提取与自动选图',
        tags: ['条形图', '5 行'],
        detail: '按总功率降序生成条形图规格',
      },
      {
        stage: 'verify',
        status: 'ok',
        elapsed_ms: 2,
        title: '结果核验',
        tags: ['口径核验通过', '2 项通过'],
        detail: '空值与数值一致性核验通过',
      },
      {
        stage: 'present',
        status: 'ok',
        elapsed_ms: 4,
        title: '深度解读生成',
        tags: ['AI 生成 SQL', '结论生成'],
        detail: '生成开放探索分析结论',
      },
    ],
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

function buildClarifyFallback(
  req: ChatTurnRequest,
  date: string,
  turnId: string,
): {
  meta: ApiMeta;
  data: ChatTurnData;
} {
  const data: ChatTurnData = {
    session_id: req.session_id,
    turn_id: turnId,
    intent: 'clarify',
    parent_turn_id: req.parent_turn_id ?? null,
    mode: 'mock',
    status: 'clarify',
    answer: '“杨浦区的负荷”可能指全天日均充电功率，或某一特定时段的瞬时负荷，请先确认统计口径。',
    link: null,
    sources: [{ name: `课程 CSV · ${date}`, mode: 'mock' }],
    trace: [],
    plan: [],
    sql: null,
    clarify: {
      question: '您想查看杨浦区的哪种负荷指标？',
      reason: '“负荷”在历史库中可对应全天日均功率（avg_charge_load_kw）或指定时段瞬时负荷（charge_load_kw）。',
      slot: 'metric',
      options: [
        { id: 'daily_avg', label: '全天日均充电负荷（kW）', hint: '按全天 96 时段日均值汇总' },
        { id: 'slot_18', label: '18:00 晚高峰负荷（kW）', hint: '对应时段 slot 73' },
      ],
      allow_free_text: true,
    },
    steps: [
      {
        stage: 'understand',
        status: 'ok',
        elapsed_ms: 8,
        title: '意图识别与规划',
        tags: ['歧义澄清', '杨浦区', date],
        detail: '识别区域：杨浦区；指标“负荷”存在口径歧义',
      },
      {
        stage: 'clarify',
        status: 'ok',
        elapsed_ms: 4,
        title: '口径歧义确认',
        tags: ['待确认槽位', 'metric'],
        detail: '等待用户确认统计口径',
      },
    ],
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
): Promise<{ meta: ApiMeta; data: ChatTurnData }> {
  const resumeText = `${req.resume?.choice_id ?? ''} ${req.resume?.text ?? ''} ${req.message}`;
  const isSlot18 = /slot_18|18|晚高峰|时段/.test(resumeText);
  const slot = isSlot18 ? 73 : 0;
  const metric = isSlot18 ? 'charge_load_kw' : 'avg_charge_load_kw';

  const env = await fixture<Heat>('GET', '/history/heatmap', {
    date,
    slot,
    metric,
    mode: 'district',
  });
  const point = env.data.points.find((p) => p.district === '杨浦区');
  const value = point?.value ?? null;
  const label = isSlot18 ? '杨浦区 18:00 充电负荷' : '杨浦区日均充电负荷';
  const tableName = isSlot18 ? 'dws_panel' : 'ads_grid_heatmap';

  const data: ChatTurnData = {
    session_id: req.session_id,
    turn_id: turnId,
    intent: 'aggregate',
    parent_turn_id: req.parent_turn_id ?? null,
    mode: 'mock',
    status: 'answered',
    answer:
      value == null
        ? `${date} ${label}暂无有效观测数据。`
        : `${date} ${label}为 ${format(value)} kW。`,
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
      alternatives: ['table'],
    },
    link: {
      page: 'history',
      date,
      slot,
      focus: '杨浦区',
      metric,
    },
    sources: [{ name: `课程 CSV · ${date}`, mode: 'mock' }],
    plan: [{ step: 1, tool: 'hive_query', status: 'ok', summary: `查询 ${label}` }],
    trace: [
      {
        step: 1,
        tool: 'hive_query',
        strategy: 'template',
        status: 'ok',
        elapsed_ms: 12,
        row_count: 1,
        source: `课程 CSV · ${date}`,
        summary: `按${isSlot18 ? 'slot=73' : '全天日均'}聚合杨浦区负荷`,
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
    follow_up_questions: ['日充电量最高的五个区是哪些？', '全市一天的充电负荷如何变化？'],
    steps: [
      {
        stage: 'understand',
        status: 'ok',
        elapsed_ms: 5,
        title: '意图识别与规划',
        tags: uniqueTags(['指标汇总', '承接上轮', '杨浦区', isSlot18 ? '18:00' : date]),
        detail: `已确认口径：${label}`,
      },
      {
        stage: 'compile',
        status: 'ok',
        elapsed_ms: 4,
        title: '路由与数据源',
        tags: ['受控语义层', `⊞ ${tableName}`],
        detail: '生成区级聚合查询',
      },
      {
        stage: 'query',
        status: 'ok',
        elapsed_ms: 10,
        title: '只读查询执行',
        tags: ['课程 CSV', '1 行'],
        detail: '读取本地 CSV 样例',
      },
      {
        stage: 'analyze',
        status: 'ok',
        elapsed_ms: 3,
        title: '特征提取与自动选图',
        tags: ['指标卡'],
        detail: '汇总杨浦区负荷指标',
      },
      {
        stage: 'verify',
        status: 'ok',
        elapsed_ms: 2,
        title: '结果核验',
        tags: ['口径核验通过'],
        detail: '口径与单位校验通过',
      },
      {
        stage: 'present',
        status: 'ok',
        elapsed_ms: 2,
        title: '深度解读生成',
        tags: ['结论生成', '大屏联动'],
        detail: '生成结论与地图定位',
      },
    ],
  };

  return {
    meta: {
      ...env.meta,
      data_time: `${date}T${timeLabel(slot || 96)}:00+08:00`,
    },
    data,
  };
}

function enrichStep(
  step: StageStep,
  data: ChatTurnData,
  req: ChatTurnRequest,
  date: string,
): StageStep {
  if (step.title && step.tags?.length) {
    return { ...step, tags: [...step.tags] };
  }

  const intentKey = data.intent || (data.status === 'clarify' ? 'clarify' : 'aggregate');
  const intentLabel = INTENT_LABELS[intentKey] || '受控语义层';
  const tables = data.semantic?.tables ?? [];
  const tableTags = tables.map((t) => `⊞ ${t}`);
  const rowCount = data.table?.row_count ?? data.table?.rows?.length ?? data.chart?.rows?.length ?? 0;
  const mark = data.chart_spec?.mark;
  const markLabel = mark ? MARK_LABELS[mark] || mark : '';
  const isFollowUp =
    Boolean(req.resume) ||
    (Boolean(req.parent_turn_id) && /(呢|改看|换成|再看|同时段|该网格|这个街道)/.test(req.message));
  const contextTag = isFollowUp ? '承接上轮' : '独立新问';
  const slotTags = collectSlotTags(data, date);

  let title = step.title || '';
  let tags: string[] = step.tags?.length ? [...step.tags] : [];

  switch (step.stage) {
    case 'understand':
      title = title || '意图识别与规划';
      if (!tags.length) {
        tags = uniqueTags([
          intentLabel,
          data.semantic?.certified === false ? '开放探索 SQL' : '受控语义层',
          contextTag,
          ...slotTags,
        ]);
      }
      break;
    case 'clarify':
    case 'clarify_gate':
      title = title || '口径歧义确认';
      if (!tags.length) {
        tags = uniqueTags(['待确认槽位', data.clarify?.slot || 'metric']);
      }
      break;
    case 'playbook': {
      title = title || '路由与剧本编排';
      const pbKey = data.semantic?.playbook || '';
      const pbLabel = PLAYBOOK_LABELS[pbKey] || pbKey || '专题诊断';
      if (!tags.length) {
        tags = uniqueTags([`剧本: ${pbLabel}`, ...tableTags]);
      }
      break;
    }
    case 'route':
    case 'compile':
      title = title || '路由与数据源';
      if (!tags.length) {
        const routeTag =
          intentKey === 'chat' || intentKey === 'concept'
            ? '0 查库直出'
            : intentKey === 'lookup'
              ? '点查路由'
              : data.semantic?.certified === false
                ? '开放探索 SQL'
                : '受控语义层';
        tags = uniqueTags([routeTag, ...tableTags]);
      }
      break;
    case 'guard':
      title = title || '6 关 AST 安全护栏';
      if (!tags.length) {
        tags =
          step.status === 'skipped'
            ? ['受控演示路径', '只读校验']
            : step.status === 'failed'
              ? ['安全拦截']
              : ['只读 SELECT', '白名单表校验', '已通过'];
      }
      break;
    case 'query':
    case 'execute_tools': {
      title = title || '只读查询执行';
      if (!tags.length) {
        const sourceTag =
          intentKey === 'lookup'
            ? '点查快照'
            : data.mode === 'mock'
              ? '课程 CSV'
              : 'MySQL cpw_ro';
        tags = uniqueTags([sourceTag, `${rowCount} 行`]);
      }
      break;
    }
    case 'analyze':
      title = title || '特征提取与自动选图';
      if (!tags.length) {
        tags = uniqueTags([
          markLabel || '表格视图',
          data.chart_spec?.highlights?.length ? '故障窗口标注' : undefined,
        ]);
      }
      break;
    case 'verify':
      title = title || '结果核验';
      if (!tags.length) {
        const passedCount = data.checks?.filter((c) => c.passed).length ?? 0;
        tags = uniqueTags([
          step.status === 'failed' ? '核验告警' : '口径核验通过',
          passedCount > 0 ? `${passedCount} 项通过` : undefined,
        ]);
      }
      break;
    case 'present':
      title = title || '深度解读生成';
      if (!tags.length) {
        tags = uniqueTags(['结论生成', data.link ? '大屏联动' : undefined]);
      }
      break;
    default:
      title = title || step.stage;
      break;
  }

  return {
    ...step,
    title,
    ...(tags.length ? { tags } : {}),
  };
}

function defaultStepsFor(data: ChatTurnData, req: ChatTurnRequest, date: string): StageStep[] {
  const base: StageStep[] = data.steps?.length
    ? data.steps
    : data.status === 'clarify'
      ? [
          { stage: 'understand', status: 'ok', elapsed_ms: 6, detail: '解析问题意图与槽位' },
          { stage: 'clarify', status: 'ok', elapsed_ms: 4, detail: '需确认查询口径' },
        ]
      : [
          { stage: 'understand', status: 'ok', elapsed_ms: 6, detail: '解析问题与上下文' },
          { stage: 'compile', status: 'ok', elapsed_ms: 5, detail: '匹配本地示例路径' },
          { stage: 'guard', status: 'skipped', elapsed_ms: 1, detail: '本地 CSV 演示模式' },
          { stage: 'query', status: 'ok', elapsed_ms: 12, detail: '读取课程 CSV 数据' },
          { stage: 'analyze', status: 'ok', elapsed_ms: 4, detail: '计算结果与图表规范' },
          { stage: 'verify', status: 'ok', elapsed_ms: 2, detail: '数值与单位校核通过' },
          { stage: 'present', status: 'ok', elapsed_ms: 2, detail: '组装回答与联动链接' },
        ];

  return base.map((step) => enrichStep(step, data, req, date));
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
  const date = contextObj.date && /^2026-09-0[1-7]$/.test(contextObj.date) ? contextObj.date : '2026-09-07';
  const generatedTurnId = createId('mock');

  let meta: ApiMeta;
  let data: ChatTurnData;

  const looksLikeYangpuClarify =
    !req.resume &&
    /杨浦.*负荷/.test(question) &&
    !/(\d{1,2})(?:点|:|：)|日均|slot/i.test(question);

  try {
    const env = await fixture<ChatTurnData>('POST', '/chat/turn', { date }, req);
    meta = env.meta;
    data = env.data;
  } catch (err) {
    const direct = !req.resume ? buildDirectChatFallback(req, date, generatedTurnId) : null;
    const openSql = !req.resume && !direct ? buildOpenSqlFallback(req, date, generatedTurnId) : null;
    if (direct) {
      meta = direct.meta;
      data = direct.data;
    } else if (openSql) {
      meta = openSql.meta;
      data = openSql.data;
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

  const turnId = data.turn_id || generatedTurnId;
  const steps = defaultStepsFor(data, req, date);
  const enriched: ChatTurnData = {
    ...data,
    session_id: data.session_id || req.session_id,
    turn_id: turnId,
    parent_turn_id: data.parent_turn_id ?? req.parent_turn_id ?? null,
    mode: data.mode ?? 'mock',
    status: data.status ?? 'answered',
    steps,
  };

  onEvent({
    type: 'start',
    request_id: meta.request_id,
    session_id: req.session_id,
    turn_id: turnId,
    parent_turn_id: req.parent_turn_id ?? null,
    mode: 'mock',
  });

  const emitSteps = steps.slice(0, 4);
  for (const step of emitSteps) {
    await delayWithSignal(stepDelayMs, signal);
    onEvent({
      type: 'step',
      stage: step.stage,
      status: 'running',
      title: step.title,
      detail: step.detail,
    });
    await delayWithSignal(stepDelayMs, signal);
    onEvent({
      type: 'step',
      ...step,
    });
  }

  for (const step of steps.slice(4)) {
    onEvent({
      type: 'step',
      ...step,
    });
  }

  if (enriched.status !== 'clarify' && (enriched.table || enriched.chart_spec || enriched.chart)) {
    onEvent({
      type: 'partial',
      table: enriched.table ?? null,
      chart_spec: enriched.chart_spec ?? null,
      answer: enriched.answer,
    });
  }

  await delayWithSignal(stepDelayMs, signal);

  onEvent({
    type: 'final',
    meta,
    data: enriched,
  });

  return enriched;
}
