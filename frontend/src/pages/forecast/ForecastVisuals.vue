<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { format, timeLabel } from '@/api/models';
import type { Sample } from './forecast';
import { chartData, errorColor, signed } from './visuals';

const props = defineProps<{ points: Sample[]; slot: number; view: 'bars' | 'heat' }>();
const emit = defineEmits<{ choose: [slot: number] }>();
const chart = computed(() => chartData(props.points));
const tip = ref<{ text: string; h: number; row?: number }>();
const selectedHour = computed(() => Math.floor((props.slot - 1) / 4));
const quarters = ['00', '15', '30', '45'];
watch(
  () => props.points,
  () => (tip.value = undefined),
);
function show(text: string, h: number, row?: number) {
  tip.value = { text, h, row };
}
function choose(slot: number) {
  tip.value = undefined;
  emit('choose', slot);
}
function tick(v: number) {
  return v >= 1000 ? format(v / 1000, '', 1) + 'k' : format(v, '', 3);
}
function caption(v: number | null) {
  if (v === null) return '—';
  if (v === 0) return '0';
  const abs = Math.abs(v);
  return (
    (v > 0 ? '+' : '−') +
    (abs >= 1000 ? format(abs / 1000, '', 1) + 'k' : abs < 0.05 ? '<0.1' : format(abs, '', abs > 99 ? 0 : 1))
  );
}
</script>

<template>
  <div
    class="visuals"
    :class="view"
    @pointerleave="tip = undefined"
    @focusout="tip = undefined"
    @keydown.esc="tip = undefined"
  >
    <div v-if="view === 'bars'" class="visuals-scroll">
      <div
        class="bar-plot"
        role="group"
        aria-label="24 小时配对平均功率柱状图，单位千瓦"
      >
        <div v-for="n in 5" :key="n" class="tick" :style="{ bottom: (n - 1) * 25 + '%' }">
          <span>{{ tick(((n - 1) * chart.max) / 4) }}</span>
        </div>
        <button
          v-for="(hour, i) in chart.hours"
          :key="hour.hour"
          type="button"
          :class="['pair', { fault: i >= 17 && i < 20, chosen: selectedHour === i }]"
          :aria-label="hour.label + '，定位到该小时整点'"
          :aria-pressed="selectedHour === i"
          @pointerenter="show(hour.label, i)"
          @pointerleave="tip = undefined"
          @focus="show(hour.label, i)"
          @click="choose(hour.slot)"
        >
          <i
            v-if="hour.predicted != null"
            class="predicted"
            :style="{ height: (hour.predicted / chart.max) * 100 + '%' }"
          ></i>
          <i
            v-if="hour.actual != null"
            class="measured"
            :style="{ height: (hour.actual / chart.max) * 100 + '%' }"
          ></i>
          <span class="hour">{{ hour.hour }}</span>
        </button>
      </div>
    </div>
    <template v-else>
      <div class="visuals-scroll heat-scroll">
        <div class="timeline">
          <span
            v-for="hour of chart.hours"
            :key="hour.hour"
            :class="{ current: hour.slot <= slot && slot < hour.slot + 4 }"
            >{{ hour.hour }} 时</span
          >
        </div>
        <div class="matrix" role="group" aria-label="96 时段预测偏差热力图，列为小时，行为分钟">
          <div v-for="(minute, row) in quarters" :key="minute" class="quarter">
            <span class="minute">:{{ minute }}</span>
            <button
              v-for="(hour, h) in chart.hours"
              :key="h"
              type="button"
              :class="['cell', { unavailable: chart.cells[h * 4 + row].delta == null }]"
              :style="{
                backgroundColor: errorColor(chart.cells[h * 4 + row].delta, chart.scale),
                color: Math.abs(chart.cells[h * 4 + row].delta ?? 0) > chart.scale * 0.48 ? 'white' : '#163c42',
              }"
              :aria-label="chart.cells[h * 4 + row].label"
              :aria-pressed="slot === hour.slot + row"
              @pointerenter="show(chart.cells[h * 4 + row].label, h, row)"
              @pointerleave="tip = undefined"
              @focus="show(chart.cells[h * 4 + row].label, h, row)"
              @click="choose(hour.slot + row)"
            >
              {{ caption(chart.cells[h * 4 + row].delta) }}
            </button>
          </div>
        </div>
      </div>
      <div class="heat-labels">
        <strong>预测减实测 · kW</strong>
        <div
          class="ramp"
          :title="'偏差绝对值第 95 百分位为 ' + format(chart.scale, '', 2) + ' kW，超过此值按最深色显示'"
        >
          <span>低估 −{{ format(chart.scale, '', 1) }}</span
          ><i></i><span>+{{ format(chart.scale, '', 1) }} 高估</span>
        </div>
        <span class="stripe"><i class="unavailable" />无对比</span>
        <button
          v-if="chart.worst && chart.worst.delta !== 0"
          type="button"
          class="peak"
          @click="choose(chart.worst.slot)"
          :title="'定位到 ' + timeLabel(chart.worst.slot) + ' 的最大绝对偏差'"
        >
          最大偏差　{{ timeLabel(chart.worst.slot) }}　<b>{{ signed(chart.worst.delta) }} kW</b> ↗
        </button>
      </div>
    </template>
    <div
      v-if="tip"
      class="hint"
      :class="{ right: tip.h > 11, upper: tip.row == null || tip.row >= 2 }"
      role="tooltip"
    >
      {{ tip.text }}
    </div>
  </div>
</template>

