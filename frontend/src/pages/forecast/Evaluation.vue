<script setup lang="ts">
import { computed, ref, useId } from 'vue';
import { format } from '@/api/models';
import type { Summary } from './forecast';
const props = defineProps<{ summary?: Summary | null; blind: boolean }>();
const dialog = ref<HTMLDialogElement>();
const headingId = useId();
let previousFocus: HTMLElement | null = null;
const metrics = computed(() => props.summary?.metrics);
const maxWape = computed(() => Math.max(0.01, ...(metrics.value?.benchmarks?.map((b) => b.wape ?? 0) || [])));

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
  },
});
</script>
<template>
  <dialog
    ref="dialog"
    class="eval-dialog"
    aria-label="回测误差分析"
    :aria-labelledby="headingId"
    @click="onBackdropClick"
    @close="onClose"
  >
    <div class="row eval-head">
      <h2 :id="headingId">
        实验集误差分析 <small>{{ blind ? '整日盲测' : '提前 15 分钟' }} · 2026-09-07</small>
      </h2>
      <button type="button" class="close-btn" @click="close">关闭</button>
    </div>
    <p>
      共预测 {{ format(metrics?.candidate_count) }} 个网格时段。其中
      {{ format(metrics?.missing_or_dirty_count) }} 个缺测或有质量标记，另有
      {{ format(metrics?.inflated_count) }} 个桩型功率异常，均只预测、不计分。
    </p>
    <h3>分时段评估 <small>仅统计有实测的网格，所有误差指标越低越好</small></h3>
    <div class="table-scroll">
      <table>
        <thead>
          <tr>
            <th>范围</th>
            <th>有效网格时段</th>
            <th>网格 WAPE</th>
            <th>全市 WAPE</th>
            <th>MAE · kW</th>
            <th>RMSE · kW</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in metrics?.periods" :key="row.label">
            <th>{{ row.label }}</th>
            <td>{{ format(row.valid_count) }}</td>
            <td>{{ format(row.wape, 'ratio') }}</td>
            <td>{{ format(row.city_wape, 'ratio') }}</td>
            <td>{{ format(row.mae_kw, '', 2) }}</td>
            <td>{{ format(row.rmse_kw, '', 2) }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <h3>
      同样本模型对比
      <small
        >网格 WAPE · 各方法共同有效的 {{ format(metrics?.benchmarks?.[0]?.valid_count) }} 个网格时段</small
      >
    </h3>
    <div v-for="row in metrics?.benchmarks" class="bar" :key="row.label">
      <span>{{ row.label }}</span>
      <div><i :style="{ width: (100 * (row.wape ?? 0)) / maxWape + '%' }"></i></div>
      <b>{{ format(row.wape, 'ratio') }}</b>
    </div>
    <div class="eval-foot">
      网格 WAPE 逐格计算绝对误差后相加。全市 WAPE
      先汇总每个时段可配对网格的负荷，再计算绝对误差，网格间的高估和低估可能抵消。
      <br />前一天同段也可能缺测，因此模型对比的样本数少于全日评估。所有结果均来自本次回测。
    </div>
  </dialog>
</template>
<style scoped>
.eval-dialog {
  width: min(1040px, 94vw);
  max-width: 94vw;
  max-height: 90dvh;
  overflow: auto;
  background: var(--bg-card);
  color: var(--ink);
  padding: 24px 28px;
  border-radius: var(--radius-lg, 14px);
  border: 1px solid var(--line);
  box-shadow: var(--shadow-popover);
  font-size: var(--text-base, 14px);
}
.eval-dialog::backdrop {
  background: rgba(22, 45, 47, 0.34);
  backdrop-filter: blur(2px);
}
.eval-head {
  flex-wrap: wrap;
  gap: 10px;
}
.eval-head h2 {
  font-size: var(--text-lg, 18px);
}
h3 {
  font-size: var(--text-md, 16px);
  margin: 20px 0 10px;
}
small {
  font-weight: 400;
  margin-left: 10px;
  font-size: var(--text-sm, 13px);
}
p,
.eval-foot {
  line-height: 1.7;
  margin-top: 12px;
  color: var(--ink-sub);
}
.eval-foot {
  border-top: 1px solid var(--line);
  padding-top: 12px;
  font-size: var(--text-sm, 13px);
  color: var(--dim);
}
.table-scroll {
  overflow-x: auto;
  max-width: 100%;
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-sm, 6px);
}
table {
  width: 100%;
  min-width: 560px;
  border-collapse: collapse;
  text-align: right;
  font-variant-numeric: tabular-nums;
}
th,
td {
  padding: 10px 10px;
  border-bottom: 1px solid var(--border-hairline);
  font-weight: 400;
}
th:first-child {
  text-align: left;
}
thead {
  background: var(--bg-rail);
  color: var(--ink-sub);
}
thead th {
  font-weight: 600;
}
tbody tr:first-child {
  color: var(--accent);
}
.bar {
  display: grid;
  grid-template-columns: 140px minmax(0, 1fr) 82px;
  align-items: center;
  gap: 14px;
  padding: 6px 0;
}
.bar div {
  height: 12px;
  border-radius: 3px;
  background: var(--bg-subtle);
}
.bar i {
  display: block;
  height: 100%;
  background: #89a1b6;
  border-radius: 3px;
}
.bar:first-of-type i {
  background: var(--accent);
}
.bar b {
  text-align: right;
  font-variant-numeric: tabular-nums;
}
.close-btn {
  background: var(--accent-soft);
  color: var(--accent);
  font-weight: 600;
}

@media (max-width: 767px) {
  .eval-dialog {
    padding: 18px;
  }
  .bar {
    grid-template-columns: 105px minmax(0, 1fr) 68px;
    gap: 10px;
  }
}
</style>
