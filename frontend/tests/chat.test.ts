// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { createApp, nextTick } from 'vue';
import { createMemoryHistory, createRouter } from 'vue-router';
import { existsSync, readFileSync } from 'node:fs';
import {
  deleteChatSession,
  getChatSession,
  listChatSessions,
  parseNdjsonStream,
  patchChatTurn,
  streamChatTurn,
} from '../src/api/chat';
import { streamMockChatTurn } from '../src/mocks/chatStream';
import type { ChatStreamEvent, ChatTurnData, ChartSpec, ResultTable } from '../src/api/models';
import { useDashboardStore } from '../src/stores/dashboard';
import { useChatThreadStore } from '../src/stores/chatThread';
import { getMarkCompatibility, resolveDefaultMark } from '../src/pages/chat/charting/compat';
import { applyViewTransform } from '../src/pages/chat/charting/transform';
import { buildEChartsOption } from '../src/pages/chat/charting/echartsOption';
import { buildCsvContent } from '../src/pages/chat/charting/export';
import { WARM_THEME_COLORS } from '../src/pages/chat/charting/theme';
import AgentPausePanel from '../src/pages/chat/components/AgentPausePanel.vue';
import StageProgress, { normalizeStageSteps } from '../src/pages/chat/components/StageProgress.vue';
import ChatPage from '../src/pages/chat/ChatPage.vue';
import { sampleAnswer } from '../src/mocks/questions';
import type { Day, Frame } from '../src/mocks/index';

function makeChunkedStream(chunks: string[], delayMs = 0): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder();
  return new ReadableStream<Uint8Array>({
    async start(controller) {
      for (const chunk of chunks) {
        if (delayMs > 0) {
          await new Promise((resolve) => setTimeout(resolve, delayMs));
        }
        controller.enqueue(encoder.encode(chunk));
      }
      controller.close();
    },
  });
}

function makeAnsweredTurn(id: string, overrides: Partial<ChatTurnData> = {}): ChatTurnData {
  return {
    turn_id: id,
    session_id: 'sess-1',
    status: 'answered',
    mode: 'strict',
    answer: `回答 ${id}`,
    link: { page: 'history', date: '2026-09-07', slot: 73, focus: '杨浦区', metric: 'charge_load_kw' },
    sources: [{ name: 'cpw_app.dws_panel', mode: 'real' }],
    trace: [],
    plan: [],
    chart_type: 'single',
    chart: { title: '测试指标', unit: 'kW', rows: [{ label: '杨浦区', value: 120.5 }] },
    ...overrides,
  };
}

