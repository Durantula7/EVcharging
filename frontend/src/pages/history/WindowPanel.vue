<script setup lang="ts">
import { computed, ref, type UnwrapNestedRefs } from 'vue';
import { useRouter } from 'vue-router';
import { useLive } from '../realtime/useLive';
import { liveMetrics, type Rule, type LiveAlert } from '@/api/live';
import { format } from '@/api/models';
import Icon from '@/components/layout/Icon.vue';
import LoadChart from '../realtime/LoadChart.vue';
const props = defineProps<{
  stream: UnwrapNestedRefs<ReturnType<typeof useLive>>;
  live: boolean;
  mock: boolean;
}>();
const router = useRouter();
const popup = ref<'rules' | 'compare' | 'alerts' | null>(null);
const frame = computed(() => props.stream.data?.window);
const state = computed(() =>
  props.stream.stale
    ? '断流'
    : !frame.value
      ? '等待数据'
      : props.stream.slot
        ? '回看'
        : props.mock
          ? '本地回放'
          : props.stream.source.startsWith('回放')
            ? '链路回放'
            : '运行中',
);
function locate(a: LiveAlert) {
  popup.value = null;
  if (props.live) props.stream.jumpToAlert(a);
  else
    router.push({
      path: '/realtime',
      query: { grid: a.grid_id || undefined, focus: a.district || undefined },
    });
}
function editRule(rule: Rule, e: Event) {
  const v = Number(new FormData(e.target as HTMLFormElement).get('threshold'));
  props.stream.save(rule, v);
}
function showRules() {
  popup.value = 'rules';
  props.stream.loadRules();
}
function toggleRead() {
  props.stream.status = props.stream.status === 'open' ? 'acknowledged' : 'open';
}
</script>
<template>
  <section class="panel window-panel" :class="{ stale: stream.stale }">
    <div class="panel-title">
      <h2>
        实时流 <small :class="{ bad: stream.stale }">● {{ state }}</small>
      </h2>
      <div class="window-links">
        <button @click="popup = 'compare'">同窗对照</button>
        <button @click="showRules">阈值规则</button>
        <button @click="popup = 'alerts'">告警 {{ format(stream.alerts.total) }} ›</button>
      </div>
    </div>
    <div v-if="stream.error" class="error">
      {{ stream.error }} <button @click="stream.refresh">重试</button>
    </div>
    <div v-else class="summary">
      <div>
        <small>当前窗口</small
        ><b>{{ frame ? frame.start.slice(11, 16) + '–' + frame.end.slice(11, 16) : '—' }}</b>
      </div>
      <div>
        <small>负荷 / kW</small><b>{{ format(stream.data?.metrics.charge_load_kw?.value) }}</b>
      </div>
      <div>
        <small>充电车辆 / 辆</small><b>{{ format(stream.data?.metrics.charging_veh_count?.value, '', 0) }}</b>
      </div>
      <div>
        <small>{{ mock ? '数据截至' : '最后更新' }}</small><b>{{
          stream.data?.connection.last_update?.slice(11, 19) || '—'
        }}</b>
      </div>
    </div>
    <div class="mini">
      <div class="ticks"><LoadChart :points="stream.series" :active="frame?.start" @pick="stream.go" /></div>
      <div class="events">
        <p v-for="a in stream.alerts.items.slice(0, 3)" :key="a.alert_id">
          <button class="event" @click="locate(a)" :title="a.message">
            <i :class="a.level">{{ a.level.toUpperCase() }}</i>
            <span>{{ a.grid_id ? a.district + ' · ' + a.street : a.title }}</span><b>{{
              format(a.value, a.unit)
            }}</b>
          </button>
          <button
            v-if="a.state === 'open'"
            class="ack"
            :disabled="stream.mutating"
            title="确认告警"
            :aria-label="'确认告警 ' + a.alert_id"
            @click="stream.ack(a.alert_id)"
          >
            <Icon name="check" :size="16" />
          </button>
        </p>
        <small v-if="!stream.alerts.items.length">{{
          stream.error ? '告警数据不可用' : '当前窗口暂无告警'
        }}</small>
      </div>
    </div>
    <div v-if="popup" class="shade" @click.self="popup = null" @keydown.esc="popup = null">
      <div class="dialog" role="dialog" aria-modal="true">
        <div class="row">
          <h2>{{ popup === 'alerts' ? '实时告警' : popup === 'rules' ? '告警阈值' : '同窗口离线对照' }}</h2>
          <button aria-label="关闭" @click="popup = null"><Icon name="close" /></button>
        </div>
        <small>{{ frame?.start.slice(0, 16).replace('T', ' ') }}　{{ stream.source }}</small>
        <template v-if="popup === 'rules'">
          <form
            v-for="rule in stream.rules"
            :key="rule.rule_id + rule.threshold"
            @submit.prevent="editRule(rule, $event)"
          >
            <span>{{ rule.description }} · {{ rule.level.toUpperCase() }}</span>
            <input
              :aria-label="rule.description"
              name="threshold"
              type="number"
              step="any"
              :min="0"
              :max="rule.unit === 'ratio' ? 100 : undefined"
              required
              :disabled="!rule.adjustable"
              :value="rule.unit === 'ratio' ? +(rule.threshold * 100).toFixed(5) : rule.threshold"
            />
            <b>{{ rule.unit === 'ratio' ? '%' : rule.unit }}</b><button
              :disabled="!rule.adjustable || stream.mutating"
            >
              {{ rule.adjustable ? '保存' : '固定' }}
            </button>
          </form>
          <small v-if="mock">演示规则仅在本次浏览会话内生效。</small>
        </template>
        <template v-else-if="popup === 'compare'">
          <table>
            <thead>
              <tr>
                <th>指标</th>
                <th>窗口值</th>
                <th>离线值</th>
                <th>差值</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="r in stream.data?.comparison" :key="r.metric">
                <td>{{ liveMetrics[r.metric] }} · {{ r.unit }}</td>
                <td>{{ format(r.realtime_value) }}</td>
                <td>{{ format(r.offline_value) }}</td>
                <td>{{ format(r.difference) }}</td>
              </tr>
            </tbody>
          </table>
          <small v-if="mock">本地回放来自课程 CSV，暂无独立的流处理结果可对照。</small>
        </template>
        <template v-else>
          <div class="row">
            <span>{{ stream.status === 'open' ? '待处理' : '已确认' }} · {{ stream.alerts.total }} 条</span
            ><button @click="toggleRead">切换到{{ stream.status === 'open' ? '已确认' : '待处理' }}</button>
          </div>
          <div class="event-list">
            <p v-for="a in stream.alerts.items" :key="a.alert_id">
              <button class="event" @click="locate(a)">
                <i :class="a.level">{{ a.level.toUpperCase() }}</i>
                <span>{{ a.grid_id ? a.district + ' · ' + a.street + '　' + a.grid_id : a.title }}</span>
                {{ a.grid_id ? '负载率' : '' }} {{ format(a.value, a.unit) }}
                {{ a.unit === 'ratio' ? '' : a.unit }}
              </button>
              <button
                v-if="a.state === 'open'"
                class="ack"
                :disabled="stream.mutating"
                @click="stream.ack(a.alert_id)"
              >
                确认
              </button>
            </p>
            <small v-if="stream.alerts.total > stream.alerts.items.length"
              >显示前 {{ stream.alerts.items.length }} 条</small
            >
          </div>
        </template>
        <p v-if="stream.message">{{ stream.message }}</p>
      </div>
    </div>
  </section>
