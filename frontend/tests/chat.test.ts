// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { createApp, nextTick } from 'vue';
import { createMemoryHistory, createRouter } from 'vue-router';
import { existsSync, readFileSync } from 'node:fs';
import { parseNdjsonStream, streamChatTurn } from '../src/api/chat';
import type { ChatStreamEvent, ChatTurnData, ChartSpec, ResultTable } from '../src/api/models';
import { useDashboardStore } from '../src/stores/dashboard';
import { useChatThreadStore } from '../src/stores/chatThread';
import { getMarkCompatibility } from '../src/pages/chat/charting/compat';
import { applyViewTransform } from '../src/pages/chat/charting/transform';
import { buildEChartsOption } from '../src/pages/chat/charting/echartsOption';
import { buildCsvContent } from '../src/pages/chat/charting/export';
import { WARM_THEME_COLORS } from '../src/pages/chat/charting/theme';
import AgentPausePanel from '../src/pages/chat/components/AgentPausePanel.vue';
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

    const data = makeAnsweredTurn('json-turn');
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
  it('supports Data Thread fork + parentId branching and refuses node insertion on clarify', async () => {
    setActivePinia(createPinia());
    const dashboard = useDashboardStore();
    dashboard.mockEnabled = false;

    let callIdx = 0;
    const responses: ChatTurnData[] = [
      makeAnsweredTurn('t1', {
        answer: 't1 回答',
        link: { page: 'history', date: '2026-09-07', slot: 73, focus: '杨浦区', street: '长海路街道' },
      }),
      makeAnsweredTurn('t2', { answer: 't2 回答', parent_turn_id: 't1' }),
      makeAnsweredTurn('t3', { answer: 't3 分叉回答', parent_turn_id: 't1' }),
      {
        turn_id: 't-clarify',
        session_id: 'sess-1',
        status: 'clarify',
        mode: 'strict',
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
        const data = responses[callIdx++];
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
    expect(store.nodes.t2.parentId).toBe('t1');

    // Fork from t1 -> next ask becomes sibling of t2 under t1
    store.fork('t1');
    expect(store.activeId).toBe('t1');

    await store.ask('问题3（分叉）');
    expect(store.activeId).toBe('t3');
    expect(store.nodes.t3.parentId).toBe('t1');
    expect(store.children('t1').map((n) => n.id)).toEqual(['t2', 't3']);
    expect(store.path('t3').map((n) => n.id)).toEqual(['t1', 't3']);
    expect(store.tree().map((n) => n.id)).toEqual(['t1', 't2', 't3']);

    // Clarify does not insert a TurnNode and blocks ask() while paused
    await store.ask('杨浦区的负荷是多少？');
    expect(store.pause?.turnId).toBe('t-clarify');
    expect(store.nodes['t-clarify']).toBeUndefined();
    expect(Object.keys(store.nodes)).toHaveLength(3);

    const blocked = await store.ask('暂停期间不应发送');
    expect(blocked).toBeNull();
  });

  it('retains latest 30 turns + favorites + all ancestors on persistence, and migrates legacy keys', () => {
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

    // 3. Create 35 nodes in demo storage:
    // n1 (root) -> n2 (favorite) -> n3..n35 (independent chain)
    store.nodes = {};
    store.order = [];
    store.nodes['n1'] = {
      id: 'n1',
      session: store.session,
      parentId: null,
      question: '祖先节点',
      result: makeAnsweredTurn('n1'),
      date: '2026-09-07',
      mode: 'strict',
      favorite: false,
      time: '09:00',
    };
    store.order.push('n1');

    store.nodes['n2'] = {
      id: 'n2',
      session: store.session,
      parentId: 'n1',
      question: '收藏节点',
      result: makeAnsweredTurn('n2'),
      date: '2026-09-07',
      mode: 'strict',
      favorite: true,
      time: '09:01',
    };
    store.order.push('n2');

    for (let i = 3; i <= 35; i++) {
      const id = `n${i}`;
      store.nodes[id] = {
        id,
        session: store.session,
        parentId: i > 6 ? `n${i - 1}` : null,
        question: `问题 ${i}`,
        result: makeAnsweredTurn(id),
        date: '2026-09-07',
        mode: 'strict',
        favorite: false,
        time: '09:05',
      };
      store.order.push(id);
    }

    store.activeId = 'n35';
    store.persist();

    // n6..n35 are latest 30; n2 is favorite; n1 is ancestor of n2; n3..n5 are evicted
    expect(store.nodes['n1']).toBeDefined();
    expect(store.nodes['n2']).toBeDefined();
    expect(store.nodes['n3']).toBeUndefined();
    expect(store.nodes['n5']).toBeUndefined();
    expect(store.nodes['n6']).toBeDefined();
    expect(store.nodes['n35']).toBeDefined();

    // Reload from demo storage and ensure api storage remained isolated
    const persistedDemo = JSON.parse(localStorage.getItem('evcharging.chatThread.v2.demo')!);
    expect(persistedDemo.nodes['n1']).toBeDefined();
    expect(persistedDemo.nodes['n2']).toBeDefined();
    expect(persistedDemo.nodes['n3']).toBeUndefined();

    dashboard.mockEnabled = false;
    store.syncModeStorage();
    expect(store.nodes['leg-1']).toBeDefined();
    expect(store.nodes['n35']).toBeUndefined();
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
        const body = JSON.parse(String(init?.body || '{}'));
        requests.push({ message: body.message, resume: body.resume ?? null });

        const data: ChatTurnData = body.resume
          ? makeAnsweredTurn('turn-resumed', {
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

      await vi.waitFor(() => expect(root.querySelector('.conclusion')?.textContent).toContain('12,345'));
      expect(store.pause).toBeNull();
      expect(store.nodes['turn-resumed']).toBeDefined();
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
      await vi.waitFor(() => expect(root1.querySelector('.conclusion')?.textContent).toContain('演示回答 111'));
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
      await vi.waitFor(() => expect(root2.querySelector('.conclusion')?.textContent).toContain('真实回答 222'));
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

  it('updates preview chart view cleanly when clicking ChartVariantStrip during initial auto-preview (activeId === "")', async () => {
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
            curves: { city: Array.from({ length: 96 }, (_, i) => [1000 + i * 10, 50]) },
            groups: [],
            quality: { missing: 0, all_missing: 0 },
          };
          const body = existsSync('.' + u) ? readFileSync('.' + u, 'utf8') : JSON.stringify(fallbackDay);
          return new Response(body, { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        return new Response(JSON.stringify({}), { status: 404 });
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

    const root = document.createElement('div');
    document.body.appendChild(root);
    const app = createApp(ChatPage).use(pinia).use(router);
    app.mount(root);

    try {
      const store = useChatThreadStore(pinia);
      await vi.waitFor(() =>
        expect(root.querySelector('.result-chart .variant-strip')).not.toBeNull(),
      );
      expect(store.activeId).toBe('');
      expect(store.preview).not.toBeNull();

      const findVariantBtn = (label: string) =>
        Array.from(root.querySelectorAll<HTMLButtonElement>('.result-chart .variant-strip button')).find(
          (b) => b.textContent?.trim() === label,
        );

      expect(findVariantBtn('面积图')?.getAttribute('aria-pressed')).toBe('true');

      // Switch preview to 折线图
      findVariantBtn('折线图')!.click();
      await nextTick();
      expect(findVariantBtn('折线图')?.getAttribute('aria-pressed')).toBe('true');
      expect(findVariantBtn('面积图')?.getAttribute('aria-pressed')).toBe('false');
      expect(store.activeId).toBe('');

      // Switch preview to 数据表 and verify DataTable renders
      findVariantBtn('数据表')!.click();
      await nextTick();
      expect(findVariantBtn('数据表')?.getAttribute('aria-pressed')).toBe('true');
      expect(root.querySelector('.result-chart .data-table')).not.toBeNull();
    } finally {
      app.unmount();
      root.remove();
    }
  });
});
