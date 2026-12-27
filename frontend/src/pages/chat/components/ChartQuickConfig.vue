<script setup lang="ts">
import { computed } from 'vue';
import type { ChartMark, ChartSpec, ResultTable } from '@/api/models';
import { getMarkCompatibility } from '../charting/compat';
import { FAULT_WINDOW_RANGE } from '../charting/theme';
import type { ChartViewConfig } from '../charting/transform';

const props = withDefaults(
  defineProps<{
    table: ResultTable;
    spec: ChartSpec;
    activeMark: ChartMark;
    view?: ChartViewConfig;
    date?: string;
    layout?: 'bar' | 'shelf';
    showMarkSelector?: boolean;
  }>(),
  {
    layout: 'bar',
    showMarkSelector: undefined,
  },
);

const emit = defineEmits<{
  (e: 'update', patch: ChartViewConfig): void;
}>();

const isShelf = computed(() => props.layout === 'shelf');
const includeMarkSelector = computed(() =>
  props.showMarkSelector !== undefined ? props.showMarkSelector : isShelf.value,
);

const markItems = computed(() => getMarkCompatibility(props.table, props.spec));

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

const showXControl = computed(() =>
  isShelf.value
    ? props.activeMark !== 'kpi' && props.activeMark !== 'table' && xCandidates.value.length > 0
    : xCandidates.value.length > 1,
);

const showYControl = computed(() =>
  isShelf.value
    ? props.activeMark !== 'table' && measureCols.value.length > 0
    : measureCols.value.length > 1,
);

const hasCustomOverrides = computed(() => {
  const v = props.view;
  if (!v) return false;
  return Boolean(
    v.mark !== undefined ||
      v.encoding?.x !== undefined ||
      v.encoding?.y !== undefined ||
      v.encoding?.color !== undefined ||
      v.sort !== undefined ||
      v.topN !== undefined ||
      v.fault !== undefined,
  );
});

const showAnyControl = computed(() => {
  if (props.table.rows.length === 0) return false;
  if (isShelf.value) return markItems.value.length > 0;
  return (
    (includeMarkSelector.value && markItems.value.length > 0) ||
    (props.activeMark !== 'kpi' &&
      (xCandidates.value.length > 1 ||
        measureCols.value.length > 1 ||
        colorCandidates.value.length > 0 ||
        showSort.value ||
        showTopN.value ||
        showFaultToggle.value))
  );
});

const MARK_GLYPHS: Record<ChartMark, string> = {
  bar_horizontal: 'M3 5h12v3H3zM3 10.5h17v3H3zM3 16h9v3H3z',
  bar: 'M4 19V11h3v8zM10.5 19V5h3v14zM17 19V9h3v10z',
  line: 'M3 16l5-6 5 3 8-8',
  area: 'M3 18V14l5-5 5 3 8-7v13z',
  scatter: 'M6 15a1.5 1.5 0 1 0 0 .01M10 9a1.5 1.5 0 1 0 0 .01M15 13a1.5 1.5 0 1 0 0 .01M18 6a1.5 1.5 0 1 0 0 .01',
  pie: 'M12 3a9 9 0 1 0 9 9h-9zM14.5 3.4A9 9 0 0 1 20.6 9.5H14.5z',
  kpi: 'M4 6h16v12H4zM8 12h8',
  table: 'M3 5h18v14H3zM3 10h18M9 10v9M15 10v9',
};

function onSelectMark(mark: ChartMark) {
  emit('update', { mark });
}

function onChangeMarkSelect(e: Event) {
  const val = (e.target as HTMLSelectElement).value as ChartMark;
  if (val) emit('update', { mark: val });
}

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

function onResetView() {
  emit('update', {
    mark: undefined,
    encoding: { x: undefined, y: undefined, color: undefined },
    sort: undefined,
    topN: undefined,
    fault: undefined,
  });
}
</script>

