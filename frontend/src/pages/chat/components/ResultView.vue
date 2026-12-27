<script setup lang="ts">
import { computed, ref } from 'vue';
import type { ChartMark, ChatTurnData } from '@/api/models';
import { destination } from '@/stores/dashboard';
import Icon from '@/components/layout/Icon.vue';
import { getMarkCompatibility, resolveDefaultMark } from '../charting/compat';
import { exportChartPng, exportTableCsv } from '../charting/export';
import { normalizeSpec } from '../charting/spec';
import type { ChartViewConfig } from '../charting/transform';
import ChartCanvas, { type DatumClickPayload } from './ChartCanvas.vue';
import ChartQuickConfig from './ChartQuickConfig.vue';
import ChartVariantStrip from './ChartVariantStrip.vue';
import DataTable from './DataTable.vue';
import KpiCard from './KpiCard.vue';

const props = withDefaults(
  defineProps<{
    result: ChatTurnData;
    view?: ChartViewConfig;
    favorite: boolean;
    canFavorite: boolean;
    date?: string;
    studio?: boolean;
  }>(),
  {
    studio: false,
  },
);

const emit = defineEmits<{
  (e: 'update-view', patch: ChartViewConfig): void;
  (e: 'toggle-favorite'): void;
  (e: 'use-sample'): void;
  (e: 'datum-click', payload: DatumClickPayload): void;
}>();

const canvasRef = ref<InstanceType<typeof ChartCanvas> | null>(null);

const normalized = computed(() => normalizeSpec(props.result));
const table = computed(() => normalized.value.table);
const spec = computed(() => normalized.value.spec);

const activeMark = computed<ChartMark>(() => {
  const compat = getMarkCompatibility(table.value, spec.value);
  if (props.view?.mark) {
    const matched = compat.find((item) => item.mark === props.view?.mark);
    if (matched?.enabled) return matched.mark;
  }
  return resolveDefaultMark(table.value, spec.value);
});

const hasVisualData = computed(
  () => props.result.chart_type !== 'none' && (table.value.rows.length > 0 || Boolean(props.result.chart)),
);

const canExportPng = computed(
  () => hasVisualData.value && activeMark.value !== 'kpi' && activeMark.value !== 'table',
);

const canExportCsv = computed(() => table.value.rows.length > 0 && table.value.columns.length > 0);

const displayUnit = computed(() => {
  const u = spec.value.unit;
  if (!u) return '';
  return u === 'ratio' ? '%' : u;
});

function onSelectMark(mark: ChartMark) {
  emit('update-view', { mark });
}

function onUpdateView(patch: ChartViewConfig) {
  emit('update-view', patch);
}

function onExportPng() {
  const instance = canvasRef.value?.getInstance();
  const baseName = (spec.value.title || 'evcharging-chart').replace(/[\\/:*?"<>|]/g, '_');
  exportChartPng(instance, `${baseName}.png`);
}

function onExportCsv() {
  const baseName = (spec.value.title || 'evcharging-data').replace(/[\\/:*?"<>|]/g, '_');
  exportTableCsv(table.value, `${baseName}.csv`);
}
</script>

<template>
  <div class="result-view">
    <div v-if="hasVisualData" class="result-chart">
      <div class="chart-header">
        <p class="chart-title">
          {{ spec.title || '查询结果'
          }}<span v-if="activeMark !== 'kpi' && displayUnit"> · {{ displayUnit }}</span>
        </p>
        <div v-if="canExportPng || canExportCsv" class="export-actions">
          <button
            v-if="canExportPng"
            type="button"
            class="export-btn"
            title="导出 PNG 图片"
            @click="onExportPng"
          >
            导出 PNG
          </button>
          <button
            v-if="canExportCsv"
            type="button"
            class="export-btn"
            title="导出 CSV 表格"
            @click="onExportCsv"
          >
            导出 CSV
          </button>
        </div>
      </div>

      <ChartVariantStrip
        v-if="table.rows.length > 0"
        :table="table"
        :spec="spec"
        :active-mark="activeMark"
        @select="onSelectMark"
      />

      <ChartQuickConfig
        :table="table"
        :spec="spec"
        :active-mark="activeMark"
        :view="view"
        :date="date"
        @update="onUpdateView"
      />

      <KpiCard
        v-if="activeMark === 'kpi'"
        :table="table"
        :spec="spec"
        :view="view"
      />
      <DataTable
        v-else-if="activeMark === 'table'"
        :table="table"
        :spec="spec"
        :view="view"
      />
      <ChartCanvas
        v-else
        ref="canvasRef"
        :table="table"
        :spec="spec"
        :view="view"
        :date="date"
        :studio="studio"
        @datum-click="emit('datum-click', $event)"
      />
    </div>

    <div class="result-actions">
      <RouterLink v-if="result.link" class="locate" :to="destination(result.link)">
        <Icon name="pin" :size="15" />定位到大屏
      </RouterLink>
      <button
        v-if="canFavorite"
        type="button"
        class="favorite"
        :class="{ saved: favorite }"
        :aria-pressed="favorite"
        @click="emit('toggle-favorite')"
      >
        <Icon name="save" :size="15" />{{ favorite ? '已收藏' : '收藏' }}
      </button>
      <button v-else type="button" class="sample-ask" @click="emit('use-sample')">
        <Icon name="forward" :size="15" />用此示例提问
      </button>
      <div v-if="result.sources?.length" class="sources">
        <Icon name="database" :size="14" />
        <span v-for="(source, i) in result.sources" :key="i">
          {{ source.name }} · {{ source.mode }}
        </span>
      </div>
    </div>
  </div>
</template>

<style scoped>
.result-chart {
  padding: 10px 12px 12px;
  margin: 8px 0 12px;
  color: #192f32;
  background: #fffefa;
  border: 1px solid #e2e8e3;
  border-radius: 8px;
  overflow: auto;
}
.chart-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.chart-title {
  font-size: 13px;
  font-weight: 600;
  line-height: 1.55;
  color: #294a47;
}
.chart-title span {
  color: #667c79;
  font-weight: 400;
}
.export-actions {
  display: flex;
  align-items: center;
  gap: 6px;
}
.export-btn {
  font-size: 11px;
  padding: 2px 8px;
  min-height: 24px;
  border-radius: 5px;
  border: 1px solid #d9e0db;
  background: #faf9f5;
  color: #425957;
}
.export-btn:hover {
  border-color: #75b9ad;
  color: #087c78;
  background: #edf6f3;
}
.result-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin: 10px 0;
}
.result-actions button {
  display: flex;
  align-items: center;
  gap: 6px;
  border: 1px solid #d9e0db;
  padding: 4px 10px;
  border-radius: 6px;
  font-size: 13px;
  color: #425957;
  min-height: 29px;
}
.result-actions .locate {
  display: flex;
  align-items: center;
  gap: 6px;
  border: 1px solid #c8dfd9;
  padding: 4px 10px;
  border-radius: 6px;
  background: #edf7f4;
  color: #087c78;
  font-size: 13px;
  min-height: 29px;
}
.result-actions .locate:hover {
  background: #dcefe9;
}
.result-actions .saved {
  color: #89662b;
  background: #fffaee;
  border-color: #ecdab5;
}
.result-actions .saved :deep(svg) {
  fill: #eed69f;
}
.sources {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  margin-left: auto;
  font-size: 12px;
  color: #607270;
  overflow-wrap: anywhere;
  gap: 5px;
}
</style>
