<script setup lang="ts">
import { computed } from 'vue';
import { timeLabel, type ChartSpec, type ResultTable } from '@/api/models';
import { formatMeasure } from '../charting/format';
import { isRatioUnit } from '../charting/compat';
import type { ChartViewConfig } from '../charting/transform';

const props = defineProps<{
  table: ResultTable;
  spec: ChartSpec;
  view?: ChartViewConfig;
}>();

const firstRow = computed(() => props.table.rows[0]);

const measureCols = computed(() => props.table.columns.filter((c) => c.role === 'measure'));

const primaryMeasure = computed(() => {
  const targetKey = props.view?.encoding?.y ?? props.spec.encoding?.y;
  if (targetKey) {
    const matched = measureCols.value.find((c) => c.key === targetKey);
    if (matched) return matched;
  }
  return measureCols.value[0];
});

const effectiveUnit = computed(() => primaryMeasure.value?.unit || props.spec.unit || '');

const rawValue = computed(() => {
  const row = firstRow.value;
  if (!row) return undefined;
  if (primaryMeasure.value && primaryMeasure.value.key in row) {
    return row[primaryMeasure.value.key];
  }
  if ('value' in row) return row.value;
  return undefined;
});

function formatCell(val: unknown, unit = ''): string {
  if (val === null || val === undefined) return '—';
  if (typeof val === 'number') return formatMeasure(val, unit);
  return String(val);
}

const formattedValue = computed(() => formatCell(rawValue.value, effectiveUnit.value));

const displayUnit = computed(() => {
  const u = effectiveUnit.value;
  if (!u || isRatioUnit(u)) return '';
  return u;
});

const contextLabel = computed(() => {
  const row = firstRow.value;
  if (!row) return '';
  const dimCols = props.table.columns.filter((c) => c.role !== 'measure');
  const parts: string[] = [];
  for (const col of dimCols) {
    const v = row[col.key];
    if (v === null || v === undefined || v === '') continue;
    if (col.key === 'slot' && typeof v === 'number') {
      parts.push(timeLabel(v));
    } else {
      parts.push(String(v));
    }
  }
  return parts.join(' · ');
});

const secondaryMeasures = computed(() => {
  const row = firstRow.value;
  if (!row || measureCols.value.length <= 1) return [];
  return measureCols.value
    .filter((c) => c.key !== primaryMeasure.value?.key)
    .map((c) => ({
      key: c.key,
      label: c.label,
      value: formatCell(row[c.key], c.unit || ''),
      unit: c.unit && !isRatioUnit(c.unit) ? c.unit : '',
    }));
});
</script>

<template>
  <div class="kpi-card">
    <div v-if="firstRow" class="single">
      {{ formattedValue }} <small v-if="displayUnit">{{ displayUnit }}</small>
    </div>
    <div v-else class="single">—</div>
    <div v-if="contextLabel" class="kpi-context">{{ contextLabel }}</div>
    <dl v-if="secondaryMeasures.length" class="kpi-extras">
      <div v-for="item in secondaryMeasures" :key="item.key">
        <dt>{{ item.label }}</dt>
        <dd>
          {{ item.value }} <small v-if="item.unit">{{ item.unit }}</small>
        </dd>
      </div>
    </dl>
  </div>
</template>

<style scoped>
.kpi-card {
  padding: 6px 0 4px;
  font-family: var(--font-sans, -apple-system, BlinkMacSystemFont, 'SF Pro Text', 'PingFang SC', 'Microsoft YaHei', sans-serif);
  font-variant-numeric: tabular-nums;
}
.single {
  font-size: clamp(25px, 2.4vw, 36px);
  font-weight: 600;
  line-height: 1.3;
  letter-spacing: -0.02em;
  color: var(--teal, #087c78);
  padding: 6px 0 4px;
  overflow-wrap: anywhere;
}
.single small {
  color: var(--ink-muted, #617370);
  font-size: 14px;
  font-weight: 400;
}
.kpi-context {
  font-size: 12px;
  color: var(--ink-muted, #607270);
}
.kpi-extras {
  display: flex;
  flex-wrap: wrap;
  gap: 16px;
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px dashed var(--line, #d9e0db);
}
.kpi-extras dt {
  font-size: 12px;
  color: var(--ink-muted, #607270);
}
.kpi-extras dd {
  font-size: 15px;
  font-weight: 600;
  color: var(--ink, #192f32);
}
.kpi-extras dd small {
  font-size: 11px;
  font-weight: 400;
  color: var(--ink-muted, #607270);
}
</style>
