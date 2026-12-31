<script setup lang="ts">
import { OUTPUT_STATUS_LABELS } from '../resultStatus';
import { outputLabel } from '../evidence';
import { computed } from 'vue';
import {
  timeLabel,
  type ChartSpec,
  type ChatOutput,
  type ResultTable,
  type TableColumn,
} from '@/api/models';
import { humanizeClockText } from '../charting/clockFormat';
import { formatMeasure } from '../charting/format';
import { isRatioUnit, resolvePrimaryMeasure } from '../charting/compat';
import { normalizeSpec, rankPartition } from '../charting/spec';

const props = withDefaults(
  defineProps<{
    outputs?: ChatOutput[];
    selectedOutputId?: string;
    table?: ResultTable | null;
    spec?: ChartSpec | null;
    maxRows?: number;
    disabled?: boolean;
  }>(),
  {
    outputs: () => [],
    selectedOutputId: '',
    table: null,
    spec: null,
    maxRows: 5,
    disabled: false,
  },
);

const emit = defineEmits<{
  (e: 'selectOutput', outputId: string): void;
}>();


const hasMultiOutputs = computed(() => props.outputs.length > 1);

const activeOutput = computed<ChatOutput | null>(() => {
  if (!props.outputs.length) return null;
  if (props.selectedOutputId) {
    const matched = props.outputs.find((o) => o.result_id === props.selectedOutputId);
    if (matched) return matched;
  }
  return props.outputs[0] ?? null;
});

const activeOutputId = computed(() => activeOutput.value?.result_id ?? '');

const resolved = computed<{ table: ResultTable; spec: ChartSpec | null }>(() => {
  if (hasMultiOutputs.value && activeOutput.value) {
    const normalized = normalizeSpec(activeOutput.value);
    return { table: normalized.table, spec: normalized.spec };
  }
  if (props.table) {
    return { table: props.table, spec: props.spec ?? null };
  }
  if (activeOutput.value) {
    const normalized = normalizeSpec(activeOutput.value);
    return { table: normalized.table, spec: normalized.spec };
  }
  return {
    table: { columns: [], rows: [], row_count: 0, truncated: false },
    spec: props.spec ?? null,
  };
});

const effectiveTable = computed(() => resolved.value.table);
const effectiveSpec = computed(() => resolved.value.spec);

const totalRows = computed(() =>
  Math.max(effectiveTable.value.row_count || 0, effectiveTable.value.rows.length),
);

const primaryMeasure = computed(() => resolvePrimaryMeasure(effectiveTable.value, effectiveSpec.value));

const isSingleValue = computed(
  () =>
    totalRows.value === 1 &&
    effectiveTable.value.rows.length === 1 &&
    Boolean(primaryMeasure.value),
);

const partition = computed(() => rankPartition(activeOutput.value));
const visibleRows = computed(() =>
  partition.value ? effectiveTable.value.rows : effectiveTable.value.rows.slice(0, props.maxRows),
);

// Slot numbers already render as clocks. Preserve the original data for charting and export.
const visibleColumns = computed(() => {
  const { columns } = effectiveTable.value;
  if (columns.some(c => c.key === 'slot') && visibleRows.value.every(row =>
    typeof row.slot === 'number' && row.time_label === timeLabel(row.slot),
  )) {
    return columns.filter(c => c.key !== 'time_label');
  }
  return columns;
});

const hasMoreRows = computed(() => totalRows.value > visibleRows.value.length);

const statusNote = computed(() => {
  const out = activeOutput.value;
  if (!out || out.status === 'ok' || effectiveTable.value.rows.length > 0) return '';
  const cleaned = humanizeClockText(out.answer || '').trim();
  return cleaned || `${out.title}${OUTPUT_STATUS_LABELS[out.status] ?? '暂不可用'}`;
});

const hasContent = computed(
  () => hasMultiOutputs.value || effectiveTable.value.rows.length > 0 || Boolean(statusNote.value),
);

function formatMeasureValue(val: unknown, unit = ''): { valueText: string; unitText: string } {
  if (val === null || val === undefined || val === '') {
    return { valueText: '—', unitText: '' };
  }
  const u = unit.trim();
  return {
    valueText: typeof val === 'number' ? formatMeasure(val, u) : String(val),
    unitText: isRatioUnit(u) ? '' : u,
  };
}

