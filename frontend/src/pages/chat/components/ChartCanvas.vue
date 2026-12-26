<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue';
import { init, type ECharts } from 'echarts/core';
import { format, type ChartSpec, type ResultTable } from '@/api/models';
import { buildEChartsOption } from '../charting/echartsOption';
import { applyViewTransform, type ChartViewConfig } from '../charting/transform';

export type DatumClickPayload = {
  grid_id?: string;
  district?: string;
  street?: string;
};

const props = defineProps<{
  table: ResultTable;
  spec: ChartSpec;
  view?: ChartViewConfig;
  date?: string;
}>();

const emit = defineEmits<{
  (e: 'datum-click', payload: DatumClickPayload): void;
}>();

const plotRef = ref<HTMLDivElement>();
let instance: ECharts | undefined;
let observer: ResizeObserver | undefined;

const transformed = computed(() => applyViewTransform(props.table, props.spec, props.view));

const xLabel = computed(() => {
  if (!transformed.value.xField) return '类别';
  return props.table.columns.find((c) => c.key === transformed.value.xField)?.label ?? transformed.value.xField;
});

function formatSeriesCell(val: number | null | undefined, unit: string): string {
  if (val === null || val === undefined) return '—';
  return format(val, unit, 2);
}

function handleChartClick(params: unknown) {
  const p = params as { data?: { rawRow?: Record<string, unknown> }; dataIndex?: number };
  const rawRow =
    p?.data?.rawRow ??
    (typeof p?.dataIndex === 'number' ? transformed.value.rows[p.dataIndex] : undefined);
  if (!rawRow) return;

  const grid_id = typeof rawRow.grid_id === 'string' && rawRow.grid_id ? rawRow.grid_id : undefined;
  const street = typeof rawRow.street === 'string' && rawRow.street ? rawRow.street : undefined;
  let district = typeof rawRow.district === 'string' && rawRow.district ? rawRow.district : undefined;
  if (
    !district &&
    typeof rawRow.label === 'string' &&
    rawRow.label &&
    rawRow.label !== '其他' &&
    rawRow.label.endsWith('区')
  ) {
    district = rawRow.label;
  }

  if (grid_id || district || street) {
    emit('datum-click', { grid_id, district, street });
  }
}

function draw() {
  if (!plotRef.value || transformed.value.rows.length === 0) return;
  if (!instance) {
    instance = init(plotRef.value);
    instance.on('click', handleChartClick);
    if (typeof ResizeObserver !== 'undefined') {
      observer = new ResizeObserver(() => instance?.resize());
      observer.observe(plotRef.value);
    }
  }
  const option = buildEChartsOption({
    table: props.table,
    spec: props.spec,
    view: props.view,
    date: props.date,
  });
  instance.setOption(option, true);
}

onMounted(draw);

watch(
  [() => props.table, () => props.spec, () => props.view, () => props.date],
  draw,
  { deep: true, flush: 'post' },
);

onUnmounted(() => {
  observer?.disconnect();
  observer = undefined;
  if (instance) {
    instance.off('click', handleChartClick);
    instance.dispose();
    instance = undefined;
  }
});

defineExpose({
  getInstance: () => instance ?? null,
});
</script>

<template>
  <div class="chart-canvas-wrap">
    <div
      ref="plotRef"
      class="plot"
      role="img"
      :aria-label="spec.title || '统计图表'"
    />
    <table class="sr-table" :aria-label="spec.title || '图表数据摘要'">
      <thead>
        <tr>
          <th>{{ xLabel }}</th>
          <th v-for="s in transformed.series" :key="s.field">
            {{ s.name }}
          </th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="(row, rIdx) in transformed.rows" :key="rIdx">
          <td>{{ transformed.categories[rIdx] }}</td>
          <td v-for="s in transformed.series" :key="s.field">
            {{ formatSeriesCell(s.values[rIdx], s.unit) }}
          </td>
        </tr>
      </tbody>
    </table>
  </div>
</template>

<style scoped>
.chart-canvas-wrap {
  position: relative;
  width: 100%;
}
.plot {
  width: 100%;
  height: clamp(180px, 27vh, 330px);
  margin-top: 6px;
}
.sr-table {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}
@media (max-height: 780px) {
  .plot {
    height: clamp(140px, 22vh, 210px);
  }
}
@media (max-width: 780px) {
  .plot {
    height: 200px;
  }
}
</style>
