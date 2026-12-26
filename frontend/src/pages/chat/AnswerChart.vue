<script setup lang="ts">
import { computed, ref, onMounted, watch, onUnmounted } from 'vue';
import { init, use, type ECharts } from 'echarts/core';
import { GridComponent, TooltipComponent } from 'echarts/components';
import { LineChart } from 'echarts/charts';
import { CanvasRenderer } from 'echarts/renderers';
import { format, timeLabel, type Answer } from '@/api/models';
use([LineChart, GridComponent, TooltipComponent, CanvasRenderer]);
const props = defineProps<{ result: Answer }>();
const chart = computed(() => props.result.chart);
const rows = computed(() => chart.value?.rows || []);
const max = computed(() => Math.max(...rows.value.map((r) => Number(r.value) || 0), 0) || 1);
const val = (v: unknown, unit?: string) => (typeof v === 'number' ? format(v, unit, 2) : (v ?? '—'));
const plot = ref<HTMLDivElement>();
let instance: ECharts | undefined, observer: ResizeObserver | undefined;
function draw() {
  if (!plot.value || !chart.value?.points?.length) return;
  if (!instance) {
    instance = init(plot.value);
    if (typeof ResizeObserver !== 'undefined') {
      observer = new ResizeObserver(() => instance?.resize());
      observer.observe(plot.value);
    }
  }
  const points = chart.value.points;
  instance.setOption({
    animation: false,
    grid: { left: 8, right: 25, bottom: 10, top: 12, containLabel: true },
    tooltip: {
      trigger: 'axis',
      renderMode: 'richText',
      backgroundColor: '#193534',
      textStyle: { color: '#fff' },
    },
    xAxis: {
      type: 'category',
      boundaryGap: false,
      axisLine: { lineStyle: { color: '#c7d6d3' } },
      axisTick: { show: false },
      axisLabel: { color: '#647774', hideOverlap: true, fontSize: 11 },
      data: points.map((p) => p.time_label || timeLabel(p.slot)),
    },
    yAxis: {
      type: 'value',
      min: 0,
      splitNumber: 4,
      axisLabel: { color: '#647774', fontSize: 11, formatter: (v: number) => val(v, chart.value?.unit) },
      splitLine: { lineStyle: { color: '#dfe7e4', type: 'dashed' } },
    },
    series: [
      {
        name: chart.value.unit,
        type: 'line',
        color: '#087c78',
        lineStyle: { width: 2 },
        showSymbol: false,
        data: points.map((p) => p.value),
        areaStyle: {
          color: {
            type: 'linear',
            x: 0,
            y: 0,
            x2: 0,
            y2: 1,
            colorStops: [
              { offset: 0, color: '#31aa9438' },
              { offset: 1, color: '#31aa9400' },
            ],
          },
        },
      },
    ],
  });
}
onMounted(draw);
watch(chart, draw, { flush: 'post' });
onUnmounted(() => {
  observer?.disconnect();
  instance?.dispose();
});
</script>
<template>
  <div v-if="chart && result.chart_type !== 'none'" class="result-chart">
    <p>
      {{ chart.title
      }}<span v-if="result.chart_type !== 'single' && chart.unit">
        · {{ chart.unit === 'ratio' ? '%' : chart.unit }}</span
      >
    </p>
    <div v-if="result.chart_type === 'single' && rows[0]" class="single">
      {{ val(rows[0].value, chart.unit) }} <small>{{ chart.unit === 'ratio' ? '' : chart.unit }}</small>
    </div>
    <div v-else-if="result.chart_type === 'line'" ref="plot" class="plot" :aria-label="chart.title"></div>
    <div v-else-if="result.chart_type === 'bar_horizontal'" class="bars">
      <div v-for="(row, i) in rows" :key="i">
        <span>{{ row.label }}</span>
        <div><i :style="{ width: (100 * Math.max(0, Number(row.value) || 0)) / max + '%' }" /></div>
        <strong>{{ val(row.value, chart.unit) }}</strong>
      </div>
    </div>
    <table v-else>
      <thead>
        <tr>
          <th v-for="col in chart.columns" :key="col.key">{{ col.label }} {{ col.unit }}</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="(row, i) in rows" :key="i">
          <td
            v-for="(item, key) in chart.columns?.map((c) => val(row[c.key], c.unit)) || Object.values(row)"
            :key="key"
          >
            {{ item ?? '—' }}
          </td>
        </tr>
      </tbody>
    </table>
  </div>
</template>
<style scoped>
.result-chart {
  padding: 9px 0 0;
  margin: 6px 0 12px;
  color: #192f32;
  overflow: auto;
}
.result-chart p {
  font-size: 13px;
  font-weight: 600;
  line-height: 1.55;
  color: #294a47;
}
.result-chart p span {
  color: #667c79;
  font-weight: 400;
}
.single {
  font: 600 clamp(25px, 2.4vw, 36px)/1.3 Arial;
  color: #087c78;
  padding: 9px 0;
}
.single small {
  color: #617370;
  font: 14px Arial;
}
.plot {
  height: clamp(154px, 25vh, 320px);
  margin-top: 7px;
}
.bars {
  margin-block: 14px 5px;
  display: grid;
  gap: 14px;
}
.bars > div {
  display: grid;
  grid-template-columns: minmax(70px, 22%) 1fr minmax(74px, auto);
  column-gap: 12px;
  align-items: center;
  font-size: 13px;
}
.bars > div > div {
  background: #edf1ee;
  border-radius: 4px;
  height: 7px;
  overflow: hidden;
}
.bars i {
  display: block;
  height: 100%;
  background: #79b8ac;
  border-radius: 4px;
}
.bars > div:first-child i {
  background: #087c78;
}
.bars strong {
  text-align: right;
  font-family: Arial;
}
table {
  width: 100%;
  margin-top: 10px;
  font-size: 13px;
  border-collapse: collapse;
  white-space: nowrap;
}
td,
th {
  padding: 8px 10px;
  text-align: left;
  border-bottom: 1px solid #dfe6e2;
}
th {
  color: #536a67;
}
@media (max-height: 780px) {
  .plot {
    height: clamp(116px, 20vh, 170px);
  }
  .result-chart {
    margin: 3px 0 6px;
    padding-top: 6px;
  }
  .bars {
    gap: 9px;
  }
}
@media (max-width: 780px) {
  .plot {
    height: 175px;
  }
  .bars > div {
    font-size: 13px;
    column-gap: 5px;
  }
}
</style>