function formatCell(val: unknown, col: TableColumn): string {
  if (val === null || val === undefined || val === '') return '—';
  if (col.key === 'slot' && typeof val === 'number' && Number.isFinite(val)) {
    return val ? `${timeLabel(val)}（第 ${val} 段）` : '全天';
  }
  if (typeof val === 'number' && Number.isFinite(val)) {
    if (col.role === 'measure') {
      return formatMeasureValue(val, col.unit || '').valueText;
    }
    return String(val);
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
  const u = col.unit?.trim() || '';
  return isRatioUnit(u) ? '%' : u;
}

const singleKpi = computed(() => {
  if (!isSingleValue.value) return null;
  const row = effectiveTable.value.rows[0];
  const measure = primaryMeasure.value;
  if (!row || !measure) return null;

  const unit = measure.unit || effectiveSpec.value?.unit || '';
  const { valueText, unitText } = formatMeasureValue(row[measure.key], unit);

  const dimCols = effectiveTable.value.columns.filter((c) => c.role !== 'measure');
  const contextParts: string[] = [];
  for (const col of dimCols) {
    const v = row[col.key];
    if (v === null || v === undefined || v === '') continue;
    if (col.key === 'slot' && typeof v === 'number' && Number.isFinite(v)) {
      contextParts.push(timeLabel(v));
    } else {
      contextParts.push(String(v));
    }
  }
  const contextText = contextParts.join(' · ');
  const label = contextText || measure.label;
  const subLabel = contextText && contextText !== measure.label ? measure.label : '';

  return { label, subLabel, valueText, unitText };
});

function onPickOutput(outputId: string) {
  if (props.disabled) return;
  emit('selectOutput', outputId);
}
</script>

<template>
  <div v-if="hasContent" class="inline-compact-block" data-testid="inline-compact-block">
    <!-- Multi-output compact switcher tabs -->
    <div
      v-if="hasMultiOutputs"
      class="inline-output-tabs"
      role="tablist"
      aria-label="分项结果预览"
      data-testid="inline-output-tabs"
    >
      <button
        v-for="item in outputs"
        :key="item.result_id"
        type="button"
        role="tab"
        class="inline-output-tab"
        :class="{ active: activeOutputId === item.result_id, warn: item.status !== 'ok' }"
        :aria-selected="activeOutputId === item.result_id"
        :disabled="disabled"
        :data-output-id="item.result_id"
        @click.stop="onPickOutput(item.result_id)"
        @keydown.stop
      >
        <span>{{ outputLabel(item, outputs) }}</span>
        <small v-if="item.status !== 'ok'" class="tab-status">
          {{ OUTPUT_STATUS_LABELS[item.status] || '未完成' }}
        </small>
      </button>
    </div>

    <!-- The primary value and its context share the same verified row. -->
    <div
      v-if="singleKpi"
      class="inline-kpi-strip"
      data-testid="inline-kpi-strip"
    >
      <div class="kpi-meta">
        <span class="kpi-label">{{ singleKpi.label }}</span>
        <span v-if="singleKpi.subLabel" class="kpi-sub">{{ singleKpi.subLabel }}</span>
      </div>
      <div class="kpi-val">
        <strong>{{ singleKpi.valueText }}</strong>
        <small v-if="singleKpi.unitText">{{ singleKpi.unitText }}</small>
      </div>
    </div>

    <!-- Keep each ranked group intact in the scrollable preview. -->
    <div
      v-if="visibleRows.length && (!singleKpi || visibleColumns.length > 1)"
      class="inline-table-box"
      data-testid="inline-compact-table"
    >
      <div class="inline-table-scroll" :class="{ grouped: partition }">
        <table class="inline-table">
          <thead>
            <tr>
              <th
                v-for="col in visibleColumns"
                :key="col.key"
                :class="{ num: col.role === 'measure' }"
              >
                {{ col.label }}<small v-if="headerUnit(col)"> ({{ headerUnit(col) }})</small>
              </th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="(row, rIdx) in visibleRows" :key="rIdx"
              :class="{ 'group-start': partition && rIdx && visibleRows[rIdx - 1][partition] !== row[partition] }"
            >
              <td
                v-for="col in visibleColumns"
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

      <div
        v-if="hasMoreRows"
        class="inline-table-footer"
        data-testid="inline-table-more"
      >
        <span>共 {{ totalRows }} 行 · 查看完整图表与明细</span>
      </div>
    </div>

    <!-- Status callout for unavailable / empty multi-output tab -->
    <p
      v-else-if="statusNote"
      class="inline-status-note"
      data-testid="inline-status-note"
    >
      {{ statusNote }}
    </p>
  </div>
</template>

<style scoped>
.inline-compact-block {
  display: grid;
  gap: 7px;
  min-width: 0;
  font-variant-numeric: tabular-nums;
}

/* Multi-output inline switcher tabs */
.inline-output-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}

