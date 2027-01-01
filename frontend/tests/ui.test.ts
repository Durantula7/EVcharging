// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import WindowPanel from '@/pages/history/WindowPanel.vue';
import { reactive, createApp, defineComponent, h, nextTick, ref, type Component } from 'vue';
import { createMemoryHistory, createRouter } from 'vue-router';
import { readFileSync } from 'node:fs';
import { request } from '@/api/request';
import { useAsyncResource } from '@/composables/useAsyncResource';
import { useDismissible } from '@/composables/useDismissible';
import { clearMapAssetsCache, loadMapAssets } from '@/components/map/mapAssets';
import StateView from '@/components/ui/StateView.vue';
import BaseDialog from '@/components/ui/BaseDialog.vue';
import SegmentedControl, { type SegmentOption } from '@/components/ui/SegmentedControl.vue';
import { computeKpiHighlights, isUncertifiedResult } from '@/pages/chat/charting/highlights';
import { humanizeClockText } from '@/pages/chat/charting/clockFormat';
import LoadChart from '@/pages/realtime/LoadChart.vue';
import { useLive } from '@/pages/realtime/useLive';
import QuestionMap from '@/components/map/QuestionMap.vue';
import type { ChartSpec, ResultViewData, ResultTable } from '@/api/models';
import { destination, selectedLocation, useDashboardStore } from '@/stores/dashboard';
import { provenanceBadge, queryMethodInfo, routeCandidateSummary, routeSummary, sourceDetail } from '@/pages/chat/evidence';
import { useChatThreadStore } from '@/stores/chatThread';
import { extractBaselineFallbackNote } from '@/pages/chat/charting/highlights';
import { resolveDefaultMark } from '@/pages/chat/charting/compat';
import { buildEChartsOption } from '@/pages/chat/charting/echartsOption';
import { normalizeSpec } from '@/pages/chat/charting/spec';
import { applyViewTransform } from '@/pages/chat/charting/transform';
import InlineCompactTable from '@/pages/chat/components/InlineCompactTable.vue';
import type { Reading } from '@/api/live';

const mockRequest = vi.fn();

vi.mock('@/api/request', () => ({
  request: (...args: unknown[]) => mockRequest(...args),
}));

function makeEnvelope<T>(data: T, slot = 73) {
  return {
    meta: {
      request_id: 'req-test',
      status: 'ok' as const,
      source: 'test',
      mode: 'mock' as const,
      data_time: '2026-09-07T18:00:00+08:00',
      generated_at: '2026-09-07T18:00:05+08:00',
      stale: false,
      placeholder: false,
    },
    data: slot ? data : data,
  };
}

function mountComp(component: Component, props: Record<string, unknown> = {}, extraPlugins: unknown[] = []) {
  const root = document.createElement('div');
  document.body.appendChild(root);
  const app = createApp(component, props);
  for (const plugin of extraPlugins) {
    app.use(plugin as never);
  }
  app.mount(root);
  return {
    root,
    app,
    unmount() {
      app.unmount();
      root.remove();
    },
  };
}

function stubCanvasForMap() {
  vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(600);
  vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(400);
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockImplementation(function (this: HTMLCanvasElement) {
    const gradient = { addColorStop: () => {} };
    return new Proxy(
      {
        canvas: this,
        createLinearGradient: () => gradient,
        createRadialGradient: () => gradient,
        measureText: (v: string) => ({ width: String(v).length * 8 }),
      },
      { get: (target, key) => (target as Record<string | symbol, unknown>)[key] ?? (() => {}) },
    ) as unknown as RenderingContext;
  });
}

afterEach(() => {
  mockRequest.mockReset();
  clearMapAssetsCache();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  document.body.innerHTML = '';
  localStorage.clear();
});

