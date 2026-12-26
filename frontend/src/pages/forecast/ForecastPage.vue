<script setup lang="ts">
import { ref, shallowRef, watch, computed } from 'vue';
import { useRoute } from 'vue-router';
import { request } from '@/api/request';
import { format, timeLabel, type Value, type Heat, type Point } from '@/api/models';
import { useDashboardStore } from '@/stores/dashboard';
import ForecastCurve from './ForecastCurve.vue';
import ShanghaiMap from '@/components/map/ShanghaiMap.vue';
import Icon from '@/components/layout/Icon.vue';
const risks = { overload: '过载风险', queue: '排队风险', normal: '正常', missing: '缺失' };
type Warning = {
  target_date: string;
  target_slot: number;
  risk: keyof typeof risks;
  model_name: string;
  overload_count?: number;
  queue_count?: number;
  placeholder?: boolean;
};
type Summary = {
  date: string;
  slot: number;
  model_name: string;
  placeholder: boolean;
  evaluation_scope: string;
  metrics: { wape: Value; mae_kw: Value; rmse_kw: Value; baseline_wape: Value; valid_count?: number };
  warnings: Warning[];
};
type Series = {
  points: { slot: number; actual_kw: Value; predicted_kw: Value; lower_kw: Value; upper_kw: Value }[];
  band_method: string;
};
const route = useRoute(),
  store = useDashboardStore();
const data = shallowRef<Summary>(),
  curve = shallowRef<Series>(),
  heat = shallowRef<Heat | null>(null);
const active = ref(0),
  district = ref(''),
  selected = ref<Point>(),
  error = ref(''),
  mapError = ref(''),
  seriesError = ref('');
