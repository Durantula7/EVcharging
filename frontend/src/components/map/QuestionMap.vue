<script setup lang="ts">
import { computed, ref, shallowRef, watch } from 'vue';
import { request } from '@/api/request';
import {
  format,
  timeLabel,
  normalizeMetric,
  type Answer,
  type Heat,
  type Point,
  type Series,
} from '@/api/models';
import ShanghaiMap from './ShanghaiMap.vue';
const props = defineProps<{ date: string; link?: Answer['link'] }>();
const map = shallowRef<Heat | null>(null);
const busy = ref(false),
  error = ref(''),
  place = ref(''),
  choice = ref(''),
  source = ref('');
const names: Record<string, string> = {
  energy_kwh: '日充电量',
  avg_charge_load_kw: '日均功率',
  charge_load_kw: '充电负荷',
  predicted_charge_load_kw: '预测充电负荷',
  predicted_load_ratio: '预测负载率',
  predicted_charging_veh_count: '预测充电车',
  load_ratio: '负载率',
  pile_count: '充电桩',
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
const date = computed(() => props.link?.date || props.date);
const title = computed(() => names[map.value?.metric || 'energy_kwh'] || '充电分布');
const reload = ref(0);
const manual = ref<number | null>(null);
const curve = shallowRef<Series['points']>([]);
const inspecting = ref(0);
const chosenSlot = computed(() => manual.value ?? props.link?.slot ?? 0);
const reading = computed(() => curve.value.find((p) => p.slot === (inspecting.value || chosenSlot.value)));
const plot = computed(() => {
  const max = Math.max(1, ...curve.value.map((p) => p.value ?? 0));
  let chain = '';
  return curve.value
    .map((p) => {
      if (p.value === null) {
        chain = '';
        return '';
      }
      const action = chain ? 'L' : 'M';
      chain = action;
      return action + (p.slot - 1) * 5 + ' ' + (45 - (p.value / max) * 41);
    })
    .join(' ');
});
function pointerSlot(e: MouseEvent) {
  const box = (e.currentTarget as SVGSVGElement).getBoundingClientRect();
  return Math.min(96, Math.max(1, 1 + Math.round((95 * (e.clientX - box.left)) / box.width)));
}
watch([date, () => props.link], () => {
  manual.value = null;
});
watch(
  date,
  async (day, _, cleanup) => {
    let old = false;
    cleanup(() => (old = true));
    curve.value = [];
    try {
      const result = await request<Series>('/history/timeseries', {
        date: day,
        scope: 'city',
        metric: 'charge_load_kw',
      });
      if (!old) curve.value = result.data.points;
    } catch {
      /* The link and point map remain usable when only the curve is unavailable. */
    }
  },
  { immediate: true },
);
function select(p: Point) {
  choice.value = p.grid_id;
  place.value = p.district;
}
function filter(d: string) {
  choice.value = '';
  place.value = place.value === d ? '' : d;
}
watch(
  [date, () => props.link, reload, manual],
  async (_, __, cleanup) => {
    let old = false;
    cleanup(() => (old = true));
    const link = props.link;
    const page = manual.value == null ? link?.page || 'history' : 'history',
      slot = chosenSlot.value;
    busy.value = true;
    error.value = '';
    if (manual.value == null) map.value = null;
    place.value = link?.focus || '';
    choice.value = link?.grid_id || '';
    try {
      const params =
        page === 'forecast'
          ? { date: date.value, target_slot: slot || 73, metric: link?.metric || 'predicted_charge_load_kw' }
          : page === 'realtime'
            ? {
                date: slot ? date.value : undefined,
                slot: slot || undefined,
                metric: link?.metric || 'charge_load_kw',
              }
            : {
                date: date.value,
                slot,
                metric:
                  manual.value != null
                    ? 'charge_load_kw'
                    : normalizeMetric(slot, link?.metric || (slot ? 'charge_load_kw' : 'energy_kwh')),
              };
      const result = await request<Heat>('/' + page + '/heatmap', { ...params, mode: 'grid' });
      if (old) return;
      map.value = result.data;
      source.value = result.meta.placeholder
        ? '占位预测'
        : result.meta.mode === 'mock'
          ? '本地演示'
          : result.meta.source;
      if (selected.value) place.value = selected.value.district;
    } catch (e) {
      if (!old) {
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
      <strong>{{ place || '上海市' }} · {{ title }}</strong
      ><span>{{ date }}　{{ timeLabel(map?.slot || 0) }}</span>
    </div>
    <ShanghaiMap
      :heat="map"
      :district="place"
      :street="selected?.street || ''"
      :selected="selected"
      :scale-max="map?.color_domain.max || 0"
      compact
      @district="filter"
      @grid="select"
    />
    <div v-if="error" class="map-notice">{{ error }}<button @click="reload++">重试</button></div>
    <div class="map-note">
      <span v-if="busy">读取地图…</span>
      <template v-else-if="selected"
        ><span
          >{{ selected.street }} · {{ selected.grid_id }}　<b
            >{{
              selected.value == null
                ? selected.quality === 'undefined'
                  ? '无定义'
                  : '缺测'
                : format(selected.value, selected.unit)
            }}
            {{ selected.unit === 'ratio' ? '' : selected.unit }}</b
          ></span
        ></template
      >
      <span v-else>{{ format(map?.points.length) }} 个网格 · {{ source }}</span>
      <button v-if="place" @click="filter('')">显示全市</button>
      <span v-else title="按相邻课程网格的街道归属估算，内部细线仅作参考">点选网格 · 街道线示意</span>
    </div>
    <div class="mini-load" v-if="curve.length">
      <div>
        <strong>全市日内负荷</strong
        ><span>{{
          reading ? timeLabel(reading.slot) + ' · ' + format(reading.value) + ' kW' : '点击曲线切换时段'
        }}</span>
        <button v-if="manual != null" @click="manual = null">回到查询时段</button>
      </div>
      <svg
        viewBox="0 0 475 48"
        preserveAspectRatio="none"
        aria-label="全市日内负荷时间轴"
        @mousemove="inspecting = pointerSlot($event)"
        @mouseleave="inspecting = 0"
        @click="manual = pointerSlot($event)"
      >
        <path d="M0 46H475" stroke="#cbd6d1" stroke-width="1" />
        <path :d="plot" fill="none" stroke="#1a847e" stroke-width="1.65" vector-effect="non-scaling-stroke" />
        <line
          v-if="reading"
          :x1="(reading.slot - 1) * 5"
          :x2="(reading.slot - 1) * 5"
          y1="1"
          y2="47"
          stroke="#ce6744"
          vector-effect="non-scaling-stroke"
        />
      </svg>
      <div class="times">
        <span v-for="t in ['00:00', '06:00', '12:00', '18:00', '23:45']" :key="t">{{ t }}</span>
      </div>
    </div>
  </section>
</template>
<style scoped>
.question-map {
  height: 100%;
  min-height: 0;
  display: grid;
  grid-template-rows: 44px minmax(0, 1fr) 40px;
  position: relative;
  background: var(--panel);
  overflow: hidden;
}
.map-caption,
.map-note {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 16px;
  gap: 8px;
  font-size: 13px;
  color: var(--dim);
}
.map-caption strong {
  font-size: 15px;
  color: #213b39;
}
.map-caption {
  border-bottom: 1px solid var(--line);
}
.map-note {
  border-top: 1px solid var(--line);
}
.map-note b,
.map-note button {
  color: var(--accent);
}
.map-notice {
  position: absolute;
  top: 44%;
  left: 10%;
  width: 80%;
  background: #fffaf0;
  color: #9e4b21;
  font-size: 14px;
  padding: 12px;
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
  border-top: 1px solid var(--line);
  padding: 9px 16px 12px;
  color: var(--dim);
  font-size: 12px;
}
.mini-load > div {
  display: flex;
  align-items: center;
  gap: 10px;
}
.mini-load strong {
  color: #2d4746;
  font-size: 13px;
  font-weight: 500;
}
.mini-load button {
  margin-left: auto;
  padding: 1px 0;
  color: var(--accent);
}
.mini-load svg {
  display: block;
  width: 100%;
  height: 48px;
  cursor: crosshair;
  margin: 4px 0;
}
.times {
  justify-content: space-between;
  font-size: 11px;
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
