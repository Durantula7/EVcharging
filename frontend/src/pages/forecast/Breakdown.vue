<script setup lang="ts">
import { ref, useId } from 'vue';
import { format, timeLabel, type Value } from '@/api/models';
import { predictionOnly, type Sample } from './forecast';
const props = defineProps<{
  points: Sample[];
  date: string;
  grid: string;
  slot: number;
  blind: boolean;
  model: string;
}>();
const emit = defineEmits<{ choose: [slot: number] }>();
const dialog = ref<HTMLDialogElement>();
const headingId = useId();
let previousFocus: HTMLElement | null = null;

function close() {
  dialog.value?.close();
}

function onClose() {
  if (previousFocus && previousFocus.isConnected) {
    previousFocus.focus();
  }
  previousFocus = null;
}

function onBackdropClick(e: MouseEvent) {
  if (e.target === dialog.value) {
    close();
  }
}

defineExpose({
  open() {
    previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    dialog.value?.showModal();
    dialog.value?.querySelector('.current')?.scrollIntoView({ block: 'center' });
  },
});
function download() {
  const lines = [
    [
      '日期',
      '时刻',
      '范围',
      '模型',
      '状态',
      '配对预测(kW)',
      '配对实测(kW)',
      '偏差(kW)',
      '绝对误差(kW)',
      '绝对相对误差(%)',
      '基线(kW)',
      '预测总量(kW)',
      '未配对预测(kW)',
      '仅预测网格',
      '有效网格',
      '总网格',
    ],
  ];
  const num = (n: Value | undefined) => (n == null ? '' : n.toFixed(4));
  for (const p of props.points) {
    lines.push([
      props.date,
      timeLabel(p.slot),
      props.grid || '全市',
      props.model,
      predictionOnly(p) ? '仅预测' : p.prediction_only_count ? '部分配对' : '有效配对',
      num(p.valid_count ? p.predicted_kw : null),
      num(p.actual_kw),
      num(p.error_kw),
      num(p.absolute_error_kw),
      num(p.relative_error == null ? null : p.relative_error * 100),
      num(p.baseline_kw),
      num(p.forecast_total_kw),
      num(p.prediction_only_kw),
      String(p.prediction_only_count ?? ''),
      String(p.valid_count ?? ''),
      String(p.expected_count ?? ''),
    ]);
  }
  const url = URL.createObjectURL(
    new Blob(['\uFEFF', lines.map((row) => row.join(',')).join('\r\n')], {
      type: 'text/csv;charset=utf-8;',
    }),
  );
  const a = document.createElement('a');
  a.href = url;
  a.download =
    '充电负荷回测-' +
    props.date +
    '-' +
    (props.grid || '全市') +
    '-' +
    (props.blind ? '整日盲测' : '滚动预测') +
    '.csv';
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
</script>
<template>
  <dialog
    ref="dialog"
    class="breakdown"
    :aria-labelledby="headingId"
    @click="onBackdropClick"
    @close="onClose"
  >
    <div class="row head-row">
      <h2 :id="headingId">{{ grid || '全市' }} · {{ blind ? '整日盲测' : '15 分钟滚动' }}明细</h2>
      <div class="head-actions">
        <button type="button" class="primary" @click="download">导出 CSV</button>
        <button type="button" class="close-btn" @click="close" aria-label="关闭明细">关闭</button>
      </div>
    </div>
    <p>
      {{ date }}　单位 kW　·　红色底纹为故障窗口。预测总量包含缺测网格，偏差只按有效配对计算。点击时刻定位。
    </p>
    <div class="scroll">
      <table>
        <thead>
          <tr>
            <th>时刻</th>
            <th>预测总量</th>
            <th>配对预测</th>
            <th>实测</th>
            <th>偏差</th>
            <th>绝对误差</th>
            <th>绝对相对误差</th>
            <th>基线</th>
            <th>有效网格</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="p in points"
            :key="p.slot"
            :class="{
              gap: p.slot >= 69 && p.slot <= 80,
              current: p.slot === slot,
            }"
          >
            <td>
              <button
                type="button"
                @click="
                  emit('choose', p.slot);
                  close();
                "
              >
                {{ timeLabel(p.slot) }}
              </button>
            </td>
            <td>{{ format(p.forecast_total_kw ?? p.predicted_kw, '', 2) }}</td>
            <td v-if="predictionOnly(p)" colspan="7" class="unmatched">仅预测 · 无有效实测，不做比较</td>
            <template v-else>
              <td>{{ format(p.predicted_kw, '', 2) }}</td>
              <td>{{ format(p.actual_kw, '', 2) }}</td>
              <td
                :class="{
                  above: (p.error_kw ?? 0) > 0,
                  below: (p.error_kw ?? 0) < 0,
                }"
              >
                {{ (p.error_kw ?? 0) > 0 ? '+' : '' }}{{ format(p.error_kw, '', 2) }}
              </td>
              <td>{{ format(p.absolute_error_kw, '', 2) }}</td>
              <td>{{ format(p.relative_error, 'ratio') }}</td>
              <td>{{ format(p.baseline_kw, '', 2) }}</td>
              <td>{{ p.valid_count }} / {{ p.expected_count }}</td>
            </template>
          </tr>
        </tbody>
      </table>
    </div>
  </dialog>
</template>
<style scoped>
.breakdown {
  width: min(1160px, 94vw);
  max-width: 94vw;
  max-height: 88dvh;
  border: 1px solid var(--line);
  border-radius: var(--radius-lg, 14px);
  padding: 24px;
  background: var(--bg-card);
  color: var(--ink);
  box-shadow: var(--shadow-popover);
}
.breakdown::backdrop {
  background: rgba(22, 45, 47, 0.34);
  backdrop-filter: blur(2px);
}
.head-row {
  flex-wrap: wrap;
  gap: 10px 14px;
}
.breakdown h2 {
  margin-right: auto;
  font-size: var(--text-lg, 18px);
}
.head-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}
.close-btn {
  border: 1px solid var(--line);
  background: var(--bg-rail);
  color: var(--ink-sub);
}
.breakdown p {
  margin: 12px 0;
  color: var(--dim);
  font-size: var(--text-sm, 13px);
}
.scroll {
  max-height: 58dvh;
  overflow: auto;
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-sm, 6px);
}
.breakdown table {
  width: 100%;
  min-width: 720px;
  border-collapse: collapse;
  text-align: right;
  font-size: var(--text-sm, 13px);
  font-variant-numeric: tabular-nums;
}
.breakdown td,
.breakdown th {
  padding: 8px 12px;
  border-bottom: 1px solid var(--border-hairline);
}
.breakdown th {
  position: sticky;
  top: 0;
  background: var(--bg-rail);
  color: var(--ink-sub);
  font-weight: 600;
}
.breakdown td button {
  padding: 2px 4px;
  color: var(--accent);
  font-weight: 600;
}
.unmatched {
  text-align: left;
  color: var(--warning);
}
.gap {
  background: var(--danger-soft);
}
.current,
.breakdown tbody tr:hover {
  background: var(--accent-soft);
}
.above {
  color: var(--danger);
}
.below {
  color: var(--blue);
}

@media (max-width: 767px) {
  .breakdown {
    padding: 16px;
  }
}
</style>
