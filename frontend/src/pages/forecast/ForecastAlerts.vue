<script setup lang="ts">
import { ref, watch } from 'vue';
import { format, timeLabel } from '@/api/models';
import { request } from '@/api/request';
import SkeletonBlock from '@/components/ui/SkeletonBlock.vue';
import StateView from '@/components/ui/StateView.vue';
import { useForecast, type ForecastAlert } from './forecast';
const props = defineProps<{
  date: string;
  fromSlot: number;
  preview: boolean;
  blind?: boolean;
  version: number;
  grid: string;
  region: { scope: string; id?: string };
  batch?: string | null;
  target?: number;
}>();
const emit = defineEmits<{ locate: [item: ForecastAlert] }>();
const state = ref('open');
const pending = ref('');
const failure = ref('');
const {
  data,
  pending: loading,
  error,
  retry,
} = useForecast<{
  items: ForecastAlert[];
  total: number;
}>(() => {
  if (props.preview) return;
  return {
    path: 'alerts',
    params: {
      date: props.date,
      from_slot: props.fromSlot,
      target_slot: props.target,
      horizon: 4,
      limit: 200,
      state: state.value,
      experiment: props.blind ? 'blind' : 'rolling',
      ...props.region,
    },
  };
}, undefined, () => props.batch);
watch(() => props.version, retry);
watch([() => props.fromSlot, state], () => (failure.value = ''));
async function acknowledge(item: ForecastAlert) {
  if (pending.value) return;
  pending.value = item.alert_id;
  failure.value = '';
  try {
    await request<ForecastAlert>(
      '/forecast/alerts/' + encodeURIComponent(item.alert_id) + '/ack',
      {},
      'POST',
      { acknowledged_by: 'operator' },
    );
    retry();
  } catch (cause) {
    failure.value = '确认失败 · ' + (cause as Error).message;
  } finally {
    pending.value = '';
  }
}
</script>
<template>
  <section class="panel alerts">
    <div class="row alerts-head">
      <h2>
        {{ region.id || '全市' }}告警 {{ target ? timeLabel(target) : '' }}
        <small v-if="data"
          >{{ format(data.total) }} 条{{
            data.items.length < data.total ? ' · 显示前 ' + data.items.length + ' 条' : ''
          }}</small
        >
      </h2>
      <div class="filters" v-if="!preview" role="group" aria-label="告警状态筛选">
        <button
          v-for="(name, key) in {
            open: '待确认',
            acknowledged: '已确认',
            all: '全部',
          }"
          :key="key"
          type="button"
          :aria-pressed="state === key"
          @click="state = key"
        >
          {{ name }}
        </button>
      </div>
    </div>
    <p v-if="failure" role="alert" class="error">{{ failure }}</p>
    <StateView v-if="preview" state="empty" message="本地基线演示不提供告警处置" class="alerts-state" />
    <StateView
      v-else-if="error"
      state="error"
      :message="'告警数据不可用 · ' + error"
      class="alerts-state"
      @retry="retry"
    />
    <div v-else-if="loading && !data" class="alerts-skeleton">
      <SkeletonBlock :lines="3" />
    </div>
    <StateView
      v-else-if="!data || !data.items.length"
      state="empty"
      :message="
        !data
          ? '读取告警中…'
          : state === 'open'
            ? '当前窗口没有待确认告警'
            : state === 'acknowledged'
              ? '当前窗口没有已确认告警'
              : '当前窗口没有告警'
      "
      class="alerts-state"
    />
    <div class="list" v-else>
      <div
        v-for="item in data.items"
        :key="item.alert_id"
        class="event"
        :class="{
          located: grid === item.grid_id && target === item.target_slot,
        }"
      >
        <button
          type="button"
          class="locate"
          :title="'定位网格 ' + item.grid_id + ' · ' + item.message"
          @click="emit('locate', item)"
        >
          <strong :class="{ overload: item.rule_id === 'F-OVERLOAD' }">{{
            item.rule_id === 'F-OVERLOAD' ? '过载' : '排队'
          }}</strong>
          <b>{{ timeLabel(item.target_slot) }}</b>
          <span class="place">{{ item.district }} {{ item.street }}</span>
          <span class="grid-code">{{ item.grid_id }}</span>
          <span class="metric-val"
            >{{ format(item.predicted_value, '', 2) }} &gt; {{ format(item.threshold, '', 2) }}
            {{ item.unit }}</span
          >
        </button>
        <button
          v-if="item.state === 'open'"
          type="button"
          :disabled="!!pending"
          @click="acknowledge(item)"
        >
          {{ pending === item.alert_id ? '提交中' : '确认' }}
        </button>
        <small v-else>已确认</small>
      </div>
    </div>
  </section>
</template>
<style scoped>
.alerts {
  display: flex;
  flex-direction: column;
  padding: 16px 20px;
  gap: 10px;
  min-height: 0;
  border-radius: var(--radius-md, 10px);
}
.alerts-head {
  flex-wrap: wrap;
  gap: 8px 12px;
}
h2 {
  font-size: var(--text-lg, 18px);
}
h2 small {
  font-weight: 400;
  font-size: var(--text-sm, 13px);
}
.filters {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.filters button {
  font-size: var(--text-sm, 13px);
  padding: 5px 12px;
  color: var(--dim);
}
.filters button[aria-pressed='true'] {
  background: var(--accent-soft);
  color: var(--accent);
  font-weight: 600;
}
.list {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  scrollbar-color: #bfcec7 transparent;
}
.alerts-state {
  flex: 1;
}
.alerts-skeleton {
  flex: 1;
  display: grid;
  align-content: center;
  padding: 12px 0;
}
.event {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 72px;
  align-items: center;
  gap: 8px;
  border-top: 1px solid var(--border-hairline);
  text-align: center;
}
.event.located {
  background: var(--accent-soft);
}
.event button {
  color: var(--accent);
  font-weight: 600;
}
.event .locate {
  display: grid;
  align-items: center;
  grid-template-columns: 56px 58px minmax(0, 1fr) 82px auto;
  gap: 8px;
  text-align: left;
  font-size: var(--text-sm, 13px);
  line-height: 1.5;
  color: var(--ink-sub);
  font-weight: 400;
  padding: 8px 4px;
  min-width: 0;
}
.locate span {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.locate .grid-code {
  color: var(--dim);
  font-family: var(--font-mono);
}
.locate .metric-val {
  font-variant-numeric: tabular-nums;
}
.locate strong {
  color: var(--warning);
  background: var(--warning-soft);
  text-align: center;
  padding: 2px 6px;
  border-radius: 4px;
  font-size: var(--text-xs, 12px);
}
.locate strong.overload {
  color: var(--danger);
  background: var(--danger-soft);
}

@media (max-width: 1180px) {
  .alerts {
    max-height: 440px;
  }
  .event {
    grid-template-columns: minmax(0, 1fr) auto;
    padding: 4px 0;
  }
  .event .locate {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px 10px;
  }
  .locate .place {
    flex: 1 1 140px;
  }
}
</style>
