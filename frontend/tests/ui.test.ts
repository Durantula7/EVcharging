// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { createApp, defineComponent, h, nextTick, ref, type Component } from 'vue';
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
import KpiCard from '@/pages/chat/components/KpiCard.vue';
import { humanizeClockText } from '@/pages/chat/charting/clockFormat';
import LoadChart from '@/pages/realtime/LoadChart.vue';
import { useLive } from '@/pages/realtime/useLive';
import QuestionMap from '@/components/map/QuestionMap.vue';
import type { ChartSpec, ChatTurnData, ResultTable } from '@/api/models';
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

describe('useAsyncResource', () => {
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
    const base: ChatTurnData = {
      turn_id: 't1',
      session_id: 's1',
      status: 'answered',
      mode: 'strict',
      answer: 'ok',
    };
    expect(isUncertifiedResult(null)).toBe(false);
    expect(isUncertifiedResult({ ...base, semantic: { metrics: [], certified: true } })).toBe(false);
    expect(isUncertifiedResult({ ...base, semantic: { metrics: [], certified: false } })).toBe(true);
    expect(isUncertifiedResult({ ...base, intent: 'explore' })).toBe(true);
    expect(isUncertifiedResult({ ...base, intent: 'open_sql' })).toBe(true);
    expect(isUncertifiedResult({ ...base, steps: [{ stage: 'query', status: 'ok', tags: ['AI 生成 SQL'] }] })).toBe(
      true,
    );
    expect(isUncertifiedResult({ ...base, trace: [{ strategy: 'llm', summary: 'sql' }] })).toBe(true);
  });

  it('computeKpiHighlights supports backend priority, multi-series time-series fallback, and categorical fallback', () => {
    const baseTurn: ChatTurnData = {
      turn_id: 't1',
      session_id: 's1',
      status: 'answered',
      mode: 'strict',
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
    // A 2-slot subset must never be labelled as full-day peak/average.
    expect(tsKpis.map((k) => k.label)).toEqual(['当前结果峰值', '当前结果均值', '当前峰均比']);
    expect(tsKpis[0]).toEqual({ label: '当前结果峰值', value: '300 kW', sub: '18:00' });
    expect(tsKpis[1]).toEqual({ label: '当前结果均值', value: '200 kW', sub: '仅 2 个时段' });
    expect(tsKpis[2]).toEqual({ label: '当前峰均比', value: '1.5×', sub: '' });

    // A complete 96-slot day (or explicit facts.complete_day) keeps full-day labels.
    const fullDayTable: ResultTable = {
      row_count: 96,
      columns: [
        { key: 'slot', label: '时段', role: 'time' },
        { key: 'charge_load_kw', label: '充电负荷', unit: 'kW', role: 'measure' },
      ],
      rows: Array.from({ length: 96 }, (_, i) => ({
        slot: i + 1,
        charge_load_kw: i === 72 ? 500 : 100,
      })),
    };
    const fullDaySpec: ChartSpec = { mark: 'line', encoding: { x: 'slot', y: 'charge_load_kw' } };
    const fullDayKpis = computeKpiHighlights({ result: baseTurn, table: fullDayTable, spec: fullDaySpec });
    expect(fullDayKpis.map((k) => k.label)).toEqual(['全天峰值', '全天均值', '峰均比']);
    expect(fullDayKpis[0]).toEqual({ label: '全天峰值', value: '500 kW', sub: '18:00' });
    expect(fullDayKpis[1].sub).toBe('96 时段');
    expect(fullDayKpis[2].sub).toBe('晚高峰集中');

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

  it('shows the concrete date beside the time in KPI context and ranged slot-ranking highlights', () => {
    const singleTable: ResultTable = {
      row_count: 1,
      columns: [
        { key: 'date', label: '日期', role: 'time' },
        { key: 'slot', label: '时段', role: 'time' },
        { key: 'veh_count', label: '车流量', unit: '辆', role: 'measure' },
      ],
      rows: [{ date: '2026-09-01', slot: 72, veh_count: 419000 }],
    };
    const singleSpec: ChartSpec = { mark: 'kpi', encoding: { x: 'slot', y: 'veh_count' }, unit: '辆' };
    const { root, unmount } = mountComp(KpiCard, { table: singleTable, spec: singleSpec });
    try {
      expect(root.textContent).toContain('419,000');
      expect(root.textContent).toContain('2026-09-01');
      expect(root.textContent).toContain('17:45');
    } finally {
      unmount();
    }

    const baseTurn: ChatTurnData = {
      turn_id: 't-range', session_id: 's1', status: 'answered', mode: 'strict', answer: 'ok',
    };
    const rankTable: ResultTable = {
      row_count: 2,
      columns: singleTable.columns,
      rows: [
        { date: '2026-09-01', slot: 72, veh_count: 419000 },
        { date: '2026-09-02', slot: 72, veh_count: 410000 },
      ],
    };
    const rankSpec: ChartSpec = { mark: 'bar_horizontal', encoding: { x: 'slot', y: 'veh_count' }, unit: '辆' };
    const kpis = computeKpiHighlights({ result: baseTurn, table: rankTable, spec: rankSpec });
    expect(kpis[0]).toEqual({ label: '榜首对象', value: '419,000 辆', sub: '2026-09-01 17:45' });
    expect(kpis.some((k) => k.label === '当前结果峰值')).toBe(false);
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

  it('QuestionMap uses only the explicit mapSpec and has no generic city curve', async () => {
    stubCanvasForMap();
    const shanghaiGeo = readFileSync('public/assets/shanghai.json', 'utf8');
    vi.stubGlobal('fetch', async (url: string) => {
      if (String(url).includes('shanghai.json')) return new Response(shanghaiGeo, { status: 200 });
      return new Response('[]', { status: 200 });
    });

    mockRequest.mockReset();
    mockRequest.mockImplementation(async (path: string, params: Record<string, unknown>) => {
      if (path === '/history/heatmap') {
        expect(params).toMatchObject({
          date: '2026-09-07',
          slot: 74,
          metric: 'load_ratio',
          mode: 'grid',
        });
        return makeEnvelope({
          points: [
            {
              grid_id: '125_120',
              district: '杨浦区',
              street: '长海路街道',
              lng: 121.5,
              lat: 31.3,
              value: 0.03,
              unit: 'ratio',
              quality: 'ok',
            },
          ],
          color_domain: { max: 0.2 },
          unit: 'ratio',
          metric: 'load_ratio',
          mode: 'grid',
          slot: 74,
        });
      }
      throw new Error(`unexpected request ${path}`);
    });

    const mounted = mountComp(QuestionMap, {
      mapSpec: {
        page: 'history',
        date: '2026-09-07',
        slot: 74,
        metric: 'load_ratio',
        mode: 'grid',
        focus: '杨浦区',
        street: null,
        grid_id: '125_120',
      },
    });

    await vi.waitFor(() =>
      expect(mounted.root.querySelector('.map-caption')?.textContent).toContain('18:15'),
    );
    expect(mounted.root.querySelector('.map-caption')?.textContent).toContain('杨浦区');
    expect(mounted.root.querySelector('.map-caption')?.textContent).toContain('负载率');
    expect(mounted.root.querySelector('.map-note')?.textContent).toContain('125_120');
    expect(mounted.root.querySelector('.mini-load')).toBeNull();
    expect(mockRequest.mock.calls.filter((c) => c[0] === '/history/timeseries')).toHaveLength(0);

    mounted.unmount();
  });

  it('QuestionMap focuses a linked street and clears back to the whole city', async () => {
    stubCanvasForMap();
    const shanghaiGeo = readFileSync('public/assets/shanghai.json', 'utf8');
    vi.stubGlobal('fetch', async (url: string) => {
      if (String(url).includes('shanghai.json')) return new Response(shanghaiGeo, { status: 200 });
      return new Response('[]', { status: 200 });
    });

    mockRequest.mockReset();
    mockRequest.mockImplementation(async (path: string) => {
      if (path !== '/history/heatmap') throw new Error(`unexpected request ${path}`);
      return makeEnvelope({
        points: [
          {
            grid_id: 'pt1',
            district: '普陀区',
            street: '桃浦镇',
            lng: 121.39,
            lat: 31.25,
            value: 70000,
            unit: 'kWh',
            quality: 'ok',
          },
          {
            grid_id: 'pt2',
            district: '普陀区',
            street: '长征镇',
            lng: 121.38,
            lat: 31.24,
            value: 60000,
            unit: 'kWh',
            quality: 'ok',
          },
          {
            grid_id: 'cn1',
            district: '长宁区',
            street: '新泾镇',
            lng: 121.36,
            lat: 31.21,
            value: 50000,
            unit: 'kWh',
            quality: 'ok',
          },
        ],
        color_domain: { max: 70000 },
        unit: 'kWh',
        metric: 'energy_kwh',
        mode: 'grid',
        slot: 0,
      });
    });

    const clearMapOverride = vi.fn();
    const mounted = mountComp(QuestionMap, {
      mapSpec: {
        page: 'history',
        date: '2026-09-07',
        slot: 0,
        metric: 'energy_kwh',
        mode: 'grid',
        focus: '普陀区',
        street: '桃浦镇',
        grid_id: null,
      },
      onClearMapOverride: clearMapOverride,
    });

    await vi.waitFor(() => {
      const caption = mounted.root.querySelector('.map-caption')?.textContent || '';
      expect(caption).toContain('普陀区');
      expect(caption).toContain('桃浦镇');
      expect(caption).toContain('日充电量');
    });
    expect(mounted.root.querySelector('.map-note')?.textContent).toContain('1 个网格');
    const showCity = mounted.root.querySelector<HTMLButtonElement>('.map-note button');
    expect(showCity).not.toBeNull();
    showCity!.click();
    await nextTick();
    await vi.waitFor(() => {
      const caption = mounted.root.querySelector('.map-caption')?.textContent || '';
      expect(caption).not.toContain('桃浦镇');
      expect(caption).toContain('上海市');
      expect(caption).toContain('日充电量');
    });
    expect(mounted.root.querySelector('.map-note')?.textContent).toContain('3 个网格');
    expect(mounted.root.querySelector('.map-note button')).toBeNull();
    expect(clearMapOverride).toHaveBeenCalledTimes(1);
    expect(mockRequest.mock.calls.filter((c) => c[0] === '/history/heatmap')).toHaveLength(1);

    mounted.unmount();
  });

  it('QuestionMap requests a date-range heatmap and shows the range in the caption', async () => {
    stubCanvasForMap();
    const shanghaiGeo = readFileSync('public/assets/shanghai.json', 'utf8');
    vi.stubGlobal('fetch', async (url: string) => {
      if (String(url).includes('shanghai.json')) return new Response(shanghaiGeo, { status: 200 });
      return new Response('[]', { status: 200 });
    });

    mockRequest.mockReset();
    mockRequest.mockImplementation(async (path: string, params: Record<string, unknown>) => {
      if (path !== '/history/heatmap') throw new Error(`unexpected request ${path}`);
      expect(params).toMatchObject({
        date: '2026-09-07',
        from_date: '2026-09-01',
        to_date: '2026-09-07',
        slot: 0,
        metric: 'energy_kwh',
        mode: 'grid',
      });
      return makeEnvelope({
        points: [
          {
            grid_id: 'pt1',
            district: '普陀区',
            street: '桃浦镇',
            lng: 121.39,
            lat: 31.25,
            value: 495763.02,
            unit: 'kWh',
            quality: 'ok',
          },
          {
            grid_id: 'yp1',
            district: '杨浦区',
            street: '长海路街道',
            lng: 121.52,
            lat: 31.3,
            value: 466909.95,
            unit: 'kWh',
            quality: 'ok',
          },
        ],
        color_domain: { max: 495763.02 },
        unit: 'kWh',
        metric: 'energy_kwh',
        mode: 'grid',
        slot: 0,
        date_range: ['2026-09-01', '2026-09-07'],
      });
    });

    const mounted = mountComp(QuestionMap, {
      mapSpec: {
        page: 'history',
        date: '2026-09-07',
        date_range: ['2026-09-01', '2026-09-07'],
        slot: 0,
        metric: 'energy_kwh',
        mode: 'grid',
        focus: null,
        street: null,
        grid_id: null,
      },
    });

    await vi.waitFor(() => {
      const caption = mounted.root.querySelector('.map-caption')?.textContent || '';
      expect(caption).toContain('2026-09-01 至 2026-09-07');
      expect(caption).toContain('日充电量');
    });
    expect(mounted.root.querySelector('.map-note')?.textContent).toContain('2 个网格');
    expect(mounted.root.querySelector('.mini-load')).toBeNull();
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
