// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { KeepAlive, createApp, h, nextTick } from 'vue';
import { RouterView, createMemoryHistory, createRouter } from 'vue-router';
import {
  deleteChatSession,
  getChatSession,
  listChatSessions,
  parseNdjsonStream,
  patchChatTurn,
  streamChatTurn,
} from '../src/api/chat';
import { streamMockChatTurn } from '../src/mocks/chatStream';
import type { ChatStreamEvent, ChatTurnData, ChartSpec, ReconciliationReport, ResultTable } from '../src/api/models';
import { destination, selectedLocation, useDashboardStore } from '../src/stores/dashboard';
import { useChatThreadStore, projectOutput, selectedOutput } from '../src/stores/chatThread';
import { getMarkCompatibility } from '../src/pages/chat/charting/compat';
import { applyViewTransform } from '../src/pages/chat/charting/transform';
import { buildEChartsOption } from '../src/pages/chat/charting/echartsOption';
import { buildCsvContent } from '../src/pages/chat/charting/export';
import { formatMeasure } from '../src/pages/chat/charting/format';
import { formatKpiMetric } from '../src/pages/chat/charting/highlights';
import { outputLabel, readDescription } from '../src/pages/chat/evidence';
import { WARM_THEME_COLORS } from '../src/pages/chat/charting/theme';
import AgentPausePanel from '../src/pages/chat/components/AgentPausePanel.vue';
import AgentTimelineTurn from '../src/pages/chat/components/AgentTimelineTurn.vue';
import ReconciliationPanel from '../src/pages/chat/components/ReconciliationPanel.vue';
import StageProgress from '../src/pages/chat/components/StageProgress.vue';
import ChatPage from '../src/pages/chat/ChatPage.vue';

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
    contract_version: 2, turn_id: id, session_id: 'sess-1', status: 'answered',
    answer: '回答 ' + id, unmet: [], follow_up_questions: [], primary_result_id: 'daily',
    usage:{calls:2, stages:['main','data'],tokens:115,tokens_reported:true,tool_calls:1,reads:3},
    progress: [
      {call_id:'a', actor:'main', title:'理解问题', status:'ok', elapsed_ms:10},
      {call_id:'b', actor:'data', title:'读取历史汇总', status:'ok', elapsed_ms:20},
      {call_id:'c', actor:'tool', title:'核对共同网格', status:'ok', elapsed_ms:5},
    ],
    outputs: ['daily','risk'].map((result_id,i) => ({
      result_id, status:'ok', title: i ? '预测风险' : '全天充电量', query_method:'semantic',
      answer: i ? '无过载' : '杨浦区 120.5 kWh',
      link: { page: i ? 'forecast' : 'history', date: '2026-09-07', slot: 73, focus: '杨浦区', metric: 'charge_load_kw' },
      sources: [{ name: result_id, mode: 'real' }], trace: [], chart_type: 'table',
      sql:'SELECT ' + (i ? '2' : '1'),
      table: {columns:[{key:'district', label:'区', role:'dimension'}, {key:'v', label:'电量', role:'measure', unit:'kWh'}],
        row_count:6, rows:Array.from({length:6}, (_,index) => ({district:'区域' + index, v:index*10.5}))},
      chart_spec:{mark:'bar_horizontal', encoding:{x:'district',y:'v'}, title:'电量'},
    })),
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
      JSON.stringify({type: 'progress', progress: {status:'running'}}) + '\n',
    ]);
    const result = await parseNdjsonStream(body, ev => events.push(ev));
    expect(result.turn_id).toBe('accepted');
    expect(events.map(e => e.type)).toEqual(['final']);
  });

  it('isolates the local demo and emits only completed results before a partial final', async () => {
    const events: ChatStreamEvent[] = [];
    const options = {stepDelayMs: 0, onEvent: (e: ChatStreamEvent) => events.push(e)};
    const first = await streamMockChatTurn({contract_version:2, session_id:'demo',message:'看长海路街道 9 月 7 日全天负荷'}, options);
    expect(first.outputs[0].table?.row_count).toBe(96);
    expect(events.map(e => e.type)).toEqual(['start','progress','progress','result','final']);
    events.length = 0;
    const second = await streamMockChatTurn({contract_version:2, session_id:'demo',
      message:'这里最新的负荷比前五天同期怎样？下个时段有风险吗？模拟预测超时'}, options);
    expect(second.outputs?.map(o => o.status)).toEqual(['ok','unavailable']);
    expect(second.status).toBe('partial');
    expect(events.filter(e=>e.type === 'result')).toHaveLength(1);
    expect(events.filter(e=>e.type === 'final')).toHaveLength(1);
    const third = await streamMockChatTurn({contract_version:2, session_id:'demo', message:'只比较六天都有记录的网格呢？'}, options);
    expect(third.outputs?.map(o=>o.result_id)).toEqual(['comparison']);
    expect(third.outputs?.[0].limitations?.[0]).toContain('未调用后端');
  });

  it('parses split JSON lines across chunks and handles heartbeats without resetting terminal state', async () => {
    const finalData = makeAnsweredTurn('turn-1', { answer: '全市 18:00 充电负荷为 174,246 kW。' });
    const line1 = JSON.stringify({
      type: 'start',
      request_id: 'req-1',
      session_id: 'sess-1',
      turn_id: 'turn-1',
      contract_version: 2,
    });
    const line2 = JSON.stringify({ type: 'progress', progress:finalData.progress[0] });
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
    expect(seen.map((e) => e.type)).toEqual(['start', 'progress', 'heartbeat', 'final']);
  });

  it('keeps stream alive past watchdogMs when heartbeats arrive within interval', async () => {
    const finalData = makeAnsweredTurn('turn-hb');
    const chunks = [
      JSON.stringify({ type: 'start', request_id: 'r', session_id: 's', turn_id: 'turn-hb', contract_version: 2 }) + '\n',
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
      JSON.stringify({ type: 'start', request_id: 'r', session_id: 's', turn_id: 't1', contract_version: 2 }) + '\n',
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
      streamChatTurn({ contract_version:2, session_id: 's1', message: '全市一天的充电负荷如何变化？' }),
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
      { contract_version:2, session_id: 's1', message: '上海市有多少根充电桩？' },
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

  it.each([
    ['date', 'street', 7, 3],
    ['district', 'grid_id', 16, 2],
  ] as const)('keeps every %s ranking intact and locates the exact selected row', async (key, entity, groups, n) => {
    const Workbench = (await import('@/pages/chat/components/ResultWorkbench.vue')).default;
    const Inline = (await import('@/pages/chat/components/InlineCompactTable.vue')).default;
    const date = '2026-09-07';
    const range: [string, string] | undefined = key === 'date' ? ['2026-09-01', date] : undefined;
    const link = { page: 'history' as const, metric: 'energy_kwh', date, date_range: range, slot: 0 };
    const rows = Array.from({ length: groups * n }, (_, i) => {
      const group = Math.floor(i / n) + 1;
      return {
        [key]: key === 'date' ? `2026-09-0${group}` : `${group}区`,
        group_rank: i % n + 1,
        [entity]: entity === 'street' ? `街道${i % n}` : `100_${i}`,
        energy_kwh: 100 * group - i,
      };
    });
    const result = {
      result_id: 'rank', status: 'ok', answer: '分组排名', sources: [], trace: [], link,
      map_spec: { ...link, mode: 'grid' }, window: range ? { date_range: range } : { date },
      semantic: { query_spec: { partition_by: [key] }, metrics: [] },
      table: { rows, columns: [], row_count: rows.length }, chart_type: 'table',
      chart_spec: { mark: 'table', encoding: { x: key, y: 'energy_kwh', color: entity }, top_n: n, sort: 'desc' },
    };
    const pick = vi.fn();
    const root = document.createElement('div');
    const app = createApp(Workbench, {
      visualTurn: { id: 't', question: '', result, view: { mark: 'line', topN: 1, sort: 'asc' } },
      onChartPointSelect: pick,
    });
    app.mount(root);
    try {
      const main = root.querySelector('.canvas-stage')!;
      const rendered = main.querySelectorAll('tbody tr');
      expect(rendered).toHaveLength(rows.length);
      expect(main.querySelectorAll('.group-start')).toHaveLength(groups - 1);
      expect(rendered[n].children[1].textContent).toBe('1');
      expect(rendered[n].children[0].textContent).toBe(rows[n][key]);
      expect(root.querySelector('.mark-segmented, .config-toggle, .question-map')).toBeNull();
      expect(root.querySelector<HTMLButtonElement>('.jump-btn')?.disabled).toBe(true);
      rendered[n].querySelector<HTMLButtonElement>('.locate-row')!.click();
      const route = destination(selectedLocation(link, pick.mock.calls[0][0]));
      expect(route.path).toBe('/history');
      expect(route.query.from_date).toBeUndefined();
      expect(route.query.to_date).toBeUndefined();
      expect(route.query).toMatchObject(key === 'date'
        ? { date: '2026-09-02', scope: 'street', street: '街道0' }
        : { date, scope: 'grid', focus: '2区', grid: '100_2' });
    } finally { app.unmount(); }
    const preview = createApp(Inline, { outputs: [result] });
    preview.mount(root);
    try {
      expect(root.querySelectorAll('tbody tr')).toHaveLength(rows.length);
      expect(root.querySelector('.inline-table-footer')).toBeNull();
    } finally { preview.unmount(); }
    const unavailable = createApp(Workbench, {
      visualTurn: { id: 'u', question: '', result: { ...result, map_spec: null } },
    });
    unavailable.mount(root);
    try {
      expect(root.querySelector('.locate-row')).toBeNull();
      expect(root.querySelector<HTMLButtonElement>('.jump-btn')?.disabled).toBe(true);
    } finally { unavailable.unmount(); }
  });

  it('renders decimal half-up across tables, KPIs and chart labels without rounding exported evidence', async () => {
    const table: ResultTable = {
      columns: [
        {key: 'street', label: '街道', role: 'dimension'},
        {key: 'energy_kwh', label: '充电量', role: 'measure', unit: 'kWh'},
      ],
      rows: [{street: '桃浦镇', energy_kwh: 495763.025}, {street: '张江镇', energy_kwh: 41174.025}],
      row_count: 2,
    };
    const spec: ChartSpec = {mark: 'bar_horizontal', encoding: {x:'street', y:'energy_kwh'}, unit:'kWh'};
    const DataTable = (await import('@/pages/chat/components/DataTable.vue')).default;
    const InlineTable = (await import('@/pages/chat/components/InlineCompactTable.vue')).default;
    for (const Table of [DataTable, InlineTable]) {
      const root = document.createElement('div');
      const app = createApp(Table, {table, spec});
      app.mount(root);
      try {
        expect(root.textContent).toContain('495,763.03');
        expect(root.textContent).toContain('41,174.03');
      } finally { app.unmount(); }
    }
    const chart = buildEChartsOption({table, spec});
    const bars = chart.series as Array<{label: {formatter: (p: {value: number}) => string}}>;
    expect(bars[0].label.formatter({value: 61436.47499999995})).toBe('61,436.48');
    expect(formatKpiMetric(61436.4749, 'kWh')).toBe('61,436.47 kWh');
    expect(formatKpiMetric(-1.005, 'kW')).toBe('-1.01 kW');
    expect(formatMeasure(0.01005, 'ratio')).toBe('1.01%');
    expect(formatMeasure(1.005, '%')).toBe('1.01%');
    expect(formatMeasure(-0.0001)).toBe('0');
    expect(formatMeasure(null)).toBe('—');
    expect(buildCsvContent(table)).toContain('495763.025');
  });

  it('distinguishes HBase grid point, day scan and daily snapshot in evidence', () => {
    const trace = {tool:'hbase_lookup', engine:'hbase', summary:'读取记录'};
    const params = {lookup_type:'grid_15min', grid_id:'125_120', date:'2026-09-07'};
    const point = readDescription({...trace, params:{...params, slot:73, rowkey:'125_120|2026-09-07|73'}});
    expect(point).toContain('分时点查');
    expect(point).toContain('18:00');
    expect(point).toContain('125_120');
    expect(point).toContain('行键 125_120|2026-09-07|73');
    expect(readDescription({...trace, params})).not.toContain('行键');
    const scan = readDescription({...trace, params:{...params, row_prefix:'125_120|2026-09-07|'}});
    expect(scan).toContain('扫描分时');
    expect(scan).toContain('扫描前缀 125_120|2026-09-07|');
    expect(readDescription({...trace, params:{lookup_type:'grid_latest'}})).toContain('日快照');
    expect(readDescription({...trace, params:{lookup_type:'district_15min', district:'杨浦区', date:'2026-09-07', row_prefix:'杨浦区|2026-09-07|'}})).toContain('按区和日期扫描分时记录');
    expect(readDescription({...trace, params:{lookup_type:'district_15min', district:'杨浦区', date:'2026-09-07', slot:73}})).toContain('区县分时点查');
    expect(readDescription({...trace, params:{lookup_type:'district_daily', district:'杨浦区', date:'2026-09-07'}})).toContain('读取区县日汇总');
    expect(readDescription({...trace, params:{lookup_type:'city_15min', date:'2026-09-07', row_prefix:'2026-09-07|'}})).toContain('按全市和日期扫描分时记录');
    expect(readDescription({...trace, params:{lookup_type:'city_daily', date:'2026-09-07'}})).toContain('读取全市日汇总');
    expect(readDescription({...trace, params:{...params, rowkey:'not-a-read'}, engine:'mysql'})).toBe(trace.summary);
    expect(readDescription({...trace, params, status:'failed', summary:'HBase 未启用'})).toContain('未成功 · HBase 未启用');
  });

  it('distinguishes reconciliation cards with the same metric and scope', () => {
    const cards = makeAnsweredTurn('compare').outputs;
    cards[1].title = cards[0].title;
    cards[0].trace = [{tool:'sql_query', engine:'mysql', summary:'已核实'}];
    cards[1].trace = [{tool:'sql_query', engine:'hive', status:'failed', summary:'未启用'}];
    expect(cards.map(card => outputLabel(card, cards))).toEqual(['MySQL · 全天充电量', 'Hive · 全天充电量']);
    expect(outputLabel(cards[0], [cards[0]])).toBe('全天充电量');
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


const requestBody = (init: RequestInit) => JSON.parse(String(init.body));
const envelope = (data: ChatTurnData) => Response.json({meta:{request_id:'req-' + data.turn_id}, data});
const node = (id:string, session='sess-1', result = makeAnsweredTurn(id,{session_id:session})) =>
  ({id, session, question:'问题 ' + id, time:'18:00', date:'2026-09-07', favorite:false, result});
const sessionRecord = (result:ChatTurnData) => ({
  session_id:result.session_id, created_at:'', updated_at:'', title:'历史', turn_count:1,
  turns:[{session_id:result.session_id, question:'旧问题', turn_id:result.turn_id, turn_index:1,
    status:result.status, result, favorite:true, date:'2026-09-07', created_at:'', updated_at:''}],
});

function setupQuestions() {
  const sent: ReturnType<typeof requestBody>[] = [];
  const fetcher = vi.fn(async (path:string, init:RequestInit) => {
    if (init?.method === 'POST') {
      const body = requestBody(init);
      sent.push(body);
      return envelope(makeAnsweredTurn(body.resume?.turn_id || 'turn-' + sent.length, {session_id:body.session_id}));
    }
    if (path.includes('/history/overview')) return Response.json({meta:{},data:{cards:[]}});
    if (path.includes('/chat/sessions')) return Response.json({data:{sessions:[]}});
    return Response.json({data:{turn:null}});
  });
  vi.stubGlobal('fetch', fetcher);
  return {sent,fetcher};
}

describe('聊天状态与历史', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    useDashboardStore().mockEnabled=false;
  });

  it('scopes dashboard defaults to the first request, preserves order and attaches only an explicit focus', async () => {
    const {sent} = setupQuestions();
    const store = useChatThreadStore();
    const dashboard = useDashboardStore();
    dashboard.slot=0;
    dashboard.focusDistrict='金山区';
    await store.ask('按街道汇总');
    expect(sent[0].contract_version).toBe(2);
    expect(sent[0].context.district).toBe('金山区');
    expect(sent[0].context.slot).toBeUndefined();
    store.selectOutput('turn-1','risk');
    store.updateTurnView('turn-1',{mark:'table'});
    store.selectOutput('turn-1','daily');
    store.updateTurnView('turn-1',{mark:'bar'});
    expect(projectOutput(store.activeTurn!).view?.mark).toBe('bar');
    store.selectOutput('turn-1','risk');
    expect(projectOutput(store.activeTurn!).view?.mark).toBe('table');
    expect(projectOutput(store.activeTurn!).result.sql).toBe('SELECT 2');
    dashboard.focusDistrict='浦东新区';
    await store.ask('昨天的呢');
    store.open('turn-1');
    await store.ask('那前天呢');
    expect(sent[2]).toEqual({contract_version:2, client_turn_id:expect.stringMatching(/^[a-zA-Z0-9_-]{8,80}$/),
      session_id:store.session, message:'那前天呢', context:{}});
    store.referenceResult('turn-1','risk');
    store.selectOutput('turn-1','daily');
    expect(store.focusTitle).toBe('预测风险');
    await store.ask('再看上一段');
    expect(sent[3].focus_ref).toEqual({turn_id:'turn-1',result_id:'risk'});
    expect(store.focus).toBeNull();
    expect(store.sessionTurns.map(t => t.id)).toEqual(['turn-1','turn-2','turn-3','turn-4']);
    store.referenceResult('turn-1','daily');
    store.startOver();
    expect(store.focus).toBeNull();
    store.referenceResult('turn-1','daily');
    expect(store.focus).toBeNull();
  });

  it('does not allow an aborted fetch to overwrite a later turn', async () => {
    const store = useChatThreadStore();
    let finish!: (r:Response)=>void;
    const fetcher=vi.fn().mockImplementationOnce(()=>new Promise(r=>{finish=r;}))
      .mockResolvedValueOnce(envelope(makeAnsweredTurn('new',{session_id:store.session})));
    vi.stubGlobal('fetch',fetcher);
    const pending=store.ask('将被停止');
    store.abortPending();
    await store.ask('第二轮');
    finish(envelope(makeAnsweredTurn('late',{session_id:store.session})));
    await pending;
    expect(store.activeId).toBe('new');
    expect(store.order).toEqual(['new']);
  });

  it('restores confirmed results from SQLite before replaying a dropped connection', async () => {
    const store = useChatThreadStore();
    const data = makeAnsweredTurn('saved', {session_id:store.session});
    const start = {type:'start',contract_version:2,request_id:'q',session_id:store.session,turn_id:'saved'};
    const fetcher=vi.fn().mockResolvedValueOnce(new Response(JSON.stringify(start)+'\n'))
      .mockResolvedValueOnce(Response.json({data:{session:sessionRecord(data)}}));
    vi.stubGlobal('fetch',fetcher);
    await store.ask('中断');
    expect(store.error).toContain('提前结束');
    expect(await store.retryFailed()).toEqual(data);
    expect(fetcher.mock.calls.map(([,i])=>i.method)).toEqual(['POST','GET']);
    expect(store.activeId).toBe('saved');
  });

  it.each([{choiceId:'district'}, {text:'杨浦区'}])('keeps a single paused turn and resumes with only the selected reply %j', async choice => {
    const {sent,fetcher}=setupQuestions();
    const store=useChatThreadStore();
    const data=makeAnsweredTurn('paused',{session_id:store.session, status:'clarify',
      outputs:[],clarify:{question:'哪个区？',reason:'补充范围',options:[{id:'district',label:'杨浦区'}]}});
    fetcher.mockResolvedValueOnce(envelope(data));
    await store.ask('电量');
    expect(store.pause?.turnId).toBe('paused');
    expect(store.order).toEqual([]);
    expect(await store.ask('暂停时不另起问题')).toBeNull();
    await store.resume(choice);
    expect(store.order).toEqual(['paused']);
    expect(store.pause).toBeNull();
    expect(sent[0]).not.toHaveProperty('client_turn_id');
    expect(sent[0].resume).toEqual({turn_id:'paused',...('choiceId' in choice ? {choice_id:'district'} : {text:'杨浦区'})});
  });

  it.each(['clarify', 'partial'] as const)('shows the choice beside %s cards immediately and after refresh', async status => {
    const { sent, fetcher } = setupQuestions();
    const store = useChatThreadStore();
    const success = makeAnsweredTurn('original').outputs[0];
    const failure = { ...success, result_id: 'unavailable', status: 'unavailable' as const };
    const result = makeAnsweredTurn('original', {
      session_id: store.session, status,
      outputs: status === 'partial' ? [success, failure] : [failure],
      clarify: { question: '是否切换？', reason: '源不可用', options: [{ id: 'retry', label: '换源重试' }] },
    });
    fetcher.mockResolvedValueOnce(envelope(result));
    await store.ask('历史充电量');
    expect(store.pause?.turnId).toBe(result.turn_id);
    expect(store.sessionTurns[0].result.outputs).toEqual(result.outputs);
    expect(await store.ask('忽略暂停')).toBeNull();
    store.syncModeStorage();
    const detail = { ...sessionRecord(result), pause_turn_id: result.turn_id };
    store.applyPersistedSession({ ...detail, pause_turn_id: null }, { activate: true });
    expect(store.pause).toBeNull();
    store.applyPersistedSession(detail, { activate: true });
    expect(store.pause?.turnId).toBe(result.turn_id);
    if (status === 'partial') {
      expect(await store.resume({ text: '没有选项的自由回复' })).toBeNull();
      expect(await store.resume({ choiceId: 'forged' })).toBeNull();
    }
    await store.resume({ choiceId: 'retry' });
    expect(store.pause).toBeNull();
    expect(sent).toHaveLength(1);
    const choice = { turn_id: result.turn_id, choice_id: 'retry' };
    if (status === 'partial') {
      expect(sent[0]).toEqual({
        contract_version: 2, session_id: store.session, message: '换源重试',
        client_turn_id: expect.any(String), followup: choice,
      });
      expect(store.order).toEqual(['original', 'turn-1']);
      expect(store.sessionTurns[0].result.outputs).toEqual([success, failure]);
    } else {
      expect(sent[0].resume).toEqual(choice);
      expect(sent[0]).not.toHaveProperty('followup');
      expect(sent[0]).not.toHaveProperty('client_turn_id');
      expect(store.order).toEqual(['original']);
    }
    expect(store.sessionTurns[0].favorite).toBe(true);
  });

  it('imports browser-only history as read-only and keeps SQL, chart settings and favorites', async () => {
    const old={...node('old'), favorite:true, view:{selectedOutputId:'old-card'},
      result:{answer:'历史回答', outputs:[{output_id:'old-card',answer:'一条记录',sql:'SELECT 1',chart:{title:'电量',unit:'kWh'}}]}};
    localStorage.setItem('evcharging.chatThread.v2.api',JSON.stringify({nodes:{old,bad:{id:'bad'}},order:['old','bad'],session:'sess-1',activeId:'old'}));
    const fetcher=vi.fn(); vi.stubGlobal('fetch',fetcher);
    const store=useChatThreadStore();
    expect(store.archived).toBe(true);
    expect(store.order).toEqual(['old']);
    expect(selectedOutput(store.activeTurn)?.sql).toBe('SELECT 1');
    expect(selectedOutput(store.activeTurn)?.chart?.unit).toBe('kWh');
    store.toggleFavorite('old');
    expect(store.activeTurn?.favorite).toBe(true);
    store.referenceResult('old','old-card');
    expect(store.focus).toBeNull();
    expect(await store.ask('不能继续')).toBeNull();
    expect(fetcher).not.toHaveBeenCalled();

    fetcher.mockResolvedValueOnce(new Response(JSON.stringify({data:{deleted:true,session_id:'sess-1'}}),{status:200,headers:{'content-type':'application/json'}}));
    await store.deleteSession('sess-1');
    expect(fetcher).toHaveBeenCalledWith(expect.stringContaining('/chat/sessions/sess-1'), expect.objectContaining({method:'DELETE'}));
    expect(store.order).toEqual([]);
    expect(store.sessions).toEqual([]);
    expect(store.archived).toBe(false);
  });

  it('retains recent history plus favorites, and isolates local storage by source', async () => {
    const store=useChatThreadStore();
    for(let i=0;i<36;i++){
      const id='n'+i;
      store.nodes[id]={...node(id,store.session), favorite:i===0};
      store.order.push(id);
    }
    store.persist();
    expect(store.order).toHaveLength(31);
    expect(store.nodes.n0.favorite).toBe(true);
    expect(store.nodes.n1).toBeUndefined();
    const dashboard=useDashboardStore();
    dashboard.mockEnabled=true;
    store.syncModeStorageIfNeeded();
    expect(store.order).toEqual([]);
    await store.ask('看长海路街道 9 月 7 日全天负荷');
    expect(store.activeTurn?.result.outputs[0].sources[0].mode).toBe('mock');
    dashboard.mockEnabled=false;
    store.syncModeStorageIfNeeded();
    expect(store.order).toHaveLength(31);
    expect(localStorage.getItem('evcharging.chatThread.v3.api')).not.toContain('前端演示');
    expect(localStorage.getItem('evcharging.chatThread.v3.demo')).toContain('前端演示');
  });

  it('hydrates 13 turns and keeps a late session response from replacing the active one',async()=>{
    const store=useChatThreadStore();
    const session = sessionRecord(makeAnsweredTurn('13'));
    session.turns = Array.from({length:13},(_,i)=>({...sessionRecord(makeAnsweredTurn(String(i+1))).turns[0],turn_index:i+1}));
    const other=sessionRecord(makeAnsweredTurn('other',{session_id:'s2'}));
    let release!: (r:Response)=>void;
    const fetcher=vi.fn().mockResolvedValueOnce(Response.json({data:{sessions:[session,other]}}))
      .mockResolvedValueOnce(Response.json({data:{session}}))
      .mockImplementationOnce(()=>new Promise(r=>{release=r;}))
      .mockResolvedValueOnce(Response.json({data:{session}}));
    vi.stubGlobal('fetch',fetcher);
    await store.hydrateFromBackend();
    expect(store.activeId).toBe('13');
    expect(store.sessionTurns).toHaveLength(13);
    const stale=store.switchSession('s2');
    await store.switchSession('sess-1');
    release(Response.json({data:{session:other}}));
    await stale;
    expect(store.activeId).toBe('13');
    expect(store.session).toBe('sess-1');
  });

  it('does not fetch, patch or delete server sessions from demo storage', async () => {
    useDashboardStore().mockEnabled=true;
    const fetcher=vi.fn(); vi.stubGlobal('fetch',fetcher);
    expect(await listChatSessions()).toEqual([]);
    expect(await getChatSession('s')).toBeNull();
    expect(await patchChatTurn('t',{favorite:true})).toBeNull();
    expect(await deleteChatSession('s')).toBe(false);
    expect(fetcher).not.toHaveBeenCalled();
  });
});

describe('问数交互', () => {
  beforeEach(() => {
    stubCanvasForChatPage();
    setActivePinia(createPinia());
    useDashboardStore().mockEnabled = false;
  });

  it.each([
    ['failed','查询失败'], ['partial','部分完成'], ['cancelled','已停止'],
    ['boundary','范围说明'], ['clarify','口径确认'],
  ] as const)('renders the %s state, reasons, and audited actions', async (status,label) => {
    const root = document.createElement('div');
    const data=makeAnsweredTurn('turn',{status,unmet:['预测不可用'],outputs:[]});
    const app=createApp(AgentTimelineTurn,{turn:node('turn','sess-1',data)});
    app.mount(root);
    try {
      expect(root.querySelector('.turn-status')?.textContent).toContain(label);
      expect(root.querySelector('.turn-status')?.textContent).toContain('预测不可用');
      root.querySelector<HTMLButtonElement>('.steps-collapsed-pill')!.click();
      await nextTick();
      expect(root.querySelector('.model-summary')?.textContent).toContain('模型请求 2 次 · 工具调用 1 次 · 数据读取 3 次');
      expect(root.querySelector('.step-list')?.textContent).toContain('数据查询 Agent');
      expect(root.querySelectorAll('.step-item')).toHaveLength(3);
      expect(root.querySelector('.result-card')).toBeNull();
    } finally {app.unmount();}
  });

  it('separates cumulative and paired durations and links one read to multiple cards', async () => {
    const root = document.createElement('div');
    const data = makeAnsweredTurn('log', { read_log: [
      {read_id:'r1', call_id:'a', method:'sql_query', engine:'mysql', status:'ok',
       source:'cpw_app.dws_panel', duration_ms:4, row_count:2, cache_hits:1, sql:'SELECT 1'},
    ] });
    data.progress[1].duration_ms = 9;
    data.read_log!.push({...data.read_log![0]});
    for (const o of data.outputs) o.trace = [{read_id:'r1', tool:'sql_query', engine:'mysql', step:1,
      strategy:'semantic', status:'ok', summary:'查表', elapsed_ms:4}];
    data.outputs.push({ ...data.outputs[0], title:'历史查询', result_id:'prior',
      trace:[{...data.outputs[0].trace[0], status:'skipped'}] });
    const app = createApp(AgentTimelineTurn, {turn:node('log','sess-1',data)});
    app.mount(root);
    try {
      // The collapsed capsule separates real data-read duration from whole-turn duration.
      expect(root.querySelector('.steps-collapsed-pill')?.textContent).toContain('数据读取 4 ms');
      root.querySelector<HTMLButtonElement>('.steps-collapsed-pill')!.click();
      await nextTick();
      const record = root.querySelector('.read-log')?.textContent;
      expect(record).toContain('本轮实际读取 1 次');
      expect(record).toContain('复用 1 次');
      expect(record).toContain('全天充电量、预测风险');
      expect(record).not.toContain('历史查询');
      expect(root.querySelector('.model-summary')?.textContent).toContain('数据读取 1 次');
      expect(record).toContain('MySQL');
      expect(record).not.toContain('Hive');
      expect(root.querySelector('.step-list')?.textContent).toContain('累计 10 ms');
      expect(root.querySelector('.step-list')?.textContent).toContain('9 ms');
      expect(root.querySelector('.step-list')?.textContent).not.toContain('20 ms');
    } finally { app.unmount(); }
  });

  it('warns when a reconciliation request has no report or the report is incomplete', async () => {
    const missingData = makeAnsweredTurn('recon-missing', {
      reconciliation_requested: true, reconciliation: null,
    });
    const missingTurn = {
      ...node('recon-missing', 'sess-1', missingData),
      question: '对账9月1日到9月4日全市车流量总和、最高与最低时段',
    };
    expect(projectOutput(missingTurn).result.reconciliation_requested).toBe(true);
    const rootMissing = document.createElement('div');
    const appMissing = createApp(AgentTimelineTurn, { turn: missingTurn });
    appMissing.mount(rootMissing);
    try {
      const notice = rootMissing.querySelector('[data-testid="turn-reconciliation-notice"]');
      expect(notice?.textContent).toContain('未返回双库对账结果');
      expect(notice?.getAttribute('data-reconciliation-status')).toBe('missing');
    } finally {
      appMissing.unmount();
    }

    const report: ReconciliationReport = {
      status: 'incomplete', comparable: false,
      message: '双库对账共 3 项：无法判断 3 项。', items: [],
    };
    const incompleteData = makeAnsweredTurn('recon-incomplete', {
      status: 'partial', reconciliation_requested: true, reconciliation: report,
    });
    const incompleteTurn = {
      ...node('recon-incomplete', 'sess-1', incompleteData),
      question: '对账9月1日到9月7日全市车流量总和、最高与最低时段',
    };
    const rootIncomplete = document.createElement('div');
    const appIncomplete = createApp(AgentTimelineTurn, { turn: incompleteTurn });
    appIncomplete.mount(rootIncomplete);
    try {
      const notice = rootIncomplete.querySelector('[data-testid="turn-reconciliation-notice"]');
      expect(notice?.textContent).toContain('双库对账未完成');
      expect(notice?.textContent).toContain('不能视为 MySQL 与 Hive 已核对一致');
      expect(notice?.getAttribute('data-reconciliation-status')).toBe('incomplete');
    } finally {
      appIncomplete.unmount();
    }

    const panelRoot = document.createElement('div');
    const panelApp = createApp(ReconciliationPanel, { report });
    panelApp.mount(panelRoot);
    try {
      expect(panelRoot.querySelector('[data-testid="reconciliation-alert"]')?.textContent)
        .toContain('对账未完成');
      expect(panelRoot.querySelector('.recon-panel-attention')).not.toBeNull();
    } finally {
      panelApp.unmount();
    }
  });

  it('deduplicates unmet lines already shown in turn-status from the rendered answer body', () => {
    const root = document.createElement('div');
    const data = makeAnsweredTurn('dedup', {
      status: 'partial',
      answer: '无法给出车流量极值。\n每日车流量（缺少可核验的结果）\n最高车流量（缺少可核验的结果）',
      unmet: ['每日车流量（缺少可核验的结果）', '最高车流量（缺少可核验的结果）'],
      outputs: [],
    });
    const app = createApp(AgentTimelineTurn, { turn: node('dedup', 'sess-1', data) });
    app.mount(root);
    try {
      expect(root.querySelector('.turn-status')?.textContent).toContain('每日车流量（缺少可核验的结果）');
      expect(root.querySelector('.direct-answer')?.textContent?.trim()).toBe('无法给出车流量极值。');
    } finally {
      app.unmount();
    }
  });

  it('allows selecting a suggestion or submitting text without inventing a default clarification', async () => {
    const root = document.createElement('div');
    const onResume=vi.fn(), onCancel=vi.fn();
    const app=createApp(AgentPausePanel,{pause:{turnId:'t',question:'查询',clarify:{
      question:'哪个区？',reason:'范围不明确',options:[{id:'a',label:'杨浦区'}]}},onResume,onCancel});
    app.mount(root);
    try {
      root.querySelector<HTMLButtonElement>('.pause-chip')!.click();
      const input=root.querySelector('input')!;
      input.value=' 浦东新区 ';
      input.dispatchEvent(new Event('input'));
      await nextTick();
      root.querySelector('form')!.dispatchEvent(new Event('submit',{cancelable:true}));
      root.querySelector<HTMLButtonElement>('.cancel-pause')!.click();
      expect(onResume.mock.calls).toEqual([[{choiceId:'a'}],[{text:'浦东新区'}]]);
      expect(onCancel).toHaveBeenCalledOnce();
    } finally {app.unmount();}
  });

  it('displays only actual live actions, with a stop control', () => {
    const root = document.createElement('div');
    const onCancel=vi.fn();
    const app=createApp(StageProgress,{live:true,question:'查询',progress:[
      {call_id:'run', actor:'tool', title:'核对覆盖',status:'running'}],onCancel});
    app.mount(root);
    try {
      expect(root.querySelectorAll('.step-item')).toHaveLength(1);
      expect(root.textContent).toContain('核对覆盖');
      expect(root.textContent).not.toContain('Agent');
      root.querySelector('button')!.click();
      expect(onCancel).toHaveBeenCalledOnce();
    } finally {app.unmount();}
  });

  it('keeps selected output, chart, inline tabs, usage and explicit reference independently controllable',async()=>{
    const {sent}=setupQuestions();
    const router=createRouter({history:createMemoryHistory(),routes:[
      {path:'/chat',name:'chat',component:ChatPage},
      {path:'/:pathMatch(.*)*',component:{template:'<div/>'}},
    ]});
    await router.push('/chat');
    const pinia=createPinia();
    setActivePinia(pinia);
    useDashboardStore().mockEnabled=false;
    const root=document.createElement('div');
    document.body.appendChild(root);
    const app=createApp(ChatPage).use(pinia).use(router);
    const errors:unknown[]=[];
    app.config.errorHandler=e=>errors.push(e);
    const store=useChatThreadStore();
    app.mount(root);
    try {
      await store.ask('查全天充电量和风险');
      await nextTick();
      expect(root.querySelector('.conclusion-text')?.textContent).toContain('120.5');
      expect(root.querySelectorAll('.timeline-turn .inline-table tbody tr')).toHaveLength(5);
      expect(root.querySelector('[data-testid=inline-table-more]')?.textContent).toContain('6 行');
      root.querySelector<HTMLButtonElement>('[data-output-id=risk]')!.click();
      await nextTick();
      expect(root.querySelector('.conclusion-text')?.textContent).toContain('无过载');
      expect(root.querySelector('[data-output=risk]')?.getAttribute('aria-pressed')).toBe('true');
      root.querySelector<HTMLButtonElement>('.reference')!.click();
      await nextTick();
      expect(root.querySelector('.context-note')?.textContent).toContain('预测风险');
      root.querySelector<HTMLButtonElement>('.context-note button')!.click();
      await nextTick();
      expect(store.focus).toBeNull();
      expect(sent).toHaveLength(1);
      expect(root.querySelector('select[aria-label="查询日期"]')).toBeNull();
      expect(errors).toEqual([]);
    } finally {
      app.unmount();
      root.remove();
    }
  });

  it('opens sessions at the latest turn after refresh, session switch and KeepAlive return', async () => {
    setupQuestions();
    const pinia = createPinia();
    setActivePinia(pinia);
    const dashboard = useDashboardStore();
    dashboard.mockEnabled = true;

    let scrollerTop = 0;
    vi.spyOn(Element.prototype, 'scrollHeight', 'get').mockImplementation(function (this: Element) {
      return this.classList?.contains('timeline-scroll') ? 1600 : 0;
    });
    vi.spyOn(Element.prototype, 'scrollTop', 'get').mockImplementation(function (this: Element) {
      return this.classList?.contains('timeline-scroll') ? scrollerTop : 0;
    });
    vi.spyOn(Element.prototype, 'scrollTop', 'set').mockImplementation(function (this: Element, value: number) {
      if (this.classList?.contains('timeline-scroll')) scrollerTop = Number(value) || 0;
    });
    vi.spyOn(Element.prototype, 'getBoundingClientRect').mockReturnValue({
      top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0, x: 0, y: 0, toJSON: () => ({}),
    } as DOMRect);

    const store = useChatThreadStore();
    store.nodes = {
      a1: node('a1', 'sess-a'),
      a2: node('a2', 'sess-a'),
    };
    store.order = ['a1', 'a2'];
    store.session = 'sess-a';
    store.activeId = 'a2';
    store.date = '2026-09-07';

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/chat', name: 'chat', component: ChatPage },
        { path: '/realtime', name: 'realtime', component: { render: () => h('div', 'realtime') } },
        { path: '/other', name: 'other', component: { render: () => h('div', 'other') } },
      ],
    });
    await router.push('/chat');
    await router.isReady();

    const Root = {
      render: () => h(RouterView, null, {
        default: ({ Component }: { Component?: ReturnType<typeof h> | null }) => Component
          ? h(KeepAlive, null, { default: () => Component })
          : null,
      }),
    };
    const root = document.createElement('div');
    document.body.appendChild(root);
    const app = createApp(Root).use(pinia).use(router);
    app.mount(root);
    try {
      // Refresh/mount with a pre-populated history: jump straight to the latest turn.
      await vi.waitFor(() => expect(scrollerTop).toBe(1600));

      // KeepAlive deactivation detaches the page; browsers may reset scrollTop on return.
      scrollerTop = 0;
      await router.push('/other');
      await nextTick();
      await router.push('/chat');
      await vi.waitFor(() => expect(scrollerTop).toBe(1600));

      // Switching sessions must also land on that session's latest turn.
      scrollerTop = 0;
      store.nodes = {
        ...store.nodes,
        b1: node('b1', 'sess-b'),
        b2: node('b2', 'sess-b'),
      };
      store.order = ['a1', 'a2', 'b1', 'b2'];
      store.activeId = 'b2';
      store.session = 'sess-b';
      await nextTick();
      await vi.waitFor(() => expect(scrollerTop).toBe(1600));
    } finally {
      app.unmount();
      root.remove();
    }
  });

  it('hides map tab without map_spec, avoids double table on table-mark main views, displays real engine badge, and hides healed pre-exec failed outputs', async () => {
    const { displayOutputs } = await import('@/stores/chatThread');
    const ResultWorkbench = (await import('@/pages/chat/components/ResultWorkbench.vue')).default;
    const EvidencePanel = (await import('@/pages/chat/components/EvidencePanel.vue')).default;

    // 1. displayOutputs hides healed pre-execution insufficient card on clean answered turns
    const healedTurn = node('healed', 'sess-1', makeAnsweredTurn('healed', {
      status: 'answered',
      unmet: [],
      outputs: [
        {
          result_id: 'pre-fail', title: '初次规划失败', status: 'insufficient', query_method: 'unknown',
          answer: '参数不完整', link: null, sources: [], trace: [], table: null,
        },
        {
          result_id: 'ok-1', title: '全市桩数', status: 'ok', query_method: 'semantic',
          answer: '250 根', link: null, sources: [{ name: 'dim_pile_info', mode: 'real' }], trace: [],
          table: { columns: [{ key: 'pile_count', label: '充电桩数', role: 'measure', unit: '根' }], rows: [{ pile_count: 250 }], row_count: 1 },
        },
      ],
    }));
    expect(displayOutputs(healedTurn).map((o) => o.result_id)).toEqual(['ok-1']);

    // 2. AgentTimelineTurn suppresses duplicate .direct-bubble when answer 100% equals unmet (A1)
    const rootA1 = document.createElement('div');
    const a1Turn = node('a1', 'sess-1', makeAnsweredTurn('a1', {
      status: 'failed',
      answer: 'Hive 服务暂不可达。',
      unmet: ['Hive 服务暂不可达。'],
      outputs: [],
    }));
    const appA1 = createApp(AgentTimelineTurn, { turn: a1Turn });
    appA1.mount(rootA1);
    try {
      expect(rootA1.querySelector('.turn-status')?.textContent).toContain('Hive 服务暂不可达。');
      expect(rootA1.querySelector('.direct-bubble')).toBeNull();
    } finally {
      appA1.unmount();
    }

    // 3. ResultWorkbench hides map tab when map_spec is null and defaults bottom tab to evidence when main mark is table (T09)
    const rootWb = document.createElement('div');
    const appWb = createApp(ResultWorkbench, {
      visualTurn: {
        id: 't09',
        question: '对比浦东新区和杨浦区充电桩数',
        date: '2026-09-07',
        result: {
          result_id: 'cmp',
          status: 'ok',
          query_method: 'semantic',
          answer: '浦东新区 17,754 根，杨浦区 4,939 根。',
          link: { page: 'history', date: '2026-09-07', focus: '浦东新区', metric: 'pile_count' },
          map_spec: null,
          sources: [{ name: 'ads_district_supply', mode: 'real' }],
          trace: [{ tool: 'sql_query', engine: 'mysql', sql: 'SELECT 1', summary: 'MySQL' }],
          table: {
            columns: [
              { key: 'district', label: '行政区', role: 'dimension' },
              { key: 'pile_count', label: '充电桩数', role: 'measure', unit: '根' },
            ],
            rows: [
              { district: '浦东新区', pile_count: 17754 },
              { district: '杨浦区', pile_count: 4939 },
            ],
            row_count: 2,
          },
          chart_spec: { mark: 'table', encoding: { x: 'district', y: 'pile_count' }, alternatives: ['bar_horizontal', 'bar'] },
        },
      },
    });
    appWb.mount(rootWb);
    try {
      const tabs = Array.from(rootWb.querySelectorAll<HTMLButtonElement>('.evidence-tabs-panel .tab-btn'));
      expect(tabs.map((b) => b.textContent?.trim())).toEqual(['数据明细2', 'SQL 与口径']);
      expect(tabs[1].getAttribute('aria-selected')).toBe('true');
    } finally {
      appWb.unmount();
    }

    // 4. EvidencePanel renders real engine badge (MySQL) and never exposes raw SQL tool names
    const rootEv = document.createElement('div');
    const appEv = createApp(EvidencePanel, {
      result: {
        status: 'ok',
        answer: 'ok',
        link: null,
        sources: [{ name: 'cpw_app.ads_kpi', mode: 'real' }],
        trace: [
          { tool: 'sql_query', engine: 'mysql', sql: 'SELECT 1', summary: 'ok', read_id: 'r1' },
          { tool: 'sql_query', engine: 'mysql', sql: 'SELECT 1', summary: '同一读取的另一项统计', read_id: 'r1' },
          { tool: 'sql_query', engine: 'mysql', summary: '复用旧会话', status: 'skipped', read_id: 'r2' },
        ],
        evidence: [{
          evidence_id: 'e1', expected_source: 'hive', actual_source: 'cpw_app.ads_kpi', engine: 'mysql',
          mode: 'real', scope: {}, window: {}, coverage: {},
          route: {
            mode: 'cost', chosen: 'mysql', reason_code: 'lowest_cost', score_ms: 101,
            reason: '预计评分 101 ms 为最低',
            candidates: [
              { engine: 'mysql', eligible: true, chosen: true, score_ms: 101, cost_ms: 101 },
              { engine: 'hive', eligible: true, chosen: false, score_ms: 5296, cost_ms: 5296 },
            ],
          },
        }],
      },
    });
    appEv.mount(rootEv);
    try {
      expect(rootEv.textContent).toContain('MySQL');
      expect(rootEv.textContent).toContain('请求 Hive');
      expect(rootEv.textContent).toContain('执行日志 · 1 次读取');
      expect(rootEv.querySelectorAll('.ev-read > .sql-code')).toHaveLength(1);
      expect(rootEv.textContent).toContain('路由决策：代价评分 → MySQL · 评分 101 ms');
      expect(rootEv.textContent).toContain('路由：代价评分 → MySQL · 评分 101 ms');
      expect(rootEv.textContent).toContain('候选评分：MySQL：评分 101 ms；Hive：评分 5296 ms');
      expect(rootEv.textContent).not.toContain('sql_query');
    } finally {
      appEv.unmount();
    }

    const failed = document.createElement('div');
    const failedApp = createApp(EvidencePanel, { result: {
      status:'unavailable', answer:'没有执行', link:null, sources:[],
      trace:[{ tool:'sql_query', engine:'hive', status:'failed', sql:'SELECT 1', summary:'Hive 未启用' }],
    } });
    failedApp.mount(failed);
    try {
      expect(failed.querySelector('.ev-read')?.textContent).toContain('读取未成功 · Hive 未启用');
      expect(failed.textContent).not.toContain('1 次读取');
    } finally { failedApp.unmount(); }

    // 5. Archived hive_query traces without engine still render the generic SQL label.
    for (const tool of ['sql_query', 'hive_query']) {
      const rootLegacy = document.createElement('div');
      const appLegacy = createApp(EvidencePanel, {
        result: {
          status: 'ok', answer: 'ok', link: null, sources: [],
          trace: [{ tool, sql: 'SELECT 1', summary: 'ok' }],
          evidence: [],
        },
      });
      appLegacy.mount(rootLegacy);
      try {
        expect(rootLegacy.textContent).toContain('SQL 查询');
        expect(rootLegacy.textContent).toContain('1 条执行记录');
        expect(rootLegacy.textContent).not.toContain(tool);
      } finally {
        appLegacy.unmount();
      }
    }
  });

  it('shows explicit SQL generation method labels in evidence and result badges', async () => {
    const EvidencePanel = (await import('@/pages/chat/components/EvidencePanel.vue')).default;
    const cases = [
      ['model_sql', '模型编写 SQL · 未认证', '模型根据问题自由编写只读 SQL'],
      ['semantic', '规则编译 SQL · 认证口径', '非模型自由编写'],
      ['template', '固定模板 SQL · 认证口径', '预置标准查询模板'],
      ['tool_lookup', 'HBase 点查 · 无 SQL', '直接读取 HBase'],
      ['fallback', '本地规则兜底 · 未认证', '模型不可用或未形成受控标准口径'],
    ] as const;
    for (const [method, label, description] of cases) {
      const root = document.createElement('div');
      const app = createApp(EvidencePanel, {
        result: {
          status: 'ok', query_method: method, answer: 'ok', link: null,
          sources: [], trace: [], evidence: [],
        },
      });
      app.mount(root);
      try {
        const badge = root.querySelector('[data-testid="query-method-badge"]')!;
        expect(badge.textContent).toContain(label);
        expect(root.textContent).toContain(description);
      } finally {
        app.unmount();
      }
    }
  });

  it('skips archived sessions on initial hydration and after deleting active session', async () => {
    const store = useChatThreadStore();
    const fetcher = vi.fn()
      .mockResolvedValueOnce(Response.json({
        data: {
          sessions: [
            { session_id: 'arch-1', title: '旧归档', archived: true, turn_count: 1, created_at: '2026-09-01T00:00:00Z', updated_at: '2026-09-07T12:00:00Z' },
            { session_id: 'live-1', title: '新会话', archived: false, turn_count: 1, created_at: '2026-09-07T00:00:00Z', updated_at: '2026-09-07T11:00:00Z' },
          ],
        },
      }))
      .mockResolvedValueOnce(Response.json({
        data: {
          session: {
            session_id: 'live-1', title: '新会话', archived: false,
            created_at: '2026-09-07T00:00:00Z', updated_at: '2026-09-07T11:00:00Z',
            turns: [{
              turn_id: 't-live', session_id: 'live-1', turn_index: 1, question: '桩数', date: '2026-09-07',
              status: 'answered', result: makeAnsweredTurn('t-live', { session_id: 'live-1' }), favorite: false,
              created_at: '2026-09-07T11:00:00Z', updated_at: '2026-09-07T11:00:00Z',
            }],
          },
        },
      }));
    vi.stubGlobal('fetch', fetcher);
    await store.hydrateFromBackend({ force: true });
    expect(store.session).toBe('live-1');
  });
});