describe('M1 verified output presentation', () => {
  const base: ResultViewData = {answer:'', trace:[], sources:[], link:null};
  const kw = {key:'actual_kw', role:'measure', label:'实测负荷', unit:'kW'} as const;
  const prediction = {...kw, key:'predicted_kw', label:'预测负荷'};
  const slot = {key:'slot', role:'time', label:'时段'} as const;
  const date = {key:'date', role:'time', label:'日期'} as const;
  const row = {date:'2026-09-07', slot:73, actual_kw:4777, predicted_kw:5934.15};
  const spec: ChartSpec = {mark:'line', encoding:{x:'slot', y:'actual_kw'}};

  it('G1/G2/G3 handles scalar, dimensional, ambiguous and explicitly selected KPIs with saved area views', () => {
    for (const [columns, primary, kpi, detail] of [
      [[kw], false, true, false],
      [[slot, date, kw], false, true, true],
      [[kw, prediction], false, false, true],
      [[kw, prediction], true, true, true],
    ] as const) {
      const data = normalizeSpec({...base, table:{columns:[...columns], rows:[row], row_count:1}, chart_spec:primary ? spec : undefined});
      expect(resolveDefaultMark(data.table, data.spec, 'area')).toBe(kpi ? 'kpi' : 'table');
      const mounted = mountComp(InlineCompactTable, data);
      expect(!!mounted.root.querySelector('.inline-kpi-strip')).toBe(kpi);
      expect(!!mounted.root.querySelector('.inline-table-box')).toBe(detail);
      if (columns.length === 3) {
        expect(mounted.root.textContent).toContain('18:00（第 73 段）');
        expect(mounted.root.textContent).toContain(row.date);
      }
      mounted.unmount();
    }
  });

  it('repairs archived scalar axes without dropping genuine time or dimension columns', () => {
    for (const columns of [[kw], [kw, prediction], [slot, kw]]) {
      const { spec } = normalizeSpec({...base, table: {columns, rows:[row], row_count:1},
        chart_spec: {mark:'kpi', encoding:{x:'actual_kw', y:'actual_kw'}}});
      expect(spec.encoding.x).toBe(columns.includes(slot) ? 'slot' : null);
      expect(spec.encoding.y).toBe('actual_kw');
    }
  });

  it('keeps current state and replay provenance separate, with source details in evidence', () => {
    const live = {...base, facts:{data_freshness:{channel:'realtime', data_mode:'replay', badge:'实时流',
      stream_state:'running', window_kind:'latest_completed', source_table:'cpw_app.rt_grid_15min'}}} as const;
    expect(provenanceBadge(live)).toBe('实时流');
    expect(sourceDetail(live)).toBe('最新完整窗 · cpw_app.rt_grid_15min');
    expect(sourceDetail(live,true)).toContain('业务时间回放');
    expect(sourceDetail(base)).toBe('');
  });

  it('G5 keeps baseline diagnostics and model failures distinct from forecast fallback', () => {
    const result = {...base, answer:'已降级历史均值基线', trace:[{tool:'diagnosis', summary:'历史均值基线'}]};
    expect(extractBaselineFallbackNote(result)).toBe('');
    expect(extractBaselineFallbackNote({...result, facts:{data_fallback:{kind:'forecast_baseline'}}})).toContain('降级');
    expect(provenanceBadge({...base, sources:[{name:'mock', mode:'mock'}],
      facts:{data_freshness:{channel:'forecast',badge:'预测'}, model_experiment:'blind'}})).toBe('样例 · 预测 · 盲测');
    expect(provenanceBadge({...base, facts:{data_freshness:{channel:'realtime',badge:'回看'}}}, 'replay')).toBe('回看');
  });

  it('F5/G4 draws only actual and paired samples over 96 slots and preserves full totals in the table', () => {
    const rows = Array.from({length:96}, (_,i) => ({ ...row, slot:i+1, paired_predicted_kw: 5,
      forecast_total_kw:20, valid_count:i === 1 ? 0 : 2 }));
    const table: ResultTable = {
      columns:[slot, kw, prediction, {...prediction, key:'paired_predicted_kw'},
        {...prediction, key:'forecast_total_kw'}, {key:'valid_count', label:'配对网格', unit:'个', role:'measure'}],
      rows, row_count:96,
    };
    const option = buildEChartsOption({table, spec});
    const series = option.series as {data:{value:number | null}[]; connectNulls:boolean}[];
    expect(series).toHaveLength(2);
    expect(applyViewTransform(table, spec).series.map(s => s.name)).toEqual(['实际负荷','预测负荷']);
    expect(series[1].data[0].value).toBe(5);
    for (const s of series) {
      expect(s.data).toHaveLength(96);
      expect(s.data[1].value).toBeNull();
      expect(s.connectNulls).toBe(false);
    }
    expect(applyViewTransform(table, spec).rows[1]).toEqual(rows[1]);
    expect(rows[1].forecast_total_kw).toBe(20);
    expect(rows[1].actual_kw).toBe(4777);
  });

  it('G6 puts the fault marker only on September 7 in a multi-day pivot, ignoring stale turn date', () => {
    const rows = ['2026-09-06', row.date].flatMap(date => [69, 70, 80].map(slot => ({...row, date, slot})));
    const table = {columns:[slot, date, kw], rows, row_count:rows.length};
    const merged = buildEChartsOption({table, spec:{...spec, encoding:{...spec.encoding, color:'date'}}});
    const series = merged.series as {markArea?:unknown}[];
    expect(series[0].markArea).toBeUndefined();
    expect(series[1].markArea).toBeDefined();
    const other = buildEChartsOption({table:{...table, rows:rows.slice(0,3)}, date:row.date, spec});
    expect(JSON.stringify(other)).not.toContain('markArea');
  });

  it('H2/REV-E1/REV-E4 keeps a range on drill-down, replaces it on a dated point and resets city filters only on explicit entry', () => {
    const from = '2026-09-01', to = row.date;
    const link = {page:'history' as const, date:to, date_range:[from,to] as [string,string], metric:'energy_kwh'};
    const focused = selectedLocation(link, {district:'杨浦区', street:'长海路街道'});
    expect(destination(focused).query).toMatchObject({scope:'street', from_date:from, to_date:to, slot:'0'});
    const dated = selectedLocation(focused, {date:'2026-09-05', slot:79, metric:'charge_load_kw'});
    expect(dated.date_range).toBeUndefined();
    setActivePinia(createPinia());
    const store = useDashboardStore();
    store.applyQueryParams(destination(dated).query);
    store.applyQueryParams({});
    expect(store.focusStreet).toBe('长海路街道');
    expect(store.slot).toBe(79);
    store.applyQueryParams(destination({page:'history', date:to, metric:'energy_kwh'}).query);
    expect([store.slot,store.metric,store.focusDistrict,store.focusStreet]).toEqual([0,'energy_kwh','','']);
  });
});

describe('useAsyncResource', () => {
  it('does not keep an empty result when A → B → A returns before B is loaded', async () => {
    const q = ref('A');
    mockRequest.mockResolvedValueOnce(makeEnvelope({value:1}))
      .mockImplementationOnce(() => new Promise(() => {})).mockResolvedValueOnce(makeEnvelope({value:2}));
    const resource = useAsyncResource<{value:number}>(() => ({path:'/history/overview',params:{id:q.value}}));
    await vi.waitFor(() => expect(resource.data.value?.value).toBe(1));
    q.value = 'B';
    await nextTick();
    q.value = 'A';
    await vi.waitFor(() => expect(resource.data.value?.value).toBe(2));
    expect(mockRequest).toHaveBeenCalledTimes(3);
  });

  it('aborts in-flight request on source change and unmount, and suppresses AbortError', async () => {
    const signals: AbortSignal[] = [];
    let resolveFirst!: (val: unknown) => void;
    let rejectSecond!: (err: unknown) => void;

    mockRequest
      .mockImplementationOnce((_path: string, _params: unknown, _m: unknown, _b: unknown, opts?: { signal?: AbortSignal }) => {
        if (opts?.signal) signals.push(opts.signal);
        return new Promise((resolve) => {
          resolveFirst = resolve;
        });
      })
      .mockImplementationOnce((_path: string, _params: unknown, _m: unknown, _b: unknown, opts?: { signal?: AbortSignal }) => {
        if (opts?.signal) signals.push(opts.signal);
        return new Promise((_resolve, reject) => {
          rejectSecond = reject;
        });
      })
      .mockImplementationOnce((_path: string, _params: unknown, _m: unknown, _b: unknown, opts?: { signal?: AbortSignal }) => {
        if (opts?.signal) signals.push(opts.signal);
        return new Promise(() => {});
      });

    const slot = ref(1);
    let state!: ReturnType<typeof useAsyncResource<{ value: number }>>;
    const mounted = mountComp(
      defineComponent({
        setup() {
          state = useAsyncResource<{ value: number }>(() => ({
            path: '/history/overview',
            params: { slot: slot.value },
          }));
          return () => h('div');
        },
      }),
    );

    await nextTick();
    expect(signals).toHaveLength(1);
    expect(signals[0].aborted).toBe(false);

    // Changing reactive source aborts first controller and ignores stale resolution
    slot.value = 2;
    await nextTick();
    expect(signals).toHaveLength(2);
    expect(signals[0].aborted).toBe(true);
    expect(signals[1].aborted).toBe(false);

    resolveFirst(makeEnvelope({ value: 111 }));
    await nextTick();
    expect(state.data.value).toBeNull();

    // AbortError must not populate error ref
    rejectSecond(new DOMException('The operation was aborted.', 'AbortError'));
    await Promise.resolve();
    await nextTick();
    expect(state.error.value).toBe('');

    // Third request aborted on unmount
    slot.value = 3;
    await nextTick();
    expect(signals).toHaveLength(3);
    expect(signals[2].aborted).toBe(false);

    mounted.unmount();
    expect(signals[2].aborted).toBe(true);
  });

  it('calls request with exact 2 args when passSignal is false', async () => {
    mockRequest.mockResolvedValue(makeEnvelope({ ok: true }));
    let state!: ReturnType<typeof useAsyncResource<{ ok: boolean }>>;

    const mounted = mountComp(
      defineComponent({
        setup() {
          state = useAsyncResource<{ ok: boolean }>(
            () => ({ path: '/forecast/overview', params: { date: '2026-09-07' } }),
            { passSignal: false },
          );
          return () => h('div');
        },
      }),
    );

    await vi.waitFor(() => expect(state.data.value).toEqual({ ok: true }));
    expect(mockRequest).toHaveBeenCalledTimes(1);
    expect(mockRequest).toHaveBeenCalledWith('/forecast/overview', { date: '2026-09-07' });
    mounted.unmount();
  });
});

