import { defineStore } from 'pinia';
import { normalizeMetric, type ChatLink, type MapSpec, type Screen } from '@/api/models';
import { canMock } from '@/api/mode';
import { liveMetrics, type LiveKey } from '@/api/live';
import type { LocationQuery } from 'vue-router';
const storageKey = 'evcharging.ui.a1';
const clean = (v: unknown) => (typeof v === 'string' ? v.trim() : '');
export function liveSelection(q: LocationQuery) {
  const slot = Number(q.slot);
  const metric = clean(q.metric);
  const grid = clean(q.grid);
  return {
    date: /^\d{4}-\d\d-\d\d$/.test(clean(q.date)) ? clean(q.date) : '2026-09-07',
    slot: Number.isInteger(slot) && slot > 0 && slot <= 96 ? slot : 0,
    metric: Object.hasOwn(liveMetrics, metric) ? metric as LiveKey : 'charge_load_kw' as const,
    mapMode: (!grid && q.mode === 'district' ? 'district' : 'grid') as 'grid' | 'district',
    focusDistrict: clean(q.focus),
    focusStreet: clean(q.street),
    selectedGridId: /^\d+_\d+$/.test(grid) ? grid : '',
  };
}

let lastPersistedJson = '';
let persistPending = false;
export function regionParams(district: string, street: string, grid: string) {
  return {
    scope: grid ? 'grid' : street ? 'street' : district ? 'district' : 'city',
    id: grid || street || district || undefined,
  };
}

export type MapSelection = Partial<ChatLink> & { district?: string };

export function selectedLocation<T extends ChatLink | MapSpec>(base: T, point?: MapSelection | null): T {
  if (!point) return base;
  const focus = point.focus ?? point.district;
  const spatial = point.grid_id || point.street || focus !== undefined;
  return {
    ...base,
    date: point.date ?? base.date,
    date_range: point.date || point.slot ? undefined : base.date_range,
    slot: point.slot ?? base.slot,
    focus: focus ?? base.focus,
    street: point.street ?? (focus ? undefined : base.street),
    grid_id: point.grid_id ?? (spatial ? undefined : base.grid_id),
    scope: spatial ? point.grid_id ? 'grid' : point.street ? 'street' : focus ? 'district' : 'city' : base.scope,
  };
}

export function destination(link: ChatLink) {
  const { page, grid_id, date_range, ...params } = link;
  const query: Record<string, string> = {
    scope: link.scope ?? (grid_id ? 'grid' : link.street ? 'street' : link.focus ? 'district' : 'city'),
  };
  if (page === 'history') {
    query.slot = '0';
    if (date_range) [query.from_date, query.to_date] = date_range;
  }
  for (const [key, value] of Object.entries({ ...params, grid: grid_id })) {
    if (value != null && value !== '') query[key] = String(value);
  }
  return { path: '/' + page, query };
}
export const useDashboardStore = defineStore('dashboard', {
  state: () => ({
    date: '2026-09-07',
    slot: 0,
    dateRange: null as [string, string] | null,
    metric: 'energy_kwh',
    mapMode: 'grid' as 'grid' | 'district',
    focusDistrict: '',
    focusStreet: '',
    selectedGridId: '',
    liveView: null as ReturnType<typeof liveSelection> | null,
    mockEnabled: canMock,
    forecastMockEnabled: false,
    inForecast: false,
    lastPage: 'realtime' as Screen,
  }),
  getters: {
    usingMock: (state) => (state.inForecast ? state.forecastMockEnabled : state.mockEnabled),
  },
  actions: {
    applyQueryParams(q: LocationQuery) {
      if (/^2026-09-0[1-7]$/.test(clean(q.date))) this.date = clean(q.date);
      const explicit = Boolean(q.scope || q.focus !== undefined || q.street || q.grid || q.from_date || q.to_date);
      if (explicit) {
        this.pickDistrict(clean(q.focus));
        this.mapMode = 'grid';
      }
      if (explicit || q.date || q.slot !== undefined) {
        const start = clean(q.from_date), end = clean(q.to_date);
        this.dateRange = start && end && start <= end && !Number(q.slot) ? [start, end] : null;
        if (this.dateRange) this.date = end;
      }
      if (clean(q.street)) this.pickStreet(clean(q.street), this.focusDistrict);
      if (/^\d+_\d+$/.test(clean(q.grid))) this.selectGrid(clean(q.grid));
      if (/^\d{1,2}$/.test(clean(q.slot)) && Number(q.slot) <= 96) this.slot = Number(q.slot);
      if ((q.scope && q.slot === undefined) || this.dateRange) this.slot = 0;
      this.metric = normalizeMetric(this.slot, clean(q.metric) || this.metric);
    },
    pickDistrict(name: string) {
      this.focusDistrict = name;
      this.focusStreet = '';
      this.selectedGridId = '';
    },
    pickStreet(name: string, district: string) {
      this.pickDistrict(district);
      this.focusStreet = name;
    },
    selectGrid(id: string) {
      this.selectedGridId = id;
      if (id) this.mapMode = 'grid';
    },
    setSlot(n: number) {
      this.dateRange = null;
      this.metric = normalizeMetric(n, this.metric);
      this.slot = n;
    },
    toggleMock() {
      if (!canMock) return;
      if (this.inForecast) this.forecastMockEnabled = !this.forecastMockEnabled;
      else this.mockEnabled = !this.mockEnabled;
    },
    persist() {
      try {
        // The flat keys describe the last dashboard for existing readers. Keep
        // history separate so a pinned live window cannot replace its date range.
        const {liveView, lastPage, mockEnabled, forecastMockEnabled, inForecast, ...history} = this.$state;
        const serialized = JSON.stringify(lastPage === 'realtime' && liveView
          ? {...liveView, dateRange: null, history, lastPage, mockEnabled, forecastMockEnabled, inForecast}
          : this.$state);
        if (serialized === lastPersistedJson) return;
        lastPersistedJson = serialized;
        localStorage.setItem(storageKey, serialized);
      } catch {}
    },
    schedulePersist() {
      if (persistPending) return;
      persistPending = true;
      queueMicrotask(() => {
        persistPending = false;
        this.persist();
      });
    },
    restoreOnce() {
      try {
        const raw = localStorage.getItem(storageKey);
        const saved = JSON.parse(raw || 'null');
        if (!saved) return;
        lastPersistedJson = raw || '';
        // Older entries have no separate history block and contain history only.
        const history = saved.history ?? saved;
        this.applyQueryParams({
          date: history.date,
          from_date: history.dateRange?.[0], to_date: history.dateRange?.[1],
          slot: String(history.slot),
          focus: history.focusDistrict,
          street: history.focusStreet,
          grid: history.selectedGridId,
          metric: history.metric,
        });
        const live = saved.history ? saved : saved.liveView;
        if (live) this.liveView = liveSelection({
          date: live.date, slot: String(live.slot), metric: live.metric, mode: live.mapMode,
          focus: live.focusDistrict, street: live.focusStreet, grid: live.selectedGridId,
        });
        this.mockEnabled = canMock && saved.mockEnabled !== false;
        if (history.mapMode === 'district' && !this.selectedGridId) this.mapMode = 'district';
        if (['history', 'realtime', 'forecast'].includes(saved.lastPage)) this.lastPage = saved.lastPage;
      } catch {}
    },
  },
});
