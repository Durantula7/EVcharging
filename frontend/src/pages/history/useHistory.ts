import { ref, reactive, watch, computed, onUnmounted, onActivated, onDeactivated, getCurrentInstance } from 'vue';
import { useRouter, useRoute } from 'vue-router';
import { useDashboardStore } from '@/stores/dashboard';
import { useAsyncResource, type AsyncResourceRequest } from '@/composables/useAsyncResource';
import { liveMetrics, type LiveKey } from '@/api/live';
import type {
  Overview,
  Detail,
  Catalog,
  Heat,
  Ranked,
  Structure,
  Series,
  Grid,
  Supply,
  Card,
} from '@/api/models';
import { useLive } from '../realtime/useLive';

export function useHistory(live: boolean) {
  const s = useDashboardStore(),
    router = useRouter(),
    route = useRoute();
  const active = ref(true);
  // On the live dashboard the realtime requests go first; the offline day-level
  // baseline widgets hydrate right after the first live frame instead of competing
  // for database connections during initial paint.
  const hydrated = ref(!live);
  const resourcesEnabled = ref(!live);
  watch(
    [active, hydrated],
    ([pageActive, ready]) => {
      resourcesEnabled.value = pageActive && ready;
    },
    { immediate: true },
  );
  let hydrateTimer: number | undefined;
  function enableDayResources() {
    if (hydrated.value) return;
    hydrated.value = true;
  }
  function resource<T>(input: () => AsyncResourceRequest | null, keepPrevious = true) {
    return useAsyncResource<T>(input, { keepPrevious, enabled: resourcesEnabled });
  }
  const stream = reactive(useLive(!live));
  if (live && getCurrentInstance()) {
    watch(
      () => stream.loading,
      (busy) => {
        if (!busy && !hydrated.value) {
          clearTimeout(hydrateTimer);
          hydrateTimer = window.setTimeout(enableDayResources, 0);
        }
      },
      { immediate: true },
    );
    // Safety net when the live endpoint is slow/unavailable: day widgets still load.
    hydrateTimer = window.setTimeout(enableDayResources, 600);
  }
  const playing = ref(false),
    supplyKind = ref<'gap' | 'idle'>('gap');
  const liveStreet = ref(live ? String(route.query.street || '') : '');
  const date = computed(() => (live ? stream.data?.date || stream.day : s.date));
  const slot = computed(() => (live ? stream.slot || stream.data?.window?.slot || 0 : s.slot));
  const district = computed(() => (live ? stream.district : s.focusDistrict));
  const street = computed(() => (live ? stream.selected?.street || liveStreet.value : s.focusStreet));
  watch(
    () => stream.selected,
    (g) => {
      if (g) liveStreet.value = g.street;
    },
  );
  const grid = computed(() => (live ? stream.gridId : s.selectedGridId));
  const mode = computed({
    get: () => (live ? stream.mode : s.mapMode),
    set: (value: 'grid' | 'district') => {
      if (live) stream.mode = value;
      else s.mapMode = value;
    },
  });
  const metric = computed({
    get: () => (live ? stream.metric : s.metric),
    set: (key: string) => {
      playing.value = false;
      if (live) stream.metric = key as LiveKey;
      else s.metric = key;
    },
  });
  const catalog = resource<Catalog>(() => ({ path: '/meta/metrics', params: {} }));
  const overview = resource<Overview>(() => ({
    path: '/history/overview',
    params: { date: date.value, slot: live ? 0 : slot.value },
  }));
  const districts = resource<{ items: Ranked[] }>(() => ({
    path: '/history/rankings',
    params: { date: date.value, kind: 'district', limit: 16 },
  }));
  const streets = resource<{ items: Ranked[] }>(() => ({
    path: '/history/rankings',
    params: { date: date.value, kind: 'street', district: district.value, limit: 10 },
  }));
  const piles = resource<{ groups: Structure[] }>(() => ({
    path: '/history/pile-structure',
    params: { date: date.value },
  }));
  const supply = resource<Supply>(() => ({
    path: '/history/supply',
    params: { date: date.value, kind: supplyKind.value, limit: 50 },
  }));
  const quality = resource<{ items: Card[] }>(() => ({
    path: '/history/quality',
    params: { date: date.value },
  }));
  const heat = resource<Heat>(() =>
    live
      ? null
      : {
          path: '/history/heatmap',
          params: { date: date.value, slot: slot.value, metric: metric.value, mode: mode.value },
        },
  );
  const detail = resource<Detail>(
    () =>
      grid.value
        ? {
            path: '/history/grid/' + encodeURIComponent(grid.value),
            params: { date: date.value, slot: slot.value },
          }
        : null,
    false,
  );
  function series(key: string) {
    return resource<Series>(() => ({
      path: '/history/timeseries',
      params: {
        date: date.value,
        metric: key,
        scope: street.value ? 'street' : district.value ? 'district' : 'city',
        id: street.value || district.value,
      },
    }));
  }
  const power = series('charge_load_kw'),
    cars = series('veh_count');
  const resources = [
    overview,
    catalog,
    districts,
    streets,
    piles,
    heat,
    power,
    cars,
    detail,
    supply,
    quality,
  ];
  const error = computed(() => resources.find((r) => r.error.value)?.error.value);
  function retry() {
    resources.forEach((r) => {
      if (r.error.value) r.retry();
    });
    if (stream.error) stream.refresh();
  }
  const details = computed(() =>
    detail.data.value?.grid.grid_id === grid.value && !detail.pending.value ? detail.data.value : null,
  );
  const source = computed(() => {
    const meta = overview.meta.value;
    if (!meta) return '';
    return meta.mode === 'mock' ? '本地 CSV' : meta.source;
  });
  function clearGrid() {
    if (live) stream.gridId = '';
    else s.selectGrid('');
  }
  function pickDistrict(name: string) {
    if (live) {
      stream.district = name;
      liveStreet.value = '';
      clearGrid();
    } else s.pickDistrict(name);
  }
  function pickStreet(name: string, area: string) {
    if (live) {
      pickDistrict(area);
      liveStreet.value = name;
    } else s.pickStreet(name, area);
  }
  function locate(g: Grid) {
    pickStreet(g.street, g.district);
    mode.value = 'grid';
    if (live) stream.gridId = g.grid_id;
    else s.selectGrid(g.grid_id);
  }
  function openSupply(g: Grid & { pile_count: number }) {
    if (!g.pile_count && live) {
      router.push({
        path: '/history',
        query: {
          grid: g.grid_id,
          focus: g.district,
          street: g.street,
          date: date.value,
          slot: 0,
          metric: 'avg_veh_count',
        },
      });
      return;
    }
    if (!g.pile_count) {
      setSlot(0);
      s.metric = 'avg_veh_count';
    }
    locate(g);
  }
  const options = computed(() => {
    if (live) return Object.entries(liveMetrics).map(([key, label]) => ({ key, label }));
    const cfg = catalog.data.value;
    const keys = (slot.value ? cfg?.history_slot : cfg?.history_daily) || [];
    return keys.map((key) => ({ key, label: cfg?.definitions.find((d) => d.key === key)?.label || key }));
  });
  function jump(n: number) {
    if (!live) {
      s.setSlot(n);
      return;
    }
    if (!n) {
      // On the live page 0/“全天” must never navigate away to /history (历史总览);
      // it means "follow the latest live window" and stays on /realtime.
      stream.go();
      return;
    }
    stream.go({ start: date.value, slot: n });
  }
  function setSlot(n: number) {
    playing.value = false;
    jump(n);
  }
  const shownHeat = computed(() => (live ? stream.heat : heat.data.value));
  const scaleMax = ref(0);
  watch(shownHeat, (v) => {
    if (!playing.value || !scaleMax.value) scaleMax.value = v?.color_domain.max || 0;
  });
  watch([metric, date, mode], () => {
    scaleMax.value = 0;
  });
  watch([date, mode], () => (playing.value = false));
  let timer: number | undefined;
  watch(
    [
      playing,
      heat.pending,
      overview.pending,
      detail.pending,
      error,
      () => stream.loading,
      () => stream.error,
    ],
    () => {
      clearTimeout(timer);
      if (error.value || (live && stream.error)) {
        playing.value = false;
        return;
      }
      if (
        !playing.value ||
        heat.pending.value ||
        overview.pending.value ||
        detail.pending.value ||
        (live && stream.loading)
      )
        return;
      timer = window.setTimeout(() => jump(slot.value === 96 ? 1 : slot.value + 1), 800);
    },
  );
  if (getCurrentInstance()) {
    onActivated(() => {
      active.value = true;
    });
    onDeactivated(() => {
      active.value = false;
      playing.value = false;
      clearTimeout(timer);
    });
  }
  onUnmounted(() => {
    clearTimeout(timer);
    clearTimeout(hydrateTimer);
  });
  return {
    s,
    stream,
    date,
    slot,
    grid,
    district,
    street,
    mode,
    metric,
    playing,
    error,
    retry,
    options,
    heat: shownHeat,
    detail: details,
    scaleMax,
    setSlot,
    locate,
    clearGrid,
    pickDistrict,
    pickStreet,
    openSupply,
    overview: overview.data,
    overviewPending: overview.pending,
    source,
    districts: districts.data,
    districtsPending: districts.pending,
    districtsError: districts.error,
    streets: streets.data,
    streetsPending: streets.pending,
    streetsError: streets.error,
    piles: piles.data,
    pilesPending: piles.pending,
    supply: supply.data,
    supplyPending: supply.pending,
    supplyError: supply.error,
    supplyKind,
    quality: quality.data,
    heatPending: computed(() => (live ? stream.loading : heat.pending.value)),
    detailPending: detail.pending,
    seriesPending: computed(() => power.pending.value || cars.pending.value),
    load: computed(() => power.data.value?.points.map((i) => i.value) || []),
    cars: computed(() => cars.data.value?.points.map((i) => i.value) || []),
  };
}
