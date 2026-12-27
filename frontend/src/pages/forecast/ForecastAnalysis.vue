<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { use } from 'echarts/core';
import { BarChart, LineChart, ScatterChart, PieChart } from 'echarts/charts';
import {
  GridComponent,
  TooltipComponent,
  MarkLineComponent,
  LegendComponent,
  TitleComponent,
} from 'echarts/components';
import { CanvasRenderer } from 'echarts/renderers';
import { useEChart } from '@/composables/useEChart';
import StateView from '@/components/ui/StateView.vue';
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

const { setOption, getInstance } = useEChart(el, (chart) => {
  chart.on('click', (p) => {
    if (p.componentType !== 'series') return;
    if (props.view === 'scatter' && Array.isArray(p.value)) emit('choose', Number(p.value[2]));
    if (props.view === 'districts') emit('district', p.name);
  });
  chart.getZr().on('click', (e) => {
    if (!option.value || !['coverage', 'energy', 'bias'].includes(props.view)) return;
    if (!chart.containPixel('grid', [e.offsetX, e.offsetY])) return;
    const i = chart.convertFromPixel({ xAxisIndex: 0 }, e.offsetX);
    const s = props.points[Math.round(i)];
    if (s) emit('choose', s.slot);
  });
  draw();
});

function draw() {
  const chart = getInstance();
  if (!chart) return;
  if (!option.value) {
    chart.clear();
    return;
  }
  setOption(option.value, { notMerge: true });
}

watch(option, draw);
</script>
<template>
  <div class="analysis">
    <div ref="el" class="plot"></div>
    <StateView
      v-if="!option"
      state="empty"
      message="当前范围没有可用于此图的有效数据"
      class="empty"
    />
  </div>
</template>
<style scoped>
.analysis {
  min-height: 0;
  height: 100%;
  position: relative;
}
.plot,
.empty {
  position: absolute;
  inset: 0;
}
</style>
