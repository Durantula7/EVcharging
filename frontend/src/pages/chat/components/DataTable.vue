<script setup lang="ts">
import { computed } from 'vue';
import { timeLabel, type ChartSpec, type ResultTable, type TableColumn } from '@/api/models';
import { formatMeasure } from '../charting/format';
import StateView from '@/components/ui/StateView.vue';
import { isRatioUnit } from '../charting/compat';
import { applyViewTransform, type ChartViewConfig } from '../charting/transform';

const props = withDefaults(
  defineProps<{
    table: ResultTable;
    spec: ChartSpec;
    view?: ChartViewConfig;
    maxHeight?: number;
  }>(),
  {
    maxHeight: 288,
  },
);

const transformed = computed(() => applyViewTransform(props.table, props.spec, props.view));

function formatCell(val: unknown, col: TableColumn): string {
  if (val === null || val === undefined) return '—';
  if (col.key === 'slot' && typeof val === 'number' && Number.isFinite(val)) {
    return val ? `${timeLabel(val)}（第 ${val} 段）` : '全天';
  }
  if (typeof val === 'number') {
    return formatMeasure(val, col.unit);
  }
  return String(val);
}

function cellTitle(val: unknown, col: TableColumn): string | undefined {
  if (col.key === 'slot' && typeof val === 'number' && Number.isFinite(val)) {
    return `${timeLabel(val)}（第 ${val} 时段）`;
  }
  return undefined;
}

function headerUnit(col: TableColumn): string {
  return isRatioUnit(col.unit) ? '%' : col.unit || '';
}
</script>

<template>
  <div class="data-table-shell">
    <div
      v-if="transformed.rows.length"
      class="data-table-wrap"
      :style="maxHeight > 0 ? { maxHeight: `${maxHeight}px` } : undefined"
    >
      <table class="data-table">
        <thead>
          <tr>
            <th
              v-for="col in transformed.columns"
              :key="col.key"
              :class="{ num: col.role === 'measure' }"
            >
              {{ col.label }}<small v-if="headerUnit(col)"> ({{ headerUnit(col) }})</small>
            </th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(row, rIdx) in transformed.rows" :key="rIdx">
            <td
              v-for="col in transformed.columns"
              :key="col.key"
              :class="{
                num: col.role === 'measure',
                time: col.key === 'slot' || col.role === 'time',
              }"
              :title="cellTitle(row[col.key], col)"
            >
              {{ formatCell(row[col.key], col) }}
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <StateView v-else state="empty" message="暂无可展示的数据行" compact />
    <p v-if="table.truncated || transformed.truncatedToOther" class="table-note">
      {{
        transformed.truncatedToOther
          ? '已按前 N 项汇总其余条目为“其他”'
          : `结果已截断，当前展示 ${transformed.rows.length} 条（共 ${table.row_count} 条）`
      }}
    </p>
  </div>
</template>

<style scoped>
.data-table-shell {
  width: 100%;
  min-width: 0;
}
.data-table-wrap {
  width: 100%;
  overflow: auto;
  border-radius: 10px;
  scrollbar-width: thin;
  scrollbar-color: rgba(25, 47, 50, 0.16) transparent;
}
.data-table {
  width: 100%;
  font-size: 13px;
  font-family: var(--font-sans, -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Microsoft YaHei", sans-serif);
  border-collapse: separate;
  border-spacing: 0;
  white-space: nowrap;
  color: var(--ink, #192F32);
}
.data-table th,
.data-table td {
  padding: 9px 12px;
  text-align: left;
  border-bottom: 1px solid var(--rule-soft, rgba(25, 47, 50, 0.06));
}
.data-table th {
  position: sticky;
  top: 0;
  z-index: 2;
  color: var(--ink-muted, #617575);
  font-size: 12px;
  font-weight: 600;
  background: var(--rail-bg, #F7F6F1);
  border-bottom: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
}
.data-table th:first-child {
  border-top-left-radius: 8px;
}
.data-table th:last-child {
  border-top-right-radius: 8px;
}
.data-table th small {
  font-weight: 400;
  color: var(--ink-muted, #617575);
}
.data-table th.num,
.data-table td.num {
  text-align: right;
  font-variant-numeric: tabular-nums;
}
.data-table td.num {
  font-weight: 500;
  color: var(--ink, #192F32);
}
.data-table td.time {
  font-variant-numeric: tabular-nums;
  color: var(--ink-sub, #3D5250);
}
.data-table tbody tr:last-child td {
  border-bottom: none;
}
.data-table tbody tr {
  transition: background-color 140ms ease;
}
.data-table tbody tr:hover td {
  background: var(--teal-soft, rgba(8, 124, 120, 0.08));
}
.empty-table,
.table-note {
  margin-top: 8px;
  font-size: 12px;
  color: var(--ink-muted, #617575);
}
</style>
