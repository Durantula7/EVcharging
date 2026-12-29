<script setup lang="ts">
import { computed, nextTick, ref, shallowRef, watch } from 'vue';
import { request } from '@/api/request';
import {
  format,
  timeLabel,
  type Heat,
  type MapSpec,
  type Point,
} from '@/api/models';
import StateView from '@/components/ui/StateView.vue';
import ShanghaiMap from './ShanghaiMap.vue';

const props = defineProps<{ mapSpec: MapSpec }>();
const emit = defineEmits<{ (e: 'clearMapOverride'): void }>();
const map = shallowRef<Heat | null>(null);
const busy = ref(false),
  error = ref(''),
  place = ref(''),
  focusStreet = ref(''),
  choice = ref(''),
  source = ref('');
const reload = ref(0);

const names: Record<string, string> = {
  energy_kwh: '日充电量',
  avg_charge_load_kw: '日均功率',
  charge_load_kw: '充电负荷',
  predicted_charge_load_kw: '预测充电负荷',
  predicted_load_ratio: '预测负载率',
  predicted_charging_veh_count: '预测充电车',
  load_ratio: '负载率',
  pile_count: '充电桩数',
  avg_veh_count: '日均车流',
  avg_charging_veh_count: '日均充电车辆',
  veh_count: '车流量',
  charging_veh_count: '充电车辆',
  online_pile_count: '在线桩数',
  station_load_kw: '台区负荷',
  pv_gen_kw: '光伏出力',
};

const selected = computed(() =>
  choice.value ? map.value?.points.find((p) => p.grid_id === choice.value) : undefined,
);
const activeStreet = computed(() => selected.value?.street || focusStreet.value || '');
const focusedCount = computed(() => {
  const points = map.value?.points ?? [];
  if (!place.value && !activeStreet.value) return points.length;
  return points.filter(
    (point) =>
      (!place.value || point.district === place.value) &&
      (!activeStreet.value || point.street === activeStreet.value),
  ).length;
});
const date = computed(() => props.mapSpec.date);
const dateRange = computed<[string, string] | null>(() => specRange(props.mapSpec));
const dateLabel = computed(() =>
  dateRange.value ? `${dateRange.value[0]} 至 ${dateRange.value[1]}` : date.value,
);
const title = computed(() => names[map.value?.metric || props.mapSpec.metric] || '地理分布');
let ignoreNextSpecSync = false;

function specRange(spec: MapSpec): [string, string] | null {
  const range = spec.date_range;
  return Array.isArray(range) && range.length === 2 ? [range[0], range[1]] : null;
}

function isAbort(cause: unknown): boolean {
  if (!cause || typeof cause !== 'object') return false;
  const err = cause as { name?: string; code?: string };
  return err.name === 'AbortError' || err.code === 'ABORT_ERR';
}

function clearLinkedOverride() {
  ignoreNextSpecSync = true;
  emit('clearMapOverride');
  nextTick(() => {
    ignoreNextSpecSync = false;
  });
}

function select(p: Point) {
  choice.value = p.grid_id;
  place.value = p.district;
  focusStreet.value = p.street || '';
  clearLinkedOverride();
}

function filter(d: string) {
  choice.value = '';
  if (!d) {
    place.value = '';
    focusStreet.value = '';
    clearLinkedOverride();
    return;
  }
  if (place.value === d && focusStreet.value) {
    focusStreet.value = '';
    clearLinkedOverride();
    return;
  }
  place.value = place.value === d ? '' : d;
  focusStreet.value = '';
  clearLinkedOverride();
}

watch(
  () => props.mapSpec,
  (spec) => {
    if (ignoreNextSpecSync) return;
    place.value = spec.focus || '';
    focusStreet.value = spec.street || '';
    choice.value = spec.grid_id || '';
  },
  { immediate: true, deep: true },
);

