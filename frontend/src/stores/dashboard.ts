import { defineStore } from 'pinia';

export type SourceMode = 'realtime' | 'history' | 'forecast';
export type MapDisplayMode = 'grid' | 'district';

export interface DashboardLinkQuery {
  focus?: string;
  street?: string;
  slot?: string;
  grid?: string;
}

const STORAGE_KEY = 'evcharging.dashboard.state.v1';

export const useDashboardStore = defineStore('dashboard', {
  state: () => ({
    focusDistrict: '' as string,
    focusStreet: '' as string,
    slot: 0 as number,
    metric: 'charge_load' as string,
    sourceMode: 'history' as SourceMode,
    mapMode: 'grid' as MapDisplayMode,
    selectedGridId: '' as string,
  }),

  actions: {
    applyQueryParams(query: DashboardLinkQuery): void {
      if (typeof query.focus === 'string' && query.focus.trim()) {
        this.focusDistrict = query.focus.trim();
      }
      if (typeof query.street === 'string' && query.street.trim()) {
        this.focusStreet = query.street.trim();
      }
      if (typeof query.slot === 'string' && query.slot !== '') {
        const parsed = Number.parseInt(query.slot, 10);
        if (!Number.isNaN(parsed) && parsed >= 0 && parsed <= 96) {
          this.slot = parsed;
        }
      }
      if (typeof query.grid === 'string' && query.grid.trim()) {
        this.selectedGridId = query.grid.trim();
        this.mapMode = 'grid';
      }
      this.persist();
    },

    toQueryParams(): Record<string, string> {
      const q: Record<string, string> = {};
      if (this.focusDistrict) q.focus = this.focusDistrict;
      if (this.focusStreet) q.street = this.focusStreet;
      if (this.slot > 0) q.slot = String(this.slot);
      if (this.selectedGridId) q.grid = this.selectedGridId;
      return q;
    },

    persist(): void {
      try {
        localStorage.setItem(
          STORAGE_KEY,
          JSON.stringify({
            focusDistrict: this.focusDistrict,
            focusStreet: this.focusStreet,
            slot: this.slot,
            metric: this.metric,
            sourceMode: this.sourceMode,
            mapMode: this.mapMode,
            selectedGridId: this.selectedGridId,
          }),
        );
      } catch {
        // Ignore storage quota / SSR errors
      }
    },

    restore(): void {
      try {
        const raw = localStorage.getItem(STORAGE_KEY);
        if (!raw) return;
        const saved = JSON.parse(raw) as Partial<typeof this.$state>;
        Object.assign(this.$state, saved);
      } catch {
        // Ignore malformed cache
      }
    },
  },
});
