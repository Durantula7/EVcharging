<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import {
  format,
  timeLabel,
  type Card,
  type ChartMark,
  type ChartSpec,
  type ChatLink,
  type ChatMode,
  type ChatTurnData,
  type KpiHighlight,
  type Overview,
  type ResultTable,
  type Screen,
} from '@/api/models';
import Icon from '@/components/layout/Icon.vue';
import { useDismissible } from '@/composables/useDismissible';
import { humanizeClockText } from '../charting/clockFormat';
import { getMarkCompatibility, resolveDefaultMark } from '../charting/compat';
import { exportChartPng, exportTableCsv } from '../charting/export';
import {
  computeKpiHighlights,
  extractBaselineFallbackNote,
  formatKpiSub,
  isUncertifiedResult,
} from '../charting/highlights';
import { normalizeSpec } from '../charting/spec';
import type { ChartViewConfig } from '../charting/transform';
import ChartCanvas, { type DatumClickPayload } from './ChartCanvas.vue';
import ChartQuickConfig from './ChartQuickConfig.vue';
import DataTable from './DataTable.vue';
import KpiCard from './KpiCard.vue';
import WorkbenchEvidence, { type EvidenceTab } from './WorkbenchEvidence.vue';
import WorkbenchWelcome, { type WelcomeOverviewItem } from './WorkbenchWelcome.vue';

export type WorkbenchTurn = {
  id: string;
  question: string;
  result: ChatTurnData;
  date?: string;
  mode?: ChatMode | 'mock' | string;
  favorite?: boolean;
  time?: string;
  view?: ChartViewConfig;
};

export type PendingPartialVisual = {
  table?: ResultTable | null;
  chart_spec?: ChartSpec | null;
  answer?: string;
  question?: string;
};

export type MapOverridePayload = {
  page?: Screen;
  date?: string;
  district?: string;
  focus?: string;
  street?: string;
  grid_id?: string;
  slot?: number;
  metric?: string;
};

const OVERVIEW_KEYS: ReadonlyArray<readonly [string, string]> = [
  ['grid_count', '网格总数'],
  ['pile_count', '充电桩数'],
  ['energy_kwh', '日充电量'],
  ['load_ratio', '日均负载率'],
];

const props = withDefaults(
  defineProps<{
    visualTurn: WorkbenchTurn | null;
    focusedTurn?: WorkbenchTurn | null;
    isFallbackVisual?: boolean;
    pendingPartial?: PendingPartialVisual | null;
    isStreaming?: boolean;
    overview?: Overview | Record<string, Card> | Card[] | null;
    overviewPending?: boolean;
    overviewError?: string;
    date?: string;
    mode?: string;
    isFavorite?: boolean;
    mapOverride?: MapOverridePayload | null;
    mockEnabled?: boolean;
  }>(),
  {
    focusedTurn: null,
    isFallbackVisual: false,
    pendingPartial: null,
    isStreaming: false,
    overview: null,
    overviewPending: false,
    overviewError: '',
    date: '2026-09-07',
    mode: 'auto',
    isFavorite: undefined,
    mapOverride: null,
    mockEnabled: false,
  },
);

const emit = defineEmits<{
  (e: 'ask', question: string): void;
  (e: 'updateView', patch: Partial<ChartViewConfig>): void;
  (e: 'toggleFavorite', turnId: string): void;
  (e: 'jumpDashboard', turn: WorkbenchTurn): void;
  (e: 'chartPointSelect', payload: DatumClickPayload): void;
  (e: 'retryOverview'): void;
}>();

const canvasRef = ref<InstanceType<typeof ChartCanvas> | null>(null);
const configAnchorRef = ref<HTMLElement>();
const configBtnRef = ref<HTMLButtonElement>();
const exportAnchorRef = ref<HTMLElement>();
const exportBtnRef = ref<HTMLButtonElement>();

const initialTab = (): EvidenceTab => {
  const output = props.visualTurn?.result.outputs?.[0];
  if (!output) return 'map';
  return output.status === 'ok' ? 'table' : 'evidence';
};
const activeTab = ref<EvidenceTab>(initialTab());
const configOpen = ref(false);
const exportMenuOpen = ref(false);
const partialLocalView = ref<ChartViewConfig | undefined>(undefined);

useDismissible({
  open: configOpen,
  container: configAnchorRef,
  onDismiss: () => {
    configOpen.value = false;
  },
  restoreFocusTo: configBtnRef,
});

useDismissible({
  open: exportMenuOpen,
  container: exportAnchorRef,
  onDismiss: () => {
    exportMenuOpen.value = false;
  },
  restoreFocusTo: exportBtnRef,
});

function closePopovers() {
  configOpen.value = false;
  exportMenuOpen.value = false;
}

watch(
  () => props.pendingPartial,
  (val) => {
    if (!val) partialLocalView.value = undefined;
  },
);