const target = computed(() => data.value?.warnings[active.value]);
const point = computed(() => curve.value?.points.find((p) => p.slot === target.value?.target_slot));
const model = computed(() =>
  data.value?.model_name === 'grid_slot_mean' ? '历史同段均值' : data.value?.model_name,
);
let ticket = 0;
async function refresh() {
  const targetSlot = Number(route.query.slot) || 73;
  const date = new Date(String(route.query.date || '2026-09-07') + 'T00:00:00Z');
  const version = ++ticket;
  data.value = undefined;
  error.value = '';
  active.value = 0;
  if (targetSlot === 1) date.setUTCDate(date.getUTCDate() - 1);
  try {
    const response = await request<Summary>('/forecast/overview', {
      date: date.toISOString().slice(0, 10),
      slot: targetSlot === 1 ? 96 : targetSlot - 1,
    });
    if (version === ticket)
      data.value = { ...response.data, placeholder: response.meta.placeholder || response.data.placeholder };
  } catch (e) {
    if (version === ticket) error.value = (e as Error).message;
  }
}
watch(() => route.fullPath, refresh, { immediate: true });
watch(
  () => target.value?.target_date,
  async (date, _, onCleanup) => {
    let old = false;
    onCleanup(() => {
      old = true;
    });
    curve.value = undefined;
    seriesError.value = '';
    if (!date) return;
    try {
      const result = await request<Series>('/forecast/series', { date });
      if (!old) curve.value = result.data;
    } catch (e) {
      if (!old) seriesError.value = (e as Error).message;
    }
  },
);
watch(target, async (item, _, onCleanup) => {
  let old = false;
  onCleanup(() => {
    old = true;
  });
  heat.value = null;
  mapError.value = '';
  selected.value = undefined;
  district.value = String(route.query.focus || '');
  if (!item) return;
  if (item.risk === 'missing') {
    mapError.value = '此时段没有可用预测';
    return;
  }
  try {
    const response = await request<Heat>('/forecast/heatmap', {
      date: item.target_date,
      target_slot: item.target_slot,
      metric: 'predicted_charge_load_kw',
    });
    if (old) return;
    heat.value = response.data;
    selected.value = response.data.points.find((p) => p.grid_id === route.query.grid);
  } catch (e) {
    if (!old) mapError.value = (e as Error).message;
  }
});
function pickGrid(p: Point) {
  selected.value = p;
  district.value = p.district;
}
function pickDistrict(name: string) {
  selected.value = undefined;
  district.value = district.value === name ? '' : name;
}
</script>
<template>
  <main class="forecast">
    <div class="row heading">
      <h2>
        未来一小时风险 <small v-if="data">{{ data.date }}　{{ timeLabel(data.slot) }} 发布</small>
      </h2>
      <div>
        {{ model }}
        <span v-if="store.mockEnabled || data?.placeholder"
          >{{ store.mockEnabled ? '本地基线演示' : '占位预测' }} · 非正式模型成绩</span
        >
      </div>
    </div>
    <div v-if="error" class="center-state error">
      预测数据不可用 · {{ error }}<button @click="refresh">重试</button>
    </div>
    <template v-else-if="data">
      <section class="windows">
        <button
          v-for="(w, i) in data.warnings"
          :key="w.target_slot"
          class="panel"
          :class="[w.risk, { chosen: i === active }]"
          :aria-pressed="active === i"
          @click="active = i"
        >
          <div class="row">
            <strong>{{ timeLabel(w.target_slot) }}</strong>
            <span
              ><Icon
                :name="w.risk === 'normal' ? 'check' : w.risk === 'missing' ? 'clock' : 'alert'"
                :size="18"
              />{{ risks[w.risk] }}</span
            >
          </div>
          <div class="row">
            <small v-if="w.overload_count != null"
              >过载 {{ w.overload_count }} 格　·　排队风险 {{ w.queue_count }} 格</small
            >
            <small v-else>{{ w.target_date }} · {{ w.model_name }}</small
            ><Icon name="arrow" :size="18" />
          </div>
        </button>
      </section>
      <div class="columns">
        <section class="panel map">
          <div class="row">
            <h2>预测负荷分布</h2>
            <small>{{ target?.target_date }}　{{ timeLabel(target?.target_slot || 0) }} · kW</small>
          </div>
          <ShanghaiMap
            immersive
            :heat="heat"
            :scale-max="heat?.color_domain.max || 0"
            :district="district"
            street=""
            :selected="selected"
            @district="pickDistrict"
            @grid="pickGrid"
          />
          <div v-if="mapError" class="map-status error">{{ mapError }}</div>
          <div v-else-if="district" class="map-status">
            {{ district }} {{ selected?.street }}
            <b v-if="selected">{{ selected.grid_id }}　{{ format(selected.value) }} kW</b
            ><button @click="pickDistrict('')">×</button>
          </div>
        </section>
        <aside>
          <section class="panel curve">
            <div class="row">
              <h2>全市负荷对比</h2>
              <small>kW</small>
            </div>
            <div class="line-key">
              <span>预测　{{ format(point?.predicted_kw) }}</span
              ><span>实际　{{ format(point?.actual_kw) }}</span
              ><span>误差带</span>
            </div>
            <ForecastCurve v-if="curve" :points="curve.points" :slot="target?.target_slot || 0" />
            <div v-else class="center-state">{{ seriesError || '读取数据中…' }}</div>
            <small>{{ curve?.band_method }}</small>
          </section>
          <section class="panel evaluation">
            <div class="row">
              <h2>模型评估</h2>
              <small>{{ format(data.metrics.valid_count) }} 个有效样本</small>
            </div>
            <div class="values">
              <div>
                <small>WAPE</small><b>{{ format(data.metrics.wape, 'ratio') }}</b>
              </div>
              <div>
                <small>MAE · kW</small><b>{{ format(data.metrics.mae_kw, '', 2) }}</b>
              </div>
              <div>
                <small>RMSE · kW</small><b>{{ format(data.metrics.rmse_kw, '', 2) }}</b>
              </div>
              <div>
                <small>基线 WAPE</small><b>{{ format(data.metrics.baseline_wape, 'ratio') }}</b>
              </div>
            </div>
            <small>{{ data.evaluation_scope }}</small>
          </section>
        </aside>
      </div>
    </template>
    <p v-else>正在读取预测…</p>
  </main>
