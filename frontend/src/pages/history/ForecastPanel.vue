<script setup lang="ts">
import { computed } from 'vue';
import { useAsyncResource } from '@/composables/useAsyncResource';
import ForecastCurve from '../forecast/ForecastCurve.vue';
import { timeLabel, type Value } from '@/api/models';
import Icon from '@/components/layout/Icon.vue';
import SkeletonBlock from '@/components/ui/SkeletonBlock.vue';
import StateView from '@/components/ui/StateView.vue';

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

const seriesRes = useAsyncResource<Serie>(
  () => ({ path: '/forecast/series', params: { date: props.date, experiment: 'rolling', scope: 'city' } }),
  { keepPrevious: false },
);

const overviewRes = useAsyncResource<{ warnings: Card[]; placeholder: boolean }>(
  () => ({
    path: '/forecast/overview',
    params: { date: props.date, slot: props.slot || 72, experiment: 'rolling', scope: 'city' },
  }),
  { keepPrevious: false },
);

const trend = computed(() => seriesRes.data.value ?? undefined);
const noCurve = seriesRes.error;
const cards = computed(() => overviewRes.data.value?.warnings ?? []);
const error = overviewRes.error;
const demo = computed(() =>
  Boolean(overviewRes.meta.value?.placeholder || overviewRes.data.value?.placeholder),
);
const labels = { overload: '过载', queue: '排队', normal: '正常', missing: '缺失' };

function retryAll() {
  if (seriesRes.error.value) seriesRes.retry();
  if (overviewRes.error.value) overviewRes.retry();
}
</script>
<template>
  <section class="panel future">
    <div class="panel-title">
      <h2>全市预测与预警</h2>
      <small>{{ demo ? '本地基线 · ' : '滚动预测 · ' }}{{ timeLabel(slot || 72) }} 发布</small>
      <RouterLink
        :to="{ path: '/forecast', query: { date: cards[0]?.target_date, slot: cards[0]?.target_slot, experiment: 'rolling', scope: 'city' } }"
        >查看预测 <Icon name="forward" :size="16"
      /></RouterLink>
    </div>
    <StateView v-if="error && !cards.length" state="error" compact :message="error" @retry="retryAll" />
    <template v-else>
      <div class="spark" v-if="trend">
        <ForecastCurve compact :points="trend.points" :slot="slot || 72" />
        <div class="key" :title="trend.band_method">
          <span>预测 / kW</span><span>实际 / kW</span><span>误差带</span>
        </div>
      </div>
      <SkeletonBlock v-else-if="seriesRes.pending.value && !noCurve" variant="chart" height="92px" />
      <StateView
        v-else
        :state="noCurve ? 'error' : 'empty'"
        compact
        :message="noCurve || '暂无预测曲线'"
        @retry="seriesRes.retry"
      />
      <div v-if="cards.length" class="four">
        <RouterLink
          v-for="r in cards"
          :key="r.target_slot"
          :title="
            r.overload_count != null
              ? '过载 ' + r.overload_count + ' 格 · 排队 ' + r.queue_count + ' 格'
              : r.target_date
          "
          :class="r.risk"
          :to="{ path: '/forecast', query: { date: r.target_date, slot: r.target_slot, experiment: 'rolling', scope: 'city' } }"
        >
          <time>{{ timeLabel(r.target_slot) }}</time>
          <b><i />{{ labels[r.risk] }}</b>
        </RouterLink>
      </div>
      <SkeletonBlock v-else-if="overviewRes.pending.value" variant="line" :lines="1" />
      <StateView v-else state="empty" compact message="暂无预测预警" />
    </template>
  </section>
</template>
<style scoped>
.future {
  display: grid;
  grid-template-rows: auto minmax(0, 1fr) auto;
  gap: 6px;
}
.panel-title {
  flex-wrap: wrap;
}
.panel-title a {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 15px;
}
.four {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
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
  padding: 4px 2px;
  transition: background-color var(--dur-fast, 140ms) var(--ease-out, ease);
}
.four a:first-child {
  border-left: none;
}
.four a:hover {
  background: #edf5f1;
}
.four time {
  font: 500 15px var(--font-sans, system-ui, sans-serif);
  font-variant-numeric: tabular-nums;
  color: var(--ink, #192f32);
}
.four b {
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: 14px;
}
.four i {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: currentColor;
}
.four .overload {
  color: var(--danger, #aa4032);
}
.four .queue {
  color: var(--warning, #94500e);
}
.four .normal {
  color: var(--success, #137561);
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
@media (max-width: 767px) {
  .spark {
    grid-template-columns: minmax(0, 1fr);
  }
  .key {
    display: flex;
    flex-wrap: wrap;
    gap: 12px;
  }
  .four {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 6px;
  }
  .four a {
    border-left: 0;
    border: 1px solid var(--line);
    border-radius: var(--radius-sm, 6px);
    padding: 6px 8px;
  }
}
</style>
