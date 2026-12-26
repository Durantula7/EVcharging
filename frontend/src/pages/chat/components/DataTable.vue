<script setup lang="ts">
import { computed } from 'vue';
import { format, timeLabel, type ChartSpec, type ResultTable, type TableColumn } from '@/api/models';
import { isRatioUnit } from '../charting/compat';
import { applyViewTransform, type ChartViewConfig } from '../charting/transform';

const props = defineProps<{
  table: ResultTable;
  spec: ChartSpec;
  view?: ChartViewConfig;
}>();

const transformed = computed(() => applyViewTransform(props.table, props.spec, props.view));

function formatCell(val: unknown, col: TableColumn): string {
  if (val === null || val === undefined) return '—';
  if (col.key === 'slot' && typeof val === 'number' && Number.isFinite(val)) {
    return `${timeLabel(val)} (${val})`;
  }
  if (typeof val === 'number') {
    return format(val, col.unit || '', 2);
  }
  return String(val);
}

function headerUnit(col: TableColumn): string {
  if (!col.unit || isRatioUnit(col.unit)) return '';
  return col.unit;
}
</script>

<template>
  <div class="data-table-wrap">
    <table v-if="transformed.rows.length" class="data-table">
      <thead>
        <tr>
          <th v-for="col in transformed.columns" :key="col.key" :class="{ num: col.role === 'measure' }">
            {{ col.label }}<small v-if="headerUnit(col)"> ({{ headerUnit(col) }})</small>
          </th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="(row, rIdx) in transformed.rows" :key="rIdx">
          <td
            v-for="col in transformed.columns"
            :key="col.key"
            :class="{ num: col.role === 'measure' }"
          >
            {{ formatCell(row[col.key], col) }}
          </td>
        </tr>
      </tbody>
    </table>
    <p v-else class="empty-table">暂无可展示的数据行</p>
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
.data-table-wrap {
  width: 100%;
  overflow-x: auto;
  margin-top: 8px;
}
.data-table {
  width: 100%;
  font-size: 13px;
  border-collapse: collapse;
  white-space: nowrap;
}
.data-table th,
.data-table td {
  padding: 8px 10px;
  text-align: left;
  border-bottom: 1px solid #dfe6e2;
}
.data-table th {
  color: #536a67;
  font-weight: 600;
  background: #f8faf8;
}
.data-table th small {
  font-weight: 400;
  color: #6b7d7a;
}
.data-table th.num,
.data-table td.num {
  text-align: right;
  font-variant-numeric: tabular-nums;
}
.data-table tbody tr:hover {
  background: #f4f9f7;
}
.empty-table,
.table-note {
  margin-top: 8px;
  font-size: 12px;
  color: #607270;
}
</style>
