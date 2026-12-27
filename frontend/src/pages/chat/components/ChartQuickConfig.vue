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
    layout?: 'bar' | 'shelf' | 'popover';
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

const isPopover = computed(() => props.layout === 'popover');
const isShelf = computed(() => props.layout === 'shelf');
const isRichPanel = computed(() => isPopover.value || isShelf.value);
const includeMarkSelector = computed(() =>
  props.showMarkSelector !== undefined ? props.showMarkSelector : isRichPanel.value,
);

const POPOVER_MARK_ORDER: ChartMark[] = [
  'line',
  'area',
  'bar',
  'bar_horizontal',
  'pie',
  'scatter',
  'kpi',
  'table',
];

const SHORT_MARK_LABELS: Record<ChartMark, string> = {
  line: '折线',
  area: '面积',
  bar: '柱状',
  bar_horizontal: '条形',
  pie: '饼环',
  scatter: '散点',
  kpi: '指标',
  table: '表格',
};

const markItems = computed(() => {
  const compat = getMarkCompatibility(props.table, props.spec);
  if (!isPopover.value) return compat;
  const byMark = new Map(compat.map((item) => [item.mark, item]));
  return POPOVER_MARK_ORDER.map((m) => byMark.get(m)).filter(
    (item): item is (typeof compat)[number] => Boolean(item),
  );
});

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
  return (currentX.value === 'slot' || currentX.value === 'time_label') && inferredDate === FAULT_WINDOW_RANGE.date;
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
  isRichPanel.value
    ? props.activeMark !== 'kpi' && props.activeMark !== 'table' && xCandidates.value.length > 0
    : xCandidates.value.length > 1,
);

const showYControl = computed(() =>
  isRichPanel.value
    ? props.activeMark !== 'table' && measureCols.value.length > 0
    : measureCols.value.length > 1,
);

const showColorControl = computed(
  () => colorCandidates.value.length > 0 && props.activeMark !== 'kpi' && props.activeMark !== 'table',
);

