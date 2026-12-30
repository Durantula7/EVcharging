<script setup lang="ts">
import { computed, ref, shallowRef, watch } from 'vue';
import { request } from '@/api/request';
import {
  format,
  timeLabel,
  type Heat,
  type MapSpec,
  type Point,
} from '@/api/models';
import type { MapSelection } from '@/stores/dashboard';
import StateView from '@/components/ui/StateView.vue';
import ShanghaiMap from './ShanghaiMap.vue';

const props = defineProps<{ mapSpec: MapSpec; batchId?: string; runId?: string }>();
const emit = defineEmits<{ (e: 'regionChange', region: MapSelection): void }>();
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

function specRange(spec: MapSpec): [string, string] | null {
  const range = spec.date_range;
  return Array.isArray(range) && range.length === 2 ? [range[0], range[1]] : null;
}

function isAbort(cause: unknown): boolean {
  if (!cause || typeof cause !== 'object') return false;
  const err = cause as { name?: string; code?: string };
  return err.name === 'AbortError' || err.code === 'ABORT_ERR';
}

function publishRegion() {
  emit('regionChange', { district: place.value, street: focusStreet.value, grid_id: choice.value });
}

function select(p: Point) {
  choice.value = p.grid_id;
  place.value = p.district;
  focusStreet.value = p.street || '';
  publishRegion();
}

function filter(d: string) {
  choice.value = '';
  if (!d) {
    place.value = '';
    focusStreet.value = '';
    publishRegion();
    return;
  }
  if (place.value === d && focusStreet.value) {
    focusStreet.value = '';
    publishRegion();
    return;
  }
  place.value = place.value === d ? '' : d;
  focusStreet.value = '';
  publishRegion();
}

watch(
  () => props.mapSpec,
  (spec) => {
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
      return `${spec.page || 'history'}|${spec.date}|${rangeKey}|${Number(spec.slot ?? 0)}|${spec.metric}|${spec.mode || 'grid'}|${spec.experiment || ''}`;
    },
    () => props.batchId,
    () => props.runId,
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
    source.value = '';
    try {
      if (page === 'forecast' && (!slot || !spec.experiment)) {
        error.value = '缺少预测模式或目标时段，无法核对地图。';
        return;
      }
      const params =
        page === 'forecast'
          ? { date: spec.date, target_slot: slot, experiment: spec.experiment, metric: spec.metric }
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
      const { data, meta } = result;
      if ((data.date && data.date !== spec.date) || (slot && data.slot !== slot) ||
          (range && (data.date_range?.[0] !== range[0] || data.date_range?.[1] !== range[1])) ||
          (data.metric && data.metric !== spec.metric)) {
        throw Error('地图返回的日期、时段或指标与结果不符。');
      }
      if (page === 'forecast' && ((meta.experiment && meta.experiment !== spec.experiment) ||
          (props.batchId && meta.batch_id !== props.batchId) || (meta.mode !== 'mock' && meta.placeholder))) {
        throw Error('地图预测模式或批次与结果不符，请重新查询。');
      }
      if (page === 'realtime' && props.runId && meta.run_id !== props.runId) {
        throw Error('实时运行已切换，请重新查询。');
      }
      map.value = data;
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
      <span v-else-if="!error">{{ format(focusedCount) }} 个网格 · {{ source }}</span>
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
</style>