describe('useDismissible', () => {
  it('dismisses on Escape and outside click, ignores internal/ignored targets, and restores focus', async () => {
    const trigger = document.createElement('button');
    trigger.textContent = '触发按钮';
    document.body.appendChild(trigger);
    trigger.focus();

    const outside = document.createElement('div');
    document.body.appendChild(outside);

    const open = ref(false);
    const onDismiss = vi.fn(() => {
      open.value = false;
    });

    const mounted = mountComp(
      defineComponent({
        setup() {
          const panelRef = ref<HTMLElement>();
          const ignoreRef = ref<HTMLElement>();
          const restoreRef = ref<HTMLElement>(trigger);
          useDismissible({
            open,
            container: panelRef,
            ignore: [ignoreRef],
            restoreFocusTo: restoreRef,
            onDismiss,
          });
          return () =>
            h('div', [
              h('button', { ref: ignoreRef, type: 'button', class: 'ignored' }, '忽略区域'),
              open.value
                ? h('div', { ref: panelRef, class: 'popover' }, [
                    h('button', { type: 'button', class: 'inside-btn' }, '内部按钮'),
                  ])
                : null,
            ]);
        },
      }),
    );

    open.value = true;
    await nextTick();
    mounted.root.querySelector<HTMLButtonElement>('.inside-btn')?.focus();

    // Clicking inside panel or ignored element does not dismiss
    mounted.root.querySelector<HTMLButtonElement>('.inside-btn')?.click();
    mounted.root.querySelector<HTMLButtonElement>('.ignored')?.click();
    expect(onDismiss).not.toHaveBeenCalled();

    // Escape closes and restores focus to trigger
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await nextTick();
    expect(onDismiss).toHaveBeenCalledTimes(1);
    expect(document.activeElement).toBe(trigger);

    // Re-open and test outside click dismissal
    open.value = true;
    await nextTick();
    outside.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
    await nextTick();
    expect(onDismiss).toHaveBeenCalledTimes(2);

    mounted.unmount();
  });
});

describe('mapAssets singleton cache', () => {
  it('reuses cached GeoJSON assets across repeated calls and evicts cache on failure for retry', async () => {
    const geoPayload = {
      features: [
        {
          properties: { name: '黄浦区', centroid: [121.48, 31.23] },
          geometry: { coordinates: [[[[121.47, 31.22], [121.49, 31.22], [121.49, 31.24]]]] },
        },
      ],
    };
    const streetPayload = [[[121.47, 31.22], [121.49, 31.24]]];

    const fetchMock = vi
      .fn()
      // First attempt fails on shanghai.json
      .mockResolvedValueOnce(new Response('fail', { status: 500 }))
      .mockResolvedValueOnce(new Response(JSON.stringify(streetPayload), { status: 200 }))
      // Retry succeeds
      .mockResolvedValueOnce(new Response(JSON.stringify(geoPayload), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify(streetPayload), { status: 200 }));

    vi.stubGlobal('fetch', fetchMock);

    await expect(loadMapAssets()).rejects.toThrow('HTTP 500');
    expect(fetchMock).toHaveBeenCalledTimes(2);

    const [first, second] = await Promise.all([loadMapAssets(), loadMapAssets()]);
    expect(first).toBe(second);
    expect(first.areas).toHaveLength(1);
    expect(first.areas[0].name).toBe('黄浦区');
    expect(first.streets).toEqual(streetPayload);
    // Only 2 more fetches (total 4), proving concurrent/subsequent calls shared singleton cache
    expect(fetchMock).toHaveBeenCalledTimes(4);

    const third = await loadMapAssets();
    expect(third).toBe(first);
    expect(fetchMock).toHaveBeenCalledTimes(4);
  });
});

