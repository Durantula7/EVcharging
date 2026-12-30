import { ref, computed, watch, shallowRef, nextTick, onUnmounted, onActivated, onDeactivated, getCurrentInstance } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { request } from '@/api/request';
import type { ApiEnvelope, StreamState } from '@/api/client';
import { liveSelection, regionParams, useDashboardStore } from '@/stores/dashboard';
import {
  streamLabels,
  type LiveOverview,
  type Reading,
  type LiveKey,
  type Rule,
  type LiveAlert,
  type AlertList,
} from '@/api/live';
import type { Heat } from '@/api/models';

const HEAT_CACHE_LIMIT = 8;

function isAbortError(cause: unknown): boolean {
  if (!cause || typeof cause !== 'object') return false;
  const err = cause as { name?: string; code?: string };
  return err.name === 'AbortError' || err.code === 'ABORT_ERR';
}

export function useLive(embedded = false) {
  const store = useDashboardStore();
  const route = useRoute(),
    router = useRouter();
  const data = shallowRef<LiveOverview>(),
    heat = shallowRef<Heat | null>(null),
    series = shallowRef<Reading[]>([]);
  const alerts = shallowRef<AlertList>({ items: [], total: 0 }),
    rules = shallowRef<Rule[]>([]);
  const metric = ref<LiveKey>('charge_load_kw'),
    mode = ref<Heat['mode']>('grid');
  const district = ref(''),
    street = ref(''),
    gridId = ref(''),
    selected = computed(() =>
      gridId.value ? heat.value?.points.find((p) => p.grid_id === gridId.value) : undefined,
    );
  const slot = ref(0),
    day = ref(''),
    loading = ref(false);
  const error = ref(''),
    message = ref(''),
    source = ref(''),
    status = ref('open'),
    mutating = ref(false);
  const query = computed(() => (slot.value ? { slot: slot.value, date: day.value } : {}));
  const region = computed(() => regionParams(district.value, street.value, gridId.value));
  const streamState = ref<StreamState>('waiting');
  const health = computed(() => data.value?.connection.live_state ?? streamState.value);
  const stale = computed(() => !!data.value && health.value === 'stale');
  const closing = computed(() => data.value?.connection.finalization);
  const stateLabel = computed(() => {
    if (!data.value && error.value) return '连接异常';
    const label = closing.value && streamState.value !== 'review'
      ? data.value?.connection.message : streamLabels[streamState.value];
    return (label || '状态未知') + (store.mockEnabled ? ' · 本地回放' : '');
  });
  const healthLabel = computed(() => {
    if (!data.value || streamState.value !== 'review') return '';
    if (closing.value) return data.value.connection.message;
    return health.value === 'stale' || health.value === 'completed' ? streamLabels[health.value] : '';
  });
  let runId = '';
  let trendKey = '';
  // Completed old windows are immutable; keep their map payloads for instant revisits.
  // Fresh requests always revalidate in the background so reset/replay changes still appear.
  const heatCache = new Map<string, Heat>();
  let disposed = false,
    active = true,
    syncing = false,
    lastSyncedPath = '',
    version = 0,
    timer: number | undefined,
    activeController: AbortController | null = null;

  function saveView() {
    if (embedded || !active) return;
    store.liveView = {
      slot: slot.value, date: day.value, metric: metric.value, mapMode: mode.value,
      selectedGridId: gridId.value, focusDistrict: district.value, focusStreet: street.value,
    };
  }

  function syncFromUrl() {
    syncing = true;
    const prevMetric = metric.value;
    const prevMode = mode.value;
    try {
      const q = embedded ? {} : route.query;
      const explicit = ['slot', 'date', 'scope', 'focus', 'street', 'grid', 'metric', 'mode'].some(key => key in q);
      const view = !embedded && !explicit && store.liveView ? store.liveView : liveSelection(q);
      slot.value = view.slot;
      day.value = view.date;
      metric.value = view.metric;
      gridId.value = view.selectedGridId;
      district.value = view.focusDistrict;
      street.value = view.focusStreet;
      mode.value = view.mapMode;
      saveView();
      if (metric.value !== prevMetric || mode.value !== prevMode) {
        heat.value = null;
      }
    } finally {
      nextTick(() => {
        syncing = false;
      });
    }
  }

  function heatKey(params: Record<string, unknown>) {
    return [runId, String(params.date ?? ''), String(params.slot ?? ''), metric.value, mode.value].join('|');
  }
  function cacheHeat(key: string, value: Heat) {
    if (!key || !value?.points?.length) return;
    if (heatCache.has(key)) heatCache.delete(key);
    heatCache.set(key, value);
    while (heatCache.size > HEAT_CACHE_LIMIT) {
      const oldest = heatCache.keys().next().value;
      if (oldest === undefined) break;
      heatCache.delete(oldest);
    }
  }

  function selectDistrict(name = '') {
    gridId.value = '';
    street.value = '';
    district.value = name === district.value ? '' : name;
  }
  function jumpToAlert(a: LiveAlert) {
    if (!a.grid_id) {
      selectDistrict();
      return;
    }
    gridId.value = a.grid_id;
    district.value = a.district || '';
    street.value = a.street || '';
    mode.value = 'grid';
  }
  function go(point?: Pick<Reading, 'slot' | 'start'> & Partial<Pick<Reading, 'phase'>>) {
    const q = { ...(embedded ? {} : route.query) };
    if (point && point.phase !== 'provisional') {
      q.slot = String(point.slot);
      q.date = point.start.slice(0, 10);
    } else {
      delete q.slot;
      delete q.date;
    }
    if (gridId.value) q.grid = gridId.value;
    else delete q.grid;
    if (district.value) q.focus = district.value;
    else delete q.focus;
    if (street.value) q.street = street.value;
    else delete q.street;
    q.scope = region.value.scope;
    q.mode = mode.value;
    q.metric = metric.value;
    router.replace({ path: '/realtime', query: q });
  }
  function clearFrame() {
    heat.value = null;
    series.value = [];
    alerts.value = { items: [], total: 0 };
    trendKey = '';
  }

  async function refresh(options: { series?: boolean } = {}) {
    if (disposed || !active) return;
    clearTimeout(timer);
    activeController?.abort();
    const controller = new AbortController();
    activeController = controller;
    const task = ++version;
    const current = () => task === version && !controller.signal.aborted;
    const params = query.value;
    const scope = region.value;
    const key = [scope.scope, scope.id, metric.value].join('|');
    const explicit = !embedded && !!slot.value;
    const seriesNeeded = options.series ?? (!explicit || key !== trendKey || series.value.at(-1)?.phase === 'provisional');
    loading.value = true;
    error.value = '';

    if (trendKey && key !== trendKey) {
      data.value = undefined;
      clearFrame();
    }
    if (explicit) heat.value = heatCache.get(heatKey(params)) ?? heat.value;
    // Scope belongs to aggregates. The heatmap itself is city-wide and is
    // focused locally. No resource from a different run may enter this frame.
    const read = <T>(path: string, args: Record<string, string | number | undefined>) =>
      request<T>('/realtime/' + path, args, 'GET', undefined, { signal: controller.signal });
    const matches = (result: ApiEnvelope<unknown>) => (result.meta.run_id ?? '') === runId;
    const overview = read<LiveOverview>('overview', { ...params, ...scope }).then(result => {
      if (!current()) return;
      const { data: summary, meta } = result;
      const nextRun = meta.run_id ?? summary.connection.run_id ?? '';
      if (nextRun !== runId) {
        heatCache.clear();
        clearFrame();
        runId = nextRun;
      }
      streamState.value = meta.stream_state ?? summary.connection.state ??
        (meta.stale ? 'stale' : summary.window ? 'running' : 'waiting');
      if (streamState.value === 'waiting' || !summary.window) {
        clearFrame();
        heatCache.clear();
        data.value = { ...summary, window: null, metrics: {}, comparison: [] };
      } else {
        if (summary.window.start !== data.value?.window?.start) alerts.value = { items: [], total: 0 };
        data.value = summary;
      }
      source.value = meta.mode === 'mock' ? '本地 CSV 回放' : (meta.mode === 'replay' ? '业务回放 · ' : '') + meta.source;
    });

    const readTrend = () => read<{ points: Reading[] }>('timeseries', { ...scope, metric: metric.value, limit: 12 });
    // A replay can restart while a historical slot is pinned. In that case
    // overview invalidates trendKey and we must fetch the new run immediately.
    const trendRequest = seriesNeeded ? readTrend() : overview.then(() =>
      current() && data.value?.window && (key !== trendKey || data.value.window.phase === 'provisional') ? readTrend() : null,
    );

    try {
      const [summary, map, trend, events] = await Promise.allSettled([
        overview,
        embedded ? null : read<Heat>('heatmap', { ...params, metric: metric.value, mode: mode.value }),
        trendRequest,
        read<AlertList>('alerts', { ...params, ...scope, state: status.value, limit: 200 }),
      ]);
      if (!current()) return;
      if (summary.status === 'rejected') throw summary.reason;
      const frame = data.value?.window;
      if (!frame) return;

      const missing: string[] = [];
      if (!embedded) {
        if (map.status === 'fulfilled' && map.value && matches(map.value) && map.value.data.slot === frame.slot &&
            (!map.value.data.date || map.value.data.date === data.value?.date)) {
          heat.value = map.value.data;
          if (explicit) cacheHeat(heatKey(params), heat.value);
        } else {
          heat.value = null;
          missing.push('地图');
        }
      }
      if (trend.status === 'fulfilled' && trend.value && matches(trend.value)) {
        // Timeseries only publishes final windows. Use this frame's scoped
        // metric for the open window, never an estimate from the last point.
        const points = trend.value.data.points;
        series.value = frame.phase === 'provisional'
          ? [...points.filter(p => p.start < frame.start).slice(-11),
             { ...frame, value: data.value?.metrics[metric.value]?.value ?? null }]
          : points;
        trendKey = key;
      } else if (seriesNeeded || key !== trendKey) {
        series.value = [];
        trendKey = '';
        missing.push('趋势');
      }
      const list = events.status === 'fulfilled' && matches(events.value) ? events.value.data : null;
      if (list && (list.window === undefined ||
          (list.window?.start === frame.start && list.window.phase === frame.phase)) &&
          list.items.every(item => !item.window_start || item.window_start === frame.start)) {
        alerts.value = list;
      } else {
        alerts.value = { items: [], total: 0 };
        missing.push('告警');
      }
      error.value = missing.length ? missing.join('、') + ' 数据暂不可用' : '';
    } catch (cause) {
      if (current() && !isAbortError(cause)) {
        data.value = undefined;
        clearFrame();
        error.value = (cause as Error).message || '实时接口暂不可用';
      }
    } finally {
      if (current()) {
        loading.value = false;
        activeController = null;
        // Review freezes the business window, not the health of the live run.
        if (!store.mockEnabled && !disposed && active) timer = window.setTimeout(refresh, 3000);
      }
    }
  }
  async function modify(action: () => Promise<unknown>) {
    if (mutating.value) return;
    message.value = '';
    mutating.value = true;
    try {
      await action();
      await refresh();
    } catch (e) {
      message.value = (e as Error).message;
    } finally {
      mutating.value = false;
    }
  }
  function ack(id: string) {
    return modify(() =>
      request('/realtime/alerts/' + encodeURIComponent(id) + '/ack', {}, 'POST', {
        acknowledged_by: 'operator',
      }),
    );
  }
  async function loadRules() {
    message.value = '';
    try {
      rules.value = (await request<{ rules: Rule[] }>('/realtime/rules')).data.rules;
    } catch (e) {
      message.value = (e as Error).message;
    }
  }
  function save(rule: Rule, value: number) {
    return modify(async () => {
      if (!rule.adjustable || !Number.isFinite(value) || value <= 0 || (rule.unit === 'ratio' && value > 100))
        throw Error('阈值超出规则范围');
      await request('/realtime/rules/' + encodeURIComponent(rule.rule_id), query.value, 'PUT', {
        threshold: rule.unit === 'ratio' ? value / 100 : value,
      });
      await loadRules();
      if (!message.value) message.value = '已更新阈值并重新计算告警';
    });
  }
  watch(
    () => (embedded ? 'summary' : route.fullPath),
    () => {
      if (!active) return;
      if (!embedded && route.name !== 'realtime' && route.path !== '/realtime') return;
      if (!embedded && route.fullPath === lastSyncedPath && data.value) return;
      syncFromUrl();
      if (!embedded) lastSyncedPath = route.fullPath;
      // Keep the previous window/KPIs/map visible while the new slot loads; the map
      // footer shows "更新中" until fresh data arrives.
      refresh();
    },
    { immediate: true },
  );
  watch([metric, mode, status, district, street, gridId], ([key, display], [oldKey, oldDisplay]) => {
    if (syncing || !active) return;
    saveView();
    if (key !== oldKey || display !== oldDisplay) heat.value = null;
    refresh();
  });
  if (getCurrentInstance()) {
    onActivated(() => {
      active = true;
      if (!embedded && (route.name === 'realtime' || route.path === '/realtime') && route.fullPath !== lastSyncedPath) {
        lastSyncedPath = route.fullPath;
        syncFromUrl();
        refresh();
        return;
      }
      if (!data.value && !loading.value) {
        refresh();
      } else if (!store.mockEnabled && !disposed) {
        clearTimeout(timer);
        timer = window.setTimeout(refresh, 3000);
      }
    });
    onDeactivated(() => {
      active = false;
      lastSyncedPath = '';
      clearTimeout(timer);
      activeController?.abort();
      activeController = null;
    });
  }
  onUnmounted(() => {
    disposed = true;
    active = false;
    version++;
    clearTimeout(timer);
    activeController?.abort();
    activeController = null;
    heatCache.clear();
  });
  return {
    data,
    heat,
    series,
    alerts,
    rules,
    metric,
    mode,
    district,
    street,
    stateLabel,
    healthLabel,
    gridId,
    day,
    selected,
    slot,
    loading,
    error,
    message,
    source,
    status,
    mutating,
    stale,
    selectDistrict,
    jumpToAlert,
    go,
    refresh,
    ack,
    loadRules,
    save,
  };
}
