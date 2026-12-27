import { defineStore } from 'pinia';
import { normalizeMetric, type Answer, type Screen } from '@/api/models';
import { canMock } from '@/api/mode';
import type { LocationQuery } from 'vue-router';
const storageKey = 'evcharging.ui.a1';
const clean = (v: unknown) => (typeof v === 'string' ? v.trim() : '');
let lastPersistedJson = '';
let persistPending = false;
export function destination(link: NonNullable<Answer['link']>) {
  const { page, grid_id, ...params } = link;
  const query: Record<string, string> = {};
  for (const [key, value] of Object.entries({ ...params, grid: grid_id })) {
    if (value != null && value !== '') query[key] = String(value);
  }
  return { path: '/' + page, query };
}
export const useDashboardStore = defineStore('dashboard', {
  state: () => ({
    date: '2026-09-07',
    slot: 0,
    metric: 'energy_kwh',
    mapMode: 'grid' as 'grid' | 'district',
    focusDistrict: '',
    focusStreet: '',
    selectedGridId: '',
    mockEnabled: canMock,
    forecastMockEnabled: false,
    inForecast: false,
    lastPage: 'realtime' as Screen,
    lastQuestion: '',
  }),
  getters: {
    usingMock: (state) => (state.inForecast ? state.forecastMockEnabled : state.mockEnabled),
  },
  actions: {
    applyQueryParams(q: LocationQuery) {
      if (/^2026-09-0[1-7]$/.test(clean(q.date))) this.date = clean(q.date);
      if (q.focus !== undefined) this.pickDistrict(clean(q.focus));
      if (clean(q.street)) this.pickStreet(clean(q.street), this.focusDistrict);
      if (/^\d+_\d+$/.test(clean(q.grid))) this.selectGrid(clean(q.grid));
      if (/^\d{1,2}$/.test(clean(q.slot)) && Number(q.slot) <= 96) this.slot = Number(q.slot);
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
        const serialized = JSON.stringify(this.$state);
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
        this.applyQueryParams({
          date: saved.date,
          slot: String(saved.slot),
          focus: saved.focusDistrict,
          street: saved.focusStreet,
          grid: saved.selectedGridId,
          metric: saved.metric,
        });
        this.lastQuestion = clean(saved.lastQuestion);
        this.mockEnabled = canMock && saved.mockEnabled !== false;
        if (saved.mapMode === 'district' && !this.selectedGridId) this.mapMode = 'district';
        if (['history', 'realtime', 'forecast'].includes(saved.lastPage)) this.lastPage = saved.lastPage;
      } catch {}
    },
  },
});