.inline-output-tab {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3.5px 9px;
  min-height: 25px;
  border-radius: var(--radius-pill, 999px);
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.1));
  background: var(--surface-subtle, #edf4f4);
  color: var(--ink-sub, #385961);
  font-size: 11.5px;
  font-weight: 500;
  cursor: pointer;
  transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease;
}

.inline-output-tab:hover:not(:disabled):not(.active) {
  border-color: rgba(8, 124, 120, 0.3);
  color: var(--teal, #007873);
}

.inline-output-tab.active {
  border-color: var(--teal, #007873);
  background: var(--teal, #007873);
  color: #ffffff;
  font-weight: 600;
}

.inline-output-tab .tab-status {
  font-size: 10.5px;
  font-weight: 500;
  opacity: 0.88;
}

.inline-output-tab.warn:not(.active) .tab-status {
  color: var(--amber, #b26a1e);
}

.inline-output-tab:focus-visible {
  outline: 2px solid var(--teal, #007873);
  outline-offset: 1px;
}

/* Single-value KPI strip */
.inline-kpi-strip {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 10px;
  padding: 8px 11px;
  border-radius: 10px;
  border: 1px solid rgba(8, 124, 120, 0.16);
  background: linear-gradient(180deg, rgba(8, 124, 120, 0.055), rgba(8, 124, 120, 0.025));
}

.kpi-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 5px;
  min-width: 0;
}

.kpi-label {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--ink, #173d46);
  overflow-wrap: anywhere;
}

.kpi-sub {
  font-size: 11.5px;
  color: var(--ink-muted, #586e75);
}

.kpi-val {
  display: inline-flex;
  align-items: baseline;
  gap: 3px;
  flex-shrink: 0;
  white-space: nowrap;
}

.kpi-val strong {
  font-size: 16px;
  font-weight: 700;
  letter-spacing: -0.02em;
  color: var(--teal, #007873);
}

.kpi-val small {
  font-size: 11px;
  font-weight: 500;
  color: var(--ink-muted, #586e75);
}

/* Compact Top-5 table */
.inline-table-box {
  min-width: 0;
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  border-radius: 10px;
  background: var(--card-bg, #ffffff);
  overflow: hidden;
}

.inline-table-scroll {
  width: 100%;
  overflow-x: auto;
  scrollbar-width: thin;
  scrollbar-color: rgba(25, 47, 50, 0.16) transparent;
}
.inline-table-scroll.grouped { max-height: 212px; }
.grouped .inline-table th { position: sticky; top: 0; }
.inline-table tr.group-start td { border-top: 1px solid var(--rule, #d8e1df); }

.inline-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
  line-height: 1.4;
  white-space: nowrap;
  color: var(--ink, #173d46);
}

.inline-table th,
.inline-table td {
  padding: 5.5px 9px;
  text-align: left;
  border-bottom: 1px solid var(--rule-soft, rgba(25, 47, 50, 0.06));
}

.inline-table thead th {
  background: var(--surface-subtle, #edf4f4);
  color: var(--ink-muted, #586e75);
  font-size: 11px;
  font-weight: 600;
  border-bottom: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
}

.inline-table thead th small {
  font-weight: 400;
  color: var(--ink-muted, #586e75);
}

.inline-table th.num,
.inline-table td.num {
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.inline-table td.num {
  font-weight: 600;
  color: var(--ink, #173d46);
}

.inline-table td.time {
  color: var(--ink-sub, #385961);
  font-variant-numeric: tabular-nums;
}

.inline-table tbody tr:last-child td {
  border-bottom: none;
}

.inline-table tbody tr:hover td {
  background: rgba(8, 124, 120, 0.045);
}

.inline-table-footer {
  padding: 5px 9px;
  border-top: 1px solid var(--rule-soft, rgba(25, 47, 50, 0.06));
  background: rgba(237, 244, 244, 0.55);
  font-size: 11px;
  color: var(--ink-muted, #586e75);
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.inline-status-note {
  margin: 0;
  padding: 7px 10px;
  border-radius: 9px;
  border: 1px solid rgba(178, 106, 30, 0.22);
  background: #fff9ef;
  font-size: 12px;
  line-height: 1.5;
  color: var(--amber, #b26a1e);
}
</style>