describe('UI primitives: StateView, BaseDialog, SegmentedControl', () => {
  it('StateView renders loading, empty, and error states with ARIA roles and retry emission', async () => {
    const state = ref<'loading' | 'empty' | 'error'>('loading');
    const message = ref('自定义加载中');
    const onRetry = vi.fn();

    const mounted = mountComp(
      defineComponent({
        setup() {
          return () =>
            h(
              StateView,
              { state: state.value, message: message.value, retryLabel: '重新拉取', onRetry },
              { action: () => h('button', { type: 'button', class: 'empty-act' }, '重置筛选') },
            );
        },
      }),
    );

    const statusEl = mounted.root.querySelector('.state-view');
    expect(statusEl?.getAttribute('role')).toBe('status');
    expect(statusEl?.getAttribute('aria-live')).toBe('polite');
    expect(mounted.root.textContent).toContain('自定义加载中');

    state.value = 'empty';
    message.value = '暂无排行记录';
    await nextTick();
    expect(mounted.root.querySelector('.state-view')?.getAttribute('role')).toBe('status');
    expect(mounted.root.querySelector('.empty-act')?.textContent).toBe('重置筛选');

    state.value = 'error';
    message.value = '网络超时';
    await nextTick();
    const alertEl = mounted.root.querySelector('.state-view');
    expect(alertEl?.getAttribute('role')).toBe('alert');
    const retryBtn = mounted.root.querySelector<HTMLButtonElement>('.state-retry');
    expect(retryBtn?.textContent?.trim()).toBe('重新拉取');
    retryBtn?.click();
    expect(onRetry).toHaveBeenCalledTimes(1);

    mounted.unmount();
  });

  it('BaseDialog exposes dialog ARIA attributes, manages focus, and closes via Escape, backdrop, or close button', async () => {
    const launcher = document.createElement('button');
    launcher.textContent = '打开弹窗';
    document.body.appendChild(launcher);
    launcher.focus();

    const open = ref(false);
    const onClose = vi.fn(() => {
      open.value = false;
    });

    const mounted = mountComp(
      defineComponent({
        setup() {
          return () =>
            h(
              BaseDialog,
              { open: open.value, title: '规则阈值设置', onClose },
              { default: () => h('input', { type: 'number', class: 'dialog-input', value: '85' }) },
            );
        },
      }),
    );

    open.value = true;
    await nextTick();
    await nextTick();

    const shade = mounted.root.querySelector<HTMLElement>('.shade');
    const dialog = mounted.root.querySelector<HTMLElement>('.dialog');
    const closeBtn = mounted.root.querySelector<HTMLButtonElement>('.dialog button[aria-label="关闭"]');
    const input = mounted.root.querySelector<HTMLInputElement>('.dialog-input');

    expect(shade).not.toBeNull();
    expect(dialog?.getAttribute('role')).toBe('dialog');
    expect(dialog?.getAttribute('aria-modal')).toBe('true');
    const headingId = dialog?.getAttribute('aria-labelledby');
    expect(headingId).toBeTruthy();
    expect(document.getElementById(headingId!)?.textContent).toBe('规则阈值设置');
    expect(closeBtn).not.toBeNull();
    expect(document.activeElement).toBe(input);

    // Clicking inside dialog does NOT close
    dialog?.click();
    expect(onClose).not.toHaveBeenCalled();

    // Backdrop click closes & restores focus
    shade?.click();
    await nextTick();
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(document.activeElement).toBe(launcher);

    // Re-open and close via Escape
    open.value = true;
    await nextTick();
    await nextTick();
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await nextTick();
    expect(onClose).toHaveBeenCalledTimes(2);
    expect(document.activeElement).toBe(launcher);

    // Re-open and close via close button
    open.value = true;
    await nextTick();
    await nextTick();
    mounted.root.querySelector<HTMLButtonElement>('.dialog button[aria-label="关闭"]')?.click();
    await nextTick();
    expect(onClose).toHaveBeenCalledTimes(3);

    mounted.unmount();
  });

  it('SegmentedControl navigates enabled options via ArrowRight, ArrowLeft, Home, and End', async () => {
    const options: SegmentOption<'a' | 'b' | 'c' | 'd'>[] = [
      { value: 'a', label: '选项 A' },
      { value: 'b', label: '禁用 B', disabled: true },
      { value: 'c', label: '选项 C' },
      { value: 'd', label: '选项 D' },
    ];
    const current = ref<'a' | 'b' | 'c' | 'd'>('a');

    const mounted = mountComp(
      defineComponent({
        setup() {
          return () =>
            h(SegmentedControl<'a' | 'b' | 'c' | 'd'>, {
              modelValue: current.value,
              options,
              role: 'tablist',
              ariaLabel: '视图切换',
              'onUpdate:modelValue': (v: 'a' | 'b' | 'c' | 'd') => {
                current.value = v;
              },
            });
        },
      }),
    );

    const tabs = Array.from(mounted.root.querySelectorAll<HTMLButtonElement>('[role="tab"]'));
    expect(tabs).toHaveLength(4);
    expect(tabs[0].getAttribute('aria-selected')).toBe('true');

    // ArrowRight skips disabled option B -> selects C
    tabs[0].focus();
    tabs[0].dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    await nextTick();
    expect(current.value).toBe('c');
    expect(document.activeElement).toBe(tabs[2]);
    expect(tabs[2].getAttribute('aria-selected')).toBe('true');

    // End -> selects D
    tabs[2].dispatchEvent(new KeyboardEvent('keydown', { key: 'End', bubbles: true }));
    await nextTick();
    expect(current.value).toBe('d');
    expect(document.activeElement).toBe(tabs[3]);

    // ArrowRight wraps around -> selects A
    tabs[3].dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    await nextTick();
    expect(current.value).toBe('a');
    expect(document.activeElement).toBe(tabs[0]);

    // ArrowLeft wraps backward -> selects D
    tabs[0].dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowLeft', bubbles: true }));
    await nextTick();
    expect(current.value).toBe('d');

    // Home -> selects A
    tabs[3].dispatchEvent(new KeyboardEvent('keydown', { key: 'Home', bubbles: true }));
    await nextTick();
    expect(current.value).toBe('a');

    mounted.unmount();
  });
});