<template>
  <aside
    v-if="showAnyControl && isShelf"
    class="quick-config shelf"
    aria-label="图表字段与视图配置"
  >
    <div class="shelf-head">
      <span class="shelf-title">编码与视图</span>
      <button
        v-if="hasCustomOverrides"
        type="button"
        class="shelf-reset"
        @click="onResetView"
      >
        恢复默认
      </button>
    </div>

    <div v-if="includeMarkSelector" class="shelf-group">
      <span class="shelf-label">图表类型</span>
      <div class="mark-grid" role="group" aria-label="图表类型">
        <button
          v-for="item in markItems"
          :key="item.mark"
          type="button"
          class="mark-tile"
          :class="{ active: item.mark === activeMark }"
          :disabled="!item.enabled"
          :aria-pressed="item.mark === activeMark"
          :title="item.reason || item.label"
          @click="onSelectMark(item.mark)"
        >
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true">
            <path :d="MARK_GLYPHS[item.mark]" stroke-linecap="round" stroke-linejoin="round" />
          </svg>
          <span>{{ item.label }}</span>
        </button>
      </div>
    </div>

    <div v-if="showXControl || showYControl || colorCandidates.length > 0" class="shelf-group">
      <span class="shelf-label">字段映射</span>

      <label v-if="showXControl" class="shelf-field">
        <span class="field-tag">X 轴</span>
        <select
          :value="currentX"
          :disabled="xCandidates.length <= 1"
          aria-label="X轴字段"
          @change="onChangeX"
        >
          <option v-for="col in xCandidates" :key="col.key" :value="col.key">
            {{ col.label }}
          </option>
        </select>
      </label>

      <label v-if="showYControl" class="shelf-field">
        <span class="field-tag">Y 轴</span>
        <select
          :value="currentY"
          :disabled="measureCols.length <= 1"
          aria-label="Y轴字段"
          @change="onChangeY"
        >
          <option v-for="col in measureCols" :key="col.key" :value="col.key">
            {{ col.unit ? `${col.label} (${col.unit === 'ratio' ? '%' : col.unit})` : col.label }}
          </option>
        </select>
      </label>

      <label v-if="colorCandidates.length > 0 && activeMark !== 'kpi' && activeMark !== 'table'" class="shelf-field">
        <span class="field-tag">分组</span>
        <select :value="currentColor" aria-label="分组字段" @change="onChangeColor">
          <option value="">不分组</option>
          <option v-for="col in colorCandidates" :key="col.key" :value="col.key">
            {{ col.label }}
          </option>
        </select>
      </label>
    </div>

    <div v-if="showSort || showTopN || showFaultToggle" class="shelf-group">
      <span class="shelf-label">排序与标注</span>

      <label v-if="showSort" class="shelf-field">
        <span class="field-tag">排序</span>
        <select :value="currentSort" aria-label="排序方式" @change="onChangeSort">
          <option value="none">默认顺序</option>
          <option value="desc">从高到低</option>
          <option value="asc">从低到高</option>
        </select>
      </label>

      <label v-if="showTopN" class="shelf-field">
        <span class="field-tag">TopN</span>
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
        class="shelf-fault-toggle"
        :class="{ active: faultEnabled }"
        :aria-pressed="faultEnabled"
        @click="onToggleFault"
      >
        <span class="fault-dot" aria-hidden="true" />
        <span>故障窗口标注</span>
        <small>{{ faultEnabled ? '开' : '关' }}</small>
      </button>
    </div>
  </aside>

  <div v-else-if="showAnyControl" class="quick-config bar" aria-label="图表字段与视图配置">
    <label v-if="includeMarkSelector" class="cfg-item">
      <span>图表</span>
      <select :value="activeMark" aria-label="图表类型" @change="onChangeMarkSelect">
        <option
          v-for="item in markItems"
          :key="item.mark"
          :value="item.mark"
          :disabled="!item.enabled"
        >
          {{ item.label }}
        </option>
      </select>
    </label>

    <label v-if="activeMark !== 'kpi' && xCandidates.length > 1" class="cfg-item">
      <span>X轴</span>
      <select :value="currentX" aria-label="X轴字段" @change="onChangeX">
        <option v-for="col in xCandidates" :key="col.key" :value="col.key">
          {{ col.label }}
        </option>
      </select>
    </label>

    <label v-if="activeMark !== 'kpi' && measureCols.length > 1" class="cfg-item">
      <span>Y轴</span>
      <select :value="currentY" aria-label="Y轴字段" @change="onChangeY">
        <option v-for="col in measureCols" :key="col.key" :value="col.key">
          {{ col.label }}
        </option>
      </select>
    </label>

    <label v-if="activeMark !== 'kpi' && colorCandidates.length > 0" class="cfg-item">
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
/* Compact horizontal toolbar mode (< 1440px & legacy ResultView) */
.quick-config.bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding: 6px 10px;
  margin-bottom: 6px;
  border-radius: 6px;
  background: #f5f7f4;
  border: 1px solid #d9e0db;
}
.cfg-item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12px;
  color: #536865;
}
.cfg-item select {
  font-size: 12px;
  padding: 2px 6px;
  min-height: 25px;
  border-radius: 4px;
  border: 1px solid #d5ded9;
  background: #fffefa;
  color: #192f32;
}
.cfg-item select:hover {
  border-color: #75b9ad;
  background: #fffefa;
  color: #192f32;
}
.fault-toggle {
  font-size: 12px;
  padding: 2px 9px;
  min-height: 25px;
  border-radius: 4px;
  border: 1px solid #d5ded9;
  background: #fffefa;
  color: #536865;
}
.fault-toggle:not(:disabled):hover {
  border-color: #ba6429;
  background: #fff8f2;
  color: #9a5219;
}
.fault-toggle.active,
.fault-toggle.active:not(:disabled):hover {
  border-color: #ba6429;
  background: #fdf2ee;
  color: #9a5219;
}

