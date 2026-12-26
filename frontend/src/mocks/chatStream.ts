import type { ApiMeta } from '@/api/client';
import {
  format,
  timeLabel,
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

function buildClarifyFallback(req: ChatTurnRequest, date: string, turnId: string): {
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
      { stage: 'understand', status: 'ok', elapsed_ms: 8, detail: '识别区域：杨浦区；指标“负荷”存在口径歧义' },
      { stage: 'clarify', status: 'ok', elapsed_ms: 4, detail: '等待用户确认统计口径' },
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
      tables: [isSlot18 ? 'dws_panel' : 'ads_grid_heatmap'],
      certified: true,
    },
    follow_up_questions: ['日充电量最高的五个区是哪些？', '全市一天的充电负荷如何变化？'],
    steps: [
      { stage: 'understand', status: 'ok', elapsed_ms: 5, detail: `已确认口径：${label}` },
      { stage: 'compile', status: 'ok', elapsed_ms: 4, detail: '生成区级聚合查询' },
      { stage: 'query', status: 'ok', elapsed_ms: 10, detail: '读取本地 CSV 样例' },
      { stage: 'analyze', status: 'ok', elapsed_ms: 3, detail: '汇总杨浦区负荷指标' },
      { stage: 'verify', status: 'ok', elapsed_ms: 2, detail: '口径与单位校验通过' },
      { stage: 'present', status: 'ok', elapsed_ms: 2, detail: '生成结论与地图定位' },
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

function defaultStepsFor(data: ChatTurnData): StageStep[] {
  if (data.steps?.length) return data.steps;
  if (data.status === 'clarify') {
    return [
      { stage: 'understand', status: 'ok', elapsed_ms: 6, detail: '解析问题意图与槽位' },
      { stage: 'clarify', status: 'ok', elapsed_ms: 4, detail: '需确认查询口径' },
    ];
  }
  return [
    { stage: 'understand', status: 'ok', elapsed_ms: 6, detail: '解析问题与上下文' },
    { stage: 'compile', status: 'ok', elapsed_ms: 5, detail: '匹配本地示例路径' },
    { stage: 'guard', status: 'skipped', elapsed_ms: 1, detail: '本地 CSV 演示模式' },
    { stage: 'query', status: 'ok', elapsed_ms: 12, detail: '读取课程 CSV 数据' },
    { stage: 'analyze', status: 'ok', elapsed_ms: 4, detail: '计算结果与图表规范' },
    { stage: 'verify', status: 'ok', elapsed_ms: 2, detail: '数值与单位校核通过' },
    { stage: 'present', status: 'ok', elapsed_ms: 2, detail: '组装回答与联动链接' },
  ];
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
    if (req.resume) {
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
  const steps = defaultStepsFor(data);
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