describe('chat charting helpers: highlights & clockFormat', () => {
  it.each([
    ['slot 72', '17:45'],
    ['第 72 个时段负荷较高', '17:45负荷较高'],
    ['晚高峰 slot 69-80 负荷突出', '晚高峰 17:00–20:00 负荷突出'],
    ['17:45（slot 72）与 17:45 (17:45) 均达峰值', '17:45与 17:45 均达峰值'],
    ['全天 96 时段覆盖率正常，时段 1 负荷较低', '全天 96 时段覆盖率正常，00:00 负荷较低'],
  ])('humanizeClockText("%s") -> "%s"', (input, expected) => {
    expect(humanizeClockText(input)).toBe(expected);
  });

  it('isUncertifiedResult detects certified flags, explore/open_sql intents, AI SQL tags, and LLM trace', () => {
    const base: ResultViewData = {
      status: 'ok', link: null, trace: [], sources: [],
      answer: 'ok',
    };
    expect(isUncertifiedResult(null)).toBe(false);
    expect(isUncertifiedResult({ ...base, semantic: { metrics: [], certified: true } })).toBe(false);
    expect(isUncertifiedResult({ ...base, semantic: { metrics: [], certified: false } })).toBe(true);
    expect(isUncertifiedResult({ ...base, query_method: 'model_sql' })).toBe(true);
    expect(isUncertifiedResult({ ...base, trace: [{ strategy: 'llm', summary: 'sql' }] })).toBe(true);
  });

  it('labels SQL generation method explicitly for model vs rule/template vs HBase vs fallback', () => {
    expect(queryMethodInfo('model_sql')).toMatchObject({
      label: '模型编写 SQL · 未认证', short: '模型编写 SQL', tone: 'amber',
    });
    expect(queryMethodInfo('semantic')).toMatchObject({
      label: '规则编译 SQL · 认证口径', short: '规则编译 SQL', tone: 'teal',
    });
    expect(queryMethodInfo('template').label).toBe('固定模板 SQL · 认证口径');
    expect(queryMethodInfo('tool_lookup')).toMatchObject({
      label: 'HBase 点查 · 无 SQL', tone: 'blue',
    });
    expect(queryMethodInfo('fallback')).toMatchObject({
      label: '本地规则兜底 · 未认证', tone: 'amber',
    });
    expect(queryMethodInfo('lookup').label).toBe('业务工具查询');
    expect(queryMethodInfo('analysis').label).toBe('固定模板 SQL + 内置算子 · 认证口径');
    expect(queryMethodInfo(undefined).label).toBe('查询方式未记录');
    expect(queryMethodInfo('model_sql').description).toContain('模型根据问题自由编写');
    expect(queryMethodInfo('semantic').description).toContain('非模型自由编写');
  });

  it('computeKpiHighlights supports backend priority, multi-series time-series fallback, and categorical fallback', () => {
    const baseTurn: ResultViewData = {
      status: 'ok', link: null, trace: [], sources: [],
      answer: 'ok',
    };

    // 1. Time-series multi-series table isolates primary/actual series
    const tsTable: ResultTable = {
      row_count: 4,
      columns: [
        { key: 'slot', label: '时段', role: 'time' },
        { key: 'series', label: '系列', role: 'dimension' },
        { key: 'charge_load_kw', label: '充电负荷', unit: 'kW', role: 'measure' },
      ],
      rows: [
        { slot: 1, series: '实际负荷', charge_load_kw: 100 },
        { slot: 73, series: '实际负荷', charge_load_kw: 300 },
        { slot: 1, series: '均值基线', charge_load_kw: 900 },
        { slot: 73, series: '均值基线', charge_load_kw: 900 },
      ],
    };
    const tsSpec: ChartSpec = { mark: 'line', encoding: { x: 'slot', y: 'charge_load_kw', color: 'series' } };
    const tsKpis = computeKpiHighlights({ result: baseTurn, table: tsTable, spec: tsSpec });
    expect(tsKpis.map((k) => k.label)).toEqual(['当前峰值', '当前均值', '当前峰均比']);
    expect(tsKpis[0]).toEqual({ label: '当前峰值', value: '300 kW', sub: '18:00' });
    expect(tsKpis[1]).toEqual({ label: '当前均值', value: '200 kW', sub: '仅 2 个时段' });
    expect(tsKpis[2]).toEqual({ label: '当前峰均比', value: '1.5×', sub: '波峰较明显' });

    const selected = { result_id: 'main', status: 'ok' as const, window: {slot_window: [69, 80]},
      title: '全市负荷', query_method: 'analysis' as const, answer: 'ok', link: null };
    const partial = { ...baseTurn, ...selected };
    const partialKpis = computeKpiHighlights({result: partial, table: tsTable, spec: tsSpec});
    expect(partialKpis[1].label).toBe('时段均值');
    const jumps = {...partial, facts: {
      mean_kw: 100, observed_slots: 11, expected_slots: 12, rise_kw: 60, rise_slot: 72,
      drop_kw: -40, drop_slot: 73,
    }};
    expect(computeKpiHighlights({result: jumps, table: tsTable, spec: tsSpec})).toEqual([
      {label: '观测均值', value: '100 kW', sub: '有效时段 11/12'},
      {label: '最大上升', value: '60 kW', sub: '17:45'},
      {label: '最大回落', value: '40 kW', sub: '18:00'},
    ]);
    const windowResult = { ...partial, facts: {
      actual_window_avg_kw: 123.45, baseline_window_avg_kw: 156.06, baseline_days: 3,
      fault_window_time: '17:00-19:45', fault_window_piled_missing_rate_pct: 0, fault_window_missing_power: 0,
    }};
    expect(computeKpiHighlights({ result: windowResult, table: tsTable, spec: tsSpec })).toEqual([
      {label: '时段均值', value: '123.45 kW', sub: '17:00-19:45'},
      {label: '同期均值', value: '156.06 kW', sub: '基准期 3 天'},
      {label: '网侧缺测率', value: '0.00%', sub: '0 条'},
    ]);

    // 2. Categorical additive ranking computes top-3 share
    const rankTable: ResultTable = {
      row_count: 4,
      columns: [
        { key: 'district', label: '区县', role: 'dimension' },
        { key: 'energy_kwh', label: '日充电量', unit: 'kWh', role: 'measure' },
      ],
      rows: [
        { district: '浦东新区', energy_kwh: 400 },
        { district: '嘉定区', energy_kwh: 300 },
        { district: '闵行区', energy_kwh: 200 },
        { district: '黄浦区', energy_kwh: 100 },
      ],
    };
    const rankSpec: ChartSpec = { mark: 'bar_horizontal', encoding: { x: 'district', y: 'energy_kwh' } };
    const rankKpis = computeKpiHighlights({ result: baseTurn, table: rankTable, spec: rankSpec });
    expect(rankKpis).toEqual([
      { label: '榜首对象', value: '400 kWh', sub: '浦东新区' },
      { label: '前 3 占比', value: '90.0%', sub: '共 4 项' },
      { label: '样本均值', value: '250 kWh', sub: '共 4 项' },
    ]);

    // 3. Backend highlights take priority
    const withBackend = computeKpiHighlights({
      result: { ...baseTurn, highlights: [{ label: '服务端指标', value: '99.9%', sub: '实测' }] },
      table: rankTable,
      spec: rankSpec,
    });
    expect(withBackend).toEqual([{ label: '服务端指标', value: '99.9%', sub: '实测' }]);
  });
});