watch(
  [
    () => {
      const spec = props.mapSpec;
      const range = specRange(spec);
      const rangeKey = range ? `${range[0]}~${range[1]}` : '';
      return `${spec.page || 'history'}|${spec.date}|${rangeKey}|${Number(spec.slot ?? 0)}|${spec.metric}|${spec.mode || 'grid'}`;
    },
    reload,
  ],
  async (_values, _old, cleanup) => {
    let old = false;
    const controller = new AbortController();
    cleanup(() => {
      old = true;
      controller.abort();
    });
    const spec = props.mapSpec;
    const page = spec.page || 'history';
    const slot = Number(spec.slot ?? 0);
    const range = specRange(spec);
    busy.value = true;
    error.value = '';
    map.value = null;
    try {
      const params =
        page === 'forecast'
          ? { date: spec.date, target_slot: slot || 73, metric: spec.metric }
          : page === 'realtime'
            ? { date: slot ? spec.date : undefined, slot: slot || undefined, metric: spec.metric }
            : {
                date: spec.date,
                ...(range ? { from_date: range[0], to_date: range[1] } : {}),
                slot,
                metric: spec.metric,
              };
      const result = await request<Heat>(
        '/' + page + '/heatmap',
        { ...params, mode: spec.mode || 'grid' },
        'GET',
        undefined,
        { signal: controller.signal },
      );
      if (old || controller.signal.aborted) return;
      map.value = result.data;
      source.value = result.meta.placeholder
        ? '占位预测'
        : result.meta.mode === 'mock'
          ? '本地演示'
          : result.meta.source;
      if (selected.value && !place.value) place.value = selected.value.district;
    } catch (e) {
      if (!old && !controller.signal.aborted && !isAbort(e)) {
        map.value = null;
        error.value = (e as Error).message;
      }
    } finally {
      if (!old) busy.value = false;
    }
  },
  { immediate: true },
);
</script>
<template>
  <section class="question-map">
    <div class="map-caption">
      <strong>{{ place || '上海市' }}<template v-if="focusStreet"> · {{ focusStreet }}</template> · {{ title }}</strong>
      <span>{{ dateLabel }}　{{ timeLabel(map?.slot ?? props.mapSpec.slot ?? 0) }}</span>
    </div>
    <ShanghaiMap
      :heat="map"
      :district="place"
      :street="activeStreet"
      :selected="selected"
      :scale-max="map?.color_domain.max || 0"
      compact
      @district="filter"
      @grid="select"
    />
    <StateView v-if="error" class="map-notice" state="error" :message="error" compact @retry="reload++" />
    <div class="map-note">
      <span v-if="busy">读取地图…</span>
      <template v-else-if="selected">
        <span>
          {{ selected.street }} · {{ selected.grid_id }}　<b>
            {{
              selected.value == null
                ? selected.quality === 'undefined'
                  ? '无定义'
                  : '缺测'
                : format(selected.value, selected.unit)
            }}
            {{ selected.unit === 'ratio' ? '' : selected.unit }}
          </b>
        </span>
      </template>
      <span v-else>{{ format(focusedCount) }} 个网格 · {{ source }}</span>
      <button v-if="place || focusStreet" type="button" @click="filter('')">显示全市</button>
      <span v-else title="按相邻课程网格的街道归属估算，内部细线仅作参考">点选网格 · 街道线示意</span>
    </div>
  </section>
</template>
<style scoped>
.question-map {
  height: 100%;
  min-height: 0;
  min-width: 0;
  display: grid;
  grid-template-rows: 44px minmax(0, 1fr) 40px;
  position: relative;
  background: var(--panel, #fffefa);
  overflow: hidden;
}
.map-caption,
.map-note {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 16px;
  gap: 8px;
  min-width: 0;
  font-size: 13px;
  color: var(--dim, #617575);
}
.map-caption strong {
  font-size: 15px;
  color: var(--ink, #192f32);
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.map-caption span,
.map-note > span {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}
.map-caption {
  border-bottom: 1px solid var(--line, #d9e0db);
}
.map-note {
  border-top: 1px solid var(--line, #d9e0db);
}
.map-note b,
.map-note button {
  color: var(--accent, #087c78);
}
.map-note button {
  flex-shrink: 0;
  padding: 3px 8px;
  border-radius: var(--radius-sm, 6px);
  font-size: 12.5px;
}
.map-notice {
  position: absolute;
  top: 50%;
  left: 50%;
  transform: translate(-50%, -50%);
  width: min(86%, 360px);
  z-index: 5;
  box-shadow: var(--shadow-popover, 0 12px 36px rgba(25, 47, 50, 0.12));
}
@media (max-width: 1100px) {
  .map-note,
  .map-caption {
    padding-inline: 10px;
    font-size: 12px;
  }
  .map-caption strong {
    font-size: 14px;
  }
}
@media (max-width: 780px) {
  .question-map {
    height: 465px;
  }
}
.question-map:has(.mini-load) {
  grid-template-rows: 44px minmax(0, 1fr) 38px 105px;
}
.mini-load {
  border-top: 1px solid var(--line, #d9e0db);
  padding: 9px 16px 12px;
  color: var(--dim, #617575);
  font-size: 12px;
  min-width: 0;
}
.mini-load > div {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}
.mini-load strong {
  color: var(--ink-sub, #3d5250);
  font-size: 13px;
  font-weight: 500;
  flex-shrink: 0;
}
.mini-load span {
  font-variant-numeric: tabular-nums;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.mini-load button {
  margin-left: auto;
  flex-shrink: 0;
  padding: 2px 6px;
  color: var(--accent, #087c78);
  border-radius: var(--radius-sm, 6px);
}
.mini-load svg {
  display: block;
  width: 100%;
  height: 48px;
  cursor: crosshair;
  margin: 4px 0;
  border-radius: 4px;
}
.mini-load svg:focus-visible {
  outline: 2px solid var(--accent, #087c78);
  outline-offset: 2px;
}
.times {
  justify-content: space-between;
  font-size: 11px;
  font-variant-numeric: tabular-nums;
}
@media (max-width: 780px), (max-height: 660px) {
  .question-map:has(.mini-load) {
    grid-template-rows: 44px minmax(0, 1fr) 38px;
  }
  .mini-load {
    display: none;
  }
}
@media (max-width: 980px) {
  .mini-load > div {
    gap: 5px;
  }
  .mini-load strong {
    font-size: 12px;
  }
  .mini-load button {
    font-size: 11px;
  }
}
</style>