</template>
<style scoped>
.forecast {
  display: grid;
  min-height: 0;
  grid-template-rows: 52px 139px minmax(0, 1fr);
  padding: 16px 24px 24px;
  gap: 18px;
  background: #faf9f5;
}
.heading h2 {
  font-size: 26px;
}
.heading h2 small {
  margin-left: 12px;
}
.heading > div {
  color: var(--dim);
  font-size: 17px;
}
.heading span {
  color: #985323;
  margin-left: 18px;
  padding-left: 18px;
  border-left: 1px solid var(--line);
}
.windows,
.columns,
aside,
.values {
  display: grid;
  min-height: 0;
}
.windows,
.values {
  grid-template-columns: repeat(4, minmax(0, 1fr));
}
.windows {
  border-block: 1px solid var(--line);
  background: var(--panel);
}
.windows button {
  display: grid;
  gap: 14px;
  padding: 22px 24px;
  --risk: var(--dim);
  text-align: left;
  border: 0;
  border-radius: 0;
  background: transparent;
  box-shadow: none;
  transition: background-color 0.15s;
}
.windows button + button {
  border-left: 1px solid var(--line);
}
.windows button.overload {
  --risk: #a83b31;
}
.windows button.queue {
  --risk: #95500d;
}
.windows button.normal {
  --risk: #137561;
}
.windows button:hover {
  background: #f2f6f1;
  color: #192f32;
}
.windows button.chosen {
  box-shadow: inset 0 -3px var(--accent);
  background: #e8f4ef;
}
.windows button > .row:last-child svg {
  color: var(--dim);
}
.windows button.chosen > .row:last-child svg,
.windows button.chosen strong {
  color: var(--accent);
}
.windows strong {
  font: 600 36px Arial;
}
.windows span {
  display: flex;
  align-items: center;
  gap: 7px;
  color: var(--risk);
  font-weight: 500;
  font-size: 18px;
}
small {
  color: var(--dim);
  font-weight: 400;
  font-size: 17px;
}
.columns {
  grid-template-columns: minmax(0, 1.22fr) minmax(0, 1fr);
  background: var(--panel);
}
.columns .panel {
  border: 0;
  border-radius: 0;
  background: transparent;
  box-shadow: none;
}
.map {
  display: grid;
  grid-template-rows: 64px minmax(0, 1fr);
  overflow: hidden;
}
.map > .row {
  padding: 0 24px;
  border-bottom: 1px solid var(--line);
}
.map-status {
  position: absolute;
  color: #192f32;
  background: #fffefaf5;
  right: 16px;
  top: 88px;
  padding: 9px 16px;
  border: 1px solid var(--line);
  border-radius: 6px;
  box-shadow: 0 4px 12px #163a3212;
}
.map-status.error {
  color: #a63829;
}
.map-status b {
  color: var(--accent);
}
aside {
  grid-template-rows: minmax(0, 1fr) 224px;
  border-left: 1px solid var(--line);
}
.curve,
.evaluation {
  display: grid;
  gap: 16px;
  padding: 24px;
}
.curve {
  grid-template-rows: 30px 35px minmax(0, 1fr) 28px;
}
.line-key {
  display: flex;
  align-items: center;
  gap: 26px;
  color: #385456;
}
.line-key span:before {
  content: '';
  display: inline-block;
  margin-right: 8px;
  width: 20px;
  border-top: 2px dashed var(--accent);
  vertical-align: middle;
}
.line-key span:nth-child(2):before {
  border-top: 2px solid var(--blue);
}
.line-key span:nth-child(3):before {
  border: none;
  height: 9px;
  background: #badfd6;
}
.columns .evaluation {
  border-top: 1px solid var(--line);
}
.values {
  align-items: center;
  padding: 12px 0;
}
.values div + div {
  padding-left: 20px;
  border-left: 1px solid var(--line);
}
.values b {
  display: block;
  font: 600 29px Arial;
  margin-top: 8px;
}
.values div:first-child b {
  color: var(--accent);
}
</style>