describe('LoadChart, QuestionMap keyboard interactions & useLive URL sync', () => {
  it('LoadChart emits pick on Enter and Space on .ticks/svg rect elements and shows empty StateView when empty', async () => {
    const points: Reading[] = [
      { slot: 71, start: '2026-09-07T17:30:00+08:00', value: 120000, quality: 'ok' },
      { slot: 72, start: '2026-09-07T17:45:00+08:00', value: 150000, quality: 'ok' },
      { slot: 73, start: '2026-09-07T18:00:00+08:00', value: 174246, quality: 'ok' },
    ];
    const picked: Reading[] = [];
    const showEmpty = ref(false);

    const mounted = mountComp(
      defineComponent({
        setup() {
          return () =>
            h(LoadChart, {
              points: showEmpty.value ? [] : points,
              active: points[2].start,
              onPick: (p: Reading) => picked.push(p),
            });
        },
      }),
    );

    const rects = Array.from(mounted.root.querySelectorAll<SVGRectElement>('svg rect'));
    expect(rects).toHaveLength(3);
    expect(rects[0].getAttribute('tabindex')).toBe('0');
    expect(rects[0].getAttribute('role')).toBe('button');

    rects[0].dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    rects[1].dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true }));
    expect(picked).toHaveLength(2);
    expect(picked[0]).toMatchObject(points[0]);
    expect(picked[1]).toMatchObject(points[1]);

    showEmpty.value = true;
    await nextTick();
    expect(mounted.root.querySelector('.state-empty')?.textContent).toContain('等待窗口数据');

    mounted.unmount();
  });

  it('QuestionMap uses explicit mapSpec with date_range, avoids timeseries fetch, skips refetch on focus-only changes, and publishes an explicit city reset', async () => {
    stubCanvasForMap();
    const shanghaiGeo = readFileSync('public/assets/shanghai.json', 'utf8');
    vi.stubGlobal('fetch', async (url: string) => {
      if (String(url).includes('shanghai.json')) return new Response(shanghaiGeo, { status: 200 });
      return new Response('[]', { status: 200 });
    });

    mockRequest.mockImplementation(async () =>
      makeEnvelope({
        date: '2026-09-07',
        date_range: ['2026-09-01', '2026-09-07'],
        points: [
          {
            grid_id: '125_120',
            lng: 121.52,
            lat: 31.31,
            district: '杨浦区',
            street: '长海路街道',
            value: 320.5,
            unit: 'kWh',
            quality: 'ok',
          },
        ],
        color_domain: { max: 500 },
        unit: 'kWh',
        metric: 'energy_kwh',
        mode: 'grid',
        slot: 0,
      }),
    );

    const cleared = vi.fn();
    const mounted = mountComp(QuestionMap, {
      mapSpec: {
        page: 'history',
        date: '2026-09-07',
        date_range: ['2026-09-01', '2026-09-07'],
        slot: 0,
        metric: 'energy_kwh',
        mode: 'grid',
        focus: '杨浦区',
        street: '长海路街道',
      },
      onRegionChange: cleared,
    });

    await vi.waitFor(() => {
      const heatmapCalls = mockRequest.mock.calls.filter((c) => c[0] === '/history/heatmap');
      expect(heatmapCalls.length).toBe(1);
      expect(heatmapCalls[0][1]).toMatchObject({
        date: '2026-09-07',
        from_date: '2026-09-01',
        to_date: '2026-09-07',
        slot: 0,
        metric: 'energy_kwh',
      });
    });
    expect(mockRequest.mock.calls.filter((c) => c[0] === '/history/timeseries')).toHaveLength(0);
    expect(mounted.root.querySelector('.mini-load')).toBeNull();
    expect(mounted.root.querySelector('.map-caption')?.textContent).toContain('2026-09-01 至 2026-09-07');
    expect(mounted.root.querySelector('.map-caption')?.textContent).toContain('长海路街道');

    const resetBtn = mounted.root.querySelector<HTMLButtonElement>('.map-note button')!;
    expect(resetBtn.textContent).toContain('显示全市');
    resetBtn.click();
    await nextTick();
    expect(cleared).toHaveBeenCalledWith({district:'',street:'',grid_id:''});
    expect(mockRequest.mock.calls.filter((c) => c[0] === '/history/heatmap')).toHaveLength(1);

    mounted.unmount();
  });

  it('useLive keeps the previous window visible, renders progressively, skips slot-independent series refetch and reuses cached heatmaps', async () => {
    setActivePinia(createPinia());
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/realtime', component: { template: '<div />' } }],
    });
    await router.push('/realtime?metric=charge_load_kw&slot=72&date=2026-09-07');
    await router.isReady();

    const overview = (slot: number) =>
      makeEnvelope({
        date: '2026-09-07',
        window: { slot, start: `2026-09-07T0${slot === 72 ? '17:45' : '18:00'}:00+08:00`, end: '', phase: 'final' },
        connection: { state: 'running', message: 'ok', last_update: '2026-09-07T18:00:05+08:00' },
        metrics: {},
        comparison: [],
      });
    const heatmap = (slot: number) =>
      makeEnvelope({
        points: [
          { grid_id: '125_120', lng: 121.5, lat: 31.3, district: '杨浦区', street: '长海路街道', value: slot, unit: 'kW', quality: 'ok' },
        ],
        color_domain: { max: 100 },
        unit: 'kW',
        metric: 'charge_load_kw',
        mode: 'grid',
        slot,
      });

    let resolve73Overview!: (value: unknown) => void;
    let resolve73Heat!: (value: unknown) => void;
    let slot73Requested = false;
    let holdRevisit = false;
    const held: Array<() => void> = [];
    const paths: string[] = [];
    mockRequest.mockImplementation((path: string, params: { slot?: number; metric?: string }) => {
      paths.push(path);
      if (path === '/realtime/overview') {
        if (params?.slot === 73 && !slot73Requested) {
          slot73Requested = true;
          return new Promise((resolve) => {
            resolve73Overview = resolve;
          });
        }
        if (holdRevisit && params?.slot === 72) {
          return new Promise((resolve) => held.push(() => resolve(overview(72))));
        }
        return Promise.resolve(overview(Number(params?.slot || 72)));
      }
      if (path === '/realtime/heatmap') {
        if (params?.slot === 73 && !resolve73Heat) {
          return new Promise((resolve) => {
            resolve73Heat = resolve;
          });
        }
        if (holdRevisit && params?.slot === 72) {
          return new Promise((resolve) => held.push(() => resolve(heatmap(72))));
        }
        return Promise.resolve(heatmap(Number(params?.slot || 72)));
      }
      if (path === '/realtime/timeseries') return Promise.resolve(makeEnvelope({ points: [] }));
      return Promise.resolve(makeEnvelope({ items: [], total: 0 }));
    });

    let live!: ReturnType<typeof useLive>;
    const mounted = mountComp(
      defineComponent({
        setup() {
          live = useLive(false);
          return () => h('div');
        },
      }),
      {},
      [createPinia(), router],
    );

    await vi.waitFor(() => {
      expect(live.data.value?.window?.slot).toBe(72);
      expect(live.heat.value?.slot).toBe(72);
      expect(live.loading.value).toBe(false);
    });
    const seriesCalls = () => mockRequest.mock.calls.filter((c) => c[0] === '/realtime/timeseries').length;
    expect(seriesCalls()).toBe(1);

    // Switch to another historical slot: old KPIs/map stay painted while requests run.
    await router.push('/realtime?metric=charge_load_kw&slot=73&date=2026-09-07');
    await vi.waitFor(() => expect(resolve73Overview).toBeTypeOf('function'));
    expect(live.loading.value).toBe(true);
    expect(live.data.value?.window?.slot).toBe(72);
    expect(live.heat.value?.slot).toBe(72);
    expect(seriesCalls()).toBe(1);

    // Overview arrives first: KPIs update before the slower heatmap is applied.
    resolve73Overview(overview(73));
    await vi.waitFor(() => expect(live.data.value?.window?.slot).toBe(73));
    expect(live.loading.value).toBe(true);
    expect(live.heat.value?.slot).toBe(72);

    await vi.waitFor(() => expect(typeof resolve73Heat).toBe('function'));
    resolve73Heat(heatmap(73));
    await vi.waitFor(() => {
      expect(live.heat.value?.slot).toBe(73);
      expect(live.loading.value).toBe(false);
      expect(live.error.value).toBe('');
    });

    // Revisiting slot 72 paints its cached heatmap immediately even while revalidating.
    holdRevisit = true;
    await router.push('/realtime?metric=charge_load_kw&slot=72&date=2026-09-07');
    await vi.waitFor(() => expect(live.heat.value?.slot).toBe(72));
    expect(live.loading.value).toBe(true);
    expect(held.length).toBeGreaterThanOrEqual(2);
    held.forEach((resolve) => resolve());
    await vi.waitFor(() => {
      expect(live.data.value?.window?.slot).toBe(72);
      expect(live.loading.value).toBe(false);
    });
    expect(seriesCalls()).toBe(1);

    mounted.unmount();
  });

  it('I8 keeps the current open reading in the last 12 points and rejects alerts from older windows', async () => {
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/realtime', component: {} }] });
    await router.push('/realtime?metric=veh_count');
    let live!: ReturnType<typeof useLive>;
    const frame = { slot: 1, start: '2026-09-07T00:00', phase: 'provisional' };
    const older = { slot: 96, start: '2026-09-06T23:45', phase: 'final' };
    let alertWindow = older;
    let value: number | null = 53;
    const points = Array.from({ length: 12 }, (_, i) => ({
      ...older, slot: 85 + i, start: '2026-09-06T' + (21 + Math.floor(i / 4)) + ':' + ['00','15','30','45'][i % 4], value: 100,
    }));
    mockRequest.mockImplementation(async (path: string) => {
      if (path === '/realtime/overview') return makeEnvelope({
        window: frame, metrics: { veh_count: { value }, charge_load_kw: { value: 42 } }, connection: { state: 'running' },
      });
      if (path === '/realtime/timeseries') return makeEnvelope({ points });
      if (path === '/realtime/alerts') return makeEnvelope({
        window: alertWindow, items: alertWindow === older ? [{ window_start: older.start }] : [], total: alertWindow === older ? 1 : 0,
      });
      return makeEnvelope({ slot: 1, points: [] });
    });
    const mounted = mountComp(defineComponent({
      setup() { live = useLive(); return () => h('div'); },
    }), {}, [createPinia(), router]);
    await vi.waitFor(() => expect(live.loading.value).toBe(false));
    expect(live.series.value).toHaveLength(12);
    expect(live.series.value.at(-1)).toEqual({ ...frame, value });
    expect(live.alerts.value.total).toBe(0);
    expect(live.error.value).toContain('告警');
    alertWindow = frame;
    value = null;
    await live.refresh();
    expect(live.series.value.at(-1)?.value).toBeNull();
    expect(live.error.value).toBe('');
    value = 57;
    await router.push('/realtime?metric=veh_count&date=2026-09-07&slot=1');
    await vi.waitFor(() => expect(live.series.value.at(-1)?.value).toBe(57));
    expect(live.stateLabel.value).not.toContain('回看');
    mounted.unmount();
  });

  it('renders a dedicated waiting panel and a separate reconciliation message on a fixed latest URL', async () => {
    const router = createRouter({ history: createMemoryHistory(), routes: [{path:'/realtime',component:{render:()=>null}}] });
    await router.push('/realtime?date=2026-09-07&slot=73');
    let live!: ReturnType<typeof useLive>;
    let waiting = true;
    mockRequest.mockImplementation(async (path: string) => {
      const state = waiting ? 'waiting' : 'running';
      const window = waiting ? null : {slot:73, phase:'final', start:'2026-09-07T18:00', end:'2026-09-07T18:15'};
      const data = path.endsWith('overview') ? {window, metrics:{}, comparison:[], connection:{
        state, live_state:state, finalization:waiting ? null : 'pending', message:waiting ? '等待数据' : '正在核对末窗',
        expected_windows: waiting ? null : 96, final_windows: waiting ? null : 95,
      }} : path.endsWith('alerts') ? {items:[],total:0} : {slot:73,points:[]};
      const e = makeEnvelope(data);
      return {...e,meta:{...e.meta,mode:'replay',stream_state:state}};
    });
    const mounted = mountComp(defineComponent({setup(){
      useDashboardStore().mockEnabled = false;
      live = useLive();
      const stream = reactive(live);
      return () => h(WindowPanel,{ stream, live:true, mock:false });
    }}), {}, [createPinia(), router]);
    await vi.waitFor(() => expect(live.loading.value).toBe(false));
    expect(mounted.root.textContent).toContain('等待数据');
    expect(mounted.root.textContent).not.toMatch(/暂无告警|告警 0|当前窗口/);
    waiting = false;
    await live.refresh();
    expect(live.stateLabel.value).toBe('正在核对末窗');
    expect(mounted.root.textContent).toContain('已确认 95/96 窗');
    mounted.unmount();
  });

  it('AUTO-17 checks five states, scoped trends, restart isolation and transport errors while reviewing', async () => {
    const router = createRouter({history:createMemoryHistory(),routes:[{path:'/realtime',component:{render:()=>null}}]});
    await router.push('/realtime?slot=73&metric=veh_count&focus=杨浦区&street=长海路街道');
    let live!: ReturnType<typeof useLive>;
    let state = 'review', run = 'a', partRun = 'a';
    let liveState: string | undefined;
    mockRequest.mockImplementation(async (path:string) => {
      if (state === 'network') throw Error('接口请求失败');
      const overview = path === '/realtime/overview';
      const data = overview ? {window:{slot:73,start:'2026-09-07T18:00'}, connection:{state, live_state:liveState, run_id:run},metrics:{}} :
        path === '/realtime/alerts' ? {items:[{alert_id:partRun}],total:1} : {slot:73,points:[{value:1}]};
      const envelope = makeEnvelope(data);
      return {...envelope,meta:{...envelope.meta,mode:'replay',stream_state:state,run_id:overview ? run : partRun}};
    });
    const mounted = mountComp(defineComponent({setup(){live = useLive();return () => h('div')}}),{},[createPinia(),router]);
    await vi.waitFor(() => expect(live.loading.value).toBe(false));
    expect(live.stateLabel.value).toContain('回看');
    const requestFor = (path:string) => mockRequest.mock.calls.find(([name]) => name === '/realtime/' + path)?.[1];
    for (const name of ['overview','timeseries','alerts']) expect(requestFor(name)).toMatchObject({scope:'street',id:'长海路街道'});
    expect(requestFor('timeseries').metric).toBe('veh_count');
    expect(live.alerts.value.total).toBe(1);
    liveState = 'stale';
    await live.refresh();
    expect(live.stateLabel.value).toContain('回看');
    expect(live.healthLabel.value).toBe('断流');
    expect(live.stale.value).toBe(true);
    liveState = 'completed';
    await live.refresh();
    expect(live.stateLabel.value).toContain('回看');
    expect(live.healthLabel.value).toBe('回放已结束');
    expect(live.stale.value).toBe(false);
    liveState = undefined;
    run = 'b';
    await live.refresh();
    expect(live.heat.value).toBeNull();
    expect(live.alerts.value.total).toBe(0);
    expect(live.series.value).toHaveLength(0);
    partRun = run = 'c';
    await live.refresh();
    expect(live.series.value).toHaveLength(1);
    partRun = run = 'd';
    await live.refresh();
    expect(live.series.value).toHaveLength(1);
    expect(live.error.value).toBe('');
    for (const [next,label] of [['waiting','等待数据'],['running','实时流'],['stale','断流'],['completed','回放已结束']]) {
      state = next;
      await live.refresh();
      expect(live.stateLabel.value).toContain(label);
      expect(live.stateLabel.value).not.toContain('回看');
      expect(live.healthLabel.value).toBe('');
      expect(live.stale.value).toBe(next === 'stale');
      if (next === 'waiting') expect(live.data.value?.window).toBeNull();
    }
    state = 'network';
    await live.refresh();
    expect(live.error.value).toContain('接口请求失败');
    expect(live.stateLabel.value).toBe('连接异常');
    expect(live.stale.value).toBe(false);
    expect(live.data.value).toBeUndefined();
    mounted.unmount();
  });

  it('restores the pinned realtime request after reload without replacing the history map range', async () => {
    const router = createRouter({history:createMemoryHistory(), routes:[{path:'/realtime',component:{render:()=>null}}]});
    await router.push('/realtime?slot=79&date=2026-09-07&focus=杨浦区&street=长海路街道&metric=veh_count');
    mockRequest.mockRejectedValue(new Error('接口暂不可用'));
    const component = defineComponent({setup() { useLive(); return () => h('div'); }});
    const pinia = createPinia();
    const store = useDashboardStore(pinia);
    store.applyQueryParams({focus:'浦东新区', street:'张江镇', from_date:'2026-09-01', to_date:'2026-09-07'});
    const mounted = mountComp(component, {}, [pinia, router]);
    store.persist();
    expect(JSON.parse(localStorage.getItem('evcharging.ui.a1')!)).toMatchObject({
      focusStreet:'长海路街道', slot:79, metric:'veh_count', dateRange:null,
    });
    mounted.unmount();
    const next = createPinia();
    const restored = useDashboardStore(next);
    restored.restoreOnce();
    expect(restored.dateRange).toEqual(['2026-09-01','2026-09-07']);
    expect(restored.focusStreet).toBe('张江镇');
    expect(useChatThreadStore(next).buildRequestContext()).toMatchObject({
      page:'realtime', street:'长海路街道', district:'杨浦区', metric:'veh_count',
    });
    await router.push('/realtime');
    mockRequest.mockClear();
    const reopened = mountComp(component, {}, [next, router]);
    const lastOverview = () => mockRequest.mock.calls.filter(([path]) => path === '/realtime/overview').at(-1)?.[1];
    expect(lastOverview()).toEqual({scope:'street', id:'长海路街道', slot:79, date:'2026-09-07'});
    await router.push('/realtime?scope=city&metric=charge_load_kw');
    await nextTick();
    expect(lastOverview()).toEqual({scope:'city', id:undefined});
    expect(restored.liveView).toMatchObject({focusStreet:'', focusDistrict:'', slot:0});
    reopened.unmount();
  });

  it('useLive URL sync does not double-trigger duplicate refresh() calls', async () => {
    setActivePinia(createPinia());
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/realtime', component: { template: '<div />' } }],
    });
    await router.push('/realtime?metric=charge_load_kw&slot=73');
    await router.isReady();

    mockRequest.mockImplementation(async (path: string) => {
      if (path === '/realtime/overview') {
        return makeEnvelope({
          date: '2026-09-07',
          window: { slot: 73, start: '2026-09-07T18:00:00+08:00', end: '2026-09-07T18:15:00+08:00' },
          connection: { state: 'ok', last_tick: null },
          kpis: [],
          alarms_summary: { open_count: 0, critical_count: 0 },
        });
      }
      if (path === '/realtime/heatmap') {
        return makeEnvelope({ points: [], color_domain: { max: 100 }, unit: 'kW', metric: 'charge_load_kw', mode: 'grid', slot: 73 });
      }
      if (path === '/realtime/timeseries') {
        return makeEnvelope({ points: [] });
      }
      return makeEnvelope({ items: [], total: 0 });
    });

    let live!: ReturnType<typeof useLive>;
    const mounted = mountComp(
      defineComponent({
        setup() {
          live = useLive(false);
          return () => h('div');
        },
      }),
      {},
      [createPinia(), router],
    );

    const overviewCount = () => mockRequest.mock.calls.filter((c) => c[0] === '/realtime/overview').length;
    await vi.waitFor(() => expect(overviewCount()).toBe(1));
    await nextTick();
    await Promise.resolve();
    expect(overviewCount()).toBe(1);

    // Changing URL query (including metric & focus) syncs state without firing a duplicate second refresh
    await router.push('/realtime?metric=load_ratio&focus=%E6%B5%A6%E4%B8%9C%E6%96%B0%E5%8C%BA&slot=73');
    await vi.waitFor(() => expect(overviewCount()).toBe(2));
    await nextTick();
    await Promise.resolve();
    expect(live.metric.value).toBe('load_ratio');
    expect(overviewCount()).toBe(2);

    // Subsequent explicit metric change triggers exactly one refresh
    live.metric.value = 'charging_veh_count';
    await vi.waitFor(() => expect(overviewCount()).toBe(3));

    mounted.unmount();
  });
});

