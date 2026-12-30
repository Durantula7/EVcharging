<script setup lang="ts">
import { computed, ref, type UnwrapNestedRefs } from 'vue';
import { useRouter } from 'vue-router';
import { useLive } from '../realtime/useLive';
import { liveMetrics, type Rule, type LiveAlert } from '@/api/live';
import { format } from '@/api/models';
import Icon from '@/components/layout/Icon.vue';
import BaseDialog from '@/components/ui/BaseDialog.vue';
import SkeletonBlock from '@/components/ui/SkeletonBlock.vue';
import StateView from '@/components/ui/StateView.vue';
import LoadChart from '../realtime/LoadChart.vue';

const props = defineProps<{
  stream: UnwrapNestedRefs<ReturnType<typeof useLive>>;
  live: boolean;
  mock: boolean;
}>();
const router = useRouter();
const popup = ref<'rules' | 'compare' | 'alerts' | null>(null);
const frame = computed(() => props.stream.data?.window);
const state = computed(() => props.stream.stateLabel);
const dialogTitle = computed(() =>
  popup.value === 'alerts'
    ? '实时告警'
    : popup.value === 'rules'
      ? '告警阈值'
      : popup.value === 'compare'
        ? '同窗口离线对照'
        : '',
);
function locate(a: LiveAlert) {
  popup.value = null;
  if (props.live) props.stream.jumpToAlert(a);
  else
    router.push({
      path: '/realtime',
      query: { grid: a.grid_id || undefined, focus: a.district || undefined, street: a.street || undefined,
        date: a.window_start.slice(0, 10), slot: frame.value?.slot },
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
        实时流 <small :class="{ bad: stream.stale || stream.data?.connection.finalization === 'overdue' }">● {{ state }}</small>
        <small v-if="stream.data?.connection.finalization && stream.data.connection.expected_windows != null">
          已确认 {{ stream.data.connection.final_windows }}/{{ stream.data.connection.expected_windows }} 窗
        </small>
        <small v-if="stream.healthLabel" :class="{ bad: stream.stale }">运行状态 {{ stream.healthLabel }}</small>
      </h2>
      <div v-if="frame" class="window-links">
        <button type="button" @click="popup = 'compare'">同窗对照</button>
        <button type="button" @click="showRules">阈值规则</button>
        <button type="button" @click="popup = 'alerts'">告警 {{ format(stream.alerts.total) }} ›</button>
      </div>
    </div>
    <StateView
      v-if="stream.error && !stream.data"
      state="error"
      compact
      :message="stream.error"
      @retry="stream.refresh"
    />
    <SkeletonBlock v-else-if="stream.loading && !stream.data" variant="line" :lines="2" />
    <StateView v-else-if="!frame" state="empty" compact :message="stream.data?.connection.message || '等待数据'" />
    <template v-else>
      <StateView
        v-if="stream.error"
        state="error"
        compact
        :message="stream.error"
        @retry="stream.refresh"
      />
      <div v-else class="summary">
        <div>
          <small>当前窗口{{ frame?.phase === 'provisional' ? ' · 未结束' : '' }}</small
          ><b>{{ frame ? frame.start.slice(11, 16) + '–' + frame.end.slice(11, 16) : '—' }}</b>
        </div>
        <div>
          <small>负荷 / kW</small><b>{{ format(stream.data?.metrics.charge_load_kw?.value) }}</b>
        </div>
        <div>
          <small>充电车辆 / 辆</small
          ><b>{{ format(stream.data?.metrics.charging_veh_count?.value, '', 0) }}</b>
        </div>
        <div>
          <small>{{ mock ? '数据截至' : '最后更新' }}</small
          ><b>{{ stream.data?.connection.last_update?.slice(11, 19) || '—' }}</b>
        </div>
      </div>
      <div class="mini">
        <div class="ticks"><LoadChart :metric="stream.metric" :points="stream.series" :active="frame?.start" @pick="stream.go" /></div>
        <div class="events">
          <p v-for="a in stream.alerts.items.slice(0, 3)" :key="a.alert_id">
            <button type="button" class="event" @click="locate(a)" :title="a.message">
              <i :class="a.level">{{ a.level.toUpperCase() }}</i>
              <span>{{ a.grid_id ? a.district + ' · ' + a.street : a.title }}</span
              ><b>{{ format(a.value, a.unit) }}</b>
            </button>
            <button
              v-if="a.state === 'open'"
              type="button"
              class="ack"
              :disabled="stream.mutating"
              title="确认告警"
              :aria-label="'确认告警 ' + a.alert_id"
              @click="stream.ack(a.alert_id)"
            >
              <Icon name="check" :size="16" />
            </button>
          </p>
          <StateView
            v-if="!stream.alerts.items.length"
            state="empty"
            compact
            :message="stream.error ? '告警数据不可用' : '当前窗口暂无告警'"
          />
        </div>
      </div>
    </template>

    <BaseDialog :open="Boolean(popup)" :title="dialogTitle" @close="popup = null">
      <template #subtitle>
        <small class="dialog-subtitle">{{ frame?.start.slice(0, 16).replace('T', ' ') }}　{{ stream.source }}</small>
      </template>

      <template v-if="popup === 'rules'">
        <SkeletonBlock v-if="!stream.rules.length && !stream.message" variant="line" :lines="3" />
        <form
          v-for="rule in stream.rules"
          :key="rule.rule_id + rule.threshold"
          class="rule-form"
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
          <b>{{ rule.unit === 'ratio' ? '%' : rule.unit }}</b>
          <button type="submit" :disabled="!rule.adjustable || stream.mutating">
            {{ rule.adjustable ? '保存' : '固定' }}
          </button>
        </form>
        <small v-if="mock">演示规则仅在本次浏览会话内生效。</small>
      </template>

      <template v-else-if="popup === 'compare'">
        <small v-if="frame?.phase === 'provisional'">窗口未结束，暂不计算差值。</small>
        <div class="table-wrap">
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
        </div>
        <StateView
          v-if="!stream.data?.comparison?.length"
          state="empty"
          compact
          message="暂无可对照指标"
        />
        <small v-if="mock">本地回放来自课程 CSV，暂无独立的流处理结果可对照。</small>
      </template>

      <template v-else-if="popup === 'alerts'">
        <div class="row">
          <span>{{ stream.status === 'open' ? '待处理' : '已确认' }} · {{ stream.alerts.total }} 条</span>
          <button type="button" class="toggle-read" @click="toggleRead">
            切换到{{ stream.status === 'open' ? '已确认' : '待处理' }}
          </button>
        </div>
        <div v-if="stream.alerts.items.length" class="event-list">
          <p v-for="a in stream.alerts.items" :key="a.alert_id">
            <button type="button" class="event" @click="locate(a)">
              <i :class="a.level">{{ a.level.toUpperCase() }}</i>
              <span>{{ a.grid_id ? a.district + ' · ' + a.street + '　' + a.grid_id : a.title }}</span>
              {{ a.grid_id ? '负载率' : '' }} {{ format(a.value, a.unit) }}
              {{ a.unit === 'ratio' ? '' : a.unit }}
            </button>
            <button
              v-if="a.state === 'open'"
              type="button"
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
        <StateView
          v-else
          state="empty"
          compact
          :message="stream.status === 'open' ? '当前窗口暂无待处理告警' : '当前窗口暂无已确认告警'"
        />
      </template>

      <p v-if="stream.message" class="dialog-msg" role="status">{{ stream.message }}</p>
    </BaseDialog>
  </section>
</template>
<style scoped>
.window-panel {
  display: grid;
  grid-template-rows: auto auto minmax(0, 1fr);
  gap: 9px;
}
.window-links {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.window-links button {
  color: var(--accent);
  background: transparent;
  padding: 4px 8px;
  font-size: 14px;
}
.window-links button:last-child {
  color: var(--danger, #a63829);
  background: var(--danger-soft, #faeae4);
}
.window-panel h2 small {
  color: var(--accent);
  font-size: 14px;
}
.window-panel h2 small.bad {
  color: var(--danger, #a63829);
}
.stale .summary,
.stale .mini {
  filter: grayscale(1);
  color: var(--dim);
}
.summary {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
}
.summary div {
  padding: 0 10px;
  border-left: 1px solid var(--line);
  min-width: 0;
}
.summary div:first-child {
  padding-left: 0;
  border-left: 0;
}
.summary small {
  font-size: 13px;
  display: block;
}
.summary b {
  display: block;
  font: 600 18px/1.45 var(--font-sans, system-ui, sans-serif);
  font-variant-numeric: tabular-nums;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.mini {
  display: grid;
  grid-template-columns: 44% minmax(0, 1fr);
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
  gap: 2px;
}
.events p,
.event-list p,
.event,
.rule-form {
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
.rule-form span {
  flex: 1;
  text-align: left;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.event i {
  padding: 0 5px;
  background: var(--danger-soft, #f9e8e4);
  color: var(--danger, #aa4032);
  font: 600 12px/19px var(--font-sans, system-ui, sans-serif);
  border-radius: 4px;
  flex-shrink: 0;
}
.event i.p1 {
  color: var(--warning, #92500e);
  background: var(--warning-soft, #fbefda);
}
button.ack {
  color: var(--accent);
}
.dialog-subtitle {
  color: var(--dim);
  font-size: 13px;
}
.dialog-msg {
  color: var(--accent);
  font-size: 14px;
}
.rule-form {
  gap: 12px;
  flex-wrap: wrap;
}
.rule-form input {
  width: 132px;
  padding: 7px 9px;
  color: var(--ink, #192f32);
  background: #ffffff;
  border: 1px solid #bacac4;
  border-radius: var(--radius-sm, 5px);
  font-variant-numeric: tabular-nums;
}
.rule-form :disabled {
  color: var(--dim);
}
.rule-form input:disabled {
  background: #f0f3ef;
}
.rule-form b {
  width: 45px;
}
.rule-form button[type='submit']:enabled {
  background: var(--accent);
  color: #ffffff;
}
.rule-form button[type='submit']:enabled:hover {
  background: var(--accent-hover, #086961);
}
.toggle-read {
  color: var(--accent);
  font-size: 14px;
  padding: 4px 10px;
}
.window-links button:hover,
.events button:not(:disabled):hover,
.event-list button:not(:disabled):hover,
.toggle-read:not(:disabled):hover {
  color: #075c59;
  background: #e7f2ef;
}
.table-wrap {
  overflow-x: auto;
}
table {
  width: 100%;
  border-collapse: collapse;
}
td,
th {
  padding: 12px 8px;
  text-align: right;
  border-top: 1px solid var(--line);
  font-variant-numeric: tabular-nums;
}
td:first-child,
th:first-child {
  text-align: left;
  padding-left: 0;
}
.event-list {
  scrollbar-color: #b6c8c2 transparent;
  scrollbar-width: thin;
  max-height: 460px;
  overflow: auto;
}
.event-list p {
  border-top: 1px solid var(--line);
  padding: 9px 0;
}
.event-list button {
  font-size: 15px;
}
@media (max-width: 767px) {
  .summary {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 8px;
  }
  .summary div:nth-child(odd) {
    border-left: 0;
    padding-left: 0;
  }
  .mini {
    grid-template-columns: minmax(0, 1fr);
  }
  .ticks {
    min-height: 120px;
  }
  .rule-form input {
    width: 100px;
  }
}
</style>
