import { defineStore } from 'pinia';

export type MapDisplayMode = 'grid' | 'district';

/**
 * URL query contract aligned with 开发与协作指南.md v1.2 §8.1 & §10.6:
 *   /{page}?date=...&focus=...&street=...&slot=...&grid=...&metric=...
 * Note: `link.grid_id` maps to URL query key `grid`, and numeric `slot=0` is preserved.
 */
export interface ScreenLinkQuery {
  date?: string;
  focus?: string;
  street?: string;
  slot?: string;
  grid?: string;
  grid_id?: string;
  metric?: string;
}

const STORAGE_KEY = 'evcharging.platform.state.v1_2';

export const useDashboardStore = defineStore('dashboard', {
  state: () => ({
    hydrated: false as boolean,
    date: '2026-09-07' as string,
    focusDistrict: '' as string,
    focusStreet: '' as string,
    slot: 0 as number,
    metric: 'charge_load_kw' as string,
    mapMode: 'grid' as MapDisplayMode,
    selectedGridId: '' as string,
    mockEnabled: false as boolean,
  }),

  actions: {
    applyQueryParams(query: ScreenLinkQuery): void {
      const incomingGrid = query.grid || query.grid_id;
      const hasSlot = query.slot !== undefined && query.slot !== '';
      const hasAny =
        Boolean(query.date) ||
        Boolean(query.focus) ||
        Boolean(query.street) ||
        hasSlot ||
        Boolean(incomingGrid) ||
        Boolean(query.metric);
      if (!hasAny) {
        return;
      }

      if (typeof query.date === 'string' && query.date.trim()) {
        this.date = query.date.trim();
      }
      if (typeof query.focus === 'string' && query.focus.trim()) {
        const nextDistrict = query.focus.trim();
        const changed = nextDistrict !== this.focusDistrict;
        this.focusDistrict = nextDistrict;
        // Switching district clears stale street and grid unless explicitly provided
        if (changed || !query.street) {
          if (!query.street) this.focusStreet = '';
        }
        if (changed || !incomingGrid) {
          if (!incomingGrid) this.selectedGridId = '';
        }
      }
      if (typeof query.street === 'string' && query.street.trim()) {
        this.focusStreet = query.street.trim();
        if (!incomingGrid) this.selectedGridId = '';
      }
      if (hasSlot) {
        const parsed = Number.parseInt(String(query.slot), 10);
        if (!Number.isNaN(parsed) && parsed >= 0 && parsed <= 96) {
          this.slot = parsed;
        }
      }
      if (typeof incomingGrid === 'string' && incomingGrid.trim()) {
        this.selectedGridId = incomingGrid.trim();
        this.mapMode = 'grid';
      }
      if (typeof query.metric === 'string' && query.metric.trim()) {
        this.metric = query.metric.trim();
      }
      this.persist();
    },

    toQueryParams(): Record<string, string> {
      const q: Record<string, string> = {};
      if (this.date) q.date = this.date;
      if (this.focusDistrict) q.focus = this.focusDistrict;
      if (this.focusStreet) q.street = this.focusStreet;
      q.slot = String(this.slot);
      if (this.selectedGridId) q.grid = this.selectedGridId;
      if (this.metric) q.metric = this.metric;
      return q;
    },

    toggleMock(): void {
      this.mockEnabled = !this.mockEnabled;
      this.persist();
    },

    persist(): void {
      try {
        localStorage.setItem(
          STORAGE_KEY,
          JSON.stringify({
            date: this.date,
            focusDistrict: this.focusDistrict,
            focusStreet: this.focusStreet,
            slot: this.slot,
            metric: this.metric,
            mapMode: this.mapMode,
            selectedGridId: this.selectedGridId,
            mockEnabled: this.mockEnabled,
          }),
        );
      } catch {
        // Ignore storage errors
      }
    },

    restoreOnce(): void {
      if (this.hydrated) return;
      this.hydrated = true;
      try {
        const raw = localStorage.getItem(STORAGE_KEY);
        if (!raw) return;
        const saved = JSON.parse(raw) as Partial<typeof this.$state>;
        const { hydrated: _ignored, ...rest } = saved;
        Object.assign(this.$state, rest);
      } catch {
        // Ignore malformed cache
      }
    },
  },
});
