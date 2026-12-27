<script setup lang="ts">
import { computed, ref } from 'vue';
import { format } from '@/api/models';
import type { Summary } from './forecast';
const props = defineProps<{ summary?: Summary; blind: boolean }>();
const dialog = ref<HTMLDialogElement>();
const metrics = computed(() => props.summary?.metrics);
const maxWape = computed(() => Math.max(0.01, ...(metrics.value?.benchmarks?.map((b) => b.wape ?? 0) || [])));
defineExpose({
  open() {
    dialog.value?.showModal();
  },
});
</script>
<template>
  <dialog ref="dialog" aria-label="回测误差分析">
    <header class="row">
      <h2>
        实验集误差分析 <small>{{ blind ? '整日盲测' : '提前 15 分钟' }} · 2026-09-07</small>
      </h2>
      <button @click="dialog?.close()">关闭</button>
    </header>
    <p>
      共预测 {{ format(metrics?.candidate_count) }} 个网格时段。其中
      {{ format(metrics?.missing_or_dirty_count) }} 个缺测或有质量标记，另有
      {{ format(metrics?.inflated_count) }} 个桩型功率异常，均只预测、不计分。
    </p>
    <h3>分时段评估 <small>仅统计有实测的网格，所有误差指标越低越好</small></h3>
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
    <footer>
      网格 WAPE 逐格计算绝对误差后相加。全市 WAPE
      先汇总每个时段可配对网格的负荷，再计算绝对误差，网格间的高估和低估可能抵消。
      <br />前一天同段也可能缺测，因此模型对比的样本数少于全日评估。所有结果均来自本次回测。
    </footer>
  </dialog>
</template>
<style scoped>
dialog {
  width: min(1110px, 95vw);
  max-height: 92vh;
  overflow: auto;
  background: var(--panel);
  color: inherit;
  padding: 26px 34px;
  border-radius: 14px;
  border: 1px solid var(--line);
  font-size: 17px;
}
dialog::backdrop {
  background: #12373766;
}
h3 {
  font-size: 19px;
  margin: 24px 0 12px;
}
small {
  font-weight: 400;
  margin-left: 12px;
}
p,
footer {
  line-height: 1.75;
  margin-top: 15px;
  color: #4b6462;
}
footer {
  border-top: 1px solid var(--line);
  padding-top: 12px;
  font-size: 16px;
}
table {
  width: 100%;
  border-collapse: collapse;
  text-align: right;
}
th,
td {
  padding: 11px 6px;
  border-bottom: 1px solid var(--line);
  font-weight: 400;
}
th:first-child {
  text-align: left;
}
thead {
  background: #eaf2ed;
}
tbody tr:first-child {
  color: var(--accent);
}
.bar {
  display: grid;
  grid-template-columns: 145px minmax(0, 1fr) 96px;
  align-items: center;
  gap: 16px;
  padding: 7px 0;
}
.bar div {
  height: 12px;
  border-radius: 3px;
  background: #edf1ed;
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
}
header button {
  background: #edf3ef;
  color: var(--accent);
}
</style>
