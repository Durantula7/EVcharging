<script setup lang="ts">
import { ref, watch, shallowRef } from 'vue';
import { request } from '@/api/request';
import ForecastCurve from '../forecast/ForecastCurve.vue';
import { timeLabel, type Value } from '@/api/models';
import Icon from '@/components/layout/Icon.vue';
const props = defineProps<{ slot: number; date: string }>();
type Card = {
  target_date: string;
  target_slot: number;
  risk: 'overload' | 'normal' | 'missing' | 'queue';
  overload_count?: number;
  queue_count?: number;
  placeholder?: boolean;
};
type Serie = {
  points: { slot: number; actual_kw: Value; predicted_kw: Value; lower_kw: Value; upper_kw: Value }[];
  band_method: string;
};
const trend = shallowRef<Serie>();
const noCurve = ref('');
watch(
  () => props.date,
  async (date, _, cleanup) => {
    let cancelled = false;
    cleanup(() => {
      cancelled = true;
    });
    trend.value = undefined;
    noCurve.value = '';
    try {
      const result = await request<Serie>('/forecast/series', { date });
      if (!cancelled) trend.value = result.data;
    } catch (e) {
      if (!cancelled) noCurve.value = (e as Error).message;
    }
  },
  { immediate: true },
);
const cards = ref<Card[]>([]);
const error = ref(''),
  demo = ref(false);
const labels = { overload: '过载', queue: '排队', normal: '正常', missing: '缺失' };
watch(
  () => [props.date, props.slot],
  async (_, __, cleanup) => {
    let expired = false;
    cleanup(() => {
      expired = true;
    });
    error.value = '';
    cards.value = [];
    try {
      const r = await request<{ warnings: Card[]; placeholder: boolean }>('/forecast/overview', {
        date: props.date,
        slot: props.slot || 72,
      });
      if (expired) return;
      cards.value = r.data.warnings;
      demo.value = r.meta.placeholder || r.data.placeholder;
    } catch (e) {
      if (!expired) error.value = (e as Error).message;
    }
  },
  { immediate: true },
);
</script>
<template>
  <section class="panel future">
    <div class="panel-title">
      <h2>预测与预警</h2>
      <small>{{ demo ? '本地基线 · ' : '' }}{{ timeLabel(slot || 72) }} 发布</small>
      <RouterLink
        :to="{ path: '/forecast', query: { date: cards[0]?.target_date, slot: cards[0]?.target_slot } }"
        >查看预测 <Icon name="forward" :size="16"
      /></RouterLink>
    </div>
    <div v-if="error" class="center-state dim">{{ error }}</div>
    <template v-else>
      <div class="spark" v-if="trend">
        <ForecastCurve compact :points="trend.points" :slot="slot || 72" />
        <div class="key" :title="trend.band_method">
          <span>预测 / kW</span><span>实际 / kW</span><span>误差带</span>
        </div>
      </div>
      <small v-else class="center-state">{{ noCurve || '正在读取曲线…' }}</small>
      <div class="four">
        <RouterLink
          v-for="r in cards"
          :key="r.target_slot"
          :title="
            r.overload_count != null
              ? '过载 ' + r.overload_count + ' 格 · 排队 ' + r.queue_count + ' 格'
              : r.target_date
          "
          :class="r.risk"
          :to="{ path: '/forecast', query: { date: r.target_date, slot: r.target_slot } }"
        >
          <time>{{ timeLabel(r.target_slot) }}</time>
          <b><i />{{ labels[r.risk] }}</b>
        </RouterLink>
      </div>
    </template>
  </section>
</template>
<style scoped>
.future {
  display: grid;
  grid-template-rows: 28px minmax(0, 1fr) 40px;
  gap: 6px;
}
.panel-title a {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 15px;
}
.four {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  border-top: 1px solid var(--line);
  padding-top: 5px;
}
.four a {
  color: var(--dim);
  display: flex;
  flex-direction: row;
  align-items: center;
  justify-content: space-evenly;
  border-left: 1px solid var(--line);
  transition: background-color 0.15s;
}
.four a:first-child {
  border-left: none;
}
.four a:hover {
  background: #edf5f1;
}
.four time {
  font: 500 16px Arial;
  color: #192f32;
}
.four b {
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: 15px;
}
.four i {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: currentColor;
}
.four .overload {
  color: #aa4032;
}
.four .queue {
  color: #94500e;
}
.four .normal {
  color: #137561;
}
.spark {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 92px;
  gap: 8px;
  align-items: center;
  min-height: 0;
}
.key {
  display: grid;
  gap: 8px;
  color: var(--dim);
  font-size: 13px;
}
.key span:before {
  content: '';
  display: inline-block;
  width: 16px;
  vertical-align: middle;
  border-top: 2px dashed var(--accent);
  margin-right: 8px;
}
.key span:nth-child(2):before {
  border-top: 2px solid var(--blue);
}
.key span:last-child:before {
  border: 0;
  height: 8px;
  background: #badfd6;
}
</style>