describe('routeSummary access paths', () => {
  it('shows the declarative HBase access path and whether telemetry calibrated the score', () => {
    const text = routeSummary({
      mode: 'cost', chosen: 'hbase', score_ms: 45, access_path_id: 'street_point',
      cost_source: 'telemetry', reason: '预计评分 45 ms 为最低',
    });
    expect(text).toContain('代价评分 → HBase');
    expect(text).toContain('路径 street_point');
    expect(text).toContain('实测校准');
  });

  it('keeps the compact summary when no access path or telemetry is present', () => {
    expect(routeSummary({ mode: 'cost', chosen: 'mysql', score_ms: 101 })).toBe(
      '代价评分 → MySQL · 评分 101 ms',
    );
  });

  it('explains a cold HBase candidate losing to a warm MySQL lookup', () => {
    const cold = routeCandidateSummary({
      engine: 'hbase', eligible: true, score_ms: 1270, cost_ms: 1270,
      connection_state: 'cold', cold_start_ms: 1200, cold_start_source: 'prior',
      cost_source: 'prior', components: { base_ms: 70, cold_start_ms: 1200 },
    });
    expect(cold).toBe('HBase：评分 1270 ms · 冷启动 +1200 ms · 静态先验');
    expect(routeCandidateSummary({
      engine: 'mysql', eligible: true, score_ms: 186, cost_ms: 186, cost_source: 'prior',
    })).toBe('MySQL：评分 186 ms · 静态先验');
    expect(routeCandidateSummary({
      engine: 'hbase', eligible: false, reason: 'HBase 缺少该范围的覆盖证明。',
    })).toBe('HBase：未入选（HBase 缺少该范围的覆盖证明。）');
  });

  it('labels a warm HBase candidate with its hot base cost', () => {
    expect(routeCandidateSummary({
      engine: 'hbase', eligible: true, score_ms: 70, cost_ms: 70,
      connection_state: 'warm', cold_start_ms: 0, cost_source: 'prior',
      components: { base_ms: 70, cold_start_ms: 0 },
    })).toContain('热态 70 ms');
  });
});
