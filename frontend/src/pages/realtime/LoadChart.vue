<script setup lang="ts">
import { computed, ref } from 'vue';
import { format } from '@/api/models';
import { liveMetrics, liveUnits, type LiveKey, type Reading } from '@/api/live';
import StateView from '@/components/ui/StateView.vue';

const props = withDefaults(defineProps<{ points: Reading[]; active?: string; metric?: LiveKey }>(), {
  metric: 'charge_load_kw',
});
const label = computed(() => liveMetrics[props.metric]);
const unit = computed(() => liveUnits[props.metric]);
function display(value: Reading['value']) {
  return format(value, unit.value, unit.value === 'kW' ? 2 : 0) + (unit.value === 'ratio' ? '' : ' ' + unit.value);
}
const emit = defineEmits<{ pick: [point: Reading] }>();
const hover = ref(-1);
const max = computed(() => {
  const peak = Math.max(unit.value === 'ratio' ? 0.001 : 1, ...props.points.map(p => p.value ?? 0));
  const step = 10 ** Math.floor(Math.log10(peak / 3));
  return Math.ceil(peak / (3 * step)) * 3 * step;
});
function tick(value: number) {
  if (unit.value === 'ratio') return +(value * 100).toFixed(2) + '%';
  return value >= 1000 ? +(value / 1000).toFixed(1) + 'k' : +value.toFixed(1);
}
const line = computed(() =>
  props.points.map((p, i) => ({
    ...p,
    x: 58 + (i * 468) / Math.max(1, props.points.length - 1),
    y: 143 - (130 * (p.value ?? 0)) / max.value,
  })),
);
const segments = computed(() => {
  const result: string[] = [];
  let chain = '';
  for (const p of line.value) {
    if (p.value == null) {
      if (chain) result.push(chain);
      chain = '';
      continue;
    }
    chain += (chain ? ' ' : '') + p.x + ',' + p.y;
  }
  if (chain) result.push(chain);
  return result;
});
const index = computed(() =>
  hover.value >= 0 ? hover.value : line.value.findIndex((p) => p.start === props.active),
);
</script>
<template>
  <div class="plot">
    <svg
      v-if="line.length"
      viewBox="0 0 550 180"
      width="100%"
      height="100%"
      :aria-label="'近十二个窗口的' + label + '曲线'"
    >
      <defs>
        <linearGradient id="wash" x1="0" x2="0" y1="0" y2="1">
          <stop offset="0%" stop-color="#24958a" stop-opacity=".32" />
          <stop offset="100%" stop-color="#43938b" stop-opacity=".015" />
        </linearGradient>
      </defs>
      <g v-for="i in [0, 1, 2, 3]" :key="i">
        <line
          x1="58"
          x2="526"
          :y1="143 - (130 * i) / 3"
          :y2="143 - (130 * i) / 3"
          stroke="#dce4df"
          stroke-dasharray="4 5"
        />
        <text x="0" :y="148 - (130 * i) / 3">{{ tick(max * i / 3) }}</text>
      </g>
      <g v-for="seg in segments" :key="seg">
        <polygon
          :points="seg.split(',')[0] + ',143 ' + seg + ' ' + seg.split(' ').at(-1)?.split(',')[0] + ',143'"
          fill="url(#wash)"
        />
        <polyline
          :points="seg"
          fill="none"
          stroke="#087c78"
          stroke-width="3.5"
          stroke-linecap="round"
          stroke-linejoin="round"
        />
      </g>
      <g v-for="(p, i) in line" :key="p.start">
        <text v-if="i % 3 === 0 || i === line.length - 1" :x="p.x" y="174" text-anchor="middle">
          {{ p.start.slice(11, 16) }}
        </text>
        <g v-if="p.value != null && i === index">
          <line :x1="p.x" :x2="p.x" :y1="p.y" y2="144" stroke="#087c78" stroke-dasharray="4 3" />
          <circle :cx="p.x" :cy="p.y" r="13" fill="#087c7833" />
          <circle :cx="p.x" :cy="p.y" r="5" fill="#087c78" stroke="#fffefa" stroke-width="2" />
        </g>
        <rect
          :x="p.x - 20"
          y="0"
          width="40"
          height="160"
          fill="transparent"
          tabindex="0"
          role="button"
          :aria-label="p.start.slice(11, 16) + '，' + label + ' ' + display(p.value)"
          @pointerenter="hover = i"
          @pointerleave="hover = -1"
          @focus="hover = i"
          @blur="hover = -1"
          @click="emit('pick', p)"
          @keydown.enter.prevent="emit('pick', p)"
          @keydown.space.prevent="emit('pick', p)"
        />
      </g>
    </svg>
    <StateView v-else state="empty" compact message="等待窗口数据" />
    <span v-if="line[hover]" :style="{ left: Math.min(34, Math.max(0, line[hover].x / 5.5 - 30)) + '%' }"
      >{{ line[hover].start.slice(11, 16) }} · {{ label }} {{ display(line[hover].value) }}</span
    >
  </div>
</template>
<style scoped>
.plot {
  height: 186px;
  position: relative;
  display: grid;
  place-items: center;
}
text {
  fill: var(--dim, #607273);
  font: 15px var(--font-sans, system-ui, sans-serif);
  font-variant-numeric: tabular-nums;
}
rect {
  cursor: pointer;
  transition: fill var(--dur-fast, 140ms) var(--ease-out, ease);
}
rect:focus-visible {
  outline: 2px solid var(--accent, #087c78);
  outline-offset: -2px;
  stroke: var(--accent, #087c78);
  stroke-width: 2;
  fill: rgba(8, 124, 120, 0.08);
}
span {
  pointer-events: none;
  position: absolute;
  bottom: 15px;
  padding: 6px 10px;
  color: var(--ink, #192f32);
  background: var(--panel);
  border: 1px solid var(--line);
  box-shadow: var(--shadow-sm, 0 4px 12px #163a3212);
  border-radius: var(--radius-sm, 5px);
  white-space: nowrap;
  font-size: 13px;
  font-variant-numeric: tabular-nums;
}
</style>