/* Data Formulator-style vertical encoding shelf mode (>= 1440px) */
.quick-config.shelf {
  width: 224px;
  min-width: 224px;
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 12px;
  border-left: 1px solid #d9e0db;
  background: #f7f9f6;
  color: #192f32;
  font-size: 12px;
}
.shelf-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding-bottom: 8px;
  border-bottom: 1px solid #dfe6e2;
}
.shelf-title {
  font-size: 12px;
  font-weight: 600;
  color: #294a47;
  letter-spacing: 0.02em;
}
.shelf-reset {
  font-size: 11px;
  padding: 2px 6px;
  border-radius: 4px;
  color: #637baa;
  border: 1px solid transparent;
}
.shelf-reset:not(:disabled):hover {
  background: #eef2f8;
  border-color: #cad5e8;
  color: #455d8c;
}
.shelf-group {
  display: flex;
  flex-direction: column;
  gap: 7px;
}
.shelf-label {
  font-size: 11px;
  font-weight: 600;
  color: #617575;
}
.mark-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 5px;
}
.mark-tile {
  display: inline-flex;
  align-items: center;
  justify-content: flex-start;
  gap: 5px;
  padding: 5px 7px;
  min-height: 28px;
  border-radius: 5px;
  border: 1px solid #d9e0db;
  background: #fffefa;
  color: #425957;
  font-size: 12px;
  font-weight: 500;
  white-space: nowrap;
}
.mark-tile svg {
  flex-shrink: 0;
  color: #617575;
}
.mark-tile:not(:disabled):hover {
  border-color: #75b9ad;
  background: #edf6f3;
  color: #087c78;
}
.mark-tile:not(:disabled):hover svg {
  color: #087c78;
}
.mark-tile.active,
.mark-tile.active:not(:disabled):hover {
  border-color: #087c78;
  background: #e6f4f0;
  color: #087c78;
  font-weight: 600;
}
.mark-tile.active svg {
  color: #087c78;
}
.mark-tile:disabled {
  opacity: 0.42;
  cursor: not-allowed;
  background: #f2f4f1;
  color: #7d8f8c;
}
.shelf-field {
  display: grid;
  grid-template-columns: 38px minmax(0, 1fr);
  align-items: center;
  gap: 6px;
}
.field-tag {
  font-size: 11px;
  font-weight: 500;
  color: #536865;
  text-align: left;
  white-space: nowrap;
}
.shelf-field select {
  width: 100%;
  min-width: 0;
  font-size: 12px;
  padding: 4px 6px;
  min-height: 28px;
  border-radius: 5px;
  border: 1px solid #d5ded9;
  background: #fffefa;
  color: #192f32;
}
.shelf-field select:hover:not(:disabled) {
  border-color: #75b9ad;
  background: #fffefa;
  color: #192f32;
}
.shelf-field select:disabled {
  background: #f0f3f0;
  border-color: #dfe6e2;
  color: #49605d;
  cursor: default;
  opacity: 0.9;
}
.shelf-fault-toggle {
  display: flex;
  align-items: center;
  gap: 7px;
  width: 100%;
  padding: 6px 8px;
  border-radius: 5px;
  border: 1px solid #d5ded9;
  background: #fffefa;
  color: #536865;
  font-size: 12px;
  font-weight: 500;
}
.shelf-fault-toggle small {
  margin-left: auto;
  font-size: 11px;
  color: #6b7d7a;
}
.fault-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #bcc8c4;
  flex-shrink: 0;
}
.shelf-fault-toggle:not(:disabled):hover {
  border-color: #ba6429;
  background: #fff8f2;
  color: #9a5219;
}
.shelf-fault-toggle.active,
.shelf-fault-toggle.active:not(:disabled):hover {
  border-color: #ba6429;
  background: #fdf2ee;
  color: #9a5219;
}
.shelf-fault-toggle.active .fault-dot {
  background: #ba6429;
}
.shelf-fault-toggle.active small {
  color: #9a5219;
  font-weight: 600;
}
</style>