watch(
  [() => props.visualTurn?.id, () => props.visualTurn?.result.outputs?.[0]?.output_id],
  () => {
    closePopovers();
    activeTab.value = initialTab();
  },
);

const hasPendingVisual = computed(() => {
  const p = props.pendingPartial;
  if (!p) return false;
  return Boolean((p.table && (p.table.rows.length > 0 || p.table.columns.length > 0)) || p.chart_spec);
});

watch(hasPendingVisual, (next, prev) => {
  if (next && !prev) {
    activeTab.value = 'map';
  }
});

const showWelcome = computed(() => !hasPendingVisual.value && !props.visualTurn);

const activeResult = computed<ChatTurnData | null>(() => {
  if (hasPendingVisual.value && props.pendingPartial) {
    return {
      answer: props.pendingPartial.answer || '',
      link: null,
      sources: [],
      trace: [],
      mode: props.mode === 'strict' ? 'strict' : 'auto',
      table: props.pendingPartial.table ?? null,
      chart_spec: props.pendingPartial.chart_spec ?? null,
    };
  }
  return props.visualTurn?.result ?? null;
});

const effectiveDate = computed(() => props.visualTurn?.date || props.date || '2026-09-07');

const effectiveView = computed<ChartViewConfig | undefined>(() =>
  hasPendingVisual.value ? partialLocalView.value : props.visualTurn?.view,
);

const normalized = computed(() =>
  activeResult.value
    ? normalizeSpec(activeResult.value)
    : {
        table: { columns: [], rows: [], row_count: 0, truncated: false } as ResultTable,
        spec: {
          mark: 'table' as ChartMark,
          encoding: { x: null, y: null, color: null },
          sort: 'none' as const,
          top_n: null,
          unit: '',
          title: '',
          highlights: [],
          alternatives: [],
        } as ChartSpec,
      },
);

const table = computed(() => normalized.value.table);
const spec = computed(() => normalized.value.spec);

const markCompatList = computed(() => getMarkCompatibility(table.value, spec.value));

const markCompatMap = computed(
  () => new Map(markCompatList.value.map((item) => [item.mark, item])),
);

const activeMark = computed<ChartMark>(() => {
  if (effectiveView.value?.mark) {
    const matched = markCompatMap.value.get(effectiveView.value.mark);
    if (matched?.enabled) return matched.mark;
  }
  return resolveDefaultMark(table.value, spec.value);
});

const quickMarkSegments = computed(() => {
  const lineInfo = markCompatMap.value.get('line');
  const areaInfo = markCompatMap.value.get('area');
  const barV = markCompatMap.value.get('bar');
  const barH = markCompatMap.value.get('bar_horizontal');
  const tableInfo = markCompatMap.value.get('table');

  const preferredBarMark: ChartMark =
    activeMark.value === 'bar'
      ? 'bar'
      : activeMark.value === 'bar_horizontal'
        ? 'bar_horizontal'
        : spec.value.mark === 'bar_horizontal' && barH?.enabled
          ? 'bar_horizontal'
          : spec.value.mark === 'bar' && barV?.enabled
            ? 'bar'
            : barH?.isDefault && barH.enabled
              ? 'bar_horizontal'
              : barV?.enabled
                ? 'bar'
                : 'bar_horizontal';

  const barEnabled = Boolean(barV?.enabled || barH?.enabled);
  const barReason = barEnabled ? undefined : barV?.reason || barH?.reason || '当前数据不支持柱状图';

  return [
    {
      key: 'line',
      label: '折线',
      mark: 'line' as ChartMark,
      active: activeMark.value === 'line',
      enabled: Boolean(lineInfo?.enabled),
      title: lineInfo?.reason || '折线图',
    },
    {
      key: 'area',
      label: '面积',
      mark: 'area' as ChartMark,
      active: activeMark.value === 'area',
      enabled: Boolean(areaInfo?.enabled),
      title: areaInfo?.reason || '面积图',
    },
    {
      key: 'bar',
      label: '柱状',
      mark: preferredBarMark,
      active: activeMark.value === 'bar' || activeMark.value === 'bar_horizontal',
      enabled: barEnabled,
      title: barReason || (preferredBarMark === 'bar_horizontal' ? '条形图' : '柱状图'),
    },
    {
      key: 'table',
      label: '表格',
      mark: 'table' as ChartMark,
      active: activeMark.value === 'table',
      enabled: Boolean(tableInfo?.enabled),
      title: tableInfo?.reason || '数据表',
    },
  ];
});

const hasVisualData = computed(() => {
  if (!activeResult.value) return false;
  return (
    activeResult.value.chart_type !== 'none' &&
    (table.value.rows.length > 0 || Boolean(activeResult.value.chart))
  );
});

