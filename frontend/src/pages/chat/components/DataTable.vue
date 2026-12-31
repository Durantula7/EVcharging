<script setup lang="ts">
import { computed } from 'vue';
import { timeLabel, type ChartSpec, type MapSpec, type ResultTable, type ResultViewData, type TableColumn } from '@/api/models';
import Icon from '@/components/layout/Icon.vue';
import type { DatumClickPayload } from './ChartCanvas.vue';
import { rankPartition } from '../charting/spec';
import { formatMeasure } from '../charting/format';
import StateView from '@/components/ui/StateView.vue';
import { isRatioUnit } from '../charting/compat';
import { applyViewTransform, type ChartViewConfig } from '../charting/transform';

const props = withDefaults(
  defineProps<{
    table: ResultTable;
    spec: ChartSpec;
    result?: ResultViewData | null;
    pending?: boolean;
    selection?: MapSpec | null;
    view?: ChartViewConfig;
    maxHeight?: number;
  }>(),
  {
    maxHeight: 288,
  },
);

const emit = defineEmits<{ (e: 'locate', point: DatumClickPayload): void }>();
const partition = computed(() => rankPartition(props.result));
// The server has already ranked each group. A global sort, pivot or Top N would change its meaning.
const transformed = computed(() => partition.value
  ? { ...props.table, truncatedToOther: false }
  : applyViewTransform(props.table, props.spec, props.view));

const locations = computed(() => {
  const output = props.result;
  const map = output?.map_spec;
  if (!partition.value || props.pending || output?.status !== 'ok' || !map?.date ||
      output.link?.page !== 'history' || (map.page && map.page !== 'history') ||
      map.slot || output.link.slot || map.mode === 'district' || !map.metric || output.link.metric !== map.metric) return [];

  return props.table.rows.map(row => {
    const date = partition.value === 'date' ? row.date : output.window?.date;
    if (typeof date !== 'string' || !/^\d{4}-\d\d-\d\d$/.test(date) ||
        (map.date_range && (date < map.date_range[0] || date > map.date_range[1])) ||
        (partition.value === 'district' && date !== map.date)) return null;
    const district = typeof row.district === 'string' ? row.district.trim() : '';
    if (partition.value === 'district' && !district) return null;
    if (typeof row.grid_id === 'string' && /^\d+_\d+$/.test(row.grid_id)) {
      return { key: 'grid_id', point: { date, district, grid_id: row.grid_id } };
    }
    if (typeof row.street === 'string' && row.street.trim()) {
      return { key: 'street', point: { date, district, street: row.street.trim() } };
    }
    return null;
  });
});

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
          <tr
            v-for="(row, rIdx) in transformed.rows" :key="rIdx"
            :class="{ 'group-start': partition && rIdx && transformed.rows[rIdx - 1][partition] !== row[partition] }"
          >
            <td
              v-for="col in transformed.columns"
              :key="col.key"
              :class="{
                num: col.role === 'measure',
                time: col.key === 'slot' || col.role === 'time',
              }"
              :title="cellTitle(row[col.key], col)"
            >
              <button
                v-if="locations[rIdx]?.key === col.key"
                type="button" class="locate-row"
                :aria-label="`在地图上定位 ${locations[rIdx]!.point.date} ${row[col.key]}`"
                :aria-current="selection?.date === locations[rIdx]!.point.date &&
                  (selection.grid_id || selection.street) === row[col.key] ? 'location' : undefined"
                title="在地图上定位此行"
                @click="emit('locate', locations[rIdx]!.point)"
              >
                <Icon name="pin" :size="13" />{{ formatCell(row[col.key], col) }}
              </button>
              <template v-else>{{ formatCell(row[col.key], col) }}</template>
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
.data-table tr.group-start td { border-top: 1px solid var(--rule, #d8e1df); }
.locate-row {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border: 0;
  padding: 0;
  color: var(--teal, #087c78);
  background: transparent;
  font: inherit;
  cursor: pointer;
}
.locate-row:hover { text-decoration: underline; }
.locate-row[aria-current] { font-weight: 700; text-decoration: underline; }
.empty-table,
.table-note {
  margin-top: 8px;
  font-size: 12px;
  color: var(--ink-muted, #617575);
}
</style>
