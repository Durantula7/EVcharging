<script setup lang="ts">
import { ref, onMounted, onUnmounted, watch } from 'vue';
import { init, use, type ECharts } from 'echarts/core';
import { GridComponent, TooltipComponent, MarkLineComponent } from 'echarts/components';
import { LineChart } from 'echarts/charts';
import { CanvasRenderer } from 'echarts/renderers';
import { timeLabel, type Value } from '@/api/models';
use([LineChart, GridComponent, TooltipComponent, MarkLineComponent, CanvasRenderer]);
type Sample = { slot: number; actual_kw: Value; predicted_kw: Value; lower_kw: Value; upper_kw: Value };
const props = defineProps<{ points: Sample[]; slot: number; compact?: boolean }>();
const el = ref<HTMLDivElement>();
let chart: ECharts | undefined;
function draw() {
  const values = props.points;
  chart?.setOption({
    animation: false,
    grid: props.compact
      ? { left: 42, right: 18, top: 9, bottom: 22 }
      : { left: 66, right: 24, top: 32, bottom: 36 },
    xAxis: {
      data: values.map((p) => timeLabel(p.slot)),
      boundaryGap: false,
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: {
        color: '#607273',
        hideOverlap: true,
        interval: props.compact ? 23 : 11,
        fontSize: props.compact ? 12 : 15,
      },
    },
    yAxis: {
      type: 'value',
      min: 0,
      splitNumber: props.compact ? 2 : 4,
      axisLabel: {
        color: '#607273',
        fontSize: props.compact ? 12 : 14,
        formatter: (v: number) => (v >= 1000 ? v / 1000 + 'k' : v),
      },
      splitLine: { lineStyle: { color: '#dce4df', type: 'dashed' } },
    },
    tooltip: {
      trigger: 'axis',
      confine: true,
      renderMode: 'richText',
      backgroundColor: '#fffefa',
      borderColor: '#cddad4',
      textStyle: { color: '#192f32' },
    },
    series: [
      {
        type: 'line',
        symbol: 'none',
        stack: 'band',
        silent: true,
        tooltip: { show: false },
        lineStyle: { opacity: 0 },
        data: values.map((p) => p.lower_kw),
      },
      {
        type: 'line',
        symbol: 'none',
        stack: 'band',
        silent: true,
        tooltip: { show: false },
        lineStyle: { opacity: 0 },
        areaStyle: { color: '#85c9bd5c' },
        data: values.map((p) => (p.upper_kw == null || p.lower_kw == null ? null : p.upper_kw - p.lower_kw)),
      },
      {
        type: 'line',
        symbol: 'none',
        name: '实际负荷 (kW)',
        color: '#637baa',
        data: values.map((p) => p.actual_kw),
        lineStyle: { width: props.compact ? 1.8 : 2.2 },
      },
      {
        type: 'line',
        symbol: 'none',
        name: '预测负荷 (kW)',
        color: '#087c78',
        lineStyle: { width: props.compact ? 1.8 : 2.4, type: 'dashed' },
        data: values.map((p) => p.predicted_kw),
        markLine: {
          symbol: 'none',
          silent: true,
          lineStyle: { color: '#82988f', type: 'dashed' },
          label: { show: !props.compact, formatter: timeLabel(props.slot), fontSize: 14, color: '#365759' },
          data: [{ xAxis: timeLabel(props.slot) }],
        },
      },
    ],
  });
}
onMounted(() => {
  chart = init(el.value!);
  draw();
});
watch(() => [props.points, props.slot], draw);
onUnmounted(() => chart?.dispose());
</script>
<template>
  <div
    ref="el"
    aria-label="全市预测负荷、实际负荷和误差带"
    style="min-height: 0; width: 100%; height: 100%"
  />
</template>