const chartTitle = computed(() => {
  if (spec.value.title) return spec.value.title;
  if (hasPendingVisual.value && props.pendingPartial?.question) return props.pendingPartial.question;
  return props.visualTurn?.question || '分析结果';
});

const displayUnit = computed(() => {
  const u = spec.value.unit;
  if (!u) return '';
  return u === 'ratio' ? '%' : u;
});

const isUncertified = computed(() => isUncertifiedResult(activeResult.value));

const baselineFallbackNote = computed(() => extractBaselineFallbackNote(activeResult.value));

const conclusionText = computed(() => {
  const raw = hasPendingVisual.value
    ? props.pendingPartial?.answer?.trim() || ''
    : props.visualTurn?.result.answer?.trim() || '';
  return humanizeClockText(raw);
});

const showBaselineNoteDetail = computed(() => {
  if (!baselineFallbackNote.value || hasPendingVisual.value) return false;
  return !conclusionText.value.includes('均值基线');
});

const canExportPng = computed(
  () => hasVisualData.value && activeMark.value !== 'kpi' && activeMark.value !== 'table',
);

const canExportCsv = computed(
  () => table.value.rows.length > 0 && table.value.columns.length > 0,
);

const rawDetailSpec = computed<ChartSpec>(() => ({
  ...spec.value,
  encoding: { x: spec.value.encoding?.x ?? null, y: spec.value.encoding?.y ?? null, color: null },
  top_n: null,
}));

const rawDetailView = computed<ChartViewConfig | undefined>(() =>
  effectiveView.value?.sort ? { sort: effectiveView.value.sort } : undefined,
);

const kpiHighlights = computed<KpiHighlight[]>(() =>
  computeKpiHighlights({
    result: activeResult.value,
    table: table.value,
    spec: spec.value,
    view: effectiveView.value,
  }),
);

const showStreamingSkeleton = computed(() => hasPendingVisual.value && !conclusionText.value);

const resolvedFavorite = computed(() =>
  props.isFavorite !== undefined ? props.isFavorite : Boolean(props.visualTurn?.favorite),
);

const effectiveMapLink = computed<ChatLink | undefined>(() => {
  const base = hasPendingVisual.value ? null : (props.visualTurn?.result.link ?? null);
  const ov = props.mapOverride ?? null;
  if (!base && !ov) return undefined;

  const hasSpatialOverride = Boolean(ov?.district || ov?.focus || ov?.street || ov?.grid_id);
  const focus = ov?.focus ?? ov?.district ?? base?.focus;
  const street =
    ov?.street !== undefined
      ? ov.street
      : ov?.district || ov?.focus
        ? undefined
        : base?.street;
  const gridId =
    ov?.grid_id !== undefined
      ? ov.grid_id
      : hasSpatialOverride
        ? undefined
        : base?.grid_id;

  return {
    page: ov?.page ?? base?.page ?? 'history',
    date: ov?.date ?? base?.date ?? effectiveDate.value,
    slot: ov?.slot !== undefined ? ov.slot : base?.slot,
    focus,
    street,
    grid_id: gridId,
    metric: ov?.metric ?? base?.metric,
  };
});

const mapFocusSummary = computed(() => {
  const ov = props.mapOverride;
  if (!ov) return '';
  const parts: string[] = [];
  if (ov.focus || ov.district) parts.push(ov.focus || ov.district || '');
  if (ov.street) parts.push(ov.street);
  if (ov.grid_id) parts.push(`网格 ${ov.grid_id}`);
  if (ov.slot !== undefined) parts.push(timeLabel(ov.slot));
  return parts.filter(Boolean).join(' · ');
});

const evidenceFooterText = computed(() => {
  const res = activeResult.value;
  if (!res) return '';
  const firstSource = res.sources?.[0];
  const rawTable = res.semantic?.tables?.[0] || firstSource?.name || '';
  const primaryTable = rawTable.replace(/^cpw_app\./, '');
  const resolvedMode = firstSource?.mode || res.mode || props.mode || '';
  const rowCount = table.value.row_count || table.value.rows.length;
  const parts = [primaryTable, resolvedMode, rowCount > 0 ? `${rowCount} 行` : ''].filter(Boolean);
  return parts.join(' · ');
});

const overviewMap = computed<Record<string, Card>>(() => {
  const ov = props.overview;
  if (!ov) return {};
  if (Array.isArray(ov)) {
    return Object.fromEntries(ov.map((item) => [item.key, item]));
  }
  if ('kpis' in ov && Array.isArray((ov as Overview).kpis)) {
    return Object.fromEntries((ov as Overview).kpis.map((item) => [item.key, item]));
  }
  return ov as Record<string, Card>;
});

const overviewItems = computed<WelcomeOverviewItem[]>(() =>
  OVERVIEW_KEYS.map(([key, label]) => {
    const card = overviewMap.value[key];
    return {
      key,
      label,
      value: card ? format(card.value, card.unit, 0) : '—',
      unit: card?.unit && card.unit !== 'ratio' ? card.unit : '',
      formula: card?.formula || '',
    };
  }),
);

