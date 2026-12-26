<script setup lang="ts">
import { onMounted, onUnmounted, ref, watch } from 'vue';
import { init, use, type ECharts } from 'echarts/core';
import { LineChart } from 'echarts/charts';
import { GridComponent, MarkAreaComponent, MarkLineComponent, TooltipComponent } from 'echarts/components';
import { CanvasRenderer } from 'echarts/renderers';
import { timeLabel, type Value } from '@/api/models';
use([LineChart, GridComponent, MarkAreaComponent, MarkLineComponent, TooltipComponent, CanvasRenderer]);
const props = defineProps<{ load: Value[]; cars: Value[]; slot: number; outage: boolean }>();
const emit = defineEmits<{ select: [slot: number] }>();
const el = ref<HTMLElement>();
let chart: ECharts | undefined;
const times = Array.from({ length: 96 }, (_, i) => timeLabel(i + 1));
const axis = (unit: string) => ({
  type: 'value',
  min: 0,
  splitNumber: 3,
  axisLabel: {
    color: '#607273',
    fontSize: 14,
    formatter: (v: number) => (v >= 1000 ? v / 1000 + 'k' : v) + ' ' + unit,
  },
  splitLine: { lineStyle: { color: '#dce4df', type: 'dashed' } },
});
function render() {
  chart?.setOption({
    animation: false,
    grid: { top: 14, bottom: 28, left: 85, right: 85 },
    tooltip: {
      trigger: 'axis',
      confine: true,
      renderMode: 'richText',
      backgroundColor: '#fffefa',
      borderColor: '#cddad4',
      textStyle: { color: '#192f32' },
    },
    xAxis: {
      type: 'category',
      boundaryGap: false,
      data: times,
      axisLabel: { interval: 11, hideOverlap: true, color: '#607273', fontSize: 14 },
      axisLine: { lineStyle: { color: '#c9d6d1' } },
      axisTick: { show: false },
    },
    yAxis: [axis('kW'), { ...axis('辆'), splitLine: { show: false } }],
    series: [
      {
        type: 'line',
        name: '充电负荷',
        showSymbol: false,
        smooth: false,
        color: '#087c78',
        lineStyle: { width: 2.2 },
        areaStyle: {
          color: {
            type: 'linear',
            x: 0,
            y: 0,
            x2: 0,
            y2: 1,
            colorStops: [
              { offset: 0, color: '#2fa99345' },
              { offset: 1, color: '#2fa99300' },
            ],
          },
        },
        data: props.load,
        markArea: {
          silent: true,
          itemStyle: { color: '#da6b4522' },
          data: props.outage ? [[{ xAxis: 68 }, { xAxis: 80 }]] : [],
        },
        markLine: {
          silent: true,
          symbol: 'none',
          lineStyle: { color: '#58766e' },
          label: { show: false },
          data: props.slot ? [{ xAxis: props.slot - 1 }] : [],
        },
      },
      {
        type: 'line',
        name: '车流量',
        data: props.cars,
        yAxisIndex: 1,
        showSymbol: false,
        color: '#637baa',
        lineStyle: { width: 1.8 },
      },
    ],
  });
}
onMounted(() => {
  chart = init(el.value!);
  chart.getZr().on('click', (e) => {
    if (chart?.containPixel('grid', [e.offsetX, e.offsetY])) {
      const [x] = chart.convertFromPixel({ gridIndex: 0 }, [e.offsetX, e.offsetY]) as number[];
      emit('select', Math.round(x) + 1);
    }
  });
  render();
});
watch(() => [props.load, props.cars, props.slot, props.outage], render);
onUnmounted(() => chart?.dispose());
</script>
<template><div ref="el" style="width: 100%; height: 100%" aria-label="96 时段充电负荷与车流曲线" /></template>
