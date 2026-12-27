<script setup lang="ts">
import { ref, watch } from 'vue';
import { format, timeLabel } from '@/api/models';
import { request } from '@/api/request';
import { useForecast, type ForecastAlert } from './forecast';
const props = defineProps<{
  date: string;
  fromSlot: number;
  preview: boolean;
  blind?: boolean;
  version: number;
  grid: string;
  target?: number;
}>();
const emit = defineEmits<{ locate: [item: ForecastAlert] }>();
const state = ref('open');
const pending = ref('');
const failure = ref('');
const { data, error, retry } = useForecast<{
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
      ...(props.blind ? { experiment: 'blind' } : {}),
    },
  };
});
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
    <div class="row">
      <h2>
        全市告警 {{ target ? timeLabel(target) : '' }}
        <small v-if="data"
          >{{ format(data.total) }} 条{{
            data.items.length < data.total ? ' · 显示前 ' + data.items.length + ' 条' : ''
          }}</small
        >
      </h2>
      <div class="filters" v-if="!preview">
        <button
          v-for="(name, key) in {
            open: '待确认',
            acknowledged: '已确认',
            all: '全部',
          }"
          :key="key"
          :aria-pressed="state === key"
          @click="state = key"
        >
          {{ name }}
        </button>
      </div>
    </div>
    <p v-if="failure" role="alert" class="error">{{ failure }}</p>
    <div v-if="preview" class="center-state dim">本地基线演示不提供告警处置</div>
    <div v-else-if="error" class="center-state error">
      告警数据不可用 · {{ error }}<button @click="retry">重试</button>
    </div>
    <div v-else-if="!data || !data.items.length" class="center-state dim">
      {{
        !data
          ? '读取告警中…'
          : state === 'open'
            ? '当前窗口没有待确认告警'
            : state === 'acknowledged'
              ? '当前窗口没有已确认告警'
              : '当前窗口没有告警'
      }}
    </div>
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
          class="locate"
          :title="'定位网格 ' + item.grid_id + ' · ' + item.message"
          @click="emit('locate', item)"
        >
          <strong :class="{ overload: item.rule_id === 'F-OVERLOAD' }">{{
            item.rule_id === 'F-OVERLOAD' ? '过载' : '排队'
          }}</strong>
          <b>{{ timeLabel(item.target_slot) }}</b>
          <span>{{ item.district }} {{ item.street }}</span>
          <span>{{ item.grid_id }}</span>
          <span
            >{{ format(item.predicted_value, '', 2) }} &gt; {{ format(item.threshold, '', 2) }}
            {{ item.unit }}</span
          >
        </button>
        <button v-if="item.state === 'open'" :disabled="!!pending" @click="acknowledge(item)">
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
  padding: 12px 22px;
  gap: 7px;
}
h2 small {
  font-weight: 400;
}
.filters {
  display: flex;
  gap: 4px;
}
.filters button {
  font-size: 16px;
  padding: 6px 15px;
  color: var(--dim);
}
.filters button[aria-pressed='true'] {
  background: #e2f1ed;
  color: var(--accent);
  font-weight: 600;
}
.list {
  overflow-y: auto;
  scrollbar-color: #bfcec7 transparent;
}
.center-state {
  flex: 1;
}
.event {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 78px;
  align-items: center;
  border-top: 1px solid #e7ece7;
  text-align: center;
}
.event.located {
  background: #e7f3ee;
}
.event button {
  color: var(--accent);
  font-weight: 600;
}
.event .locate {
  display: grid;
  align-items: center;
  grid-template-columns: 72px 82px minmax(0, 1fr) 102px 198px;
  text-align: left;
  font-size: 16px;
  line-height: 30px;
  color: #294448;
  font-weight: 400;
  padding: 6px 0;
}
.locate span {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.locate span:nth-last-child(2) {
  color: var(--dim);
  font-family: monospace;
}
.locate strong {
  color: #975010;
  background: #fcf0d9;
  text-align: center;
  width: 56px;
  border-radius: 4px;
  font-size: 15px;
}
.locate strong.overload {
  color: #ac3d2e;
  background: #fde9e2;
}
</style>
