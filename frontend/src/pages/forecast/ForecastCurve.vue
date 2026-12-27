<script setup lang="ts">
import { ref, onMounted, onUnmounted, watch } from 'vue';
import { init, use, type ECharts } from 'echarts/core';
import { GridComponent, TooltipComponent, MarkLineComponent, MarkAreaComponent } from 'echarts/components';
import { LineChart } from 'echarts/charts';
import { CanvasRenderer } from 'echarts/renderers';
import { timeLabel } from '@/api/models';
import { predictionOnly, type Sample } from './forecast';
use([LineChart, GridComponent, TooltipComponent, MarkLineComponent, MarkAreaComponent, CanvasRenderer]);
const props = defineProps<{
  points: Sample[];
  slot: number;
  compact?: boolean;
  showBaseline?: boolean;
}>();
const emit = defineEmits<{ choose: [slot: number] }>();
const el = ref<HTMLDivElement>();
let chart: ECharts | undefined;
function draw() {
  const values = props.points;
  const compact = props.compact;
  const band = {
    type: 'line',
    symbol: 'none',
    stack: 'band',
    silent: true,
    tooltip: { show: false },
    lineStyle: { opacity: 0 },
    stackStrategy: 'all',
  };
  chart?.setOption(
    {
      animation: false,
      grid: compact
        ? { left: 42, right: 18, top: 9, bottom: 22 }
        : { left: 64, right: 26, top: 29, bottom: 30 },
      xAxis: {
        data: values.map((p) => timeLabel(p.slot)),
        boundaryGap: false,
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: {
          color: '#607273',
          hideOverlap: true,
          interval: compact ? 23 : 7,
          fontSize: compact ? 12 : 15,
        },
      },
      yAxis: {
        type: 'value',
        min: 0,
        splitNumber: compact ? 2 : 4,
        axisLabel: {
          color: '#607273',
          fontSize: compact ? 12 : 14,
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
        valueFormatter: (v: number | null) =>
          v == null ? '—' : v.toLocaleString('zh-CN', { maximumFractionDigits: 2 }) + ' kW',
      },
      series: [
        { ...band, data: values.map((p) => p.lower_kw) },
        {
          ...band,
          areaStyle: { color: '#85c9bd65' },
          data: values.map((p) =>
            p.upper_kw == null || p.lower_kw == null ? null : p.upper_kw - p.lower_kw,
          ),
        },
        ...(props.showBaseline && !compact
          ? [
              {
                type: 'line',
                symbol: 'none',
                name: '同段均值基线',
                color: '#bc863c',
                lineStyle: { width: 2, type: [3, 4] },
                data: values.map((p) => (predictionOnly(p) ? null : p.baseline_kw)),
              },
            ]
          : []),
        {
          type: 'line',
          symbol: 'none',
          name: '实际负荷',
          color: '#536da5',
          markArea: {
            silent: true,
            itemStyle: { color: 'rgba(192, 69, 45, 0.08)' },
            label: {
              show: !compact,
              position: 'insideTop',
              color: '#a34434',
              fontSize: 13,
            },
            data: [[{ name: '17–20 时缺测', xAxis: '17:00' }, { xAxis: '20:00' }]],
          },
          data: values.map((p) => (predictionOnly(p) ? null : p.actual_kw)),
          lineStyle: { width: compact ? 1.8 : 2.5 },
        },
        {
          type: 'line',
          symbol: 'none',
          name: '预测负荷',
          color: '#087c78',
          lineStyle: { width: compact ? 1.8 : 2.8, type: 'dashed' },
          data: values.map((p) =>
            !compact && predictionOnly(p)
              ? { value: p.predicted_kw, symbol: 'circle', symbolSize: 6, itemStyle: { color: '#ae692c' } }
              : p.predicted_kw,
          ),
          markLine: {
            symbol: 'none',
            silent: true,
            lineStyle: { color: '#42645f', type: 'dashed', width: 1.2 },
            label: {
              show: !compact,
              formatter: timeLabel(props.slot),
              fontSize: 14,
              color: 'white',
              backgroundColor: '#255d5d',
              padding: [4, 7],
              borderRadius: 4,
              distance: 2,
            },
            data: [{ xAxis: timeLabel(props.slot) }],
          },
        },
      ],
    },
    { notMerge: true },
  );
}
onMounted(() => {
  chart = init(el.value!);
  draw();
  if (props.compact) return;
  chart.getZr().on('click', ({ offsetX, offsetY }) => {
    const xy = [offsetX, offsetY];
    if (!chart?.containPixel('grid', xy)) return;
    const index = chart.convertFromPixel({ xAxisIndex: 0 }, offsetX);
    const point = props.points[Math.round(index)];
    if (point) emit('choose', point.slot);
  });
});
watch(() => [props.points, props.slot, props.showBaseline], draw);
onUnmounted(() => chart?.dispose());
</script>
<template>
  <div
    ref="el"
    aria-label="预测负荷、实际负荷和误差带"
    :style="{
      minHeight: 0,
      width: '100%',
      height: '100%',
      cursor: compact ? 'auto' : 'crosshair',
    }"
  />
</template>
