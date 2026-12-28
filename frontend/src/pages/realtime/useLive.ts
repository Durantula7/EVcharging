import { ref, computed, watch, shallowRef, nextTick, onUnmounted, onActivated, onDeactivated, getCurrentInstance } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { request } from '@/api/request';
import { useDashboardStore } from '@/stores/dashboard';
import {
  liveMetrics,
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
  const streamLost = ref(false);
  const stale = computed(() => streamLost.value || data.value?.connection.state === 'stale');
  // Completed old windows are immutable; keep their map payloads for instant revisits.
  // Fresh requests always revalidate in the background so reset/replay changes still appear.
  const heatCache = new Map<string, Heat>();
  let hasSeries = false;
  let disposed = false,
    active = true,
    syncing = false,
    lastSyncedPath = '',
    version = 0,
    timer: number | undefined,
    activeController: AbortController | null = null;

  function syncFromUrl() {
    syncing = true;
    const prevMetric = metric.value;
    const prevMode = mode.value;
    try {
      const q = embedded ? {} : route.query;
      slot.value = Number(q.slot) || 0;
      day.value = String(q.date || '2026-09-07');
      metric.value = Object.hasOwn(liveMetrics, String(q.metric)) ? (q.metric as LiveKey) : 'charge_load_kw';
      gridId.value = String(q.grid || '');
      district.value = String(q.focus || '');
      if (gridId.value) mode.value = 'grid';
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
    return [String(params.date ?? ''), String(params.slot ?? ''), metric.value, mode.value].join('|');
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
    district.value = name === district.value ? '' : name;
  }
  function jumpToAlert(a: LiveAlert) {
    if (!a.grid_id) {
      selectDistrict();
      return;
    }
    gridId.value = a.grid_id;
    district.value = a.district || '';
    mode.value = 'grid';
  }
  function go(point?: Pick<Reading, 'slot' | 'start'>) {
    const q = { ...(embedded ? {} : route.query) };
    if (point) {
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
    if (!district.value) delete q.street;
    q.metric = metric.value;
    router.replace({ path: '/realtime', query: q });
  }
  async function refresh(options: { series?: boolean } = {}) {
    if (disposed) return;
    clearTimeout(timer);
    activeController?.abort();
    const controller = new AbortController();
    activeController = controller;
    const task = ++version;
    const params = query.value;
    const explicitHistory = Boolean(!embedded && slot.value && day.value);
    const mapKey = explicitHistory
      ? heatKey({ date: day.value, slot: slot.value })
      : '';
    const seriesNeeded = options.series ?? (!hasSeries || !slot.value);
    loading.value = true;
    error.value = '';

    // Paint a previously viewed historical window immediately while revalidating it.
    if (mapKey) {
      const cached = heatCache.get(mapKey);
      if (cached) heat.value = cached;
    }

    let summary: LiveOverview | null = null;
    let summaryReady = false;
    let summaryFailed = false;
    let summaryError = '';
    let mapData: Heat | null = null;
    let mapReady = false;
    let mapFailed = false;
    let mapApplied = false;
    let trendReady = false;
    let trendFailed = false;
    let eventsReady = false;
    let eventsFailed = false;

    const applyMapIfReady = () => {
      if (embedded || mapFailed || !mapReady || !mapData || !summaryReady) return;
      if (!summary || !summary.window || mapData.slot === summary.window.slot) {
        heat.value = mapData;
        mapApplied = true;
        if (mapKey) cacheHeat(mapKey, mapData);
      }
    };

    const tasks: Promise<void>[] = [];
    tasks.push(
      (async () => {
        try {
          const res = await request<LiveOverview>('/realtime/overview', params, 'GET', undefined, {
            signal: controller.signal,
          });
          if (task !== version || controller.signal.aborted) return;
          summary = res.data;
          summaryReady = true;
          data.value = res.data;
          const meta = res.meta;
          streamLost.value = meta.stale;
          source.value =
            meta.mode === 'mock' ? '本地 CSV 回放' : (meta.mode === 'replay' ? '回放 · ' : '') + meta.source;
          if (embedded) heat.value = null;
          else applyMapIfReady();
        } catch (cause) {
          if (task !== version || controller.signal.aborted || isAbortError(cause)) return;
          summaryFailed = true;
          summaryError = (cause as Error).message;
          streamLost.value = true;
        }
      })(),
    );

    if (!embedded) {
      tasks.push(
        (async () => {
          try {
            const res = await request<Heat>(
              '/realtime/heatmap',
              { ...params, metric: metric.value, mode: mode.value },
              'GET',
              undefined,
              { signal: controller.signal },
            );
            if (task !== version || controller.signal.aborted) return;
            mapData = res.data;
            mapReady = true;
            applyMapIfReady();
          } catch (cause) {
            if (task !== version || controller.signal.aborted || isAbortError(cause)) return;
            mapFailed = true;
          }
        })(),
      );
    }

    if (seriesNeeded) {
      tasks.push(
        (async () => {
          try {
            const res = await request<{ points: Reading[] }>(
              '/realtime/timeseries',
              { metric: 'charge_load_kw', limit: 12 },
              'GET',
              undefined,
              { signal: controller.signal },
            );
            if (task !== version || controller.signal.aborted) return;
            series.value = res.data.points;
            hasSeries = true;
            trendReady = true;
          } catch (cause) {
            if (task !== version || controller.signal.aborted || isAbortError(cause)) return;
            trendFailed = true;
          }
        })(),
      );
    } else {
      trendReady = true;
    }

    tasks.push(
      (async () => {
        try {
          const res = await request<AlertList>(
            '/realtime/alerts',
            { ...params, state: status.value, limit: 200 },
            'GET',
            undefined,
            { signal: controller.signal },
          );
          if (task !== version || controller.signal.aborted) return;
          alerts.value = res.data;
          eventsReady = true;
        } catch (cause) {
          if (task !== version || controller.signal.aborted || isAbortError(cause)) return;
          eventsFailed = true;
        }
      })(),
    );

    try {
      // Each resource above updates its own slice as soon as it resolves; only the
      // final status flags and loading indicator wait for the slowest request.
      await Promise.allSettled(tasks);
      if (task !== version || controller.signal.aborted) return;
      if (summaryFailed) {
        error.value = summaryError || '数据暂不可用';
      } else {
        const missing: string[] = [];
        if (!embedded && (!mapReady || mapFailed || !mapApplied)) {
          missing.push('地图');
        }
        if (!trendReady || trendFailed) missing.push('趋势');
        if (!eventsReady || eventsFailed) missing.push('告警');
        error.value = missing.length ? missing.join('、') + ' 数据暂不可用' : '';
      }
    } catch (cause) {
      if (task === version && !controller.signal.aborted && !isAbortError(cause)) {
        streamLost.value = true;
        error.value = (cause as Error).message;
      }
    } finally {
      if (task === version) {
        loading.value = false;
        if (activeController === controller) activeController = null;
        if (!store.mockEnabled && !slot.value && !disposed && active) {
          timer = window.setTimeout(refresh, 3000);
        }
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
      if (!embedded) lastSyncedPath = route.fullPath;
      syncFromUrl();
      // Keep the previous window/KPIs/map visible while the new slot loads; the map
      // footer shows "更新中" until fresh data arrives.
      refresh();
    },
    { immediate: true },
  );
  watch([metric, mode, status], ([key, display], [oldKey, oldDisplay]) => {
    if (syncing || !active) return;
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
      } else if (!store.mockEnabled && !slot.value && !disposed) {
        clearTimeout(timer);
        timer = window.setTimeout(refresh, 3000);
      }
    });
    onDeactivated(() => {
      active = false;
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