const hasFieldControls = computed(
  () => showXControl.value || showYControl.value || showColorControl.value || showSort.value || showTopN.value,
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
  if (isRichPanel.value) return markItems.value.length > 0;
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
  line: 'M4 17l5-6 4.5 3.5L20 7',
  area: 'M4 19v-4.5l5-5 4.5 3.2L20 6.5V19H4z',
  bar: 'M5 19v-7h3.2v7M10.4 19V5h3.2v14M15.8 19v-9.5H19V19',
  bar_horizontal: 'M4 5.5h11v3H4zM4 10.5h16v3H4zM4 15.5h8.5v3H4z',
  pie: 'M11.5 4a8 8 0 1 0 8 8h-8V4zM14 4.3a8 8 0 0 1 5.7 5.7H14V4.3z',
  scatter: 'M4 19h16M4 5v14M8.5 14.5h.01M11.5 9.5h.01M15 13h.01M18 7.5h.01',
  kpi: 'M4 6.5a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v11a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2v-11zM8 12h8M8 15.5h4.5',
  table: 'M4 6a1.5 1.5 0 0 1 1.5-1.5h13A1.5 1.5 0 0 1 20 6v12a1.5 1.5 0 0 1-1.5 1.5h-13A1.5 1.5 0 0 1 4 18V6zM4 10h16M9.5 10v9.5M15 10v9.5',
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
  <!-- Apple Frosted-Glass Floating Popover Inspector -->
  <div
    v-if="showAnyControl && isPopover"
    class="quick-config popover"
    role="dialog"
    aria-label="图表配置检查器"
    data-testid="chart-config-popover"
  >
    <div v-if="includeMarkSelector" class="pop-section">
      <div class="pop-head">
        <span class="pop-title">图表类型</span>
        <button
          v-if="hasCustomOverrides"
          type="button"
          class="pop-reset"
          @click="onResetView"
        >
          恢复默认
        </button>
      </div>

      <div class="mark-grid-4" role="group" aria-label="图表类型">
        <button
          v-for="item in markItems"
          :key="item.mark"
          type="button"
          class="mark-tile"
          :class="{ active: item.mark === activeMark }"
          :disabled="!item.enabled"
          :aria-pressed="item.mark === activeMark"
          :aria-label="item.label"
          :data-mark="item.mark"
          :title="item.reason || item.label"
          @click="onSelectMark(item.mark)"
        >
          <svg
            viewBox="0 0 24 24"
            width="18"
            height="18"
            :fill="item.mark === 'area' ? 'currentColor' : 'none'"
            :fill-opacity="item.mark === 'area' ? 0.16 : 0"
            stroke="currentColor"
            :stroke-width="item.mark === 'scatter' ? 2.2 : 1.75"
            aria-hidden="true"
          >
            <path :d="MARK_GLYPHS[item.mark]" stroke-linecap="round" stroke-linejoin="round" />
          </svg>
          <span class="tile-caption">{{ SHORT_MARK_LABELS[item.mark] }}</span>
        </button>
      </div>
    </div>

    <div v-if="hasFieldControls" class="pop-divider" />

    <div v-if="hasFieldControls" class="pop-section pop-fields">
      <label v-if="showXControl" class="pop-row">
        <span class="row-label">X 轴</span>
        <select
          class="apple-select"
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

      <label v-if="showYControl" class="pop-row">
        <span class="row-label">Y 轴</span>
        <select
          class="apple-select"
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

      <label v-if="showColorControl" class="pop-row">
        <span class="row-label">分组</span>
        <select
          class="apple-select"
          :value="currentColor"
          aria-label="分组字段"
          @change="onChangeColor"
        >
          <option value="">不分组</option>
          <option v-for="col in colorCandidates" :key="col.key" :value="col.key">
            {{ col.label }}
          </option>
        </select>
      </label>

      <label v-if="showSort" class="pop-row">
        <span class="row-label">排序方式</span>
        <select
          class="apple-select"
          :value="currentSort"
          aria-label="排序方式"
          @change="onChangeSort"
        >
          <option value="none">默认顺序</option>
          <option value="desc">从高到低</option>
          <option value="asc">从低到高</option>
        </select>
      </label>

      <label v-if="showTopN" class="pop-row">
        <span class="row-label">展示条数</span>
        <select
          class="apple-select"
          :value="currentTopN || 0"
          aria-label="展示条数"
          @change="onChangeTopN"
        >
          <option :value="0">全部 ({{ table.rows.length }})</option>
          <option :value="5">前 5</option>
          <option :value="10">前 10</option>
          <option :value="15">前 15</option>
        </select>
      </label>
    </div>

    <div v-if="showFaultToggle" class="pop-divider" />

    <div v-if="showFaultToggle" class="pop-switch-row">
      <div class="switch-copy">
        <span class="switch-title">故障窗口标注</span>
        <span class="switch-sub">17:00–20:00</span>
      </div>
      <button
        type="button"
        role="switch"
        class="apple-switch"
        :class="{ checked: faultEnabled }"
        :aria-checked="faultEnabled"
        aria-label="故障窗口标注"
        data-testid="fault-window-switch"
        @click="onToggleFault"
      >
        <span class="switch-knob" aria-hidden="true" />
      </button>
    </div>
  </div>

  <!-- Legacy Vertical Shelf Mode (preserved for external compatibility) -->
  <aside
    v-else-if="showAnyControl && isShelf"
    class="quick-config shelf"
    aria-label="图表字段与视图配置"
  >
    <div class="shelf-head">
      <span class="shelf-title">编码与视图</span>
      <button
        v-if="hasCustomOverrides"
        type="button"
        class="pop-reset"
        @click="onResetView"
      >
        恢复默认
      </button>
    </div>

    <div v-if="includeMarkSelector" class="shelf-group">
      <span class="shelf-label">图表类型</span>
      <div class="mark-grid-2" role="group" aria-label="图表类型">
        <button
          v-for="item in markItems"
          :key="item.mark"
          type="button"
          class="mark-tile shelf-tile"
          :class="{ active: item.mark === activeMark }"
          :disabled="!item.enabled"
          :aria-pressed="item.mark === activeMark"
          :data-mark="item.mark"
          :title="item.reason || item.label"
          @click="onSelectMark(item.mark)"
        >
          <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true">
            <path :d="MARK_GLYPHS[item.mark]" stroke-linecap="round" stroke-linejoin="round" />
          </svg>
          <span>{{ item.label }}</span>
        </button>
      </div>
    </div>

    <div v-if="showXControl || showYControl || showColorControl" class="shelf-group">
      <span class="shelf-label">字段映射</span>

      <label v-if="showXControl" class="shelf-field">
        <span class="field-tag">X 轴</span>
        <select
          class="apple-select"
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
          class="apple-select"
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

      <label v-if="showColorControl" class="shelf-field">
        <span class="field-tag">分组</span>
        <select class="apple-select" :value="currentColor" aria-label="分组字段" @change="onChangeColor">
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
        <select class="apple-select" :value="currentSort" aria-label="排序方式" @change="onChangeSort">
          <option value="none">默认顺序</option>
          <option value="desc">从高到低</option>
          <option value="asc">从低到高</option>
        </select>
      </label>

      <label v-if="showTopN" class="shelf-field">
        <span class="field-tag">TopN</span>
        <select class="apple-select" :value="currentTopN || 0" aria-label="展示条数" @change="onChangeTopN">
          <option :value="0">全部 ({{ table.rows.length }})</option>
          <option :value="5">前 5</option>
          <option :value="10">前 10</option>
          <option :value="15">前 15</option>
        </select>
      </label>

      <div v-if="showFaultToggle" class="pop-switch-row">
        <div class="switch-copy">
          <span class="switch-title">故障窗口标注</span>
          <span class="switch-sub">17:00–20:00</span>
        </div>
        <button
          type="button"
          role="switch"
          class="apple-switch"
          :class="{ checked: faultEnabled }"
          :aria-checked="faultEnabled"
          aria-label="故障窗口标注"
          @click="onToggleFault"
        >
          <span class="switch-knob" aria-hidden="true" />
        </button>
      </div>
    </div>
  </aside>

  <!-- Compact Horizontal Toolbar Mode (legacy ResultView compatibility) -->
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
/* Apple Frosted-Glass Floating Popover Inspector */
.quick-config.popover {
  width: 296px;
  max-width: calc(100vw - 32px);
  padding: 14px;
  border-radius: 16px;
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.1));
  background: var(--surface-popover, rgba(255, 254, 250, 0.92));
  backdrop-filter: blur(22px) saturate(180%);
  -webkit-backdrop-filter: blur(22px) saturate(180%);
  box-shadow: var(--shadow-popover, 0 12px 36px rgba(25, 47, 50, 0.12), 0 2px 8px rgba(25, 47, 50, 0.06));
  color: var(--ink, #192F32);
  display: flex;
  flex-direction: column;
  gap: 12px;
  font-family: var(--font-sans, -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Microsoft YaHei", sans-serif);
}

.pop-section {
  display: flex;
  flex-direction: column;
  gap: 9px;
}

.pop-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.pop-title {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--ink, #192F32);
}

.pop-reset {
  font-size: 11.5px;
  font-weight: 500;
  padding: 2px 7px;
  border-radius: 6px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--teal, #087C78);
  cursor: pointer;
}
.pop-reset:not(:disabled):hover {
  background: var(--teal-soft, rgba(8, 124, 120, 0.09));
}

.mark-grid-4 {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 7px;
}

.mark-tile {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 3px;
  padding: 7px 4px 6px;
  min-height: 52px;
  border-radius: 11px;
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  background: rgba(255, 254, 250, 0.88);
  color: var(--ink-sub, #3D5250);
  cursor: pointer;
  transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease, box-shadow 140ms ease;
}

.mark-tile svg {
  flex-shrink: 0;
  color: var(--ink-sub, #3D5250);
}

.tile-caption {
  font-size: 10.5px;
  font-weight: 500;
  line-height: 1.2;
  white-space: nowrap;
}

.mark-tile:not(:disabled):hover {
  border-color: rgba(8, 124, 120, 0.34);
  background: var(--teal-soft, rgba(8, 124, 120, 0.09));
  color: var(--teal, #087C78);
}

.mark-tile:not(:disabled):hover svg {
  color: var(--teal, #087C78);
}

.mark-tile.active,
.mark-tile.active:not(:disabled):hover {
  border-color: var(--teal, #087C78);
  background: var(--teal-soft, rgba(8, 124, 120, 0.1));
  color: var(--teal, #087C78);
  box-shadow: inset 0 0 0 0.5px var(--teal, #087C78);
}

.mark-tile.active svg {
  color: var(--teal, #087C78);
}

.mark-tile.active .tile-caption {
  font-weight: 600;
}

.mark-tile:disabled {
  opacity: 0.36;
  cursor: not-allowed;
  background: rgba(25, 47, 50, 0.04);
  border-color: rgba(25, 47, 50, 0.06);
}

.pop-divider {
  height: 1px;
  background: var(--rule-soft, rgba(25, 47, 50, 0.06));
  margin: 0 -2px;
}

.pop-fields {
  gap: 9px;
}

.pop-row {
  display: grid;
  grid-template-columns: 62px minmax(0, 1fr);
  align-items: center;
  gap: 10px;
}

.row-label {
  font-size: 13px;
  font-weight: 500;
  color: var(--ink, #192F32);
  white-space: nowrap;
}

.apple-select {
  width: 100%;
  min-width: 0;
  height: 32px;
  padding: 0 26px 0 10px;
  border-radius: 9px;
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.1));
  background-color: rgba(255, 254, 250, 0.95);
  background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 24 24' fill='none' stroke='%23617575' stroke-width='2.2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='m6 9 6 6 6-6'/%3E%3C/svg%3E");
  background-repeat: no-repeat;
  background-position: right 8px center;
  appearance: none;
  -webkit-appearance: none;
  font-size: 12.5px;
  font-weight: 500;
  color: var(--ink, #192F32);
  cursor: pointer;
  transition: border-color 140ms ease, box-shadow 140ms ease;
}

.apple-select:hover:not(:disabled) {
  border-color: rgba(8, 124, 120, 0.45);
}

.apple-select:focus-visible {
  outline: 2px solid var(--teal, #087C78);
  outline-offset: 1px;
  border-color: var(--teal, #087C78);
  box-shadow: 0 0 0 3px var(--teal-ring, rgba(8, 124, 120, 0.22));
}

.apple-select:disabled {
  background-color: var(--surface-subtle, #F0EFE9);
  color: var(--ink-muted, #617575);
  cursor: default;
  opacity: 0.9;
}

/* Authentic Apple Green Pill Switch */
.pop-switch-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.switch-copy {
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.switch-title {
  font-size: 13px;
  font-weight: 500;
  color: var(--ink, #192F32);
}

.switch-sub {
  font-size: 11.5px;
  color: var(--ink-muted, #617575);
  font-variant-numeric: tabular-nums;
}

.apple-switch {
  position: relative;
  width: 44px;
  height: 26px;
  padding: 2px;
  border-radius: 999px;
  border: none;
  background: #DEDCD4;
  cursor: pointer;
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  transition: background-color 180ms cubic-bezier(0.22, 1, 0.36, 1);
}

.apple-switch.checked {
  background: var(--apple-green, #34C759);
}

.apple-switch:focus-visible {
  outline: 2px solid var(--teal, #087C78);
  outline-offset: 2px;
}

.switch-knob {
  width: 22px;
  height: 22px;
  border-radius: 50%;
  background: #FFFFFF;
  box-shadow: 0 2px 5px rgba(25, 47, 50, 0.18), 0 0 1px rgba(25, 47, 50, 0.12);
  transform: translateX(0);
  transition: transform 180ms cubic-bezier(0.22, 1, 0.36, 1);
}

.apple-switch.checked .switch-knob {
  transform: translateX(18px);
}

/* Legacy compact bar mode (ResultView) */
.quick-config.bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding: 6px 10px;
  margin-bottom: 6px;
  border-radius: 10px;
  background: var(--rail-bg, #F7F6F1);
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
}
.cfg-item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12px;
  color: var(--ink-muted, #617575);
}
.cfg-item select {
  font-size: 12px;
  padding: 2px 7px;
  min-height: 26px;
  border-radius: 7px;
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.1));
  background: var(--card-bg, #FFFEFA);
  color: var(--ink, #192F32);
}
.fault-toggle {
  font-size: 12px;
  padding: 2px 10px;
  min-height: 26px;
  border-radius: 999px;
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.1));
  background: var(--card-bg, #FFFEFA);
  color: var(--ink-sub, #3D5250);
}
.fault-toggle.active {
  border-color: rgba(217, 56, 41, 0.35);
  background: var(--fault-bg, rgba(255, 59, 48, 0.08));
  color: var(--fault-ink, #D93829);
}

/* Legacy shelf mode */
.quick-config.shelf {
  width: 224px;
  min-width: 224px;
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 12px;
  border-left: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  background: var(--rail-bg, #F7F6F1);
  color: var(--ink, #192F32);
  font-size: 12px;
}
.shelf-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--rule-soft, rgba(25, 47, 50, 0.06));
}
.shelf-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink, #192F32);
}
.shelf-group {
  display: flex;
  flex-direction: column;
  gap: 7px;
}
.shelf-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--ink-muted, #617575);
}
.mark-grid-2 {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 6px;
}
.shelf-tile {
  flex-direction: row;
  justify-content: flex-start;
  min-height: 30px;
  padding: 5px 8px;
  border-radius: 8px;
  gap: 6px;
  font-size: 12px;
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
  color: var(--ink-muted, #617575);
  white-space: nowrap;
}

@media (prefers-reduced-motion: reduce) {
  .apple-switch,
  .switch-knob,
  .mark-tile,
  .apple-select {
    transition: none;
  }
}
</style>