function onToggleConfig() {
  exportMenuOpen.value = false;
  configOpen.value = !configOpen.value;
}

function onToggleExportMenu() {
  configOpen.value = false;
  exportMenuOpen.value = !exportMenuOpen.value;
}

function onUpdateView(patch: Partial<ChartViewConfig>) {
  if (hasPendingVisual.value) {
    partialLocalView.value = {
      ...partialLocalView.value,
      ...patch,
      encoding: patch.encoding
        ? { ...partialLocalView.value?.encoding, ...patch.encoding }
        : partialLocalView.value?.encoding,
    };
    return;
  }
  emit('updateView', patch);
}

function onSelectQuickMark(mark: ChartMark) {
  onUpdateView({ mark });
}

function onExportPng() {
  exportMenuOpen.value = false;
  const instance = canvasRef.value?.getInstance();
  const baseName = (chartTitle.value || 'evcharging-chart').replace(/[\\/:*?"<>|]/g, '_');
  exportChartPng(instance, `${baseName}.png`);
}

function onExportCsv() {
  exportMenuOpen.value = false;
  const baseName = (chartTitle.value || 'evcharging-data').replace(/[\\/:*?"<>|]/g, '_');
  exportTableCsv(table.value, `${baseName}.csv`);
}

function onChartPointSelect(payload: DatumClickPayload) {
  emit('chartPointSelect', payload);
}

function onToggleFavorite() {
  if (!props.visualTurn) return;
  emit('toggleFavorite', props.visualTurn.id);
}

function onJumpDashboard() {
  if (!props.visualTurn) return;
  emit('jumpDashboard', props.visualTurn);
}
</script>

<template>
  <section class="result-workbench" aria-label="可视化与证据工作台">
    <!-- Empty / Welcome Canvas -->
    <WorkbenchWelcome
      v-if="showWelcome"
      :effective-date="effectiveDate"
      :overview-items="overviewItems"
      :is-streaming="isStreaming"
      :overview-pending="overviewPending"
      :overview-error="overviewError"
      @ask="emit('ask', $event)"
      @retry-overview="emit('retryOverview')"
    />

    <!-- Active / Streaming Apple Workbench -->
    <div v-else class="studio-shell wb-enter">
      <div class="studio-scroll">
        <!-- 1. Hero Full-Width Chart Floating Card -->
        <section v-if="hasVisualData || !activeResult?.outputs?.length" class="studio-card apple-card" aria-label="主图表工作室">
          <header class="studio-header">
            <div class="header-title-wrap">
              <h3 class="studio-title">
                {{ chartTitle }}
                <span v-if="activeMark !== 'kpi' && displayUnit" class="title-unit">
                  {{ displayUnit }}
                </span>
              </h3>
              <div class="header-badges">
                <span v-if="hasPendingVisual" class="badge badge-live">
                  <span class="badge-dot" aria-hidden="true" />
                  实时图表预览
                </span>
                <span
                  v-else
                  class="badge"
                  :class="isUncertified ? 'badge-amber' : 'badge-teal'"
                >
                  <span class="badge-dot" aria-hidden="true" />
                  {{ isUncertified ? 'AI 生成 SQL' : activeResult?.semantic?.certified ? '认证口径' : '查询记录' }}
                </span>
                <span
                  v-if="baselineFallbackNote && !hasPendingVisual"
                  class="badge badge-baseline"
                  :title="baselineFallbackNote"
                  data-testid="baseline-fallback-badge"
                >
                  降级历史均值基线
                </span>
                <span
                  v-if="isFallbackVisual && !hasPendingVisual"
                  class="badge badge-fallback"
                >
                  当前保留上一轮分析图表
                </span>
                <span
                  v-else-if="isStreaming && !hasPendingVisual"
                  class="badge badge-syncing"
                >
                  正在执行新一轮查询…
                </span>
              </div>
            </div>

            <div class="header-controls">
              <!-- Apple Segmented Control: 4 Quick Marks -->
              <div
                v-if="hasVisualData"
                class="apple-segmented mark-segmented"
                role="group"
                aria-label="快速切换图表类型"
                data-testid="quick-mark-segmented"
              >
                <button
                  v-for="seg in quickMarkSegments"
                  :key="seg.key"
                  type="button"
                  class="seg-btn"
                  :class="{ active: seg.active }"
                  :disabled="!seg.enabled"
                  :aria-pressed="seg.active"
                  :data-mark-quick="seg.key"
                  :title="seg.title"
                  @click="onSelectQuickMark(seg.mark)"
                >
                  {{ seg.label }}
                </button>
              </div>

              <!-- Floating Frosted-Glass Config Inspector Trigger + Popover -->
              <div
                v-if="hasVisualData"
                ref="configAnchorRef"
                class="popover-anchor config-popover-anchor"
              >
                <button
                  ref="configBtnRef"
                  type="button"
                  class="tool-btn config-toggle"
                  :class="{ active: configOpen }"
                  :aria-expanded="configOpen"
                  aria-haspopup="dialog"
                  aria-label="图表配置"
                  data-testid="config-popover-btn"
                  @click="onToggleConfig"
                >
                  <svg
                    viewBox="0 0 24 24"
                    width="14"
                    height="14"
                    fill="none"
                    stroke="currentColor"
                    stroke-width="1.8"
                    stroke-linecap="round"
                    stroke-linejoin="round"
                    aria-hidden="true"
                  >
                    <circle cx="12" cy="12" r="3" />
                    <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33h.08a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51h.08a1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82v.08a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" />
                  </svg>
                  <span>配置</span>
                </button>

                <Transition name="apple-pop">
                  <div v-if="configOpen" class="config-popover-slot">
                    <ChartQuickConfig
                      layout="popover"
                      :show-mark-selector="true"
                      :table="table"
                      :spec="spec"
                      :active-mark="activeMark"
                      :view="effectiveView"
                      :date="effectiveDate"
                      @update="onUpdateView"
                    />
                  </div>
                </Transition>
              </div>

              <!-- Export Dropdown Menu -->
              <div
                v-if="canExportPng || canExportCsv"
                ref="exportAnchorRef"
                class="popover-anchor export-popover-anchor"
              >
                <button
                  ref="exportBtnRef"
                  type="button"
                  class="tool-btn export-toggle"
                  :class="{ active: exportMenuOpen }"
                  :aria-expanded="exportMenuOpen"
                  aria-haspopup="menu"
                  aria-label="导出图表或数据"
                  data-testid="export-menu-btn"
                  @click="onToggleExportMenu"
                >
                  <svg
                    viewBox="0 0 24 24"
                    width="14"
                    height="14"
                    fill="none"
                    stroke="currentColor"
                    stroke-width="1.8"
                    stroke-linecap="round"
                    stroke-linejoin="round"
                    aria-hidden="true"
                  >
                    <path d="M12 4v11m0 0-4-4m4 4 4-4M4 17v2a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-2" />
                  </svg>
                  <span>导出</span>
                </button>

                <Transition name="apple-pop">
                  <div
                    v-if="exportMenuOpen"
                    class="export-menu"
                    role="menu"
                    aria-label="导出选项"
                  >
                    <button
                      v-if="canExportPng"
                      type="button"
                      class="export-menu-item"
                      role="menuitem"
                      data-testid="export-png-btn"
                      @click="onExportPng"
                    >
                      <span>导出 PNG 图片</span>
                      <small>.png</small>
                    </button>
                    <button
                      v-if="canExportCsv"
                      type="button"
                      class="export-menu-item"
                      role="menuitem"
                      data-testid="export-csv-btn"
                      @click="onExportCsv"
                    >
                      <span>导出 CSV 数据</span>
                      <small>.csv</small>
                    </button>
                  </div>
                </Transition>
              </div>
            </div>
          </header>

          <!-- 100% Full-Width Canvas Stage -->
          <div class="canvas-stage">
            <template v-if="hasVisualData">
              <KpiCard
                v-if="activeMark === 'kpi'"
                :table="table"
                :spec="spec"
                :view="effectiveView"
              />
              <DataTable
                v-else-if="activeMark === 'table'"
                :table="table"
                :spec="spec"
                :view="effectiveView"
                :max-height="340"
              />
              <ChartCanvas
                v-else
                ref="canvasRef"
                :table="table"
                :spec="spec"
                :view="effectiveView"
                :date="effectiveDate"
                :studio="true"
                @datum-click="onChartPointSelect"
              />
            </template>
            <p v-else class="empty-stage">
              当前轮次未返回可绘图数据，请结合下方结论与证据详情查看。
            </p>
          </div>
        </section>

        <!-- 2. AI Executive Insight Floating Card (3-KPI Strip + Clean Answer) -->
        <section
          class="conclusion-block apple-card"
          :class="{
            streaming: showStreamingSkeleton,
            boundary: !hasPendingVisual && visualTurn?.result.status === 'boundary',
          }"
          aria-label="结论与深度解读"
        >
          <dl
            v-if="!showStreamingSkeleton && kpiHighlights.length > 0"
            class="kpi-highlight-strip"
            :style="{ '--kpi-cols': kpiHighlights.length }"
            data-testid="kpi-highlight-strip"
          >
            <div
              v-for="(item, idx) in kpiHighlights"
              :key="idx"
              class="kpi-highlight-item"
            >
              <dt class="kpi-hl-label">{{ item.label }}</dt>
              <dd class="kpi-hl-value">
                <strong>{{ item.value }}</strong>
                <span v-if="item.sub" class="kpi-hl-sub">{{ formatKpiSub(item.sub) }}</span>
              </dd>
            </div>
          </dl>

          <div
            v-if="!showStreamingSkeleton && kpiHighlights.length > 0"
            class="insight-divider"
          />

          <div v-if="showStreamingSkeleton" class="streaming-hint" role="status">
            <div class="streaming-status">
              <span class="pulse-dot" aria-hidden="true" />
              <span>正在基于核验数据生成深度解读…</span>
            </div>
            <div class="skeleton-lines" aria-hidden="true">
              <span class="sk-line long" />
              <span class="sk-line short" />
            </div>
          </div>

          <p v-else class="conclusion-text">
            {{ conclusionText || '已完成取数，可查看下方数据明细与 SQL 口径。' }}
          </p>
          <p v-for="note of activeResult?.outputs?.[0]?.limitations" :key="note" class="result-note"
            :class="{neutral: note.includes('模板')}">{{ note }}</p>

          <p v-if="showBaselineNoteDetail" class="baseline-note-bar" role="note">
            <Icon name="alert" :size="13" />
            <span>{{ baselineFallbackNote }}</span>
          </p>
        </section>

        <!-- 3. Bottom 3-Tab Evidence Floating Card -->
        <WorkbenchEvidence
          v-model:active-tab="activeTab"
          :visual-turn="visualTurn"
          :has-pending-visual="hasPendingVisual"
          :table="table"
          :raw-detail-spec="rawDetailSpec"
          :raw-detail-view="rawDetailView"
          :effective-date="effectiveDate"
          :effective-map-link="effectiveMapLink"
          :map-focus-summary="mapFocusSummary"
          :has-map-override="Boolean(mapOverride)"
          :evidence-footer-text="evidenceFooterText"
          :resolved-favorite="resolvedFavorite"
          :mock-enabled="mockEnabled"
          @toggle-favorite="onToggleFavorite"
          @jump-dashboard="onJumpDashboard"
        />
      </div>
    </div>
  </section>
</template>

<style scoped>
.result-note { margin: 6px 0 0; color: #90551e; font-size: 13px; line-height: 1.6; }
.result-note.neutral { color: var(--ink-sub); font-size: 12px; }
.conclusion-block { order: -1; }
.result-workbench {
  height: 100%;
  min-height: 0;
  min-width: 0;
  display: flex;
  flex-direction: column;
  background: var(--canvas-bg, #F3F3EE);
  color: var(--ink, #192F32);
  font-family: var(--font-sans, -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif);
  font-variant-numeric: tabular-nums;
}

.apple-card {
  background: var(--card-bg, #FFFEFA);
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  border-radius: var(--radius-card, 18px);
  box-shadow: var(--shadow-card, 0 1px 2px rgba(25, 47, 50, 0.04), 0 6px 20px rgba(25, 47, 50, 0.04));
}

.wb-enter {
  animation: wb-fade-slide 180ms cubic-bezier(0.22, 1, 0.36, 1) both;
}

@keyframes wb-fade-slide {
  from {
    opacity: 0;
    transform: translateY(4px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

/* Active Apple Workbench Shell */
.studio-shell {
  flex: 1 1 auto;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.studio-scroll {
  flex: 1 1 auto;
  min-width: 0;
  min-height: 0;
  overflow-x: hidden;
  overflow-y: auto;
  padding: clamp(14px, 1.5vw, 18px) clamp(16px, 1.8vw, 22px) 22px;
  display: flex;
  flex-direction: column;
  gap: 14px;
  scrollbar-color: rgba(25, 47, 50, 0.16) transparent;
  scrollbar-width: thin;
}

/* 1. Hero Full-Width Chart Floating Card */
.studio-card {
  flex-shrink: 0;
  min-width: 0;
  position: relative;
  overflow: visible;
}

.studio-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 14px;
  padding: 14px 18px 10px;
}

.header-title-wrap {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 10px;
  min-width: 0;
}

.studio-title {
  margin: 0;
  font-size: 15.5px;
  font-weight: 600;
  color: var(--ink, #192F32);
  letter-spacing: -0.015em;
  line-height: 1.35;
}

.title-unit {
  margin-left: 4px;
  font-weight: 400;
  color: var(--ink-muted, #617575);
  font-size: 13px;
}

.header-badges {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.badge {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 9px;
  border-radius: var(--radius-pill, 999px);
  font-size: 11.5px;
  font-weight: 500;
  line-height: 1.45;
  white-space: nowrap;
}

.badge-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex-shrink: 0;
}

.badge-teal {
  background: var(--teal-soft, rgba(8, 124, 120, 0.09));
  color: var(--teal, #087C78);
}

.badge-teal .badge-dot {
  background: var(--apple-green, #34C759);
}

.badge-amber {
  background: var(--amber-soft, rgba(178, 106, 30, 0.1));
  color: var(--amber, #B26A1E);
}

.badge-amber .badge-dot {
  background: #D97706;
}

.badge-baseline {
  background: var(--amber-soft, rgba(178, 106, 30, 0.1));
  color: var(--amber, #B26A1E);
}

.badge-fallback {
  background: var(--slate-soft, rgba(91, 107, 130, 0.1));
  color: var(--slate, #5B6B82);
}

.badge-live,
.badge-syncing {
  background: var(--teal-soft, rgba(8, 124, 120, 0.09));
  color: var(--teal, #087C78);
}

.badge-live .badge-dot {
  background: var(--teal, #087C78);
}

.header-controls {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

/* Apple Segmented Control */
.apple-segmented {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 2px;
  border-radius: var(--radius-control, 10px);
  background: var(--surface-segment, rgba(25, 47, 50, 0.065));
}

.seg-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  padding: 4px 11px;
  min-height: 28px;
  border: none;
  border-radius: 8px;
  background: transparent;
  color: var(--ink-sub, #3D5250);
  font-size: 12.5px;
  font-weight: 500;
  white-space: nowrap;
  cursor: pointer;
  transition: background-color 140ms ease, color 140ms ease, box-shadow 140ms ease;
}

.seg-btn:not(:disabled):hover {
  color: var(--ink, #192F32);
}

.seg-btn.active,
.seg-btn.active:not(:disabled):hover {
  background: var(--card-bg, #FFFEFA);
  color: var(--ink, #192F32);
  font-weight: 600;
  box-shadow: 0 1px 3px rgba(25, 47, 50, 0.1), 0 0.5px 1px rgba(25, 47, 50, 0.06);
}

.seg-btn:disabled {
  opacity: 0.36;
  cursor: not-allowed;
}

/* Compact Header Tool Buttons & Anchored Popovers */
.popover-anchor {
  position: relative;
}

.tool-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12.5px;
  font-weight: 500;
  padding: 4px 11px;
  min-height: 32px;
  border-radius: var(--radius-control, 10px);
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  background: var(--card-bg, #FFFEFA);
  color: var(--ink-sub, #3D5250);
  white-space: nowrap;
  cursor: pointer;
  transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease;
}

.tool-btn:not(:disabled):hover {
  border-color: var(--rule-strong, rgba(25, 47, 50, 0.14));
  background: var(--rail-bg, #F7F6F1);
  color: var(--ink, #192F32);
}

.tool-btn.active,
.tool-btn.active:not(:disabled):hover {
  border-color: rgba(8, 124, 120, 0.38);
  background: var(--teal-soft, rgba(8, 124, 120, 0.09));
  color: var(--teal, #087C78);
}

.config-popover-slot {
  position: absolute;
  right: 0;
  top: calc(100% + 8px);
  z-index: 30;
}

.export-menu {
  position: absolute;
  right: 0;
  top: calc(100% + 8px);
  z-index: 30;
  min-width: 172px;
  padding: 6px;
  border-radius: 13px;
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.1));
  background: var(--surface-popover, rgba(255, 254, 250, 0.94));
  backdrop-filter: blur(22px) saturate(180%);
  -webkit-backdrop-filter: blur(22px) saturate(180%);
  box-shadow: var(--shadow-popover, 0 12px 36px rgba(25, 47, 50, 0.12), 0 2px 8px rgba(25, 47, 50, 0.06));
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.export-menu-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  width: 100%;
  padding: 7px 10px;
  border: none;
  border-radius: 8px;
  background: transparent;
  color: var(--ink, #192F32);
  font-size: 12.5px;
  font-weight: 500;
  text-align: left;
  cursor: pointer;
}

.export-menu-item small {
  font-size: 11px;
  color: var(--ink-muted, #617575);
  font-family: var(--font-mono, "SF Mono", "JetBrains Mono", Consolas, monospace);
}

.export-menu-item:hover {
  background: var(--teal-soft, rgba(8, 124, 120, 0.09));
  color: var(--teal, #087C78);
}

.export-menu-item:hover small {
  color: var(--teal, #087C78);
}

/* Popover entrance animation */
.apple-pop-enter-active,
.apple-pop-leave-active {
  transition: opacity 150ms ease, transform 160ms cubic-bezier(0.22, 1, 0.36, 1);
  transform-origin: top right;
}

.apple-pop-enter-from,
.apple-pop-leave-to {
  opacity: 0;
  transform: translateY(-4px) scale(0.97);
}

.canvas-stage {
  width: 100%;
  min-width: 0;
  padding: 4px 18px 16px;
}

.empty-stage {
  padding: 40px 16px;
  text-align: center;
  font-size: 13px;
  color: var(--ink-muted, #617575);
}

/* 2. AI Executive Insight Floating Card */
.conclusion-block {
  flex-shrink: 0;
  min-width: 0;
  padding: 16px 20px;
}

.conclusion-block.boundary {
  background: #FFFBF4;
  border-color: rgba(178, 106, 30, 0.2);
}

.kpi-highlight-strip {
  display: grid;
  grid-template-columns: repeat(var(--kpi-cols, 3), minmax(0, 1fr));
  gap: 0;
  margin: 0;
}

.kpi-highlight-item {
  padding: 2px 18px;
  border-left: 1px solid var(--rule-soft, rgba(25, 47, 50, 0.06));
  min-width: 0;
}

.kpi-highlight-item:first-child {
  padding-left: 0;
  border-left: none;
}

.kpi-hl-label {
  font-size: 12px;
  font-weight: 500;
  color: var(--ink-muted, #617575);
  margin-bottom: 5px;
}

.kpi-hl-value {
  margin: 0;
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 5px;
  line-height: 1.25;
}

.kpi-hl-value strong {
  font-size: clamp(19px, 1.5vw, 22px);
  font-weight: 650;
  color: var(--ink, #192F32);
  letter-spacing: -0.02em;
  font-variant-numeric: tabular-nums;
}

.kpi-hl-sub {
  font-size: 13px;
  font-weight: 500;
  color: var(--ink-muted, #617575);
}

.insight-divider {
  height: 1px;
  background: var(--rule-soft, rgba(25, 47, 50, 0.06));
  margin: 13px 0;
}

.conclusion-text {
  margin: 0;
  font-size: 14px;
  line-height: 1.72;
  color: var(--ink, #192F32);
  white-space: pre-line;
  overflow-wrap: anywhere;
}

.baseline-note-bar {
  margin: 10px 0 0;
  padding: 7px 11px;
  border-radius: 10px;
  border: 1px solid rgba(178, 106, 30, 0.22);
  background: var(--amber-soft, rgba(178, 106, 30, 0.09));
  color: var(--amber, #B26A1E);
  font-size: 12px;
  display: flex;
  align-items: center;
  gap: 6px;
}

.baseline-note-bar svg {
  flex-shrink: 0;
}

.streaming-hint {
  display: flex;
  flex-direction: column;
  gap: 8px;
  font-size: 13px;
  color: var(--teal, #087C78);
}

.streaming-status {
  display: flex;
  align-items: center;
  gap: 7px;
  font-weight: 500;
}

.pulse-dot {
  display: inline-block;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--teal, #087C78);
  flex-shrink: 0;
  animation: wb-pulse 1.3s ease-in-out infinite;
}

.skeleton-lines {
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.sk-line {
  display: block;
  height: 10px;
  border-radius: 999px;
  background: var(--surface-subtle, #F0EFE9);
}

.sk-line.long {
  width: 78%;
}

.sk-line.short {
  width: 48%;
}

@keyframes wb-pulse {
  0%,
  100% {
    opacity: 0.35;
  }
  50% {
    opacity: 1;
  }
}

/* Responsive adjustments */
@media (max-width: 720px) {
  .kpi-highlight-strip {
    gap: 4px;
  }
  .kpi-highlight-item {
    padding: 0 4px;
    overflow-wrap: anywhere;
  }
  .kpi-hl-value strong { font-size: clamp(14px, 3.7vw, 17px); }
  .kpi-hl-sub { font-size: 11px; }
  .kpi-hl-label { font-size: 11px; }
  .conclusion-block { padding: 14px; }
  .kpi-highlight-item:last-child {
    padding-bottom: 0;
    border-bottom: none;
  }
  .studio-header {
    padding: 12px 14px 8px;
  }
  .canvas-stage {
    padding: 4px 12px 12px;
  }
}

@media (max-width: 560px) {
  .studio-scroll {
    padding: 12px 12px 18px;
  }
  .studio-header {
    padding: 12px 12px 8px;
    gap: 8px;
  }
  .header-controls {
    width: 100%;
    position: relative;
    flex-wrap: nowrap;
    justify-content: space-between;
    gap: 6px;
  }
  .mark-segmented {
    flex: 1 1 auto;
    min-width: 0;
  }
  .mark-segmented .seg-btn {
    flex: 1 1 0;
    padding: 4px 6px;
    min-height: 28px;
    font-size: 12px;
  }
  .tool-btn {
    padding: 4px 8px;
    gap: 4px;
    min-height: 30px;
    font-size: 12px;
  }
  .config-popover-anchor {
    position: static;
  }
}

@media (max-width: 355px) {
  .tool-btn span {
    display: none;
  }
  .tool-btn {
    padding: 4px 7px;
  }
}

@media (prefers-reduced-motion: reduce) {
  .wb-enter,
  .pulse-dot {
    animation: none;
  }
  .apple-pop-enter-active,
  .apple-pop-leave-active,
  .seg-btn,
  .tool-btn {
    transition: none;
  }
}
</style>