function stubCanvasForChatPage() {
  vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(1020);
  vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(500);
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockImplementation(function (
    this: HTMLCanvasElement,
  ) {
    const gradient = { addColorStop: () => {} };
    return new Proxy(
      {
        canvas: this,
        createLinearGradient: () => gradient,
        createRadialGradient: () => gradient,
        measureText: (v: string) => ({ width: String(v).length * 9 }),
      },
      { get: (target, key) => (target as Record<string | symbol, unknown>)[key] ?? (() => {}) },
    ) as unknown as RenderingContext;
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  localStorage.clear();
});

describe('api/chat.ts NDJSON streaming parser & client', () => {
  it('discards late progress after a terminal result', async () => {
    const events: ChatStreamEvent[] = [];
    const body = makeChunkedStream([
      JSON.stringify({type: 'final', data: makeAnsweredTurn('accepted')}) + '\n',
      JSON.stringify({type: 'step', status: 'running', stage: 'query'}) + '\n',
    ]);
    const result = await parseNdjsonStream(body, ev => events.push(ev));
    expect(result.turn_id).toBe('accepted');
    expect(events.map(e => e.type)).toEqual(['final']);
  });

  it('simulates parallel UI events, streaming answer_delta, unavailable prediction and a comparison-only follow-up', async () => {
    const events: ChatStreamEvent[] = [];
    const options = {stepDelayMs: 0, onEvent: (e: ChatStreamEvent) => events.push(e)};
    const first = await streamMockChatTurn({session_id:'demo',message:'看长海路街道 9 月 7 日全天负荷'}, options);
    expect(first.table?.row_count).toBe(96);
    expect(events.some(e => e.type === 'answer_delta')).toBe(true);
    events.length = 0;
    const second = await streamMockChatTurn({session_id:'demo',
      message:'这里最新的负荷比前五天同期怎样？下个时段有风险吗？模拟预测超时'}, options);
    expect(second.outputs?.map(o => o.status)).toEqual(['ok','unavailable']);
    expect(events.filter(e=>e.type === 'partial')).toHaveLength(2);
    expect(events.slice(2,4).every(e=> e.type === 'step' && e.status === 'running')).toBe(true);
    expect(events.some(e=> e.type === 'answer_delta')).toBe(true);
    expect(events.filter(e=>e.type === 'final')).toHaveLength(1);
    const third = await streamMockChatTurn({session_id:'demo', message:'只比较六天都有记录的网格呢？'}, options);
    expect(third.outputs?.map(o=>o.output_id)).toEqual(['comparison']);
    expect(third.outputs?.[0].limitations?.[0]).toContain('未调用后端');
  });

  it('parses split JSON lines across chunks and handles heartbeats without resetting terminal state', async () => {
    const finalData = makeAnsweredTurn('turn-1', { answer: '全市 18:00 充电负荷为 174,246 kW。' });
    const line1 = JSON.stringify({
      type: 'start',
      request_id: 'req-1',
      session_id: 'sess-1',
      turn_id: 'turn-1',
      mode: 'strict',
    });
    const line2 = JSON.stringify({ type: 'step', stage: 'understand', status: 'ok', elapsed_ms: 12 });
    const line3 = JSON.stringify({ type: 'heartbeat', t: 1700000000 });
    const line4 = JSON.stringify({
      type: 'final',
      meta: {
        request_id: 'req-1',
        status: 'ok',
        mode: 'real',
        source: 'mysql',
        data_time: '2026-09-07T18:00:00+08:00',
        generated_at: '2026-09-07T18:01:00+08:00',
        stale: false,
        placeholder: false,
      },
      data: finalData,
    });

    // Split right in the middle of JSON payloads and multi-byte Chinese characters
    const combined = `${line1}\r\n\n${line2}\n${line3}\n${line4}\n`;
    const chunks = [
      combined.slice(0, 25),
      combined.slice(25, 90),
      combined.slice(90, 165),
      combined.slice(165, 240),
      combined.slice(240),
    ];

    const seen: ChatStreamEvent[] = [];
    const result = await parseNdjsonStream(makeChunkedStream(chunks), (ev) => seen.push(ev));

    expect(result.turn_id).toBe('turn-1');
    expect(result.answer).toContain('174,246');
    expect(seen.map((e) => e.type)).toEqual(['start', 'step', 'heartbeat', 'final']);
  });

  it('keeps stream alive past watchdogMs when heartbeats arrive within interval', async () => {
    const finalData = makeAnsweredTurn('turn-hb');
    const chunks = [
      JSON.stringify({ type: 'start', request_id: 'r', session_id: 's', turn_id: 'turn-hb', mode: 'strict' }) + '\n',
      JSON.stringify({ type: 'heartbeat', t: 1 }) + '\n',
      JSON.stringify({ type: 'heartbeat', t: 2 }) + '\n',
      JSON.stringify({ type: 'heartbeat', t: 3 }) + '\n',
      JSON.stringify({
        type: 'final',
        meta: {
          request_id: 'r',
          status: 'ok',
          mode: 'real',
          source: 'mysql',
          data_time: null,
          generated_at: '2026-09-07T18:01:00+08:00',
          stale: false,
          placeholder: false,
        },
        data: finalData,
      }) + '\n',
    ];

    const events: ChatStreamEvent[] = [];
    // Total duration ~125ms > watchdogMs 60ms, saved by heartbeats every 25ms
    const result = await parseNdjsonStream(makeChunkedStream(chunks, 25), (ev) => events.push(ev), {
      watchdogMs: 60,
      totalTimeoutMs: 1000,
    });

    expect(result.turn_id).toBe('turn-hb');
    expect(events.filter((e) => e.type === 'heartbeat')).toHaveLength(3);
  });

  it('rejects premature EOF without a terminal event', async () => {
    const chunks = [
      JSON.stringify({ type: 'start', request_id: 'r', session_id: 's', turn_id: 't1', mode: 'strict' }) + '\n',
      JSON.stringify({ type: 'heartbeat', t: 1 }) + '\n',
    ];

    await expect(parseNdjsonStream(makeChunkedStream(chunks))).rejects.toThrow(
      '流式响应提前结束，未收到完整结果',
    );
  });

  it('enforces a single terminal event per stream', async () => {
    const finalPayload = {
      type: 'final',
      meta: {
        request_id: 'r',
        status: 'ok',
        mode: 'real',
        source: 'mysql',
        data_time: null,
        generated_at: '2026-09-07T18:01:00+08:00',
        stale: false,
        placeholder: false,
      },
      data: makeAnsweredTurn('t1'),
    };
    const errorPayload = {
      type: 'error',
      error: { code: 'INTERNAL_ERROR', message: 'boom', retryable: false },
    };

    await expect(
      parseNdjsonStream(
        makeChunkedStream([JSON.stringify(finalPayload) + '\n', JSON.stringify(finalPayload) + '\n']),
      ),
    ).rejects.toThrow('流式响应包含多个终止事件');

    await expect(
      parseNdjsonStream(
        makeChunkedStream([JSON.stringify(finalPayload) + '\n', JSON.stringify(errorPayload) + '\n']),
      ),
    ).rejects.toThrow('流式响应包含多个终止事件');
  });

  it('rejects with formatted error message on terminal error event', async () => {
    const errChunk =
      JSON.stringify({
        type: 'error',
        error: { code: 'QUERY_TIMEOUT', message: '查询超过 60 秒超时', retryable: true },
      }) + '\n';

    await expect(parseNdjsonStream(makeChunkedStream([errChunk]))).rejects.toThrow(
      '[QUERY_TIMEOUT] 查询超过 60 秒超时',
    );
  });

  it('never silently falls back to mock when HTTP fails and mockEnabled is false', async () => {
    setActivePinia(createPinia());
    const dashboard = useDashboardStore();
    dashboard.mockEnabled = false;

    const fetcher = vi.fn(
      async () =>
        new Response(JSON.stringify({ error: { code: 'UNAVAILABLE', message: '后端服务不可用' } }), {
          status: 503,
          headers: { 'Content-Type': 'application/json' },
        }),
    );
    vi.stubGlobal('fetch', fetcher);

    await expect(
      streamChatTurn({ session_id: 's1', message: '全市一天的充电负荷如何变化？' }),
    ).rejects.toThrow('后端服务不可用');
    expect(fetcher).toHaveBeenCalledOnce();
    expect(String(fetcher.mock.calls[0][0])).toContain('/api/v1/chat/turn');
  });

  it('handles non-streaming application/json responses as a final event', async () => {
    setActivePinia(createPinia());
    useDashboardStore().mockEnabled = false;

    const data = makeAnsweredTurn('json-turn', { session_id: 's1' });
    vi.stubGlobal(
      'fetch',
      vi.fn(
        async () =>
          new Response(
            JSON.stringify({
              meta: {
                request_id: 'req-json',
                status: 'ok',
                mode: 'real',
                source: 'mysql',
                data_time: null,
                generated_at: '2026-09-07T18:01:00+08:00',
                stale: false,
                placeholder: false,
              },
              data,
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
      ),
    );

    const events: ChatStreamEvent[] = [];
    const res = await streamChatTurn(
      { session_id: 's1', message: '上海市有多少根充电桩？' },
      { onEvent: (ev) => events.push(ev) },
    );

    expect(res.turn_id).toBe('json-turn');
    expect(events).toHaveLength(1);
    expect(events[0].type).toBe('final');
  });
});

describe('Charting engine (compat, transform, echartsOption, export)', () => {
  const ratioTable: ResultTable = {
    columns: [
      { key: 'district', label: '行政区', role: 'dimension' },
      { key: 'load_ratio', label: '负载率', unit: 'ratio', role: 'measure' },
    ],
    rows: [
      { district: '浦东新区', load_ratio: 0.1234567 },
      { district: '杨浦区', load_ratio: 0.0876543 },
      { district: '徐汇区', load_ratio: 0.0654321 },
      { district: '静安区', load_ratio: 0.054321 },
    ],
    row_count: 4,
  };

  const ratioSpec: ChartSpec = {
    mark: 'bar_horizontal',
    encoding: { x: 'district', y: 'load_ratio' },
    unit: 'ratio',
    title: '各区负载率对比',
  };

  it('blocks pie chart and TopN "其他" aggregation for non-additive ratio metrics', () => {
    const compat = getMarkCompatibility(ratioTable, ratioSpec);
    const pie = compat.find((c) => c.mark === 'pie')!;
    expect(pie.enabled).toBe(false);
    expect(pie.reason).toContain('非可加');

    const transformed = applyViewTransform(ratioTable, ratioSpec, { topN: 2, sort: 'desc' });
    expect(transformed.additive).toBe(false);
    expect(transformed.isRatio).toBe(true);
    expect(transformed.truncatedToOther).toBe(false);
    expect(transformed.categories).toEqual(['浦东新区', '杨浦区']);
    expect(transformed.rows.some((r) => r.district === '其他')).toBe(false);
  });

  it('enables pie and aggregates tail into "其他" for additive metrics', () => {
    const additiveTable: ResultTable = {
      columns: [
        { key: 'district', label: '行政区', role: 'dimension' },
        { key: 'energy_kwh', label: '日充电量', unit: 'kWh', role: 'measure' },
      ],
      rows: [
        { district: '浦东新区', energy_kwh: 1000 },
        { district: '嘉定区', energy_kwh: 800 },
        { district: '闵行区', energy_kwh: 600 },
        { district: '杨浦区', energy_kwh: 400 },
      ],
      row_count: 4,
    };
    const additiveSpec: ChartSpec = {
      mark: 'bar_horizontal',
      encoding: { x: 'district', y: 'energy_kwh' },
      unit: 'kWh',
      title: '行政区日充电量',
    };

    const compat = getMarkCompatibility(additiveTable, additiveSpec);
    expect(compat.find((c) => c.mark === 'pie')?.enabled).toBe(true);

    const transformed = applyViewTransform(additiveTable, additiveSpec, { topN: 2, sort: 'desc' });
    expect(transformed.additive).toBe(true);
    expect(transformed.truncatedToOther).toBe(true);
    expect(transformed.categories).toEqual(['浦东新区', '嘉定区', '其他']);
    expect(transformed.series[0].values).toEqual([1000, 800, 1000]);
  });

  it('multiplies ratio values by 100 in ECharts options while preserving raw unrounded precision in CSV export', () => {
    const option = buildEChartsOption({ table: ratioTable, spec: ratioSpec });
    const series = option.series as Array<{ data: Array<{ value: number | null }> }>;
    expect(series[0].data[0].value).toBeCloseTo(12.34567, 5);
    expect(series[0].data[1].value).toBeCloseTo(8.76543, 5);

    const tooltip = option.tooltip as { valueFormatter?: (v: unknown) => string };
    expect(tooltip.valueFormatter?.(12.34567)).toBe('12.35%');

    const csv = buildCsvContent(ratioTable);
    expect(csv.startsWith('\uFEFF')).toBe(true);
    expect(csv).toContain('0.1234567');
    expect(csv).toContain('0.0876543');
  });

  it('plots the verified baseline only for the matching date and power axes', () => {
    const table: ResultTable = {
      columns: [
        { key: 'date', label: '日期', role: 'time' },
        { key: 'charge_load_kw', label: '负荷', role: 'measure', unit: 'kW' },
      ],
      rows: [105, 95, 132].map((value, i) => ({date: '2026-09-0' + (5 + i), charge_load_kw: value})),
      row_count: 3,
    };
    const spec: ChartSpec = {
      mark: 'line', encoding: {x: 'date', y: 'charge_load_kw'}, unit: 'kW',
      highlights: [{field: 'charge_load_kw', from: 100, to: 100, label: '前 2 天同期均值'}],
    };
    const option = buildEChartsOption({ table, spec });
    expect(option.series).toMatchObject([{ markLine: {data: [{yAxis: 100}]}}]);
    expect(option.yAxis).toMatchObject({scale: true});
    const bar = buildEChartsOption({ table, spec, view: { mark: 'bar' } });
    expect(bar.yAxis).toMatchObject({scale: false});
    expect(JSON.stringify(bar.series)).not.toContain('markLine');
  });

  it('labels multi-day slot rankings with date and time instead of an ambiguous time only', () => {
    const table: ResultTable = {
      columns: [
        { key: 'date', label: '日期', role: 'time' },
        { key: 'slot', label: '时段', role: 'time' },
        { key: 'veh_count', label: '车流量', unit: '辆', role: 'measure' },
      ],
      rows: [
        { date: '2026-09-01', slot: 72, veh_count: 419000 },
        { date: '2026-09-02', slot: 72, veh_count: 410000 },
      ],
      row_count: 2,
    };
    const spec: ChartSpec = {
      mark: 'bar_horizontal',
      encoding: { x: 'slot', y: 'veh_count' },
      unit: '辆',
    };
    const transformed = applyViewTransform(table, spec);
    expect(transformed.categories).toEqual(['2026-09-01 17:45', '2026-09-02 17:45']);
    const option = buildEChartsOption({ table, spec, date: '2026-09-01' });
    expect(JSON.stringify(option)).toContain('2026-09-01 17:45');
    expect(JSON.stringify(option)).toContain('2026-09-02 17:45');
  });

  it('renders a single top-1 slot ranking as KPI and keeps slot rankings as horizontal bars', () => {
    const singleTable: ResultTable = {
      columns: [
        { key: 'slot', label: '时段', role: 'time' },
        { key: 'veh_count', label: '车流量', unit: '辆', role: 'measure' },
      ],
      rows: [{ slot: 72, veh_count: 412834 }],
      row_count: 1,
    };
    const singleSpec: ChartSpec = {
      mark: 'kpi',
      encoding: { x: 'slot', y: 'veh_count' },
      unit: '辆',
    };
    const singleCompat = getMarkCompatibility(singleTable, singleSpec);
    expect(singleCompat.find((c) => c.mark === 'kpi')?.enabled).toBe(true);
    expect(singleCompat.find((c) => c.mark === 'area')?.enabled).toBe(false);
    expect(resolveDefaultMark(singleTable, singleSpec)).toBe('kpi');

    const option = buildEChartsOption({ table: singleTable, spec: singleSpec, date: '2026-09-07' });
    expect(option.series).toBeUndefined();

    const rankingTable: ResultTable = {
      columns: [
        { key: 'slot', label: '时段', role: 'time' },
        { key: 'energy_kwh', label: '日充电量', unit: 'kWh', role: 'measure' },
      ],
      rows: [
        { slot: 79, energy_kwh: 1546.78 },
        { slot: 72, energy_kwh: 986.25 },
        { slot: 71, energy_kwh: 969 },
      ],
      row_count: 3,
    };
    const rankingSpec: ChartSpec = {
      mark: 'bar_horizontal',
      encoding: { x: 'slot', y: 'energy_kwh' },
      unit: 'kWh',
    };
    const rankingCompat = getMarkCompatibility(rankingTable, rankingSpec);
    expect(rankingCompat.find((c) => c.mark === 'bar_horizontal')?.enabled).toBe(true);
    expect(rankingCompat.find((c) => c.mark === 'area')?.enabled).toBe(false);
    expect(resolveDefaultMark(rankingTable, rankingSpec)).toBe('bar_horizontal');
    const rankOption = buildEChartsOption({ table: rankingTable, spec: rankingSpec, date: '2026-09-07' });
    const rankSeries = (rankOption.series as Array<{ markArea?: unknown }>)[0];
    expect(rankSeries.markArea).toBeUndefined();
  });

  it('sets connectNulls: false and renders red markArea on 2026-09-07 slots 69..80', () => {
    const rows = Array.from({ length: 96 }, (_, idx) => {
      const slot = idx + 1;
      const inGap = slot >= 70 && slot <= 72;
      return {
        slot,
        actual_kw: inGap ? null : 100_000 + slot * 100,
        baseline_kw: 150_000 + slot * 80,
      };
    });
    const tsTable: ResultTable = {
      columns: [
        { key: 'slot', label: '时段', role: 'time' },
        { key: 'actual_kw', label: '实际负荷', unit: 'kW', role: 'measure' },
        { key: 'baseline_kw', label: '基线负荷', unit: 'kW', role: 'measure' },
      ],
      rows,
      row_count: 96,
    };
    const tsSpec: ChartSpec = {
      mark: 'line',
      encoding: { x: 'slot', y: null, color: null },
      unit: 'kW',
      title: '2026-09-07 充电负荷异常对比',
    };

    const option = buildEChartsOption({ table: tsTable, spec: tsSpec, date: '2026-09-07' });
    const series = option.series as Array<{
      connectNulls?: boolean;
      data: Array<{ value: number | null }>;
      markArea?: {
        itemStyle?: { color?: string };
        data?: Array<[{ name?: string; xAxis?: string }, { xAxis?: string }]>;
      };
    }>;

    expect(series).toHaveLength(2);
    expect(series[0].connectNulls).toBe(false);
    expect(series[1].connectNulls).toBe(false);
    expect(series[0].data[70].value).toBeNull();

    const markArea = series[0].markArea;
    expect(markArea).toBeDefined();
    expect(markArea?.itemStyle?.color).toBe(WARM_THEME_COLORS.faultArea);
    expect(markArea?.data?.[0]?.[0]?.xAxis).toBe('17:00');
    expect(markArea?.data?.[0]?.[1]?.xAxis).toBe('19:45');

    // Respects view.fault === false
    const optionHiddenFault = buildEChartsOption({
      table: tsTable,
      spec: tsSpec,
      date: '2026-09-07',
      view: { fault: false },
    });
    const hiddenSeries = optionHiddenFault.series as Array<{ markArea?: unknown }>;
    expect(hiddenSeries[0].markArea).toBeUndefined();
  });
});

describe('useChatThreadStore branching, clarify & persistence', () => {
  it('does not allow a cancelled late response to replace the new request', async () => {
    setActivePinia(createPinia());
    useDashboardStore().mockEnabled = false;
    const store = useChatThreadStore();
    let release!: () => void;
    vi.stubGlobal('fetch', vi.fn(async (_url, init) => {
      const q = JSON.parse(init.body).message;
      if (q === '慢请求') await new Promise<void>(resolve => { release = resolve; });
      return Response.json({data: makeAnsweredTurn(q, {session_id:store.session, mode:'auto'})});
    }));
    const slow = store.ask('慢请求');
    await vi.waitFor(() => expect(release).toBeTypeOf('function'));
    store.abortPending();
    expect(store.stopped).toBe(true);
    await store.ask('新请求');
    release();
    expect(await slow).toBeNull();
    expect(store.order).toEqual(['新请求']);
    expect(store.activeId).toBe('新请求');
    expect(store.pending).toBeNull();
    expect(store.error).toBe('');
  });

  it('sends clean session_id requests without parent_turn_id/parent_output_id/mode even after focusing an older turn', async () => {
    setActivePinia(createPinia());
    useDashboardStore().mockEnabled = false;
    const store = useChatThreadStore();
    const bodies: Record<string, unknown>[] = [];
    vi.stubGlobal('fetch', vi.fn(async (_url, init) => {
      if (init.method !== 'POST') return Response.json({});
      const body = JSON.parse(init.body);
      bodies.push(body);
      const n = bodies.length;
      const answer = makeAnsweredTurn('turn-' + n, {
        session_id: body.session_id,
        answer: `第 ${n} 轮回答`,
        link: { page: 'history', date: n === 1 ? '2026-09-05' : '2026-09-07', slot: 0, focus: '浦东新区' },
      });
      if (n === 1) {
        answer.outputs = ['comparison', 'risk'].map((output_id) => ({
          output_id,
          title: output_id === 'comparison' ? '同期对比' : '预测风险',
          status: 'ok',
          answer: '已确认',
          query_method: 'analysis',
          sources: [],
          trace: [],
          link: null,
        }));
      }
      return Response.json({ data: answer });
    }));

    const sessionId = store.session;
    await store.ask('浦东新区充电量前五街道');
    await store.ask('杨浦区呢');
    expect(store.sessionTurns.map((t) => t.id)).toEqual(['turn-1', 'turn-2']);

    // Clicking an older turn ONLY focuses it in the right workbench and NEVER changes next request payload
    store.focusTurn('turn-1');
    store.selectOutput('turn-1', 'risk');
    expect(store.activeId).toBe('turn-1');
    expect(store.nodes['turn-1'].view?.selectedOutputId).toBe('risk');

    await store.ask('闵行区呢');
    expect(store.sessionTurns.map((t) => t.id)).toEqual(['turn-1', 'turn-2', 'turn-3']);
    expect(bodies).toHaveLength(3);
    for (const body of bodies) {
      expect(body.session_id).toBe(sessionId);
      expect(body).not.toHaveProperty('parent_turn_id');
      expect(body).not.toHaveProperty('parent_output_id');
      expect(body).not.toHaveProperty('mode');
    }
    expect(bodies[1].context).toEqual({});
    expect(bodies[2].context).toEqual({});
  });

  it('handles parallel steps, ignores unverified drafts, retries, and isolated per-output views', async () => {
    setActivePinia(createPinia());
    useDashboardStore().mockEnabled = false;
    const store = useChatThreadStore();
    const outputs = ['comparison','risk'].map(output_id => ({
      output_id, title:output_id, status:'ok', answer:output_id, query_method:'analysis',
      link:{page:'history', street:'长海路街道'}, sources:[], trace:[]
    }));
    const line = (ev:unknown) => JSON.stringify(ev) + '\n';
    const chunks = ['B','C','B'].map((task_id,i) => line({type:'step',task_id,stage:'query',attempt:i===2?2:1,status:'running'}));
    const first =
      line({type:'start',request_id:'r',session_id:store.session,turn_id:'multi'}) +
      chunks.join('') +
      line({type:'partial',output:outputs[1]}) +
      line({type:'partial',output:outputs[0]}) +
      line({type:'answer_delta', delta:'长海路街道实测负荷'}) +
      line({type:'answer_delta', delta:'较前五天同期下降 4.2%'});
    const replaced = line({type:'answer_replace', answer:'长海路街道 19:30 实测负荷较前五天同期下降 4.18%，下一时段未预测到过载。'});
    const final = line({type:'final',meta:{request_id:'r',mode:'mock'},data:{...makeAnsweredTurn('multi', {
      session_id:store.session,
      answer: '长海路街道 19:30 实测负荷较前五天同期下降 4.18%，下一时段未预测到过载。',
    }), outputs, primary_output_id:'comparison'}});
    let sendReplace!: () => void;
    let finish!: () => void;
    const requests: Record<string,unknown>[] = [];
    vi.stubGlobal('fetch', vi.fn(async (_url,init) => {
      if (init.method !== 'POST') return Response.json({});
      requests.push(JSON.parse(init.body));
      if (requests.length === 1) return new Response(new ReadableStream({
        start(controller){
          controller.enqueue(new TextEncoder().encode(first));
          sendReplace = () => controller.enqueue(new TextEncoder().encode(replaced));
          finish = () => { controller.enqueue(new TextEncoder().encode(final)); controller.close(); };
        },
      }),{headers:{'Content-Type':'application/x-ndjson'}});
      if (requests.length === 2) throw new Error('网络中断');
      return Response.json({data:makeAnsweredTurn('next', {session_id:store.session})});
    }));

    const ask = store.ask('同期与预测');
    await vi.waitFor(() => expect(store.pending?.outputs.length).toBe(2));
    expect(store.pending).not.toHaveProperty('answerDraft');
    expect(store.pending?.steps.map(s=>s.task_id)).toEqual(['B','C','B']);

    sendReplace();
    await nextTick();
    expect(store.pending?.outputs.map(o => o.answer)).toEqual(['risk', 'comparison']);
    finish();
    await ask;
    store.updateTurnView('multi',{mark:'line'});
    store.selectOutput('multi','risk');
    store.updateTurnView('multi',{mark:'table'});
    store.syncModeStorage();
    expect(store.nodes.multi.view?.outputs?.comparison.mark).toBe('line');
    expect(store.nodes.multi.view?.selectedOutputId).toBe('risk');
    await store.ask('那下一段呢');
    await store.retryFailed();
    expect(requests[1]).not.toHaveProperty('parent_turn_id');
    expect(requests[1]).not.toHaveProperty('parent_output_id');
    expect(requests[1]).not.toHaveProperty('mode');
    expect(requests[1].context).not.toHaveProperty('street');
    expect(requests[2]).toEqual(requests[1]);
  });

  it('keeps chronological session turns and refuses node insertion on clarify', async () => {
    setActivePinia(createPinia());
    const dashboard = useDashboardStore();
    dashboard.mockEnabled = false;

    let callIdx = 0;
    const responses: ChatTurnData[] = [
      makeAnsweredTurn('t1', {
        answer: 't1 回答',
        link: { page: 'history', date: '2026-09-07', slot: 73, focus: '杨浦区', street: '长海路街道' },
      }),
      makeAnsweredTurn('t2', { answer: 't2 回答' }),
      makeAnsweredTurn('t3', { answer: 't3 回答' }),
      {
        turn_id: 't-clarify',
        session_id: 'sess-1',
        status: 'clarify',
        answer: '请确认负荷口径',
        link: null,
        sources: [],
        trace: [],
        clarify: {
          question: '您想查看杨浦区的哪种负荷？',
          reason: '口径歧义',
          slot: 'metric',
          options: [
            { id: 'daily_avg', label: '日均功率' },
            { id: 'slot_18', label: '某时段负荷' },
          ],
          allow_free_text: true,
        },
      },
    ];

    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        const data = {...responses[callIdx++], session_id:store.session};
        return new Response(
          JSON.stringify({
            meta: {
              request_id: `req-${callIdx}`,
              status: 'ok',
              mode: 'real',
              source: 'mysql',
              data_time: null,
              generated_at: '2026-09-07T18:01:00+08:00',
              stale: false,
              placeholder: false,
            },
            data,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }),
    );

    const store = useChatThreadStore();
    await store.ask('问题1');
    expect(store.activeId).toBe('t1');

    await store.ask('问题2');
    expect(store.activeId).toBe('t2');

    // Focusing t1 only changes activeId; next question still appends chronologically to the session
    store.focusTurn('t1');
    expect(store.activeId).toBe('t1');

    await store.ask('问题3');
    expect(store.activeId).toBe('t3');
    expect(store.sessionTurns.map((n) => n.id)).toEqual(['t1', 't2', 't3']);

    // Clarify does not insert a TurnNode and blocks ask() while paused
    await store.ask('杨浦区的负荷是多少？');
    expect(store.pause?.turnId).toBe('t-clarify');
    expect(store.nodes['t-clarify']).toBeUndefined();
    expect(Object.keys(store.nodes)).toHaveLength(3);

    const blocked = await store.ask('暂停期间不应发送');
    expect(blocked).toBeNull();
  });

  it('retains latest 30 turns + favorites on persistence, and migrates legacy keys', () => {
    // 1. Seed legacy storage before initializing Pinia/store
    localStorage.setItem(
      'evcharging.chat.api',
      JSON.stringify({
        session: 'legacy-sess',
        active: 'leg-1',
        date: '2026-09-06',
        turns: [
          {
            id: 'leg-1',
            session: 'legacy-sess',
            question: '历史迁移问题',
            result: makeAnsweredTurn('leg-1'),
            date: '2026-09-06',
            favorite: false,
            time: '10:00',
          },
        ],
      }),
    );

    setActivePinia(createPinia());
    const dashboard = useDashboardStore();
    dashboard.mockEnabled = false;

    const store = useChatThreadStore();
    store.syncModeStorage();

    expect(store.nodes['leg-1']?.question).toBe('历史迁移问题');
    expect(localStorage.getItem('evcharging.chatThread.v2.api')).not.toBeNull();

    // 2. Partitioning: demo storage is separate from api storage
    dashboard.mockEnabled = true;
    store.syncModeStorage();
    expect(store.nodes['leg-1']).toBeUndefined();

    // 3. Create 35 nodes in demo storage: n2 is favorite, n6..n35 are latest 30
    store.nodes = {};
    store.order = [];
    for (let i = 1; i <= 35; i++) {
      const id = `n${i}`;
      store.nodes[id] = {
        id,
        session: store.session,
        question: i === 2 ? '收藏节点' : `问题 ${i}`,
        result: makeAnsweredTurn(id),
        date: '2026-09-07',
        favorite: i === 2,
        time: '09:05',
      };
      store.order.push(id);
    }

    store.activeId = 'n35';
    store.persist();

    // n6..n35 are latest 30; n2 is favorite; n1 and n3..n5 are evicted
    expect(store.nodes['n1']).toBeUndefined();
    expect(store.nodes['n2']).toBeDefined();
    expect(store.nodes['n3']).toBeUndefined();
    expect(store.nodes['n5']).toBeUndefined();
    expect(store.nodes['n6']).toBeDefined();
    expect(store.nodes['n35']).toBeDefined();

    // Reload from demo storage and ensure api storage remained isolated
    const persistedDemo = JSON.parse(localStorage.getItem('evcharging.chatThread.v2.demo')!);
    expect(persistedDemo.nodes['n2']).toBeDefined();
    expect(persistedDemo.nodes['n3']).toBeUndefined();

    dashboard.mockEnabled = false;
    store.syncModeStorage();
    expect(store.nodes['leg-1']).toBeDefined();
    expect(store.nodes['n35']).toBeUndefined();
  });

  it('tracks isVisualTurn, activeVisualTurn fallback, StageStep title/tags, and most-recently-active session ordering', async () => {
    setActivePinia(createPinia());
    const dashboard = useDashboardStore();
    dashboard.mockEnabled = false;

    const visualSteps = [
      {
        stage: 'understand',
        status: 'ok' as const,
        elapsed_ms: 42,
        title: '意图识别与规划',
        tags: ['排名分析', '独立新问', '2026-09-07', '浦东新区'],
      },
      {
        stage: 'compile',
        status: 'ok' as const,
        elapsed_ms: 8,
        title: '路由与数据源',
        tags: ['受控语义层', '⊞ ads_street_supply'],
      },
    ];

    const streamPayloads = [
      // Turn 1: visual ranking turn via NDJSON stream
      [
        JSON.stringify({
          type: 'start',
          request_id: 'r1',
          session_id: 's1',
          turn_id: 'vis-1',
          mode: 'strict',
        }),
        JSON.stringify({ type: 'step', stage: 'understand', status: 'running', title: '意图识别与规划' }),
        JSON.stringify({ type: 'step', ...visualSteps[0] }),
        JSON.stringify({ type: 'step', ...visualSteps[1] }),
        JSON.stringify({
          type: 'final',
          meta: {
            request_id: 'r1',
            status: 'ok',
            mode: 'real',
            source: 'mysql',
            data_time: null,
            generated_at: '2026-09-07T18:01:00+08:00',
            stale: false,
            placeholder: false,
          },
          data: makeAnsweredTurn('vis-1', {
            answer: '康桥镇以 78,412 kWh 位居浦东新区第一。',
            table: {
              columns: [
                { key: 'street', label: '街道', role: 'dimension' },
                { key: 'energy_kwh', label: '日充电量', unit: 'kWh', role: 'measure' },
              ],
              rows: [{ street: '康桥镇', energy_kwh: 78412 }],
              row_count: 1,
            },
            chart_spec: {
              mark: 'bar_horizontal',
              encoding: { x: 'street', y: 'energy_kwh' },
              unit: 'kWh',
              title: '浦东新区街道充电量 Top 5',
            },
            steps: visualSteps,
          }),
        }),
      ].join('\n') + '\n',
      // Turn 2: direct-chat text-only turn
      [
        JSON.stringify({
          type: 'start',
          request_id: 'r2',
          session_id: 's1',
          turn_id: 'chat-2',
          mode: 'strict',
        }),
        JSON.stringify({
          type: 'final',
          meta: {
            request_id: 'r2',
            status: 'ok',
            mode: 'real',
            source: 'direct',
            data_time: null,
            generated_at: '2026-09-07T18:02:00+08:00',
            stale: false,
            placeholder: false,
          },
          data: {
            turn_id: 'chat-2',
            session_id: 's1',
            intent: 'chat',
            status: 'answered',
            mode: 'strict',
            answer: '你好！我是沪电助手。',
            link: null,
            sources: [],
            trace: [],
            chart_type: 'none',
            chart: null,
            table: null,
            chart_spec: null,
            steps: [
              {
                stage: 'understand',
                status: 'ok',
                elapsed_ms: 5,
                title: '意图识别与规划',
                tags: ['闲聊直答', '0 查库'],
              },
            ],
          },
        }),
      ].join('\n') + '\n',
      // Turn 3 (in new session)
      JSON.stringify({
        type: 'final',
        meta: {
          request_id: 'r3',
          status: 'ok',
          mode: 'real',
          source: 'mysql',
          data_time: null,
          generated_at: '2026-09-07T18:03:00+08:00',
          stale: false,
          placeholder: false,
        },
        data: makeAnsweredTurn('sess2-1', { answer: '会话二结果' }),
      }) + '\n',
      // Turn 4 (appended back to session 1 -> session 1 should float back to top)
      JSON.stringify({
        type: 'final',
        meta: {
          request_id: 'r4',
          status: 'ok',
          mode: 'real',
          source: 'mysql',
          data_time: null,
          generated_at: '2026-09-07T18:04:00+08:00',
          stale: false,
          placeholder: false,
        },
        data: makeAnsweredTurn('vis-3', { answer: '回到会话一的新问题' }),
      }) + '\n',
    ];

    let callIdx = 0;
    const deletedUrls: string[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        const u = String(url);
        if (u.includes('/chat/sessions/') && init?.method === 'DELETE') {
          deletedUrls.push(u);
          return new Response(JSON.stringify({ data: { deleted: true } }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (u.includes('/chat/sessions/')) return Response.json({data:{session:null}});
        const session_id = JSON.parse(String(init?.body)).session_id;
        const events = streamPayloads[callIdx++].trim().split('\n').map(s => JSON.parse(s));
        const final = events.at(-1);
        final.data.session_id = session_id;
        if (events[0].type === 'start') events[0].session_id = session_id;
        else events.unshift({type:'start',session_id,request_id:final.meta.request_id,turn_id:final.data.turn_id});
        return new Response(makeChunkedStream(events.map(ev => JSON.stringify(ev) + '\n')), {
          status: 200,
          headers: { 'Content-Type': 'application/x-ndjson' },
        });
      }),
    );

    const store = useChatThreadStore();
    const sess1Id = store.session;

    await store.ask('浦东新区充电量前 5 街道？');
    expect(store.activeTurn?.id).toBe('vis-1');
    expect(store.isVisualTurn(store.activeTurn)).toBe(true);
    expect(store.activeVisualTurn?.id).toBe('vis-1');
    expect(store.isFallbackVisual).toBe(false);
    expect(store.nodes['vis-1'].result.steps?.[0]?.title).toBe('意图识别与规划');
    expect(store.nodes['vis-1'].result.steps?.[1]?.tags).toContain('⊞ ads_street_supply');

    await store.ask('你是谁');
    expect(store.activeTurn?.id).toBe('chat-2');
    expect(store.isVisualTurn(store.activeTurn)).toBe(false);
    expect(store.activeVisualTurn?.id).toBe('vis-1');
    expect(store.isFallbackVisual).toBe(true);

    // Start new session 2
    store.startOver();
    const sess2Id = store.session;
    await store.ask('新会话问题');
    expect(store.sessions.map((s) => s.id)).toEqual([sess2Id, sess1Id]);

    // Switch back to session 1 and append a turn -> session 1 floats to top
    await store.switchSession(sess1Id);
    await store.ask('回到会话一继续问');
    expect(store.sessions.map((s) => s.id)).toEqual([sess1Id, sess2Id]);

    // Delete session 2
    await store.deleteSession(sess2Id);
    expect(store.sessions.map((s) => s.id)).toEqual([sess1Id]);
    expect(deletedUrls.some((u) => u.includes(sess2Id))).toBe(true);
  });

  it('hydrates SQLite sessions from backend, lazily switches sessions, syncs PATCH/DELETE, and falls back gracefully when offline or in mock mode', async () => {
    setActivePinia(createPinia());
    const dashboard = useDashboardStore();
    dashboard.mockEnabled = false;

    const patchCalls: Array<{ url: string; body: Record<string, unknown> }> = [];
    const deleteCalls: string[] = [];

    const sessionList = [
      {
        session_id: 'sql-sess-new',
        title: '浦东新区充电量前 5 街道',
        turn_count: 1,
        created_at: '2026-09-07T14:00:00+08:00',
        updated_at: '2026-09-07T14:05:00+08:00',
        last_question: '浦东新区充电量前 5 街道',
      },
      {
        session_id: 'sql-sess-old',
        title: '杨浦区 18 点充电负荷',
        turn_count: 1,
        created_at: '2026-09-07T10:00:00+08:00',
        updated_at: '2026-09-07T10:05:00+08:00',
        last_question: '杨浦区 18 点充电负荷',
      },
    ];

    const sessionDetails: Record<string, unknown> = {
      'sql-sess-new': {
        session_id: 'sql-sess-new',
        title: '浦东新区充电量前 5 街道',
        created_at: '2026-09-07T14:00:00+08:00',
        updated_at: '2026-09-07T14:05:00+08:00',
        turns: [
          {
            turn_id: 'sql-t1',
            session_id: 'sql-sess-new',
            turn_index: 0,
            question: '浦东新区充电量前 5 街道',
            date: '2026-09-07',
            status: 'answered',
            result: makeAnsweredTurn('sql-t1', {
              answer: '张江镇以 41,174 kWh 位居第一。',
              steps: [
                {
                  stage: 'understand',
                  status: 'ok',
                  elapsed_ms: 35,
                  title: '意图识别与规划',
                  tags: ['排名分析', '独立新问', '浦东新区'],
                },
                {
                  stage: 'route',
                  status: 'ok',
                  elapsed_ms: 4,
                  title: '路由与数据源',
                  tags: ['受控语义层', '⊞ ads_street_daily'],
                },
              ],
            }),
            view: { mark: 'bar', sort: 'asc' },
            favorite: true,
            created_at: '2026-09-07T14:00:00+08:00',
            updated_at: '2026-09-07T14:05:00+08:00',
          },
        ],
      },
      'sql-sess-old': {
        session_id: 'sql-sess-old',
        title: '杨浦区 18 点充电负荷',
        created_at: '2026-09-07T10:00:00+08:00',
        updated_at: '2026-09-07T10:05:00+08:00',
        turns: [
          {
            turn_id: 'sql-t2',
            session_id: 'sql-sess-old',
            turn_index: 0,
            question: '杨浦区 18 点充电负荷',
            date: '2026-09-07',
            status: 'answered',
            result: makeAnsweredTurn('sql-t2', { answer: '杨浦区 18:00 负荷为 12,880 kW。' }),
            view: {},
            favorite: false,
            created_at: '2026-09-07T10:00:00+08:00',
            updated_at: '2026-09-07T10:05:00+08:00',
          },
        ],
      },
    };

    let offlineMode = false;
    const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
      if (offlineMode) {
        return new Response(JSON.stringify({ error: { code: 'UNAVAILABLE', message: 'offline' } }), {
          status: 503,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      const u = String(url);
      const method = (init?.method || 'GET').toUpperCase();
      if (u.includes('/api/v1/chat/sessions?')) {
        return new Response(JSON.stringify({ data: { sessions: sessionList } }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (u.includes('/api/v1/chat/sessions/') && method === 'GET') {
        const id = decodeURIComponent(u.split('/api/v1/chat/sessions/')[1].split('?')[0]);
        const session = sessionDetails[id];
        if (!session) return new Response(JSON.stringify({ error: { code: 'NOT_FOUND', message: 'not found' } }), { status: 404 });
        return new Response(JSON.stringify({ data: { session } }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (u.includes('/api/v1/chat/sessions/') && method === 'DELETE') {
        deleteCalls.push(u);
        return new Response(JSON.stringify({ data: { deleted: true } }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (u.includes('/api/v1/chat/turns/') && method === 'PATCH') {
        patchCalls.push({ url: u, body: JSON.parse(String(init?.body || '{}')) });
        return new Response(JSON.stringify({ data: { turn: { turn_id: 'sql-t1' } } }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });
    vi.stubGlobal('fetch', fetcher);

    // Direct API helper sanity checks
    expect(await listChatSessions(50)).toHaveLength(2);
    expect((await getChatSession('sql-sess-new'))?.turns[0].turn_id).toBe('sql-t1');
    expect(await patchChatTurn('sql-t1', { favorite: false })).not.toBeNull();
    expect(await deleteChatSession('missing-id')).toBe(true);
    patchCalls.length = 0;
    deleteCalls.length = 0;

    // Store hydration from empty localStorage
    const store = useChatThreadStore();
    await store.hydrateFromBackend();

    expect(store.session).toBe('sql-sess-new');
    expect(store.activeId).toBe('sql-t1');
    expect(store.nodes['sql-t1']?.favorite).toBe(true);
    expect(store.nodes['sql-t1']?.view).toEqual({ mark: 'bar', sort: 'asc' });
    expect(store.nodes['sql-t1']?.result.steps?.[1]?.tags).toContain('⊞ ads_street_daily');
    expect(store.sessions.map((s) => s.id)).toEqual(['sql-sess-new', 'sql-sess-old']);

    // PATCH view & favorite sync
    store.updateTurnView('sql-t1', { sort: 'desc' });
    store.toggleFavorite('sql-t1');
    await vi.waitFor(() => expect(patchCalls).toHaveLength(2));
    expect(patchCalls[0].url).toContain('/api/v1/chat/turns/sql-t1');
    expect(patchCalls[0].body).toEqual({ view: { mark: 'bar', sort: 'desc' } });
    expect(patchCalls[1].body).toEqual({ favorite: false });

    // Lazy switch to unhydrated older SQLite session
    expect(store.nodes['sql-t2']).toBeUndefined();
    await store.switchSession('sql-sess-old');
    expect(store.session).toBe('sql-sess-old');
    expect(store.activeId).toBe('sql-t2');
    expect(store.nodes['sql-t2']?.result.answer).toContain('12,880');

    // DELETE session sync
    await store.deleteSession('sql-sess-old');
    expect(deleteCalls.some((u) => u.includes('/api/v1/chat/sessions/sql-sess-old'))).toBe(true);
    expect(store.sessions.map((s) => s.id)).toEqual(['sql-sess-new']);

    // Offline graceful fallback preserves local data without error
    offlineMode = true;
    await store.hydrateFromBackend({ force: true });
    expect(store.error).toBe('');
    expect(store.nodes['sql-t1']).toBeDefined();

    // Mock mode no-op makes zero backend calls
    dashboard.mockEnabled = true;
    const callsBeforeMock = fetcher.mock.calls.length;
    expect(await listChatSessions()).toEqual([]);
    expect(await getChatSession('sql-sess-new')).toBeNull();
    expect(await patchChatTurn('sql-t1', { favorite: true })).toBeNull();
    expect(await deleteChatSession('sql-sess-new')).toBe(false);
    await store.hydrateFromBackend({ force: true });
    expect(fetcher.mock.calls.length).toBe(callsBeforeMock);

    // Old persisted v2 storage with legacy mode/parentId loads cleanly without error
    dashboard.mockEnabled = false;
    localStorage.setItem(
      'evcharging.chatThread.v2.api',
      JSON.stringify({
        nodes: {},
        order: [],
        session: 'stale-strict-sess',
        activeId: '',
        mode: 'strict',
        date: '2026-09-07',
      }),
    );
    store.syncModeStorage();
    expect(store.session).toBe('stale-strict-sess');

    // Async race guard: slow switchSession cannot hijack a newer startOver()
    offlineMode = false;
    let releaseSlowFetch!: () => void;
    const slowGate = new Promise<void>((resolve) => {
      releaseSlowFetch = resolve;
    });
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        await slowGate;
        return new Response(JSON.stringify({ data: { session: sessionDetails['sql-sess-old'] } }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }),
    );
    const slowSwitch = store.switchSession('sql-sess-old');
    store.startOver();
    const freshSessionId = store.session;
    releaseSlowFetch();
    await slowSwitch;
    expect(store.session).toBe(freshSessionId);
    expect(store.activeId).toBe('');
  });

  it('streamMockChatTurn handles Route-2 chitchat, concept, and open_sql automatically without mode toggle', async () => {
    const chitchat = await streamMockChatTurn(
      { session_id: 'm1', message: '你是谁' },
      { stepDelayMs: 0 },
    );
    expect(chitchat.intent).toBe('chitchat');
    expect(chitchat.chart_type).toBe('none');
    expect(chitchat.steps?.some((s) => s.tags?.includes('闲聊直答'))).toBe(true);

    const concept = await streamMockChatTurn(
      { session_id: 'm1', message: '负载率怎么算？' },
      { stepDelayMs: 0 },
    );
    expect(concept.intent).toBe('concept');
    expect(concept.chart_type).toBe('none');
    expect(concept.steps?.some((s) => s.tags?.includes('概念口径'))).toBe(true);

    const openSql = await streamMockChatTurn(
      { session_id: 'm1', message: '哪个建成年份总功率最大？' },
      { stepDelayMs: 0 },
    );
    expect(openSql.intent).toBe('open_sql');
    expect(openSql.semantic?.certified).toBe(false);
    expect(openSql.table?.rows.length).toBeGreaterThan(0);
    expect(openSql.steps?.some((s) => s.stage === 'guard' && s.tags?.includes('全部通过'))).toBe(true);
    expect(openSql.steps?.some((s) => s.tags?.includes('⊞ dim_pile_info'))).toBe(true);
    expect(openSql.highlights).toHaveLength(3);

    const gridCurve = await streamMockChatTurn(
      { session_id: 'm1', message: '网格 125_120 在 2026-09-07 全天各时段的充电负荷曲线是怎样的？' },
      { stepDelayMs: 0 },
    );
    expect(gridCurve.chart_type).toBe('line');
    expect(gridCurve.table?.rows).toHaveLength(96);
    expect(gridCurve.highlights).toHaveLength(3);
    expect(gridCurve.highlights?.[0]?.value).toContain('278.4');
    expect(gridCurve.highlights?.[0]?.sub).toBe('17:45');
    expect(gridCurve.answer).toContain('17:45');
    expect(gridCurve.answer).not.toMatch(/第\s*\d+\s*时段|\bslot\s*\d+/i);
    expect(gridCurve.steps?.every((s) => (s.tags ?? []).every((t) => !/\bslot\s*\d+|第\s*\d+\s*时段/i.test(t)))).toBe(true);
    expect(gridCurve.follow_up_questions?.length).toBeGreaterThanOrEqual(2);
  });
});

describe('AgentPausePanel & ChatPage clarify/resume and fault-window demos', () => {
  it('AgentPausePanel emits resume with option choiceId or default continue', async () => {
    const onResume = vi.fn();
    const onCancel = vi.fn();
    const app = createApp(AgentPausePanel, {
      pause: {
        turnId: 'clarify-1',
        clarify: {
          question: '您想查看杨浦区的哪种负荷指标？',
          reason: '指标存在口径歧义',
          slot: 'metric',
          options: [
            { id: 'daily_avg', label: '日均功率', hint: '全天均值' },
            { id: 'slot_18', label: '某时段负荷', hint: '18:00' },
          ],
          allow_free_text: true,
        },
      },
      busy: false,
      onResume,
      onCancel,
    });
    const host = document.createElement('div');
    document.body.appendChild(host);
    app.mount(host);

    try {
      const chips = host.querySelectorAll<HTMLButtonElement>('.pause-chip');
      expect(chips).toHaveLength(2);
      chips[0].click();
      expect(onResume).toHaveBeenLastCalledWith({ choiceId: 'daily_avg' });

      host.querySelector<HTMLButtonElement>('.default-continue')!.click();
      expect(onResume).toHaveBeenLastCalledWith({});
    } finally {
      app.unmount();
      host.remove();
    }
  });

  it('runs clarify -> resume via option chip and "按默认继续" inside ChatPage', async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    const dashboard = useDashboardStore(pinia);
    dashboard.mockEnabled = false;
    stubCanvasForChatPage();

    const requests: Array<{ message: string; resume?: { turn_id: string; choice_id?: string | null; text?: string | null } | null }> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        const u = String(url);
        if (u.startsWith('/assets/')) {
          return new Response(readFileSync('public' + u, 'utf8'), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (u.includes('/history/overview')) {
          return new Response(
            JSON.stringify({
              meta: { request_id: 'ov', status: 'ok', mode: 'real', source: 'm', data_time: null, generated_at: '', stale: false, placeholder: false },
              data: { kpis: [], slot_metrics: {}, grids_with_pile: 0 },
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (u.includes('/history/timeseries')) {
          return new Response(
            JSON.stringify({
              meta: { request_id: 'ts', status: 'ok', mode: 'real', source: 'm', data_time: null, generated_at: '', stale: false, placeholder: false },
              data: { points: [] },
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (u.includes('/history/heatmap')) {
          return new Response(
            JSON.stringify({
              meta: { request_id: 'hm', status: 'ok', mode: 'real', source: 'm', data_time: null, generated_at: '', stale: false, placeholder: false },
              data: {
                points: [],
                color_domain: { max: 0 },
                unit: 'kW',
                metric: 'charge_load_kw',
                mode: 'grid',
                slot: 0,
              },
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (u.includes('/chat/sessions')) {
          return new Response(JSON.stringify({ data: { sessions: [] } }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (u.includes('/chat/turns/')) {
          return new Response(JSON.stringify({ data: { turn: null } }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        const body = JSON.parse(String(init?.body || '{}'));
        requests.push({ message: body.message, resume: body.resume ?? null });

        const data: ChatTurnData = body.resume
          ? makeAnsweredTurn(body.resume.turn_id, {
              session_id: body.session_id,
              answer: `已按「${body.message}」完成杨浦区查询：12,345 kW。`,
              table: {
                columns: [
                  { key: 'district', label: '行政区', role: 'dimension' },
                  { key: 'charge_load_kw', label: '充电负荷', unit: 'kW', role: 'measure' },
                ],
                rows: [{ district: '杨浦区', charge_load_kw: 12345 }],
                row_count: 1,
              },
              chart_spec: {
                mark: 'kpi',
                encoding: { x: 'district', y: 'charge_load_kw' },
                unit: 'kW',
                title: '杨浦区负荷',
              },
            })
          : {
              turn_id: 'turn-pause',
              session_id: body.session_id,
              status: 'clarify',
              mode: 'strict',
              answer: '请确认杨浦区负荷口径。',
              link: null,
              sources: [],
              trace: [],
              clarify: {
                question: '您想查看杨浦区的哪种负荷指标？',
                reason: '口径歧义',
                slot: 'metric',
                options: [
                  { id: 'daily_avg', label: '日均功率' },
                  { id: 'slot_18', label: '某时段负荷' },
                ],
                allow_free_text: true,
              },
            };

        return new Response(
          JSON.stringify({
            meta: { request_id: 'r', status: 'ok', mode: 'real', source: 'm', data_time: null, generated_at: '', stale: false, placeholder: false },
            data,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }),
    );

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/', name: 'realtime', component: { template: '<div />' } },
        { path: '/realtime', redirect: '/' },
        { path: '/history', name: 'history', component: { template: '<div />' } },
        { path: '/chat', name: 'chat', component: ChatPage },
      ],
    });
    await router.push('/chat');
    await router.isReady();

    const app = createApp(ChatPage).use(pinia).use(router);
    const root = document.createElement('div');
    document.body.appendChild(root);
    app.mount(root);

    try {
      const store = useChatThreadStore(pinia);
      await store.ask('杨浦区的负荷是多少？');
      await nextTick();

      expect(store.pause?.turnId).toBe('turn-pause');
      expect(Object.keys(store.nodes)).toHaveLength(0);
      expect(root.querySelector('.pause-panel')).not.toBeNull();

      // Click second option chip ("某时段负荷")
      const chips = root.querySelectorAll<HTMLButtonElement>('.pause-panel .pause-chip');
      chips[1].click();

      await vi.waitFor(() => expect(root.querySelector('.conclusion-text')?.textContent).toContain('12,345'));
      expect(store.pause).toBeNull();
      expect(store.nodes['turn-pause']).toBeDefined();
      expect(requests[1].message).toBe('某时段负荷');
      expect(requests[1].resume).toEqual({
        turn_id: 'turn-pause',
        choice_id: 'slot_18',
        text: '某时段负荷',
      });

      // Second clarify -> click "按默认继续"
      await store.ask('杨浦区的负荷是多少？');
      await nextTick();
      expect(root.querySelector('.pause-panel')).not.toBeNull();
      root.querySelector<HTMLButtonElement>('.pause-panel .default-continue')!.click();

      await vi.waitFor(() => expect(requests).toHaveLength(4));
      expect(requests[3].message).toBe('按默认继续');
      expect(requests[3].resume).toEqual({
        turn_id: 'turn-pause',
        choice_id: null,
        text: null,
      });
      await vi.waitFor(() => expect(store.pause).toBeNull());
    } finally {
      app.unmount();
      root.remove();
    }
  });

  const demoReady = existsSync('tmp/demo/2026-09-07/day.data') && existsSync('tmp/demo/2026-09-02/day.data');
  it.skipIf(!demoReady)(
    'mocks/questions.ts supports §4.5 clarify/resume and fault-window playbook from demo CSV data',
    async () => {
      const loadDemo = async <T>(date: string, key: string | number): Promise<T> => {
        return JSON.parse(readFileSync(`tmp/demo/${date}/${key}.data`, 'utf8')) as T;
      };

      const clarify = await sampleAnswer(
        { session_id: 'demo-s1', message: '杨浦区的负荷是多少？' },
        loadDemo,
      );
      expect(clarify.status).toBe('clarify');
      expect(clarify.mode).toBe('mock');
      expect(clarify.clarify?.options.map((o) => o.label)).toEqual(['日均功率', '某时段负荷']);

      const resumed = await sampleAnswer(
        {
          session_id: 'demo-s1',
          message: '某时段负荷',
          resume: { turn_id: 'mock-1', choice_id: 'slot_18', text: '某时段负荷' },
        },
        loadDemo,
      );
      expect(resumed.status).toBe('answered');
      expect(resumed.mode).toBe('mock');
      expect(resumed.table?.rows).toHaveLength(1);
      expect(resumed.chart_spec?.mark).toBe('kpi');

      const fault = await sampleAnswer(
        { session_id: 'demo-s1', message: '9月7日傍晚负荷为何异常？' },
        loadDemo,
      );
      expect(fault.status).toBe('answered');
      expect(fault.mode).toBe('mock');
      expect(fault.table?.rows).toHaveLength(96);
      expect(fault.table?.columns.map((c) => c.key)).toEqual(['slot', 'actual_kw', 'baseline_kw']);
      expect(fault.chart_spec?.mark).toBe('line');
      expect(fault.chart_spec?.highlights).toEqual([
        { field: 'slot', from: 69, to: 80, label: '故障窗口 17:00-20:00' },
      ]);

      // Verify existing demo paths preserve expected values and carry full new fields
      const day07 = await loadDemo<Day>('2026-09-07', 'day');
      const frame73 = await loadDemo<Frame>('2026-09-07', 73);
      expect(frame73['125_120'][0]).toBe(138.8);
      expect(day07.curves.city).toHaveLength(96);

      const grid125 = await sampleAnswer(
        { session_id: 'demo-s2', message: '网格 125_120 在 18 点的充电负荷是多少？' },
        loadDemo,
      );
      expect(grid125.chart_type).toBe('single');
      expect(grid125.chart?.rows?.[0]?.value).toBe(138.8);
      expect(grid125.table?.rows[0]?.charge_load_kw).toBe(138.8);
      expect(grid125.chart_spec?.mark).toBe('kpi');
      expect(grid125.semantic?.metrics[0]?.key).toBe('charge_load_kw');
      expect(grid125.steps?.length).toBeGreaterThan(0);
    },
  );

  it('toggles mockEnabled across ChatPage unmount/remount without overwriting the opposite storage partition', async () => {
    localStorage.setItem(
      'evcharging.chatThread.v2.demo',
      JSON.stringify({
        session: 'demo-sess',
        activeId: 'demo-n1',
        mode: 'strict',
        date: '2026-09-07',
        order: ['demo-n1'],
        nodes: {
          'demo-n1': {
            id: 'demo-n1',
            session: 'demo-sess',
            parentId: null,
            question: '演示存储节点',
            result: makeAnsweredTurn('demo-n1', { answer: '演示回答 111' }),
            date: '2026-09-07',
            mode: 'strict',
            favorite: false,
            time: '10:00',
          },
        },
      }),
    );
    localStorage.setItem(
      'evcharging.chatThread.v2.api',
      JSON.stringify({
        session: 'api-sess',
        activeId: 'api-n1',
        mode: 'strict',
        date: '2026-09-07',
        order: ['api-n1'],
        nodes: {
          'api-n1': {
            id: 'api-n1',
            session: 'api-sess',
            parentId: null,
            question: '真实存储节点',
            result: makeAnsweredTurn('api-n1', { answer: '真实回答 222' }),
            date: '2026-09-07',
            mode: 'strict',
            favorite: true,
            time: '11:00',
          },
        },
      }),
    );

    stubCanvasForChatPage();
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        const u = String(url);
        if (u.startsWith('/assets/')) {
          return new Response(readFileSync('public' + u, 'utf8'), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (u.startsWith('/tmp/demo/')) {
          const fallbackDay: Day = {
            date: '2026-09-07',
            grids: [
              {
                grid_id: '125_120',
                district: '浦东新区',
                street: '张江镇',
                lng: 121.6,
                lat: 31.2,
                pile_count: 10,
                capacity_kw: 600,
                energy_kwh: 1200,
                valid_slots: 96,
              },
            ],
            curves: { city: Array.from({ length: 96 }, (_, i) => [1000 + i, 50]) },
            groups: [],
            quality: { missing: 0, all_missing: 0 },
          };
          const body = existsSync('.' + u) ? readFileSync('.' + u, 'utf8') : JSON.stringify(fallbackDay);
          return new Response(body, { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        if (u.includes('/history/overview')) {
          return new Response(
            JSON.stringify({
              meta: { request_id: 'ov', status: 'ok', mode: 'real', source: 'm', data_time: null, generated_at: '', stale: false, placeholder: false },
              data: { kpis: [], slot_metrics: {}, grids_with_pile: 0 },
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (u.includes('/history/timeseries')) {
          return new Response(
            JSON.stringify({
              meta: { request_id: 'ts', status: 'ok', mode: 'real', source: 'm', data_time: null, generated_at: '', stale: false, placeholder: false },
              data: { points: [] },
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        return new Response(
          JSON.stringify({
            meta: { request_id: 'hm', status: 'ok', mode: 'real', source: 'm', data_time: null, generated_at: '', stale: false, placeholder: false },
            data: { points: [], color_domain: { max: 0 }, unit: 'kW', metric: 'charge_load_kw', mode: 'grid', slot: 0 },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }),
    );

    const pinia = createPinia();
    setActivePinia(pinia);
    const dashboard = useDashboardStore(pinia);
    dashboard.mockEnabled = true;

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/', name: 'realtime', component: { template: '<div />' } },
        { path: '/realtime', redirect: '/' },
        { path: '/history', name: 'history', component: { template: '<div />' } },
        { path: '/chat', name: 'chat', component: ChatPage },
      ],
    });
    await router.push('/chat');
    await router.isReady();

    // Mount 1 (demo mode)
    const root1 = document.createElement('div');
    document.body.appendChild(root1);
    const app1 = createApp(ChatPage).use(pinia).use(router);
    app1.mount(root1);

    try {
      await vi.waitFor(() => expect(root1.querySelector('.conclusion-text')?.textContent).toContain('演示回答 111'));
      const store = useChatThreadStore(pinia);
      expect(store.activeId).toBe('demo-n1');
      expect(store.nodes['api-n1']).toBeUndefined();
    } finally {
      app1.unmount();
      root1.remove();
    }

    // Opposite partition must remain untouched
    const apiRawAfterDemo = JSON.parse(localStorage.getItem('evcharging.chatThread.v2.api')!);
    expect(apiRawAfterDemo.nodes['api-n1']?.question).toBe('真实存储节点');

    // Toggle mockEnabled while unmounted and remount ChatPage (simulates RouterView :key remount)
    dashboard.mockEnabled = false;
    const root2 = document.createElement('div');
    document.body.appendChild(root2);
    const app2 = createApp(ChatPage).use(pinia).use(router);
    app2.mount(root2);

    try {
      await vi.waitFor(() => expect(root2.querySelector('.conclusion-text')?.textContent).toContain('真实回答 222'));
      const store = useChatThreadStore(pinia);
      expect(store.activeId).toBe('api-n1');
      expect(store.nodes['demo-n1']).toBeUndefined();
    } finally {
      app2.unmount();
      root2.remove();
    }

    // Demo partition must remain completely intact after switching to API mode
    const demoRawAfterApi = JSON.parse(localStorage.getItem('evcharging.chatThread.v2.demo')!);
    expect(demoRawAfterApi.nodes['demo-n1']?.question).toBe('演示存储节点');
    expect(demoRawAfterApi.activeId).toBe('demo-n1');
  });

  it('renders dual-pane master-detail workspace with reasoning rail, MiniChartThumb, fallback chart, lazy map tab, encoding shelf, and accurate certified badges', async () => {
    stubCanvasForChatPage();
    vi.stubGlobal('innerWidth', 1440);
    vi.stubGlobal(
      'matchMedia',
      vi.fn((query: string) => ({
        matches: query.includes('1440'),
        media: query,
        onchange: null,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        addListener: vi.fn(),
        removeListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    );

    const requestedUrls: string[] = [];
    let chatTurnCalls = 0;

    const pudongTurn: ChatTurnData = makeAnsweredTurn('t-pudong', {
      mode: 'explore',
      answer: '2026-09-07 浦东新区日充电量最高的街道为康桥镇（78,412 kWh）与张江镇（65,104 kWh）。',
      chart_type: 'bar_horizontal',
      sql: 'SELECT street, energy_kwh FROM cpw_app.ads_street_supply WHERE data_date = \'2026-09-07\' AND district = \'浦东新区\' ORDER BY energy_kwh DESC LIMIT 5',
      table: {
        columns: [
          { key: 'street', label: '街道', role: 'dimension' },
          { key: 'district', label: '行政区', role: 'dimension' },
          { key: 'energy_kwh', label: '日充电量', unit: 'kWh', role: 'measure' },
        ],
        rows: [
          { street: '康桥镇', district: '浦东新区', energy_kwh: 78412 },
          { street: '张江镇', district: '浦东新区', energy_kwh: 65104 },
          { street: '金桥镇', district: '浦东新区', energy_kwh: 52890 },
          { street: '唐镇', district: '浦东新区', energy_kwh: 46320 },
          { street: '川沙新镇', district: '浦东新区', energy_kwh: 41205 },
        ],
        row_count: 5,
      },
      chart_spec: {
        mark: 'bar_horizontal',
        encoding: { x: 'street', y: 'energy_kwh', color: null },
        sort: 'desc',
        top_n: 5,
        unit: 'kWh',
        title: '浦东新区日充电量 Top 5 街道',
      },
      semantic: {
        metrics: [{ key: 'energy_kwh', label: '日充电量', formula: 'SUM(energy_kwh)', unit: 'kWh' }],
        filters: { date: '2026-09-07', district: '浦东新区' },
        grain: 'street_daily',
        tables: ['ads_street_supply'],
        certified: true,
      },
      link: { page: 'history', date: '2026-09-07', slot: 0, focus: '浦东新区', street: '康桥镇', metric: 'energy_kwh' },
      map_spec: {
        page: 'history', date: '2026-09-07', slot: 0, metric: 'energy_kwh',
        mode: 'grid', focus: '浦东新区', street: null, grid_id: null,
      },
      steps: [
        {
          stage: 'understand',
          status: 'ok',
          elapsed_ms: 412,
          title: '意图识别与规划',
          tags: ['排名分析', '受控语义层', '独立新问', '2026-09-07', '浦东新区'],
        },
        {
          stage: 'route',
          status: 'ok',
          elapsed_ms: 6,
          title: '路由与数据源',
          tags: ['受控语义层', '⊞ ads_street_supply'],
        },
        {
          stage: 'guard',
          status: 'ok',
          elapsed_ms: 4,
          title: '6 关 AST 安全护栏',
          tags: ['只读 SELECT', '白名单表校验', '已通过'],
        },
        {
          stage: 'query',
          status: 'ok',
          elapsed_ms: 18,
          title: '只读查询执行',
          tags: ['MySQL cpw_ro', '5 行'],
        },
      ],
      checks: [{ name: 'facts_match_rows', passed: true, detail: '数值复算一致' }],
      follow_up_questions: ['康桥镇 18 点负荷是多少？', '浦东新区和嘉定区对比如何？'],
    });

    const exploreSqlTurn: ChatTurnData = makeAnsweredTurn('t-explore-sql', {
      mode: 'explore',
      answer: '2024 年建成的充电桩装机总功率最高（184,200 kW）。',
      chart_type: 'bar_horizontal',
      sql: 'SELECT build_year, SUM(rated_power_kw) AS total_kw FROM cpw_app.dim_pile_info GROUP BY build_year ORDER BY total_kw DESC LIMIT 5',
      table: {
        columns: [
          { key: 'build_year', label: '建成年份', role: 'dimension' },
          { key: 'total_kw', label: '总功率', unit: 'kW', role: 'measure' },
        ],
        rows: [
          { build_year: '2024', total_kw: 184200 },
          { build_year: '2023', total_kw: 152400 },
        ],
        row_count: 2,
      },
      chart_spec: {
        mark: 'bar',
        encoding: { x: 'build_year', y: 'total_kw' },
        unit: 'kW',
        title: '各建成年份总功率排名',
      },
      semantic: {
        metrics: [],
        filters: {},
        grain: 'custom',
        tables: ['dim_pile_info'],
        certified: false,
      },
      steps: [
        { stage: 'understand', status: 'ok', elapsed_ms: 320, title: '意图识别与规划', tags: ['开放探索 SQL', '独立新问'] },
        { stage: 'guard', status: 'ok', elapsed_ms: 5, title: '6 关 AST 安全护栏', tags: ['只读 SELECT', '已通过'] },
        { stage: 'query', status: 'ok', elapsed_ms: 21, title: '只读查询执行', tags: ['MySQL cpw_ro', '2 行'] },
      ],
    });

    const directChatTurn: ChatTurnData = {
      turn_id: 't-direct',
      session_id: 's1',
      intent: 'chitchat',
      status: 'answered',
      mode: 'explore',
      answer: '你好！我是沪电助手，负责上海市车桩网充电服务运行监测平台的智能问数与诊断分析。',
      link: null,
      sources: [],
      trace: [],
      chart_type: 'none',
      chart: null,
      table: null,
      chart_spec: null,
      semantic: null,
      steps: [
        { stage: 'understand', status: 'ok', elapsed_ms: 8, title: '意图识别与规划', tags: ['闲聊直答', '0 查库', '独立新问'] },
        { stage: 'route', status: 'ok', elapsed_ms: 2, title: '路由与数据源', tags: ['0 查库直出'] },
      ],
    };

    const conceptTurn: ChatTurnData = {
      turn_id: 't-concept',
      session_id: 's1',
      intent: 'concept',
      status: 'answered',
      mode: 'explore',
      answer: '日均负载率 = 日充电量 ÷ 24 小时 ÷ 总装机容量。',
      link: null,
      sources: [],
      trace: [],
      chart_type: 'none',
      chart: null,
      table: null,
      chart_spec: null,
      semantic: null,
      steps: [
        { stage: 'understand', status: 'ok', elapsed_ms: 6, title: '意图识别与规划', tags: ['概念口径', '0 查库', '独立新问'] },
        { stage: 'route', status: 'ok', elapsed_ms: 2, title: '路由与数据源', tags: ['0 查库直出'] },
      ],
    };

    const forecastBaselineTurn: ChatTurnData = makeAnsweredTurn('t-forecast-fallback', {
      intent: 'forecast',
      mode: 'explore',
      answer: '未来四窗预测完成，共监测到 2 个高风险预警网格。',
      chart_type: 'table',
      sources: [{ name: 'cpw_app.dws_panel (历史同段均值基线)', mode: 'placeholder' }],
      table: {
        columns: [
          { key: 'grid_id', label: '网格', role: 'dimension' },
          { key: 'predicted_charge_load_kw', label: '预测负荷', unit: 'kW', role: 'measure' },
        ],
        rows: [
          {
            grid_id: '125_120',
            predicted_charge_load_kw: 142.5,
            source_note: '预测表缺失（MySQL 1146），已自动降级为历史同段均值基线',
          },
        ],
        row_count: 1,
      },
      chart_spec: {
        mark: 'table',
        encoding: { x: 'grid_id', y: 'predicted_charge_load_kw' },
        unit: 'kW',
        title: '未来四窗负荷预警',
      },
      semantic: {
        metrics: [],
        filters: {},
        grain: 'forecast',
        tables: ['dws_panel'],
        certified: true,
      },
      steps: [
        { stage: 'query', status: 'ok', elapsed_ms: 19, title: '只读查询执行', tags: ['降级历史均值基线', '1 行'] },
      ],
    });

    const turnQueue = [pudongTurn, exploreSqlTurn, directChatTurn, conceptTurn, forecastBaselineTurn];

    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        const u = String(url);
        requestedUrls.push(u);
        if (u.startsWith('/assets/')) {
          return new Response(readFileSync('public' + u, 'utf8'), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (u.includes('/chat/sessions')) {
          return new Response(JSON.stringify({ data: { sessions: [] } }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (u.includes('/chat/turns/')) {
          return new Response(JSON.stringify({ data: { turn: null } }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (u.includes('/history/overview')) {
          return new Response(
            JSON.stringify({
              meta: { request_id: 'ov', status: 'ok', mode: 'real', source: 'm', data_time: null, generated_at: '', stale: false, placeholder: false },
              data: {
                kpis: [
                  { key: 'grid_count', label: '网格总数', value: 28110, unit: '个', quality: 'ok', source_table: 'dim_grid' },
                  { key: 'pile_count', label: '充电桩数', value: 65341, unit: '根', quality: 'ok', source_table: 'dim_pile_info' },
                  { key: 'energy_kwh', label: '日充电量', value: 2894510, unit: 'kWh', quality: 'ok', source_table: 'dws_panel' },
                  { key: 'load_ratio', label: '日均负载率', value: 0.0842, unit: 'ratio', quality: 'ok', source_table: 'dws_panel' },
                ],
                slot_metrics: {},
                grids_with_pile: 5000,
              },
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (u.includes('/history/timeseries')) {
          return new Response(
            JSON.stringify({
              meta: { request_id: 'ts', status: 'ok', mode: 'real', source: 'm', data_time: null, generated_at: '', stale: false, placeholder: false },
              data: { points: [] },
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (u.includes('/history/heatmap')) {
          return new Response(
            JSON.stringify({
              meta: { request_id: 'hm', status: 'ok', mode: 'real', source: 'm', data_time: null, generated_at: '', stale: false, placeholder: false },
              data: { points: [], color_domain: { max: 0 }, unit: 'kWh', metric: 'energy_kwh', mode: 'grid', slot: 0 },
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        chatTurnCalls += 1;
        const data = {...(turnQueue[chatTurnCalls - 1] ?? pudongTurn), session_id:useChatThreadStore().session};
        return new Response(
          JSON.stringify({
            meta: { request_id: `r-${chatTurnCalls}`, status: 'ok', mode: 'real', source: 'mysql', data_time: null, generated_at: '', stale: false, placeholder: false },
            data,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }),
    );

    const pinia = createPinia();
    setActivePinia(pinia);
    const dashboard = useDashboardStore(pinia);
    dashboard.mockEnabled = false;

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/', name: 'realtime', component: { template: '<div />' } },
        { path: '/realtime', redirect: '/' },
        { path: '/history', name: 'history', component: { template: '<div />' } },
        { path: '/chat', name: 'chat', component: ChatPage },
      ],
    });
    await router.push('/chat');
    await router.isReady();

    const root = document.createElement('div');
    document.body.appendChild(root);
    const app = createApp(ChatPage).use(pinia).use(router);
    app.mount(root);

    try {
      const store = useChatThreadStore(pinia);

      // 1. Dual-pane welcome layout, NO permanent .map-slot, NO ModeToggle, NO quote bar, NO map requests
      expect(root.querySelector('.timeline-pane')).not.toBeNull();
      expect(root.querySelector('.workbench-pane')).not.toBeNull();
      expect(root.querySelector('.map-slot')).toBeNull();
      expect(root.querySelector('.lazy-map-shell')).toBeNull();
      expect(root.querySelector('.mode-toggle')).toBeNull();
      expect(root.querySelector('.reply-target')).toBeNull();
      expect(root.querySelector('.reask-auto')).toBeNull();
      expect(root.querySelector('.boundary-inline')).toBeNull();
      expect(root.querySelector('.chat-subheader')?.textContent).not.toContain('严谨模式');
      expect(root.querySelector('.chat-subheader')?.textContent).not.toContain('探索模式');
      expect(root.querySelector('.welcome-canvas')).not.toBeNull();
      expect(root.querySelectorAll('.welcome-canvas .kpi-cell')).toHaveLength(4);
      expect(root.querySelectorAll('.welcome-canvas .starter-card')).toHaveLength(8);

      // Overview pill & prompt menu popovers
      root.querySelector<HTMLButtonElement>('[data-testid="overview-pill"]')!.click();
      await nextTick();
      expect(root.querySelectorAll('.overview-popover .overview-kpis > div')).toHaveLength(4);

      root.querySelector<HTMLButtonElement>('[data-testid="prompt-menu-btn"]')!.click();
      await nextTick();
      expect(root.querySelectorAll('.prompt-popover .prompt-item')).toHaveLength(8);

      // 2. Ask Turn 1 (certified semantic query even in explore mode)
      await store.ask('2026-09-07 浦东新区充电量排名前 5 的街道有哪些？');
      await nextTick();

      const turn1El = root.querySelector<HTMLElement>('article.timeline-turn[data-turn-id="t-pudong"]')!;
      expect(turn1El).not.toBeNull();

      // Completed turn defaults to a collapsed 1-line Apple capsule (aria-expanded="false")
      const turn1Capsule = turn1El.querySelector<HTMLButtonElement>('.steps-collapsed-pill')!;
      expect(turn1Capsule).not.toBeNull();
      expect(turn1Capsule.getAttribute('aria-expanded')).toBe('false');
      expect(turn1Capsule.textContent).toContain('执行记录');
      expect(turn1Capsule.textContent).toContain('4 步');
      expect(turn1Capsule.textContent).toContain('⊞ ads_street_supply');
      expect(turn1El.querySelector('.steps-expanded')).toBeNull();

      // Clicking "展开" reveals compact Apple-polished step cards with icon badges, titles, tag pills & durations
      turn1Capsule.click();
      await nextTick();
      expect(turn1El.querySelector('.steps-expanded')).not.toBeNull();
      const turn1CollapseBtn = turn1El.querySelector<HTMLButtonElement>('.steps-collapse-btn')!;
      expect(turn1CollapseBtn.getAttribute('aria-expanded')).toBe('true');
      const turn1StepItems = turn1El.querySelectorAll('.steps-expanded .step-item');
      expect(turn1StepItems).toHaveLength(4);
      expect(turn1StepItems[0].querySelector('.step-icon svg')).not.toBeNull();
      expect(turn1StepItems[0].querySelector('.step-title')?.textContent?.trim()).toBe('意图识别与规划');
      expect(turn1StepItems[0].querySelector('.step-ms')?.textContent?.trim()).toBe('412ms');
      expect(turn1El.querySelector('.step-tag.tag-table')?.textContent?.trim()).toBe('⊞ ads_street_supply');

      // Clicking "收起" collapses back to the 1-line Apple capsule
      turn1CollapseBtn.click();
      await nextTick();
      expect(turn1El.querySelector('.steps-expanded')).toBeNull();
      expect(turn1El.querySelector('.steps-collapsed-pill')?.getAttribute('aria-expanded')).toBe('false');

      expect(turn1El.querySelector('svg.mini-chart-thumb')?.getAttribute('data-mark')).toBe('bar_horizontal');
      expect(turn1El.querySelector('.result-card.selected')).not.toBeNull();
      expect(turn1El.querySelector('.turn-mode')).toBeNull();

      // Left timeline shows complete polished answer + inline compact top-5 table (no overflow footer for 5 rows)
      expect(turn1El.querySelector('[data-testid="turn-full-answer"]')?.textContent).toContain('康桥镇（78,412 kWh）与张江镇（65,104 kWh）');
      expect(turn1El.querySelectorAll('[data-testid="inline-compact-table"] tbody tr')).toHaveLength(5);
      expect(turn1El.querySelector('[data-testid="inline-compact-table"]')?.textContent).toContain('78,412');
      expect(turn1El.querySelector('[data-testid="inline-table-more"]')).toBeNull();

      // Certified badge check: semantic.certified === true overrides mode === 'explore'
      expect(turn1El.querySelector('.trust-badge.certified')?.textContent?.trim()).toBe('认证口径');
      expect(root.querySelector('.studio-header .badge-teal')?.textContent?.trim()).toBe('认证口径');

      // Hero chart card is full-width with configOpen defaulting to false (no permanent sidebar, popover closed)
      expect(root.querySelector('.quick-config.shelf')).toBeNull();
      expect(root.querySelector('[data-testid="chart-config-popover"]')).toBeNull();
      const configToggleBtn = root.querySelector<HTMLButtonElement>('[data-testid="config-popover-btn"]')!;
      expect(configToggleBtn).not.toBeNull();
      expect(configToggleBtn.getAttribute('aria-expanded')).toBe('false');

      // Apple Segmented Control switches marks instantly without re-querying & disables incompatible marks
      const segGroup = root.querySelector('[data-testid="quick-mark-segmented"]')!;
      expect(segGroup).not.toBeNull();
      const segLine = segGroup.querySelector<HTMLButtonElement>('[data-mark-quick="line"]')!;
      const segBar = segGroup.querySelector<HTMLButtonElement>('[data-mark-quick="bar"]')!;
      const segTable = segGroup.querySelector<HTMLButtonElement>('[data-mark-quick="table"]')!;
      expect(segLine.disabled).toBe(true);
      expect(segBar.getAttribute('aria-pressed')).toBe('true');

      const callsBeforeSwitch = chatTurnCalls;
      segTable.click();
      await nextTick();
      expect(store.nodes['t-pudong'].view?.mark).toBe('table');
      expect(chatTurnCalls).toBe(callsBeforeSwitch);
      segBar.click();
      await nextTick();

      // Clicking "配置" opens frosted-glass Popover with 2×4 mark grid; switching mark redraws without re-querying
      configToggleBtn.click();
      await nextTick();
      expect(configToggleBtn.getAttribute('aria-expanded')).toBe('true');
      const popover = root.querySelector<HTMLElement>('[data-testid="chart-config-popover"]')!;
      expect(popover).not.toBeNull();
      expect(popover.getAttribute('role')).toBe('dialog');
      expect(popover.querySelectorAll('.mark-grid-4 .mark-tile')).toHaveLength(8);

      const barTile = popover.querySelector<HTMLButtonElement>('.mark-tile[data-mark="bar"]')!;
      barTile.click();
      await nextTick();
      expect(store.nodes['t-pudong'].view?.mark).toBe('bar');
      expect(chatTurnCalls).toBe(callsBeforeSwitch);

      // Pressing Escape closes the Popover
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
      await nextTick();
      expect(configToggleBtn.getAttribute('aria-expanded')).toBe('false');
      await vi.waitFor(() => expect(root.querySelector('[data-testid="chart-config-popover"]')).toBeNull());

      // Re-opening Popover and clicking outside closes it
      configToggleBtn.click();
      await nextTick();
      expect(root.querySelector('[data-testid="chart-config-popover"]')).not.toBeNull();
      root.querySelector<HTMLElement>('.studio-title')!.dispatchEvent(new MouseEvent('click', { bubbles: true }));
      await nextTick();
      expect(configToggleBtn.getAttribute('aria-expanded')).toBe('false');
      await vi.waitFor(() => expect(root.querySelector('[data-testid="chart-config-popover"]')).toBeNull());

      // Export dropdown menu offers PNG & CSV and closes on Escape
      const exportBtn = root.querySelector<HTMLButtonElement>('[data-testid="export-menu-btn"]')!;
      exportBtn.click();
      await nextTick();
      expect(root.querySelector('[data-testid="export-png-btn"]')).not.toBeNull();
      expect(root.querySelector('[data-testid="export-csv-btn"]')).not.toBeNull();
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
      await nextTick();
      expect(exportBtn.getAttribute('aria-expanded')).toBe('false');
      await vi.waitFor(() => expect(root.querySelector('[data-testid="export-png-btn"]')).toBeNull());

      // 3-KPI highlight strip renders via frontend fallback when result.highlights is omitted
      const kpiStrip = root.querySelector('[data-testid="kpi-highlight-strip"]')!;
      expect(kpiStrip).not.toBeNull();
      const kpiItems = kpiStrip.querySelectorAll('.kpi-highlight-item');
      expect(kpiItems).toHaveLength(3);
      expect(kpiItems[0].textContent).toContain('榜首对象');
      expect(kpiItems[0].textContent).toContain('康桥镇');
      expect(kpiItems[1].textContent).toContain('前 3 占比');
      expect(kpiItems[2].textContent).toContain('样本均值');

      // Bottom evidence card: spatial results include the map tab, but data table is default.
      expect(root.querySelector('.evidence-tabs-panel .evidence-actions .fav-btn')).not.toBeNull();
      expect(root.querySelector('.evidence-tabs-panel .evidence-actions .jump-btn')?.textContent).toContain('定位到大屏');

      const findEvidenceTab = (label: string) =>
        Array.from(root.querySelectorAll<HTMLButtonElement>('.evidence-tabs-panel .tab-btn')).find((b) =>
          b.textContent?.includes(label),
        )!;
      const evidenceTabs = Array.from(root.querySelectorAll<HTMLButtonElement>('.evidence-tabs-panel .tab-btn'));
      expect(evidenceTabs.map((b) => b.textContent?.replace(/\s+/g, ' ').trim())).toEqual([
        '地理分布',
        '数据明细5',
        'SQL 与口径',
      ]);
      expect(findEvidenceTab('数据明细').getAttribute('aria-selected')).toBe('true');
      expect(findEvidenceTab('地理分布').getAttribute('aria-selected')).toBe('false');

      // The map loads only when the user opens the 地理分布 tab.
      findEvidenceTab('地理分布').click();
      await nextTick();
      expect(root.querySelector('.lazy-map-shell .map-frame')).not.toBeNull();
      await vi.waitFor(() =>
        expect(requestedUrls.some((u) => u.includes('/history/heatmap') || u.includes('shanghai.json'))).toBe(true),
      );

      // Switch to "数据明细" tab -> shows 5-row data table
      findEvidenceTab('数据明细').click();
      await nextTick();
      expect(root.querySelectorAll('.evidence-tabs-panel .data-table tbody tr')).toHaveLength(5);

      // Switch to "SQL 与口径" tab -> flat embedded EvidencePanel (no <details>)
      findEvidenceTab('SQL 与口径').click();
      await nextTick();
      expect(root.querySelector('.evidence-embedded')).not.toBeNull();
      expect(root.querySelector('.evidence-tabs-panel details.execution')).toBeNull();
      expect(root.querySelector('.evidence-embedded .sql-code')?.textContent).toContain('ads_street_supply');
      expect(root.querySelector('.evidence-embedded .banner-pill')?.textContent?.trim()).toBe('认证语义口径');

      // 3. Ask Turn 2 (uncertified AI SQL) -> non-spatial result has no 地理分布 tab
      await store.ask('哪个建成年份总功率最大？');
      await nextTick();
      expect(findEvidenceTab('地理分布')).toBeUndefined();
      expect(root.querySelector('.lazy-map-shell')).toBeNull();
      expect(findEvidenceTab('数据明细').getAttribute('aria-selected')).toBe('true');
      const collapsedPill = turn1El.querySelector<HTMLButtonElement>('.steps-collapsed-pill')!;
      expect(collapsedPill).not.toBeNull();
      expect(collapsedPill.getAttribute('aria-expanded')).toBe('false');
      expect(collapsedPill.textContent).toContain('4 步');
      expect(collapsedPill.textContent).toContain('⊞ ads_street_supply');
      collapsedPill.click();
      await nextTick();
      expect(turn1El.querySelector('.steps-expanded')).not.toBeNull();

      const turn2El = root.querySelector<HTMLElement>('article.timeline-turn[data-turn-id="t-explore-sql"]')!;
      expect(turn2El.querySelector('.steps-collapsed-pill')?.getAttribute('aria-expanded')).toBe('false');
      expect(turn2El.querySelector('.steps-expanded')).toBeNull();
      expect(turn2El.querySelector('.trust-badge.ai-sql')?.textContent?.trim()).toBe('AI 生成 SQL');
      expect(root.querySelector('.studio-header .badge-amber')?.textContent?.trim()).toBe('AI 生成 SQL');

      // 4. Ask Turn 3 (chitchat) & Turn 4 (concept) -> natural bubbles with Route-2 badges on left, fallback chart retained on right!
      await store.ask('你是谁');
      await nextTick();
      const turn3El = root.querySelector<HTMLElement>('article.timeline-turn[data-turn-id="t-direct"]')!;
      expect(turn3El.querySelector('.direct-bubble')).not.toBeNull();
      expect(turn3El.querySelector('.steps-row')).toBeNull();
      expect(turn3El.querySelector('.direct-badge.tone-teal')?.textContent?.trim()).toBe('闲聊直答');
      expect(turn3El.querySelector('.result-card')).toBeNull();
      expect(turn3El.querySelector('svg.mini-chart-thumb')).toBeNull();
      expect(root.querySelector('.studio-header .badge-fallback')?.textContent?.trim()).toBe(
        '当前保留上一轮分析图表',
      );
      expect(root.querySelector('.studio-title')?.textContent).toContain('各建成年份总功率排名');

      await store.ask('负载率怎么算？');
      await nextTick();
      const turn4El = root.querySelector<HTMLElement>('article.timeline-turn[data-turn-id="t-concept"]')!;
      expect(turn4El.querySelector('.direct-bubble')).not.toBeNull();
      expect(turn4El.querySelector('.direct-badge.tone-slate')?.textContent?.trim()).toBe('概念口径');
      expect(root.querySelector('.studio-header .badge-fallback')?.textContent?.trim()).toBe(
        '当前保留上一轮分析图表',
      );

      // 4b. Ask Turn 5 (forecast MySQL 1146 baseline fallback) -> shows 降级历史均值基线 badge & note
      await store.ask('下一时段哪些网格可能过载？');
      await nextTick();
      expect(root.querySelector('[data-testid="baseline-fallback-badge"]')?.textContent?.trim()).toBe(
        '降级历史均值基线',
      );
      expect(root.querySelector('.baseline-note-bar')?.textContent).toContain('MySQL 1146');

      // 5. Click Turn 1's result card -> right workbench switches back to Pudong streets
      turn1El.querySelector<HTMLElement>('.result-card')!.click();
      await nextTick();
      expect(store.activeId).toBe('t-pudong');
      expect(root.querySelector('.studio-header .badge-fallback')).toBeNull();
      expect(root.querySelector('.studio-title')?.textContent).toContain('浦东新区日充电量 Top 5 街道');
      expect(root.querySelector('.conclusion-text')?.textContent).toContain('康桥镇');

      // 6. Favorite star on Turn 1 (@click.stop + PATCH sync) + Favorites drawer + Session switcher
      turn1El.querySelector<HTMLButtonElement>('.fav-btn')!.click();
      await nextTick();
      expect(store.nodes['t-pudong'].favorite).toBe(true);
      expect(requestedUrls.some((u) => u.includes('/api/v1/chat/turns/t-pudong'))).toBe(true);

      root.querySelector<HTMLButtonElement>('[aria-label="收藏夹"]')!.click();
      await nextTick();
      expect(root.querySelectorAll('.favorites-drawer .fav-record')).toHaveLength(1);
      root.querySelector<HTMLButtonElement>('.favorites-drawer [aria-label="关闭收藏夹"]')!.click();
      await nextTick();

      root.querySelector<HTMLButtonElement>('[data-testid="session-switcher"]')!.click();
      await nextTick();
      expect(root.querySelectorAll('.session-popover .session-row')).toHaveLength(1);
    } finally {
      app.unmount();
      root.remove();
    }
  });

  it('StageProgress renders the real backend engine instead of inferring Hive from hive_query', () => {
    const steps = normalizeStageSteps([
      { stage: 'query', status: 'ok', title: '车流量总量', tags: ['hive_query', '引擎: mysql'], engine: 'mysql' },
      { stage: 'query', status: 'ok', title: '真正 Hive 查询', tags: ['hive_query', '引擎: hive'], engine: 'hive' },
      { stage: 'query', status: 'ok', title: '未知引擎', tags: ['hive_query'] },
      { stage: 'route', status: 'ok', title: '点查', tags: ['hbase_lookup'] },
    ]);
    expect(steps[0].tags).toContain('MySQL 查询');
    expect(steps[0].tags.some((t) => t.includes('Hive'))).toBe(false);
    expect(steps[1].tags).toContain('Hive 查询');
    expect(steps[2].tags).toContain('数据查询（引擎未知）');
    expect(steps[3].tags).toContain('HBase 点查');
  });

  it('StageProgress renders live vertical rail with tags, partial hint, timer, and emits cancel', async () => {
    vi.useFakeTimers();
    const onCancel = vi.fn();
    const host = document.createElement('div');
    document.body.appendChild(host);
    const app = createApp(StageProgress, {
      live: true,
      hasPartial: true,
      question: '浦东新区前 5 街道？',
      steps: [
        {
          stage: 'understand',
          status: 'ok',
          elapsed_ms: 120,
          title: '意图识别与规划',
          tags: ['排名分析', '独立新问'],
        },
        {
          stage: 'route',
          status: 'ok',
          elapsed_ms: 8,
          title: '路由与数据源',
          tags: ['受控语义层', '⊞ ads_street_supply'],
        },
        {
          stage: 'present',
          status: 'running',
          title: '深度解读生成',
        },
      ],
      onCancel,
    });
    app.mount(host);

    try {
      expect(host.querySelector('.live-prompt-text')?.textContent).toContain('浦东新区前 5 街道');
      expect(host.querySelectorAll('.stage-node')).toHaveLength(3);
      expect(host.querySelector('.stage-node .node-icon svg')).not.toBeNull();
      expect(host.querySelector('.stage-node.status-running .node-running-label')?.textContent).toContain('执行中');
      expect(host.querySelector('.node-tag.tag-table')?.textContent?.trim()).toBe('⊞ ads_street_supply');
      expect(host.querySelector('.partial-hint')?.textContent).toContain('已有分项通过核验');
      expect(host.querySelector('.working-bar')?.textContent).toContain('执行进度');

      vi.advanceTimersByTime(1200);
      await nextTick();
      expect(host.querySelector('.working-time')?.textContent).toBe('1.2s');

      host.querySelector<HTMLButtonElement>('.cancel-btn')!.click();
      expect(onCancel).toHaveBeenCalledOnce();
    } finally {
      app.unmount();
      host.remove();
      vi.useRealTimers();
    }
  });

  it('renders 3-KPI strip from explicit highlights and time-series fallback, Apple fault-window Switch in Popover, and human-clock step tag polish', async () => {
    stubCanvasForChatPage();
    const curveRows = Array.from({ length: 96 }, (_, i) => {
      const slot = i + 1;
      return {
        slot,
        time_label: `${String(Math.floor((slot - 1) / 4)).padStart(2, '0')}:${String(((slot - 1) % 4) * 15).padStart(2, '0')}`,
        charge_load_kw: slot === 72 ? 278.4 : slot >= 69 && slot <= 80 ? 185.0 : 52.0,
      };
    });

    const explicitTurn: ChatTurnData = makeAnsweredTurn('t-curve-explicit', {
      mode: 'explore',
      answer: '网格 125_120 全天峰值 278.4 kW 出现在 17:45，17:00–20:00 故障窗口波动显著。',
      chart_type: 'line',
      table: {
        columns: [
          { key: 'slot', label: '时段', role: 'time' },
          { key: 'charge_load_kw', label: '充电负荷', unit: 'kW', role: 'measure' },
        ],
        rows: curveRows,
        row_count: 96,
      },
      chart_spec: {
        mark: 'line',
        encoding: { x: 'slot', y: 'charge_load_kw', color: null },
        unit: 'kW',
        title: '125_120 · 全天充电负荷曲线',
        highlights: [{ field: 'slot', from: 69, to: 80, label: '故障窗口 17:00–20:00' }],
      },
      highlights: [
        { label: '全天峰值', value: '278.4 kW', sub: '17:45' },
        { label: '全天均值', value: '73.1 kW', sub: '96 时段' },
        { label: '峰均比', value: '3.8×', sub: '晚高峰集中' },
      ],
      semantic: {
        metrics: [{ key: 'charge_load_kw', label: '充电负荷', formula: 'charge_load_kw', unit: 'kW' }],
        filters: { date: '2026-09-07', grid_id: '125_120' },
        grain: 'grid_slot',
        tables: ['dws_panel'],
        certified: true,
      },
      steps: [
        {
          stage: 'understand',
          status: 'ok',
          elapsed_ms: 140,
          title: '意图识别与规划',
          tags: ['分时趋势', '独立新问', '2026-09-07', '网格 125_120'],
        },
        {
          stage: 'route',
          status: 'ok',
          elapsed_ms: 8,
          title: '路由与数据源',
          tags: ['受控语义层', '分时趋势', '⊞ dws_panel'],
        },
        {
          stage: 'query',
          status: 'ok',
          elapsed_ms: 88,
          title: '只读查询执行',
          tags: ['MySQL cpw_ro', '96 行'],
        },
        {
          stage: 'analyze',
          status: 'ok',
          elapsed_ms: 3,
          title: '特征提取与自动选图',
          tags: ['折线图', '96 行', '故障窗口标注'],
        },
        {
          stage: 'verify',
          status: 'ok',
          elapsed_ms: 2,
          title: '结果核验',
          tags: ['4/4 项通过', '峰值 slot 72 校验一致'],
        },
      ],
    });

    const fallbackCurveTurn: ChatTurnData = makeAnsweredTurn('t-curve-fallback', {
      mode: 'explore',
      answer: '当日峰值出现在 17:45（第72时段），故障窗口 17:00–20:00（slot 69-80），18:00 (slot 73) 仍有波动，另见第 74 时段变化。',
      chart_type: 'line',
      table: explicitTurn.table,
      chart_spec: explicitTurn.chart_spec,
      highlights: undefined,
      semantic: explicitTurn.semantic,
      steps: [
        ...explicitTurn.steps!.slice(0, 4),
        {
          stage: 'verify',
          status: 'ok',
          elapsed_ms: 2,
          title: '结果核验',
          tags: ['4/4 项通过', '峰值 17:45（第72时段）校验一致'],
        },
      ],
    });

    // Multi-series 192-row table: actual peaks at 204,550.6 kW (17:45), baseline peaks higher at 224,898 kW (18:15)
    const multiSeriesRows: Array<Record<string, unknown>> = [];
    for (let slot = 1; slot <= 96; slot++) {
      multiSeriesRows.push({
        slot,
        series: '实际负荷',
        charge_load_kw: slot === 72 ? 204550.6 : 95000,
      });
      multiSeriesRows.push({
        slot,
        series: '09-02~09-06 基线负荷',
        charge_load_kw: slot === 74 ? 224898.0 : 120000,
      });
    }
    const multiSeriesTurn: ChatTurnData = makeAnsweredTurn('t-curve-multiseries', {
      mode: 'explore',
      answer: '2026-09-07 实际充电负荷峰值 204,550.6 kW 出现在 17:45（第72时段）。',
      chart_type: 'line',
      table: {
        columns: [
          { key: 'slot', label: '时段', role: 'time' },
          { key: 'series', label: '曲线', role: 'dimension' },
          { key: 'charge_load_kw', label: '充电负荷', unit: 'kW', role: 'measure' },
        ],
        rows: multiSeriesRows,
        row_count: 192,
      },
      chart_spec: {
        mark: 'line',
        encoding: { x: 'slot', y: 'charge_load_kw', color: 'series' },
        unit: 'kW',
        title: '2026-09-07 全市充电负荷 vs 基线',
        highlights: [{ field: 'slot', from: 69, to: 80, label: '故障窗口 17:00–20:00' }],
      },
      highlights: undefined,
      semantic: explicitTurn.semantic,
      steps: explicitTurn.steps,
    });

    let callCount = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        const u = String(url);
        if (u.startsWith('/assets/')) {
          return new Response(readFileSync('public' + u, 'utf8'), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (u.includes('/chat/sessions')) {
          return new Response(JSON.stringify({ data: { sessions: [] } }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (u.includes('/chat/turns/')) {
          return new Response(JSON.stringify({ data: { turn: null } }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (u.includes('/history/overview')) {
          return new Response(
            JSON.stringify({
              meta: { request_id: 'ov', status: 'ok', mode: 'real', source: 'm', data_time: null, generated_at: '', stale: false, placeholder: false },
              data: { kpis: [], slot_metrics: {}, grids_with_pile: 0 },
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (u.includes('/history/timeseries')) {
          return new Response(
            JSON.stringify({
              meta: { request_id: 'ts', status: 'ok', mode: 'real', source: 'm', data_time: null, generated_at: '', stale: false, placeholder: false },
              data: { points: [] },
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (u.includes('/history/heatmap')) {
          return new Response(
            JSON.stringify({
              meta: { request_id: 'hm', status: 'ok', mode: 'real', source: 'm', data_time: null, generated_at: '', stale: false, placeholder: false },
              data: { points: [], color_domain: { max: 0 }, unit: 'kW', metric: 'charge_load_kw', mode: 'grid', slot: 0 },
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        callCount += 1;
        const data = {...(callCount === 1 ? explicitTurn : callCount === 2 ? fallbackCurveTurn : multiSeriesTurn), session_id:useChatThreadStore().session};
        return new Response(
          JSON.stringify({
            meta: { request_id: `r-${callCount}`, status: 'ok', mode: 'real', source: 'mysql', data_time: null, generated_at: '', stale: false, placeholder: false },
            data,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }),
    );

    const pinia = createPinia();
    setActivePinia(pinia);
    useDashboardStore(pinia).mockEnabled = false;

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/', name: 'realtime', component: { template: '<div />' } },
        { path: '/realtime', redirect: '/' },
        { path: '/history', name: 'history', component: { template: '<div />' } },
        { path: '/chat', name: 'chat', component: ChatPage },
      ],
    });
    await router.push('/chat');
    await router.isReady();

    const root = document.createElement('div');
    document.body.appendChild(root);
    const app = createApp(ChatPage).use(pinia).use(router);
    app.mount(root);

    try {
      const store = useChatThreadStore(pinia);

      // 1. Explicit result.highlights -> 3-KPI strip renders verbatim
      await store.ask('网格 125_120 在 2026-09-07 全天各时段的充电负荷曲线是怎样的？');
      await nextTick();

      const explicitStrip = root.querySelectorAll('[data-testid="kpi-highlight-strip"] .kpi-highlight-item');
      expect(explicitStrip).toHaveLength(3);
      expect(explicitStrip[0].textContent).toContain('全天峰值');
      expect(explicitStrip[0].textContent).toContain('278.4 kW');
      expect(explicitStrip[0].textContent).toContain('17:45');
      expect(explicitStrip[1].textContent).toContain('73.1 kW');
      expect(explicitStrip[2].textContent).toContain('3.8×');
      expect(explicitStrip[2].textContent).toContain('晚高峰集中');

      // Expand reasoning chain -> verify human clock normalization (slot 72 -> 17:45) and cross-step deduplication
      const turnEl = root.querySelector<HTMLElement>('article.timeline-turn[data-turn-id="t-curve-explicit"]')!;
      turnEl.querySelector<HTMLButtonElement>('.steps-collapsed-pill')!.click();
      await nextTick();
      const expandedText = turnEl.querySelector('.steps-expanded')?.textContent ?? '';
      expect(expandedText).toContain('17:45');
      expect(expandedText).toContain('故障窗口 17:00–20:00');
      expect(expandedText).not.toMatch(/\bslot\s*72\b/i);
      const stepCards = turnEl.querySelectorAll('.steps-expanded .step-item');
      // Analyze step suppresses duplicate "96 行" already shown in query step
      expect(stepCards[2].textContent).toContain('96 行');
      expect(stepCards[3].textContent).not.toContain('96 行');

      // Open frosted-glass Popover -> verify Apple green pill Switch for fault window toggles cleanly
      root.querySelector<HTMLButtonElement>('[data-testid="config-popover-btn"]')!.click();
      await nextTick();
      const faultSwitch = root.querySelector<HTMLButtonElement>('[data-testid="fault-window-switch"]')!;
      expect(faultSwitch).not.toBeNull();
      expect(faultSwitch.getAttribute('role')).toBe('switch');
      expect(faultSwitch.getAttribute('aria-checked')).toBe('true');

      faultSwitch.click();
      await nextTick();
      expect(faultSwitch.getAttribute('aria-checked')).toBe('false');
      expect(store.nodes['t-curve-explicit'].view?.fault).toBe(false);

      // 2. Ask Turn 2 with omitted highlights -> frontend fallback computes 3-KPI strip & deduplicates "17:45（第72时段）" -> "17:45"
      await store.ask('再看一次同网格曲线');
      await nextTick();
      const fallbackStrip = root.querySelectorAll('[data-testid="kpi-highlight-strip"] .kpi-highlight-item');
      expect(fallbackStrip).toHaveLength(3);
      expect(fallbackStrip[0].textContent).toContain('全天峰值');
      expect(fallbackStrip[0].textContent).toContain('278.4 kW');
      expect(fallbackStrip[0].textContent).toContain('17:45');
      expect(fallbackStrip[1].textContent).toContain('全天均值');
      expect(fallbackStrip[2].textContent).toContain('峰均比');
      expect(fallbackStrip[2].textContent).toContain('晚高峰集中');

      const conclusionText = root.querySelector('.conclusion-text')?.textContent ?? '';
      expect(conclusionText).toContain('17:45');
      expect(conclusionText).toContain('18:00');
      expect(conclusionText).toContain('18:15');
      expect(conclusionText).not.toContain('17:45（17:45）');
      expect(conclusionText).not.toContain('18:00 (18:00)');
      expect(conclusionText).not.toMatch(/第\s*\d+\s*时段|\bslot\s*\d+/i);

      // Step tag deduplication: "峰值 17:45（第72时段）校验一致" -> "峰值 17:45 校验一致" (never 17:45（17:45）)
      const turn2El = root.querySelector<HTMLElement>('article.timeline-turn[data-turn-id="t-curve-fallback"]')!;
      turn2El.querySelector<HTMLButtonElement>('.steps-collapsed-pill')!.click();
      await nextTick();
      const turn2StepsText = turn2El.querySelector('.steps-expanded')?.textContent ?? '';
      expect(turn2StepsText).toContain('17:45');
      expect(turn2StepsText).not.toContain('17:45（17:45）');
      expect(turn2StepsText).not.toContain('第72时段');

      // 3. Multi-series 192-row turn -> fallback 3-KPI selects primary "实际负荷" series (204,550.6 kW @ 17:45), NOT baseline (224,898 kW @ 18:15)
      await store.ask('9月7日全市负荷与基线对比');
      await nextTick();
      const multiStrip = root.querySelectorAll('[data-testid="kpi-highlight-strip"] .kpi-highlight-item');
      expect(multiStrip).toHaveLength(3);
      expect(multiStrip[0].textContent).toContain('全天峰值');
      expect(multiStrip[0].textContent).toContain('204,550.6');
      expect(multiStrip[0].textContent).toContain('17:45');
      expect(multiStrip[0].textContent).not.toContain('224,898');
      expect(multiStrip[0].textContent).not.toContain('18:15');
      expect(root.querySelector('.conclusion-text')?.textContent).not.toContain('17:45（17:45）');
    } finally {
      app.unmount();
      root.remove();
    }
  });

  it('renders unified UX: no mode toggle/quote bar, verified partial before final, inline KPI strip, top-5 overflow footer, multi-output inline tabs, and clean next-turn payloads', async () => {
    stubCanvasForChatPage();
    const postedBodies: Record<string, unknown>[] = [];
    let emitDelta2!: () => void;
    let emitReplace!: () => void;
    let finishStream!: () => void;

    const multiTurn: ChatTurnData = makeAnsweredTurn('t-multi', {
      answer: '长海路街道 19:30 实测负荷较前五天同期下降 4.18%，下一时段三条预测均未超 90% 过载阈值。',
      primary_output_id: 'comparison',
      outputs: [
        {
          output_id: 'comparison',
          title: '同期对比',
          status: 'ok',
          query_method: 'analysis',
          answer: '19:30 实测负荷较前五天同期下降 4.18%。',
          sources: [{ name: 'dws_panel', mode: 'real' }],
          trace: [],
          link: { page: 'history', date: '2026-09-07', slot: 79, focus: '杨浦区', street: '长海路街道' },
          facts: { days: 5, change_pct: -4.18, direction: '下降' },
          table: {
            columns: [
              { key: 'date', label: '日期', role: 'time' },
              { key: 'charge_load_kw', label: '充电负荷', unit: 'kW', role: 'measure' },
            ],
            rows: [
              { date: '2026-09-02', charge_load_kw: 239 },
              { date: '2026-09-03', charge_load_kw: 233 },
              { date: '2026-09-04', charge_load_kw: 247 },
              { date: '2026-09-05', charge_load_kw: 240 },
              { date: '2026-09-06', charge_load_kw: 237 },
              { date: '2026-09-07', charge_load_kw: 212 },
            ],
            row_count: 6,
          },
          chart_spec: {
            mark: 'line',
            encoding: { x: 'date', y: 'charge_load_kw' },
            unit: 'kW',
            title: '长海路街道同期负荷对比',
          },
        },
        {
          output_id: 'risk',
          title: '预测风险',
          status: 'ok',
          query_method: 'analysis',
          answer: '下一时段未预测到过载。',
          sources: [{ name: 'ads_forecast', mode: 'real' }],
          trace: [],
          link: { page: 'forecast', date: '2026-09-07', slot: 80, focus: '杨浦区', street: '长海路街道' },
          facts: { overload_count: 0, queue_count: 0 },
          table: {
            columns: [
              { key: 'grid_id', label: '网格', role: 'dimension' },
              { key: 'load_pct', label: '预测负载率', unit: '%', role: 'measure' },
            ],
            rows: [
              { grid_id: '110_122', load_pct: 68 },
              { grid_id: '111_122', load_pct: 74 },
              { grid_id: '112_122', load_pct: 82 },
            ],
            row_count: 3,
          },
          chart_spec: {
            mark: 'table',
            encoding: { x: 'grid_id', y: 'load_pct' },
            unit: '%',
            title: '下一时段预测风险',
          },
        },
      ],
    });

    const singleKpiTurn: ChatTurnData = makeAnsweredTurn('t-kpi', {
      answer: '全市共有 65,341 根充电桩，覆盖 5,000 个有桩网格。',
      chart_type: 'single',
      table: {
        columns: [
          { key: 'scope', label: '范围', role: 'dimension' },
          { key: 'pile_count', label: '充电桩数', unit: '根', role: 'measure' },
        ],
        rows: [{ scope: '全市', pile_count: 65341 }],
        row_count: 1,
      },
      chart_spec: {
        mark: 'kpi',
        encoding: { x: 'scope', y: 'pile_count' },
        unit: '根',
        title: '全市充电桩总数',
      },
    });

    const line = (ev: unknown) => JSON.stringify(ev) + '\n';
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        const u = String(url);
        if (u.startsWith('/assets/')) {
          return new Response(readFileSync('public' + u, 'utf8'), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (u.includes('/chat/sessions')) {
          return Response.json({ data: { sessions: [] } });
        }
        if (u.includes('/chat/turns/')) {
          return Response.json({ data: { turn: null } });
        }
        if (u.includes('/history/overview')) {
          return Response.json({ data: { kpis: [], slot_metrics: {}, grids_with_pile: 0 } });
        }
        if (u.includes('/history/timeseries')) {
          return Response.json({ data: { points: [] } });
        }
        if (u.includes('/history/heatmap')) {
          return Response.json({
            data: { points: [], color_domain: { max: 0 }, unit: 'kW', metric: 'charge_load_kw', mode: 'grid', slot: 0 },
          });
        }
        const body = JSON.parse(String(init?.body || '{}'));
        postedBodies.push(body);

        if (postedBodies.length === 1) {
          return new Response(
            new ReadableStream<Uint8Array>({
              start(controller) {
                const enc = new TextEncoder();
                controller.enqueue(
                  enc.encode(
                    line({ type: 'start', request_id: 'r1', session_id: body.session_id, turn_id: 't-multi' }) +
                      line({ type: 'step', stage: 'main_plan', role: 'main', status: 'ok', title: '主 Agent 理解与规划' }) +
                      line({ type: 'partial', output: multiTurn.outputs![0] }) +
                      line({ type: 'answer_delta', delta: '长海路街道 19:30 实测负荷' }),
                  ),
                );
                emitDelta2 = () => controller.enqueue(enc.encode(line({ type: 'answer_delta', delta: '较前五天下降 99%' })));
                emitReplace = () =>
                  controller.enqueue(
                    enc.encode(
                      line({
                        type: 'answer_replace',
                        answer: multiTurn.answer,
                      }),
                    ),
                  );
                finishStream = () => {
                  controller.enqueue(enc.encode(line({ type: 'final', meta: { request_id:'r1', mode:'real' }, data: {...multiTurn,session_id:body.session_id} })));
                  controller.close();
                };
              },
            }),
            { status: 200, headers: { 'Content-Type': 'application/x-ndjson' } },
          );
        }

        return Response.json({ data: {...singleKpiTurn,session_id:body.session_id} });
      }),
    );

    const pinia = createPinia();
    setActivePinia(pinia);
    useDashboardStore(pinia).mockEnabled = false;

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/', name: 'realtime', component: { template: '<div />' } },
        { path: '/realtime', redirect: '/' },
        { path: '/history', name: 'history', component: { template: '<div />' } },
        { path: '/chat', name: 'chat', component: ChatPage },
      ],
    });
    await router.push('/chat');
    await router.isReady();

    const root = document.createElement('div');
    document.body.appendChild(root);
    const app = createApp(ChatPage).use(pinia).use(router);
    app.mount(root);

    try {
      const store = useChatThreadStore(pinia);

      const pendingTurn = store.ask('长海路街道最新负荷比前五天同期怎样？下个时段有风险吗？');
      await vi.waitFor(() =>
        expect(root.querySelector('[data-testid="verified-answer"]')?.textContent).toContain('较前五天同期下降 4.18%'),
      );
      emitDelta2();
      await nextTick();
      expect(root.textContent).not.toContain('较前五天下降 99%');
      emitReplace();
      await nextTick();
      expect(root.querySelector('[data-testid="streaming-answer-draft"]')).toBeNull();
      expect(root.querySelector('[data-testid="verified-answer"]')?.textContent).not.toContain('三条预测');
      finishStream();
      await pendingTurn;
      await nextTick();

      // Verify NO mode toggle, NO quote bar, NO 追问此项, NO 严格/自动 badge
      expect(root.querySelector('.mode-toggle')).toBeNull();
      expect(root.querySelector('.reply-target')).toBeNull();
      expect(root.querySelector('.reask-auto')).toBeNull();
      expect(root.querySelector('.output-summary')?.textContent).not.toContain('追问此项');
      expect(root.querySelector('.output-summary')?.textContent).not.toContain('严格');
      expect(root.querySelector('.output-summary')?.textContent).not.toContain('自动');

      // Multi-output turn renders full answer + top-5 compact table with 6-row overflow footer + inline switcher tabs
      const turn1El = root.querySelector<HTMLElement>('article.timeline-turn[data-turn-id="t-multi"]')!;
      expect(turn1El.querySelector('[data-testid="turn-full-answer"]')?.textContent).toContain('下一时段三条预测均未超 90% 过载阈值');
      expect(turn1El.querySelectorAll('[data-testid="inline-compact-table"] tbody tr')).toHaveLength(5);
      expect(turn1El.querySelector('[data-testid="inline-table-more"]')?.textContent).toContain('共 6 行 · 查看完整图表与明细');

      // Click inline "预测风险" tab -> previews 3-row risk table inline AND syncs right workbench
      const riskTab = turn1El.querySelector<HTMLButtonElement>('[data-testid="inline-output-tabs"] button[data-output-id="risk"]')!;
      riskTab.click();
      await nextTick();
      expect(turn1El.querySelectorAll('[data-testid="inline-compact-table"] tbody tr')).toHaveLength(3);
      expect(turn1El.querySelector('[data-testid="inline-compact-table"]')?.textContent).toContain('68%');
      expect(turn1El.querySelector('[data-testid="inline-table-more"]')).toBeNull();
      expect(root.querySelector('.studio-title')?.textContent).toContain('下一时段预测风险');

      // Turn 2: single-value KPI strip (1 row, 1 measure)
      await store.ask('全市有多少根充电桩？');
      await nextTick();
      const turn2El = root.querySelector<HTMLElement>('article.timeline-turn[data-turn-id="t-kpi"]')!;
      expect(turn2El.querySelector('[data-testid="inline-kpi-strip"]')).not.toBeNull();
      expect(turn2El.querySelector('[data-testid="inline-kpi-strip"]')?.textContent).toContain('65,341');
      expect(turn2El.querySelector('[data-testid="inline-kpi-strip"]')?.textContent).toContain('根');
      expect(turn2El.querySelector('[data-testid="inline-compact-table"]')).toBeNull();

      // Clicking Turn 1 only focuses right workbench; Turn 3 request payload stays clean & unaffected
      turn1El.querySelector<HTMLElement>('.result-card')!.click();
      await nextTick();
      expect(store.activeId).toBe('t-multi');
      expect(root.querySelector('.studio-title')?.textContent).toContain('下一时段预测风险');

      await store.ask('再看一次总数');
      expect(postedBodies).toHaveLength(3);
      for (const reqBody of postedBodies) {
        expect(reqBody).not.toHaveProperty('parent_turn_id');
        expect(reqBody).not.toHaveProperty('parent_output_id');
        expect(reqBody).not.toHaveProperty('mode');
      }
      expect(postedBodies[2]).toEqual({
        session_id: store.session,
        message: '再看一次总数',
        context: {},
      });
    } finally {
      app.unmount();
      root.remove();
    }
  });
});