<style scoped>
.visuals {
  --left: 68px;
  display: grid;
  grid-template-rows: minmax(0, 1fr);
  gap: 10px;
  min-height: 0;
  min-width: 0;
  height: 100%;
  position: relative;
  padding-top: 6px;
}
.visuals.heat {
  grid-template-rows: minmax(0, 1fr) auto;
}
.visuals-scroll {
  min-width: 0;
  min-height: 0;
  overflow-x: auto;
  overflow-y: hidden;
  display: grid;
  grid-template-rows: minmax(0, 1fr);
}
.heat-scroll {
  grid-template-rows: 28px minmax(0, 1fr);
  gap: 6px;
}
.heat-scroll .timeline,
.heat-scroll .quarter,
.heat-scroll .matrix {
  min-width: 960px;
}
.timeline {
  display: grid;
  grid-template-columns: repeat(24, minmax(0, 1fr));
  min-width: 780px;
  margin-left: var(--left);
  text-align: center;
  font-size: var(--text-sm, 13px);
  color: var(--dim);
  align-items: center;
}
.current {
  font-weight: 700;
  color: var(--accent);
}
.bar-plot,
.quarter {
  display: grid;
  grid-template-columns: repeat(24, minmax(0, 1fr));
  min-width: 780px;
  margin-left: var(--left);
  position: relative;
}
.bar-plot {
  min-height: 240px;
  margin-bottom: 34px;
  margin-top: 16px;
  grid-template-rows: minmax(0, 1fr);
  border-bottom: 1px solid #b3c6c0;
}
.tick {
  position: absolute;
  inset-inline: 0;
  border-top: 1px dashed #dfe6e0;
  pointer-events: none;
  color: var(--dim);
}
.tick span,
.minute {
  position: absolute;
  right: calc(100% + 10px);
  top: 50%;
  transform: translateY(-50%);
  font-size: var(--text-sm, 13px);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.pair {
  position: relative;
  display: flex;
  align-items: flex-end;
  justify-content: center;
  gap: 3px;
  padding: 0;
  border-radius: 0;
  outline-offset: 2px;
}
.pair.fault {
  background: rgba(198, 59, 43, 0.06);
}
.pair.chosen,
.pair:hover,
.pair.fault.chosen {
  background: rgba(8, 124, 120, 0.09);
}
.pair.chosen {
  box-shadow: inset 0 2px var(--accent);
}
.pair i {
  width: 29%;
  max-width: 20px;
  border-radius: 3px 3px 0 0;
}
.predicted {
  background: #12837d;
}
.measured {
  background: #6f86b7;
}
.pair.chosen .predicted {
  background: #005b58;
}
.pair.chosen .measured {
  background: #334f8c;
}
.hour {
  position: absolute;
  top: calc(100% + 8px);
  font-size: var(--text-sm, 13px);
  font-variant-numeric: tabular-nums;
  color: var(--ink-sub);
}
.fault .hour {
  color: #a6442c;
}
.chosen .hour {
  color: var(--accent);
  font-weight: 700;
}
.matrix {
  display: grid;
  grid-template-rows: repeat(4, minmax(38px, 1fr));
  gap: 3px;
  min-width: 780px;
}
.cell {
  font-size: 11px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.02em;
  margin-inline: 1.5px;
  border-radius: 3px;
  padding: 0 1px;
  min-height: 0;
}
.cell[aria-pressed='true'],
.cell:hover,
.cell:focus-visible {
  outline: 2px solid #203f42;
  outline-offset: 0;
  box-shadow: inset 0 0 0 1.5px white;
  z-index: 1;
}
.unavailable,
.cell.unavailable:hover {
  background: repeating-linear-gradient(125deg, #e6e8e5 0px 4px, #c3cac8 4px 6px);
}
.heat-labels,
.ramp,
.stripe,
.peak {
  display: flex;
  align-items: center;
}
.heat-labels {
  flex-wrap: wrap;
  gap: 8px 18px;
  font-size: var(--text-sm, 13px);
  color: var(--ink-sub);
  padding-top: 4px;
}
.heat-labels strong {
  font-weight: 600;
  color: var(--ink);
}
.ramp,
.stripe {
  gap: 7px;
}
.ramp i {
  width: 110px;
  height: 10px;
  border-radius: 3px;
  background: linear-gradient(90deg, #3066a6, #edf1ec, #c24b26);
}
.stripe i {
  width: 20px;
  height: 12px;
  border-radius: 2px;
}
.peak {
  margin-left: auto;
  color: var(--accent);
  background: var(--accent-soft);
  padding: 5px 10px;
  font-size: var(--text-sm, 13px);
  white-space: pre;
  gap: 5px;
}
.peak b {
  font-variant-numeric: tabular-nums;
}
.hint {
  position: absolute;
  z-index: 5;
  left: calc(var(--left) + 8px);
  bottom: 112px;
  padding: 8px 12px;
  border-radius: var(--radius-sm, 6px);
  box-shadow: var(--shadow-popover);
  pointer-events: none;
  background: #173839f2;
  color: white;
  font-size: var(--text-sm, 13px);
  white-space: nowrap;
  max-width: calc(100% - 24px);
  overflow: hidden;
  text-overflow: ellipsis;
}
.hint.upper {
  bottom: auto;
  top: 8px;
}
.hint:not(.right) {
  left: auto;
  right: 6px;
}

@media (max-width: 767px) {
  .visuals {
    --left: 50px;
  }
  .peak {
    margin-left: 0;
  }
}
</style>
