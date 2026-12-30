<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue';
import { format, type ChartSpec, type ResultTable } from '@/api/models';
import { useEChart } from '@/composables/useEChart';
import { buildEChartsOption } from '../charting/echartsOption';
import { applyViewTransform, type ChartViewConfig } from '../charting/transform';

export type DatumClickPayload = {
  grid_id?: string;
  district?: string;
  street?: string;
  slot?: number;
  date?: string;
};

const props = withDefaults(
  defineProps<{
    table: ResultTable;
    spec: ChartSpec;
    view?: ChartViewConfig;
    date?: string;
    studio?: boolean;
  }>(),
  {
    studio: false,
  },
);

const emit = defineEmits<{
  (e: 'datum-click', payload: DatumClickPayload): void;
}>();

const plotRef = ref<HTMLDivElement>();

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
  const p = params as { data?: { rawRow?: Record<string, unknown> }; dataIndex?: number; seriesName?: string };
  const rawRow =
    p?.data?.rawRow ??
    (typeof p?.dataIndex === 'number' ? transformed.value.rows[p.dataIndex] : undefined);
  if (!rawRow) return;

  const grid_id = typeof rawRow.grid_id === 'string' && rawRow.grid_id ? rawRow.grid_id : undefined;
  const street = typeof rawRow.street === 'string' && rawRow.street ? rawRow.street : undefined;
  let district = typeof rawRow.district === 'string' && rawRow.district ? rawRow.district : undefined;
  const slot =
    typeof rawRow.slot === 'number' && Number.isFinite(rawRow.slot) && rawRow.slot >= 0 && rawRow.slot <= 96
      ? rawRow.slot
      : undefined;
  if (
    !district &&
    typeof rawRow.label === 'string' &&
    rawRow.label &&
    rawRow.label !== '其他' &&
    rawRow.label.endsWith('区')
  ) {
    district = rawRow.label;
  }

  const day = transformed.value.colorField === 'date' ? p.seriesName : rawRow.date;
  const date = typeof day === 'string' && /^\d{4}-\d\d-\d\d$/.test(day) ? day : undefined;
  if (grid_id || district || street || slot !== undefined || date) {
    const payload: DatumClickPayload = { grid_id, district, street, date };
    if (slot !== undefined) payload.slot = slot;
    emit('datum-click', payload);
  }
}

const { chart, setOption, getInstance, resize } = useEChart(plotRef, (instance) => {
  instance.on('click', handleChartClick);
});

function draw() {
  if (!chart.value || transformed.value.rows.length === 0) return;
  const option = buildEChartsOption({
    table: props.table,
    spec: props.spec,
    view: props.view,
    date: props.date,
  });
  setOption(option, true);
}

watch(
  [() => props.table, () => props.spec, () => props.view, () => props.date, chart],
  draw,
  { immediate: true, flush: 'post' },
);

watch(
  () => props.studio,
  () => {
    resize();
  },
  { flush: 'post' },
);

onUnmounted(() => {
  chart.value?.off('click', handleChartClick);
});

defineExpose({
  getInstance,
});
</script>

<template>
  <div class="chart-canvas-wrap" :class="{ studio }">
    <div
      ref="plotRef"
      class="plot"
      :class="{ 'plot-studio': studio }"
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
  min-width: 0;
  overflow: hidden;
}
.plot {
  width: 100%;
  height: clamp(180px, 27vh, 320px);
  margin-top: 6px;
}
.plot.plot-studio {
  height: clamp(248px, 34vh, 356px);
  margin-top: 0;
}
.sr-table {
  position: absolute;
  top: 0;
  left: 0;
  display: block;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  clip-path: inset(50%);
  white-space: nowrap;
  border: 0;
}
@media (max-height: 780px) {
  .plot:not(.plot-studio) {
    height: clamp(140px, 22vh, 210px);
  }
  .plot.plot-studio {
    height: clamp(220px, 31vh, 300px);
  }
}
@media (max-width: 780px) {
  .plot:not(.plot-studio) {
    height: 200px;
  }
  .plot.plot-studio {
    height: clamp(230px, 35vh, 300px);
  }
}
</style>