</template>
<style scoped>
.window-panel {
  display: grid;
  grid-template-rows: 28px 50px minmax(0, 1fr);
  gap: 9px;
}
.window-links {
  display: flex;
  align-items: center;
  gap: 6px;
}
.window-links button,
.dialog button {
  color: var(--accent);
  background: transparent;
  padding: 4px 8px;
  font-size: 15px;
}
.window-links button:last-child {
  color: #a63829;
  background: #faeae4;
}
.window-panel h2 small {
  color: var(--accent);
  font-size: 14px;
}
.window-panel h2 small.bad {
  color: #a63829;
}
.stale .summary,
.stale .mini {
  filter: grayscale(1);
  color: var(--dim);
}
.summary {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
}
.summary div {
  padding: 0 12px;
  border-left: 1px solid var(--line);
}
.summary div:first-child {
  padding-left: 0;
  border-left: 0;
}
.summary small {
  font-size: 14px;
}
.summary b {
  display: block;
  font: 600 19px/1.5 Arial;
}
.mini {
  display: grid;
  grid-template-columns: 44% 1fr;
  gap: 10px;
  min-height: 0;
}
.ticks,
.events {
  min-height: 0;
}
.ticks :deep(.plot) {
  height: 100%;
}
.ticks :deep(svg) {
  max-height: 100%;
  overflow: visible;
}
.ticks :deep(text) {
  font-size: 22px;
}
.events {
  display: flex;
  flex-direction: column;
  justify-content: space-evenly;
}
.events p,
.event-list p,
.event,
.dialog form {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.events button,
.event-list button {
  font-size: 14px;
  padding: 3px 4px;
  line-height: 20px;
  background: none;
  color: #263f41;
}
.event {
  flex: 1;
}
.event span,
.dialog form span {
  flex: 1;
  text-align: left;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.event i {
  padding: 0 5px;
  background: #f9e8e4;
  color: #aa4032;
  font: 600 13px/19px Arial;
  border-radius: 4px;
}
.event i.p1 {
  color: #92500e;
  background: #fbefda;
}
button.ack {
  color: var(--accent);
}
.shade {
  position: absolute;
  inset: 0;
  background: #162d2f47;
  display: grid;
  place-items: center;
  z-index: 20;
}
.window-panel {
  position: static !important;
}
.dialog {
  width: 685px;
  padding: 26px;
  display: grid;
  gap: 20px;
  color: #192f32;
  border-radius: 12px;
  background: var(--panel);
  border: 1px solid var(--line);
  box-shadow: 0 18px 56px #192f3226;
}
.dialog input {
  width: 140px;
  padding: 8px;
  color: #192f32;
  background: #fff;
  border: 1px solid #bacac4;
  border-radius: 5px;
}
.dialog :disabled {
  color: var(--dim);
}
.dialog input:disabled {
  background: #f0f3ef;
}
.dialog button[type='submit']:enabled {
  background: var(--accent);
  color: white;
}
.dialog button[type='submit']:enabled:hover {
  background: #086961;
}
.window-links button:hover,
.events button:not(:disabled):hover,
.dialog button:not(:disabled):hover {
  color: #075c59;
  background: #e7f2ef;
}
.dialog form {
  gap: 15px;
}
.dialog form b {
  width: 45px;
}
.dialog td,
.dialog th {
  padding: 14px 0;
  text-align: right;
  border-top: 1px solid var(--line);
}
.dialog td:first-child,
.dialog th:first-child {
  text-align: left;
}
.event-list {
  scrollbar-color: #b6c8c2 transparent;
  scrollbar-width: thin;
  max-height: 540px;
  overflow: auto;
}
.event-list p {
  border-top: 1px solid var(--line);
  padding: 10px 0;
}
.event-list button {
  font-size: 17px;
}
</style>
