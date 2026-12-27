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
  async function refresh() {
    if (disposed) return;
    clearTimeout(timer);
    activeController?.abort();
    const controller = new AbortController();
    activeController = controller;
    const task = ++version;
    const params = query.value;
    loading.value = true;
    try {
      const [summary, map, trend, events] = await Promise.allSettled([
        request<LiveOverview>('/realtime/overview', params, 'GET', undefined, {
          signal: controller.signal,
        }),
        embedded
          ? Promise.resolve(null)
          : request<Heat>(
              '/realtime/heatmap',
              { ...params, metric: metric.value, mode: mode.value },
              'GET',
              undefined,
              { signal: controller.signal },
            ),
        request<{ points: Reading[] }>(
          '/realtime/timeseries',
          { metric: 'charge_load_kw', limit: 12 },
          'GET',
          undefined,
          { signal: controller.signal },
        ),
        request<AlertList>(
          '/realtime/alerts',
          { ...params, state: status.value, limit: 200 },
          'GET',
          undefined,
          { signal: controller.signal },
        ),
      ]);
      if (task !== version || controller.signal.aborted) return;
      if (summary.status === 'rejected') throw summary.reason;
      data.value = summary.value.data;
      const meta = summary.value.meta;
      streamLost.value = meta.stale;
      source.value =
        meta.mode === 'mock' ? '本地 CSV 回放' : (meta.mode === 'replay' ? '回放 · ' : '') + meta.source;
      error.value = '';
      const missing = [];
      if (embedded) {
        heat.value = null;
      } else if (
        map.status === 'fulfilled' &&
        map.value &&
        (!data.value.window || map.value.data.slot === data.value.window.slot)
      ) {
        heat.value = map.value.data;
      } else {
        heat.value = null;
        missing.push('地图');
      }
      if (trend.status === 'fulfilled') series.value = trend.value.data.points;
      else {
        series.value = [];
        missing.push('趋势');
      }
      if (events.status === 'fulfilled') alerts.value = events.value.data;
      else {
        alerts.value = { items: [], total: 0 };
        missing.push('告警');
      }
      if (missing.length) error.value = missing.join('、') + ' 数据暂不可用';
    } catch (e) {
      if (task === version && !controller.signal.aborted && !isAbortError(e)) {
        streamLost.value = true;
        error.value = (e as Error).message;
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
      if (day.value !== data.value?.date || slot.value !== data.value?.window?.slot) {
        data.value = undefined;
        alerts.value = { items: [], total: 0 };
      }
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
        if (day.value !== data.value?.date || slot.value !== data.value?.window?.slot) {
          data.value = undefined;
          alerts.value = { items: [], total: 0 };
        }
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
