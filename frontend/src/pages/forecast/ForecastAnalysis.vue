<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue';
import { init, use, type ECharts } from 'echarts/core';
import { BarChart, LineChart, ScatterChart, PieChart } from 'echarts/charts';
import {
  GridComponent,
  TooltipComponent,
  MarkLineComponent,
  LegendComponent,
  TitleComponent,
} from 'echarts/components';
import { CanvasRenderer } from 'echarts/renderers';
import { chartOption, type Inputs } from './analysis';

use([
  BarChart,
  LineChart,
  ScatterChart,
  PieChart,
  GridComponent,
  TooltipComponent,
  MarkLineComponent,
  LegendComponent,
  TitleComponent,
  CanvasRenderer,
]);
const props = defineProps<Inputs>();
const emit = defineEmits<{ choose: [slot: number]; district: [name: string] }>();
const el = ref<HTMLDivElement>();
const option = computed(() => chartOption(props));
let chart: ECharts | undefined;
function draw() {
  if (!chart) return;
  if (!option.value) {
    chart.clear();
    return;
  }
  chart.setOption(option.value, { notMerge: true });
}
onMounted(() => {
  chart = init(el.value!);
  chart.on('click', (p) => {
    if (p.componentType !== 'series') return;
    if (props.view === 'scatter' && Array.isArray(p.value)) emit('choose', Number(p.value[2]));
    if (props.view === 'districts') emit('district', p.name);
  });
  chart.getZr().on('click', (e) => {
    if (!option.value || !['coverage', 'energy', 'bias'].includes(props.view)) return;
    if (!chart?.containPixel('grid', [e.offsetX, e.offsetY])) return;
    const i = chart.convertFromPixel({ xAxisIndex: 0 }, e.offsetX);
    const s = props.points[Math.round(i)];
    if (s) emit('choose', s.slot);
  });
  draw();
});
watch(option, draw);
onUnmounted(() => chart?.dispose());
</script>
<template>
  <div class="analysis">
    <div ref="el" class="plot"></div>
    <div v-if="!option" class="empty">当前范围没有可用于此图的有效数据</div>
  </div>
</template>
<style scoped>
.analysis {
  min-height: 0;
  position: relative;
}
.plot,
.empty {
  position: absolute;
  inset: 0;
}
.empty {
  display: grid;
  place-items: center;
  color: var(--dim);
  font-size: 19px;
}
</style>
