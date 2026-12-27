<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { use, type ECharts } from 'echarts/core';
import { LineChart } from 'echarts/charts';
import { GridComponent, MarkAreaComponent, MarkLineComponent, TooltipComponent } from 'echarts/components';
import { CanvasRenderer } from 'echarts/renderers';
import { timeLabel, type Value } from '@/api/models';
import { useEChart } from '@/composables/useEChart';
import StateView from '@/components/ui/StateView.vue';

use([LineChart, GridComponent, MarkAreaComponent, MarkLineComponent, TooltipComponent, CanvasRenderer]);

const props = defineProps<{ load: Value[]; cars: Value[]; slot: number; outage: boolean }>();
const emit = defineEmits<{ select: [slot: number] }>();

const el = ref<HTMLElement>();
const hasData = computed(
  () => props.load.some((v) => v != null) || props.cars.some((v) => v != null),
);
const times = Array.from({ length: 96 }, (_, i) => timeLabel(i + 1));

const axis = (unit: string) => ({
  type: 'value' as const,
  min: 0,
  splitNumber: 3,
  axisLabel: {
    color: '#617575',
    fontSize: 12,
    formatter: (v: number) => (v >= 1000 ? v / 1000 + 'k' : v) + ' ' + unit,
  },
  splitLine: { lineStyle: { color: '#dce4df', type: 'dashed' as const } },
});

function buildOption() {
  return {
    animation: false,
    grid: { top: 14, bottom: 8, left: 10, right: 10, containLabel: true },
    tooltip: {
      trigger: 'axis' as const,
      confine: true,
      renderMode: 'richText' as const,
      backgroundColor: '#fffefa',
      borderColor: '#d9e0db',
      textStyle: { color: '#192f32', fontSize: 13 },
    },
    xAxis: {
      type: 'category' as const,
      boundaryGap: false,
      data: times,
      axisLabel: { interval: 11, hideOverlap: true, color: '#617575', fontSize: 12 },
      axisLine: { lineStyle: { color: '#d9e0db' } },
      axisTick: { show: false },
    },
    yAxis: [axis('kW'), { ...axis('辆'), splitLine: { show: false } }],
    series: [
      {
        type: 'line' as const,
        name: '充电负荷',
        showSymbol: false,
        smooth: false,
        color: '#087c78',
        lineStyle: { width: 2.2 },
        areaStyle: {
          color: {
            type: 'linear' as const,
            x: 0,
            y: 0,
            x2: 0,
            y2: 1,
            colorStops: [
              { offset: 0, color: 'rgba(8, 124, 120, 0.24)' },
              { offset: 1, color: 'rgba(8, 124, 120, 0)' },
            ],
          },
        },
        data: props.load,
        markArea: {
          silent: true,
          itemStyle: { color: 'rgba(198, 59, 43, 0.1)' },
          data: props.outage ? [[{ xAxis: 68 }, { xAxis: 80 }]] : [],
        },
        markLine: {
          silent: true,
          symbol: 'none',
          lineStyle: { color: '#3d5250', width: 1.2 },
          label: { show: false },
          data: props.slot ? [{ xAxis: props.slot - 1 }] : [],
        },
      },
      {
        type: 'line' as const,
        name: '车流量',
        data: props.cars,
        yAxisIndex: 1,
        showSymbol: false,
        color: '#5b6b82',
        lineStyle: { width: 1.8 },
      },
    ],
  };
}

function attachClick(instance: ECharts) {
  instance.getZr().on('click', (e) => {
    if (instance.containPixel('grid', [e.offsetX, e.offsetY])) {
      const [x] = instance.convertFromPixel({ gridIndex: 0 }, [e.offsetX, e.offsetY]) as number[];
      if (Number.isFinite(x)) {
        emit('select', Math.min(96, Math.max(1, Math.round(x) + 1)));
      }
    }
  });
}

const { setOption } = useEChart(el, (instance) => {
  attachClick(instance);
  setOption(buildOption());
});

watch(
  () => [props.load, props.cars, props.slot, props.outage],
  () => {
    if (hasData.value) {
      setOption(buildOption());
    }
  },
);
</script>
<template>
  <div class="trend-chart">
    <div
      v-if="hasData"
      ref="el"
      class="trend-canvas"
      role="img"
      aria-label="96 时段充电负荷与车流曲线"
    />
    <StateView v-else state="empty" message="暂无日内负荷与车流数据" compact />
  </div>
</template>
<style scoped>
.trend-chart {
  width: 100%;
  height: 100%;
  min-height: 0;
  min-width: 0;
  display: grid;
}
.trend-canvas {
  width: 100%;
  height: 100%;
  min-height: 0;
  min-width: 0;
}
</style>
