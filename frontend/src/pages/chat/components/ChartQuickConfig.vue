<script setup lang="ts">
import { computed } from 'vue';
import type { ChartMark, ChartSpec, ResultTable } from '@/api/models';
import type { TurnViewPatch } from '@/stores/chatThread';
import { FAULT_WINDOW_RANGE } from '../charting/theme';
import type { ChartViewConfig } from '../charting/transform';

const props = defineProps<{
  table: ResultTable;
  spec: ChartSpec;
  activeMark: ChartMark;
  view?: ChartViewConfig;
  date?: string;
}>();

const emit = defineEmits<{
  (e: 'update', patch: TurnViewPatch): void;
}>();

const dimAndTimeCols = computed(() =>
  props.table.columns.filter((c) => c.role === 'dimension' || c.role === 'time'),
);
const dimCols = computed(() => props.table.columns.filter((c) => c.role === 'dimension'));
const measureCols = computed(() => props.table.columns.filter((c) => c.role === 'measure'));

const currentX = computed(
  () =>
    props.view?.encoding?.x ??
    props.spec.encoding?.x ??
    dimAndTimeCols.value[0]?.key ??
    measureCols.value[0]?.key ??
    '',
);

const currentY = computed(
  () => props.view?.encoding?.y ?? props.spec.encoding?.y ?? measureCols.value[0]?.key ?? '',
);

const currentColor = computed(
  () => props.view?.encoding?.color ?? props.spec.encoding?.color ?? '',
);

const currentSort = computed(() => props.view?.sort ?? props.spec.sort ?? 'none');
const currentTopN = computed(() => props.view?.topN ?? props.spec.top_n ?? 0);

const xCandidates = computed(() =>
  props.activeMark === 'scatter' ? measureCols.value : dimAndTimeCols.value,
);

const colorCandidates = computed(() =>
  dimCols.value.filter((c) => c.key !== currentX.value),
);

const showFaultToggle = computed(() => {
  if (props.activeMark === 'kpi' || props.activeMark === 'table') return false;
  if ((props.spec.highlights?.length ?? 0) > 0) return true;
  const inferredDate =
    props.date ||
    (typeof props.table.rows[0]?.date === 'string' ? (props.table.rows[0].date as string) : '');
  return currentX.value === 'slot' && inferredDate === FAULT_WINDOW_RANGE.date;
});

const faultEnabled = computed(() => props.view?.fault !== false);

const showSort = computed(
  () => props.activeMark !== 'kpi' && props.table.rows.length > 1 && measureCols.value.length > 0,
);

const showTopN = computed(
  () =>
    props.activeMark !== 'kpi' &&
    props.table.rows.length > 5 &&
    props.table.columns.find((c) => c.key === currentX.value)?.role !== 'time',
);

const showAnyControl = computed(
  () =>
    props.activeMark !== 'kpi' &&
    props.table.rows.length > 0 &&
    (xCandidates.value.length > 1 ||
      measureCols.value.length > 1 ||
      colorCandidates.value.length > 0 ||
      showSort.value ||
      showTopN.value ||
      showFaultToggle.value),
);

function onChangeX(e: Event) {
  const val = (e.target as HTMLSelectElement).value || null;
  emit('update', { encoding: { x: val } });
}

function onChangeY(e: Event) {
  const val = (e.target as HTMLSelectElement).value || null;
  emit('update', { encoding: { y: val } });
}

function onChangeColor(e: Event) {
  const val = (e.target as HTMLSelectElement).value || null;
  emit('update', { encoding: { color: val } });
}

function onChangeSort(e: Event) {
  const val = (e.target as HTMLSelectElement).value as 'asc' | 'desc' | 'none';
  emit('update', { sort: val });
}

function onChangeTopN(e: Event) {
  const raw = Number((e.target as HTMLSelectElement).value);
  emit('update', { topN: raw > 0 ? raw : undefined });
}

function onToggleFault() {
  emit('update', { fault: !faultEnabled.value });
}
</script>

<template>
  <div v-if="showAnyControl" class="quick-config" aria-label="图表字段与视图配置">
    <label v-if="xCandidates.length > 1" class="cfg-item">
      <span>X轴</span>
      <select :value="currentX" aria-label="X轴字段" @change="onChangeX">
        <option v-for="col in xCandidates" :key="col.key" :value="col.key">
          {{ col.label }}
        </option>
      </select>
    </label>

    <label v-if="measureCols.length > 1" class="cfg-item">
      <span>Y轴</span>
      <select :value="currentY" aria-label="Y轴字段" @change="onChangeY">
        <option v-for="col in measureCols" :key="col.key" :value="col.key">
          {{ col.label }}
        </option>
      </select>
    </label>

    <label v-if="colorCandidates.length > 0" class="cfg-item">
      <span>分组</span>
      <select :value="currentColor" aria-label="分组字段" @change="onChangeColor">
        <option value="">不分组</option>
        <option v-for="col in colorCandidates" :key="col.key" :value="col.key">
          {{ col.label }}
        </option>
      </select>
    </label>

    <label v-if="showSort" class="cfg-item">
      <span>排序</span>
      <select :value="currentSort" aria-label="排序方式" @change="onChangeSort">
        <option value="none">默认顺序</option>
        <option value="desc">从高到低</option>
        <option value="asc">从低到高</option>
      </select>
    </label>

    <label v-if="showTopN" class="cfg-item">
      <span>TopN</span>
      <select :value="currentTopN || 0" aria-label="展示条数" @change="onChangeTopN">
        <option :value="0">全部 ({{ table.rows.length }})</option>
        <option :value="5">前 5</option>
        <option :value="10">前 10</option>
        <option :value="15">前 15</option>
      </select>
    </label>

    <button
      v-if="showFaultToggle"
      type="button"
      class="fault-toggle"
      :class="{ active: faultEnabled }"
      :aria-pressed="faultEnabled"
      @click="onToggleFault"
    >
      故障窗口标注
    </button>
  </div>
</template>

<style scoped>
.quick-config {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding: 5px 8px;
  margin-bottom: 4px;
  border-radius: 6px;
  background: #f5f7f4;
  border: 1px solid #e4eae6;
}
.cfg-item {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12px;
  color: #566b69;
}
.cfg-item select {
  font-size: 12px;
  padding: 2px 6px;
  min-height: 24px;
  border-radius: 4px;
  border: 1px solid #d5ded9;
  background: #fffefa;
  color: #192f32;
}
.fault-toggle {
  font-size: 12px;
  padding: 2px 8px;
  min-height: 24px;
  border-radius: 4px;
  border: 1px solid #d5ded9;
  background: #fffefa;
  color: #566b69;
}
.fault-toggle.active {
  border-color: #ce6744;
  background: #fdf2ee;
  color: #a7492f;
}
</style>
