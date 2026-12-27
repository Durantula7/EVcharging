<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue';
import {
  format,
  type Card,
  type ChartMark,
  type ChartSpec,
  type ChatLink,
  type ChatMode,
  type ChatTurnData,
  type Overview,
  type ResultTable,
  type Screen,
} from '@/api/models';
import Icon from '@/components/layout/Icon.vue';
import QuestionMap from '@/components/map/QuestionMap.vue';
import { getMarkCompatibility, resolveDefaultMark } from '../charting/compat';
import { exportChartPng, exportTableCsv } from '../charting/export';
import { normalizeSpec } from '../charting/spec';
import type { ChartViewConfig } from '../charting/transform';
import { playbooks, questions } from '../questions';
import ChartCanvas, { type DatumClickPayload } from './ChartCanvas.vue';
import ChartQuickConfig from './ChartQuickConfig.vue';
import DataTable from './DataTable.vue';
import EvidencePanel from './EvidencePanel.vue';
import KpiCard from './KpiCard.vue';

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

type EvidenceTab = 'table' | 'evidence' | 'map';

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
    date: '2026-09-07',
    mode: 'strict',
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
}>();

const canvasRef = ref<InstanceType<typeof ChartCanvas> | null>(null);
const activeTab = ref<EvidenceTab>('table');
const configOpen = ref(true);
const isWideViewport = ref(detectWideViewport());
const partialLocalView = ref<ChartViewConfig | undefined>(undefined);

let mediaQuery: MediaQueryList | null = null;

function detectWideViewport(): boolean {
  if (typeof window === 'undefined') return true;
  if (typeof window.matchMedia === 'function') {
    const mq = window.matchMedia('(min-width: 1440px)');
    // jsdom matchMedia stubs may always return false when innerWidth was manually set
    if (mq.matches) return true;
    return window.innerWidth >= 1440;
  }
  return window.innerWidth >= 1440;
}

function handleViewportChange() {
  isWideViewport.value = detectWideViewport();
}

onMounted(() => {
  handleViewportChange();
  if (typeof window !== 'undefined') {
    window.addEventListener('resize', handleViewportChange);
    if (typeof window.matchMedia === 'function') {
      mediaQuery = window.matchMedia('(min-width: 1440px)');
      mediaQuery.addEventListener?.('change', handleViewportChange);
    }
  }
});

onUnmounted(() => {
  if (typeof window !== 'undefined') {
    window.removeEventListener('resize', handleViewportChange);
  }
  mediaQuery?.removeEventListener?.('change', handleViewportChange);
  mediaQuery = null;
});

watch(
  () => props.pendingPartial,
  (val) => {
    if (!val) partialLocalView.value = undefined;
  },
);

watch(configOpen, () => {
  nextTick(() => {
    canvasRef.value?.getInstance()?.resize();
  });
});

const hasPendingVisual = computed(() => {
  const p = props.pendingPartial;
  if (!p) return false;
  return Boolean((p.table && (p.table.rows.length > 0 || p.table.columns.length > 0)) || p.chart_spec);
});

const showWelcome = computed(() => !hasPendingVisual.value && !props.visualTurn);

const activeResult = computed<ChatTurnData | null>(() => {
  if (hasPendingVisual.value && props.pendingPartial) {
    return {
      answer: props.pendingPartial.answer || '',
      link: null,
      sources: [],
      trace: [],
      mode: (props.mode === 'explore' ? 'explore' : 'strict') as ChatMode,
      table: props.pendingPartial.table ?? null,
      chart_spec: props.pendingPartial.chart_spec ?? null,
    };
  }
  return props.visualTurn?.result ?? null;
});

const effectiveDate = computed(
  () => props.visualTurn?.date || props.date || '2026-09-07',
);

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

const activeMark = computed<ChartMark>(() => {
  const compat = getMarkCompatibility(table.value, spec.value);
  if (effectiveView.value?.mark) {
    const matched = compat.find((item) => item.mark === effectiveView.value?.mark);
    if (matched?.enabled) return matched.mark;
  }
  return resolveDefaultMark(table.value, spec.value);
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

const isUncertified = computed(() => {
  const res = activeResult.value;
  if (!res) return false;
  if (typeof res.semantic?.certified === 'boolean') {
    return !res.semantic.certified;
  }
  if (res.intent === 'explore' || res.intent === 'open_sql') return true;
  const hasAiSqlStep = (res.steps ?? []).some((s) =>
    (s.tags ?? []).some((t) => t.includes('AI 生成 SQL') || t.includes('开放探索 SQL')),
  );
  if (hasAiSqlStep) return true;
  if ((res.trace ?? []).some((t) => t.strategy === 'llm')) return true;
  return false;
});

const baselineFallbackNote = computed(() => {
  const res = activeResult.value;
  if (!res) return '';
  for (const row of res.table?.rows ?? []) {
    if (typeof row.source_note === 'string' && row.source_note.trim()) {
      return row.source_note.trim();
    }
  }
  const hasBaselineStep = (res.steps ?? []).some((s) =>
    (s.tags ?? []).some((t) => t.includes('均值基线')),
  );
  const hasBaselineSource = (res.sources ?? []).some(
    (s) => s.mode === 'placeholder' || /均值基线|grid_slot_mean/.test(s.name || ''),
  );
  const hasBaselineTrace = (res.trace ?? []).some((t) =>
    /均值基线|grid_slot_mean/.test(`${t.source || ''} ${t.summary || ''}`),
  );
  if (hasBaselineStep || hasBaselineSource || hasBaselineTrace) {
    return '预测表暂缺，已自动降级为历史同段均值基线 (grid_slot_mean)';
  }
  return '';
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

const showShelfAside = computed(
  () => hasVisualData.value && configOpen.value && isWideViewport.value,
);

const showCompactBar = computed(
  () => hasVisualData.value && configOpen.value && !isWideViewport.value,
);

const rawDetailSpec = computed<ChartSpec>(() => ({
  ...spec.value,
  encoding: { x: spec.value.encoding?.x ?? null, y: spec.value.encoding?.y ?? null, color: null },
  top_n: null,
}));

const rawDetailView = computed<ChartViewConfig | undefined>(() =>
  effectiveView.value?.sort ? { sort: effectiveView.value.sort } : undefined,
);

const conclusionText = computed(() => {
  if (hasPendingVisual.value) return props.pendingPartial?.answer?.trim() || '';
  return props.visualTurn?.result.answer?.trim() || '';
});

const showStreamingSkeleton = computed(
  () => hasPendingVisual.value && !conclusionText.value,
);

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
  if (ov.slot !== undefined) parts.push(`时段 #${ov.slot}`);
  return parts.filter(Boolean).join(' · ');
});

const sourceMetaText = computed(() => {
  const res = activeResult.value;
  if (!res) return '';
  const firstSource = res.sources?.[0];
  const primaryTable = res.semantic?.tables?.[0] || firstSource?.name || '';
  const resolvedMode = firstSource?.mode || res.mode || props.mode || '';
  if (primaryTable && resolvedMode) return `${primaryTable} · ${resolvedMode}`;
  return primaryTable || resolvedMode;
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

const overviewItems = computed(() =>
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

function onExportPng() {
  const instance = canvasRef.value?.getInstance();
  const baseName = (chartTitle.value || 'evcharging-chart').replace(/[\\/:*?"<>|]/g, '_');
  exportChartPng(instance, `${baseName}.png`);
}

function onExportCsv() {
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
    <div v-if="showWelcome" class="welcome-canvas">
      <section class="overview-strip" aria-label="全市运行概览">
        <div class="strip-head">
          <div class="strip-title">
            <span class="accent-bar" aria-hidden="true" />
            <h3>全市运行概览</h3>
          </div>
          <span class="strip-date">{{ effectiveDate }}</span>
        </div>
        <dl class="kpi-grid">
          <div v-for="item in overviewItems" :key="item.key" class="kpi-cell" :title="item.formula">
            <dt>{{ item.label }}</dt>
            <dd>
              <span>{{ item.value }}</span>
              <small v-if="item.unit">{{ item.unit }}</small>
            </dd>
          </div>
        </dl>
      </section>

      <div class="welcome-intro">
        <h4>从指标、区域或异常事件开始探索</h4>
        <p>在左侧自然语言提问，右侧将实时生成交互图表、数据明细、可复跑 SQL 与按需地图联动。</p>
      </div>

      <div class="starter-columns">
        <section class="starter-group" aria-label="精选分析示例">
          <div class="group-head">
            <Icon name="bars" :size="15" />
            <h5>精选示例</h5>
            <span>受控语义层直出</span>
          </div>
          <div class="starter-list">
            <button
              v-for="item in questions"
              :key="item.text"
              type="button"
              class="starter-card"
              :disabled="isStreaming"
              @click="emit('ask', item.text)"
            >
              <span class="starter-icon teal">
                <Icon :name="item.icon" :size="15" />
              </span>
              <span class="starter-copy">
                <strong>{{ item.label }}</strong>
                <span>{{ item.text }}</span>
              </span>
              <Icon name="arrow" :size="14" class="starter-arrow" />
            </button>
          </div>
        </section>

        <section class="starter-group" aria-label="专题分析剧本">
          <div class="group-head">
            <Icon name="layers" :size="15" />
            <h5>专题分析剧本</h5>
            <span>多步核验诊断</span>
          </div>
          <div class="starter-list">
            <button
              v-for="pb in playbooks"
              :key="pb.key"
              type="button"
              class="starter-card playbook"
              :disabled="isStreaming"
              @click="emit('ask', pb.text)"
            >
              <span class="starter-icon amber">
                <Icon :name="pb.icon" :size="15" />
              </span>
              <span class="starter-copy">
                <strong>{{ pb.label }}</strong>
                <span>{{ pb.text }}</span>
              </span>
              <Icon name="arrow" :size="14" class="starter-arrow" />
            </button>
          </div>
        </section>
      </div>
    </div>

    <!-- Active / Streaming Studio Workbench -->
    <div v-else class="studio-shell">
      <div class="studio-scroll">
        <!-- Chart Studio Card -->
        <section class="studio-card" aria-label="主图表工作室">
          <header class="studio-header">
            <div class="header-title-wrap">
              <h3 class="studio-title">
                {{ chartTitle }}<span v-if="activeMark !== 'kpi' && displayUnit" class="title-unit"> · {{ displayUnit }}</span>
              </h3>
              <div class="header-badges">
                <span
                  v-if="hasPendingVisual"
                  class="badge badge-live"
                >
                  实时图表预览
                </span>
                <span
                  v-else
                  class="badge"
                  :class="isUncertified ? 'badge-amber' : 'badge-teal'"
                >
                  {{ isUncertified ? 'AI 生成 SQL' : '认证口径' }}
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
              <button
                v-if="canExportPng"
                type="button"
                class="tool-btn"
                title="导出 PNG 图片"
                @click="onExportPng"
              >
                导出 PNG
              </button>
              <button
                v-if="canExportCsv"
                type="button"
                class="tool-btn"
                title="导出 CSV 表格"
                @click="onExportCsv"
              >
                导出 CSV
              </button>
              <button
                v-if="hasVisualData"
                type="button"
                class="tool-btn config-toggle"
                :class="{ active: configOpen }"
                :aria-expanded="configOpen"
                @click="configOpen = !configOpen"
              >
                <Icon name="tune" :size="14" />
                <span>编码配置</span>
              </button>
            </div>
          </header>

          <!-- Compact horizontal config bar (< 1440px when open) -->
          <div v-if="showCompactBar" class="compact-bar-slot">
            <ChartQuickConfig
              layout="bar"
              :show-mark-selector="true"
              :table="table"
              :spec="spec"
              :active-mark="activeMark"
              :view="effectiveView"
              :date="effectiveDate"
              @update="onUpdateView"
            />
          </div>

          <!-- Main Stage + Optional 224px Right Encoding Shelf (>= 1440px) -->
          <div class="stage-body" :class="{ 'with-shelf': showShelfAside }">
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

            <ChartQuickConfig
              v-if="showShelfAside"
              layout="shelf"
              :show-mark-selector="true"
              :table="table"
              :spec="spec"
              :active-mark="activeMark"
              :view="effectiveView"
              :date="effectiveDate"
              @update="onUpdateView"
            />
          </div>
        </section>

        <!-- Conclusion / AI Deep Analysis Block -->
        <section
          class="conclusion-block"
          :class="{
            streaming: showStreamingSkeleton,
            boundary: !hasPendingVisual && visualTurn?.result.status === 'boundary',
          }"
          aria-label="结论与深度解读"
        >
          <div class="conclusion-head">
            <span class="conclusion-label">
              {{ showStreamingSkeleton ? '深度解读生成中' : '一句结论 / AI 深度解读' }}
            </span>
            <span v-if="visualTurn?.time && !hasPendingVisual" class="conclusion-meta">
              {{ visualTurn.date || effectiveDate }} · {{ visualTurn.time }}
            </span>
          </div>

          <div v-if="showStreamingSkeleton" class="streaming-hint" role="status">
            <div class="streaming-status">
              <span class="pulse-dot" aria-hidden="true" />
              <span>正在基于核验数据生成解读…</span>
            </div>
            <div class="skeleton-lines" aria-hidden="true">
              <span class="sk-line long" />
              <span class="sk-line short" />
            </div>
          </div>
          <p v-else class="conclusion-text">
            {{ conclusionText || '已完成取数，可查看下方数据明细与 SQL 口径。' }}
          </p>
          <p v-if="showBaselineNoteDetail" class="baseline-note-bar" role="note">
            <Icon name="alert" :size="13" />
            <span>{{ baselineFallbackNote }}</span>
          </p>
        </section>

        <!-- Bottom 3-Tab Evidence Area -->
        <section class="evidence-tabs-panel" aria-label="数据明细与证据区">
          <div class="tab-bar" role="tablist" aria-label="分析证据切换">
            <button
              type="button"
              role="tab"
              class="tab-btn"
              :class="{ active: activeTab === 'table' }"
              :aria-selected="activeTab === 'table'"
              @click="activeTab = 'table'"
            >
              <Icon name="grid" :size="14" />
              <span>数据明细</span>
              <small v-if="table.rows.length" class="tab-count">{{ table.row_count || table.rows.length }}</small>
            </button>

            <button
              type="button"
              role="tab"
              class="tab-btn"
              :class="{ active: activeTab === 'evidence' }"
              :aria-selected="activeTab === 'evidence'"
              @click="activeTab = 'evidence'"
            >
              <Icon name="database" :size="14" />
              <span>SQL 与口径</span>
            </button>

            <button
              type="button"
              role="tab"
              class="tab-btn"
              :class="{ active: activeTab === 'map' }"
              :aria-selected="activeTab === 'map'"
              @click="activeTab = 'map'"
            >
              <Icon name="pin" :size="14" />
              <span>地理分布</span>
              <span v-if="mapOverride" class="tab-dot" title="已联动图表选点" aria-hidden="true" />
            </button>
          </div>

          <div class="tab-body" role="tabpanel">
            <template v-if="activeTab === 'table'">
              <div class="detail-meta-bar">
                <span>
                  共 <b>{{ table.row_count || table.rows.length }}</b> 行
                  <template v-if="table.columns.length"> · {{ table.columns.length }} 列</template>
                </span>
                <span v-if="table.truncated" class="truncated-pill">
                  结果已截断，当前展示前 {{ table.rows.length }} 行
                </span>
              </div>
              <DataTable :table="table" :spec="rawDetailSpec" :view="rawDetailView" />
            </template>

            <template v-else-if="activeTab === 'evidence'">
              <EvidencePanel
                v-if="visualTurn && !hasPendingVisual"
                :result="visualTurn.result"
                :embedded="true"
                :mock-enabled="mockEnabled"
              />
              <p v-else class="tab-waiting-note">
                正在完成取数核验与 SQL 审计，终态到达后将展示完整 SQL、指标口径与 6 关 AST 护栏记录…
              </p>
            </template>

            <!-- STRICT LAZY MOUNT: zero mount & zero map requests until clicked -->
            <div v-else-if="activeTab === 'map'" class="lazy-map-shell">
              <div v-if="mapFocusSummary" class="map-override-bar">
                <Icon name="pin" :size="13" />
                <span>已按图表选点联动：{{ mapFocusSummary }}</span>
              </div>
              <div class="map-frame">
                <QuestionMap :date="effectiveDate" :link="effectiveMapLink" />
              </div>
            </div>
          </div>
        </section>
      </div>

      <!-- Anchored Bottom Action Bar -->
      <footer class="action-bar">
        <div class="action-left">
          <button
            type="button"
            class="jump-btn"
            :disabled="!visualTurn || hasPendingVisual"
            :title="visualTurn?.result.link ? '携带当前区/街道/网格/时段跳转监控大屏' : '跳转监控大屏'"
            @click="onJumpDashboard"
          >
            <Icon name="pin" :size="15" />
            <span>定位到大屏 →</span>
          </button>

          <button
            type="button"
            class="fav-btn"
            :class="{ saved: resolvedFavorite }"
            :disabled="!visualTurn || hasPendingVisual"
            :aria-pressed="resolvedFavorite"
            @click="onToggleFavorite"
          >
            <Icon name="star" :size="15" />
            <span>{{ resolvedFavorite ? '已收藏' : '收藏' }}</span>
          </button>
        </div>

        <div v-if="sourceMetaText" class="source-meta" :title="sourceMetaText">
          <span class="source-glyph" aria-hidden="true">⊞</span>
          <code>{{ sourceMetaText }}</code>
        </div>
      </footer>
    </div>
  </section>
</template>

<style scoped>
.result-workbench {
  height: 100%;
  min-height: 0;
  min-width: 0;
  display: flex;
  flex-direction: column;
  background: #faf9f5;
  color: #192f32;
  font-variant-numeric: tabular-nums;
}

/* Welcome / Empty Canvas */
.welcome-canvas {
  flex: 1 1 auto;
  min-width: 0;
  min-height: 0;
  overflow: auto;
  padding: clamp(16px, 2vw, 26px);
  display: flex;
  flex-direction: column;
  gap: 20px;
}
.overview-strip {
  flex-shrink: 0;
  background: #fffefa;
  border: 1px solid #d9e0db;
  border-radius: 8px;
  padding: 14px 18px 16px;
}
.strip-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 12px;
}
.strip-title {
  display: flex;
  align-items: center;
  gap: 8px;
}
.accent-bar {
  width: 3px;
  height: 14px;
  border-radius: 2px;
  background: #087c78;
}
.strip-title h3 {
  font-size: 14px;
  font-weight: 600;
  color: #192f32;
}
.strip-date {
  font-size: 12px;
  color: #617575;
  font-family: 'Cascadia Code', 'JetBrains Mono', Consolas, monospace;
}
.kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 0;
}
.kpi-cell {
  padding: 2px 14px;
  border-left: 1px solid #e4eae6;
}
.kpi-cell:first-child {
  padding-left: 0;
  border-left: none;
}
.kpi-cell dt {
  font-size: 12px;
  color: #617575;
  margin-bottom: 4px;
}
.kpi-cell dd {
  font-size: clamp(18px, 1.55vw, 24px);
  font-weight: 600;
  line-height: 1.3;
  color: #192f32;
  letter-spacing: -0.02em;
}
.kpi-cell dd small {
  margin-left: 4px;
  font-size: 12px;
  font-weight: 400;
  color: #617575;
}
.welcome-intro {
  flex-shrink: 0;
}
.welcome-intro h4 {
  margin: 0 0 4px;
  font-size: 15px;
  font-weight: 600;
  color: #192f32;
}
.welcome-intro p {
  font-size: 13px;
  color: #617575;
  line-height: 1.6;
}
.starter-columns {
  flex-shrink: 0;
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
}
.starter-group {
  background: #fffefa;
  border: 1px solid #d9e0db;
  border-radius: 8px;
  padding: 14px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.group-head {
  display: flex;
  align-items: center;
  gap: 7px;
  padding-bottom: 8px;
  border-bottom: 1px solid #e6ece8;
  color: #294a47;
}
.group-head h5 {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
}
.group-head span {
  margin-left: auto;
  font-size: 11px;
  color: #617575;
}
.starter-list {
  display: flex;
  flex-direction: column;
  gap: 7px;
}
.starter-card {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  width: 100%;
  text-align: left;
  padding: 10px 11px;
  border-radius: 6px;
  border: 1px solid #e3e9e5;
  background: #faf9f5;
  color: #192f32;
  white-space: normal;
  line-height: 1.45;
}
.starter-card:not(:disabled):hover {
  border-color: #75b9ad;
  background: #edf6f3;
  color: #192f32;
}
.starter-card.playbook:not(:disabled):hover {
  border-color: #d9a775;
  background: #fff8f0;
  color: #192f32;
}
.starter-icon {
  width: 28px;
  height: 28px;
  border-radius: 6px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  margin-top: 1px;
}
.starter-icon.teal {
  background: #e6f4f0;
  color: #087c78;
}
.starter-icon.amber {
  background: #fdf2e6;
  color: #ba6429;
}
.starter-copy {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
  flex: 1 1 auto;
}
.starter-copy strong {
  font-size: 13px;
  font-weight: 600;
  color: #192f32;
}
.starter-copy span {
  font-size: 12px;
  color: #536865;
}
.starter-arrow {
  flex-shrink: 0;
  margin-top: 6px;
  color: #8ea09c;
}
.starter-card:not(:disabled):hover .starter-arrow {
  color: #087c78;
}
.starter-card.playbook:not(:disabled):hover .starter-arrow {
  color: #ba6429;
}

/* Active Studio Shell */
.studio-shell {
  flex: 1 1 auto;
  min-width: 0;
  min-height: 0;
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  grid-template-rows: minmax(0, 1fr) auto;
}
.studio-scroll {
  min-width: 0;
  min-height: 0;
  overflow: auto;
  padding: clamp(14px, 1.6vw, 20px);
  display: flex;
  flex-direction: column;
  gap: 14px;
  scrollbar-color: #c5d5d0 transparent;
  scrollbar-width: thin;
}

/* Chart Studio Card */
.studio-card {
  flex-shrink: 0;
  min-width: 0;
  background: #fffefa;
  border: 1px solid #d9e0db;
  border-radius: 8px;
  overflow: hidden;
}
.studio-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 12px;
  padding: 11px 16px;
  border-bottom: 1px solid #e4eae6;
  background: #fffefa;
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
  font-size: 15px;
  font-weight: 600;
  color: #192f32;
  line-height: 1.4;
}
.title-unit {
  font-weight: 400;
  color: #617575;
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
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  line-height: 1.4;
  white-space: nowrap;
}
.badge-teal {
  background: #e6f4f0;
  color: #087c78;
  border: 1px solid #c2e0d9;
}
.badge-amber {
  background: #fff5e6;
  color: #9a5219;
  border: 1px solid #ebd0a3;
}
.badge-baseline {
  background: #fdf4e8;
  color: #9a5219;
  border: 1px solid #e6c697;
  font-weight: 500;
}
.badge-fallback {
  background: #f0f4fa;
  color: #4c6494;
  border: 1px solid #cfdbee;
  font-weight: 500;
}
.badge-live,
.badge-syncing {
  background: #edf6f3;
  color: #087c78;
  border: 1px solid #c8dfd9;
  font-weight: 500;
}
.header-controls {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.tool-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12px;
  font-weight: 500;
  padding: 4px 10px;
  min-height: 28px;
  border-radius: 5px;
  border: 1px solid #d9e0db;
  background: #faf9f5;
  color: #425957;
  white-space: nowrap;
}
.tool-btn:not(:disabled):hover {
  border-color: #75b9ad;
  background: #edf6f3;
  color: #087c78;
}
.config-toggle.active,
.config-toggle.active:not(:disabled):hover {
  border-color: #087c78;
  background: #e6f4f0;
  color: #087c78;
}
.compact-bar-slot {
  padding: 10px 14px 2px;
}
.stage-body {
  display: block;
}
.stage-body.with-shelf {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 224px;
  align-items: stretch;
}
.canvas-stage {
  min-width: 0;
  padding: 12px 16px 14px;
}
.empty-stage {
  padding: 44px 16px;
  text-align: center;
  font-size: 13px;
  color: #617575;
}

/* Conclusion Block */
.conclusion-block {
  flex-shrink: 0;
  min-width: 0;
  background: #fffefa;
  border: 1px solid #d9e0db;
  border-left: 3px solid #087c78;
  border-radius: 6px;
  padding: 12px 16px;
}
.conclusion-block.boundary {
  border-left-color: #ba6429;
  background: #fffaf2;
}
.conclusion-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 6px;
}
.conclusion-label {
  font-size: 12px;
  font-weight: 600;
  color: #087c78;
}
.conclusion-block.boundary .conclusion-label {
  color: #9a5219;
}
.conclusion-meta {
  font-size: 11px;
  color: #617575;
  font-family: 'Cascadia Code', 'JetBrains Mono', Consolas, monospace;
}
.conclusion-text {
  font-size: 14px;
  line-height: 1.75;
  color: #192f32;
  white-space: pre-line;
  overflow-wrap: anywhere;
  max-width: 78ch;
}
.baseline-note-bar {
  margin-top: 8px;
  padding: 6px 10px;
  border-radius: 5px;
  border: 1px solid #ebd0a3;
  background: #fff8ee;
  color: #9a5219;
  font-size: 12px;
  display: flex;
  align-items: center;
  gap: 6px;
}
.baseline-note-bar svg {
  flex-shrink: 0;
  color: #ba6429;
}
.streaming-hint {
  display: flex;
  flex-direction: column;
  gap: 8px;
  font-size: 13px;
  color: #087c78;
}
.streaming-status {
  display: flex;
  align-items: center;
  gap: 6px;
}
.pulse-dot {
  display: inline-block;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #087c78;
  flex-shrink: 0;
  animation: wb-pulse 1.3s ease-in-out infinite;
}
.skeleton-lines {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.sk-line {
  display: block;
  height: 10px;
  border-radius: 4px;
  background: #eaf0ed;
}
.sk-line.long {
  width: 76%;
}
.sk-line.short {
  width: 48%;
}
@keyframes wb-pulse {
  0%,
  100% {
    opacity: 0.4;
  }
  50% {
    opacity: 1;
  }
}

/* 3-Tab Evidence Area */
.evidence-tabs-panel {
  flex-shrink: 0;
  min-width: 0;
  background: #fffefa;
  border: 1px solid #d9e0db;
  border-radius: 8px;
  overflow: hidden;
}
.tab-bar {
  display: flex;
  align-items: center;
  gap: 4px;
  padding: 0 12px;
  border-bottom: 1px solid #d9e0db;
  background: #f7f9f6;
}
.tab-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 10px 12px;
  font-size: 13px;
  font-weight: 500;
  color: #536865;
  border-radius: 0;
  border-bottom: 2px solid transparent;
  margin-bottom: -1px;
  white-space: nowrap;
}
.tab-btn:not(:disabled):hover {
  background: transparent;
  color: #087c78;
}
.tab-btn.active,
.tab-btn.active:not(:disabled):hover {
  background: transparent;
  color: #087c78;
  font-weight: 600;
  border-bottom-color: #087c78;
}
.tab-count {
  font-size: 11px;
  padding: 0 6px;
  border-radius: 999px;
  background: #e8eeeb;
  color: #425957;
  font-family: 'Cascadia Code', 'JetBrains Mono', Consolas, monospace;
}
.tab-btn.active .tab-count {
  background: #e1f3ee;
  color: #087c78;
}
.tab-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #ba6429;
}
.tab-body {
  padding: 12px 16px 16px;
}
.detail-meta-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  font-size: 12px;
  color: #617575;
  margin-bottom: 4px;
}
.detail-meta-bar b {
  color: #192f32;
}
.truncated-pill {
  padding: 1px 8px;
  border-radius: 999px;
  background: #fff5e6;
  border: 1px solid #ebd0a3;
  color: #9a5219;
  font-size: 11px;
}
.tab-waiting-note {
  padding: 18px 4px;
  font-size: 13px;
  color: #617575;
}
.lazy-map-shell {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.map-override-bar {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 6px 10px;
  border-radius: 5px;
  background: #f0f4fa;
  border: 1px solid #cfdbee;
  color: #4c6494;
  font-size: 12px;
}
.map-frame {
  height: clamp(360px, 46vh, 480px);
  border: 1px solid #d9e0db;
  border-radius: 6px;
  overflow: hidden;
  background: #fffefa;
}

/* Bottom Action Bar */
.action-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 14px;
  padding: 10px clamp(14px, 1.6vw, 20px);
  border-top: 1px solid #d9e0db;
  background: #fffefa;
}
.action-left {
  display: flex;
  align-items: center;
  gap: 8px;
}
.jump-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 7px 14px;
  min-height: 34px;
  border-radius: 6px;
  background: #087c78;
  border: 1px solid #087c78;
  color: #ffffff;
  font-size: 13px;
  font-weight: 600;
  white-space: nowrap;
}
.jump-btn:not(:disabled):hover {
  background: #075f5c;
  border-color: #075f5c;
  color: #ffffff;
}
.jump-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
.fav-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 6px 12px;
  min-height: 34px;
  border-radius: 6px;
  border: 1px solid #d9e0db;
  background: #faf9f5;
  color: #425957;
  font-size: 13px;
  font-weight: 500;
  white-space: nowrap;
}
.fav-btn:not(:disabled):hover {
  border-color: #75b9ad;
  background: #edf6f3;
  color: #087c78;
}
.fav-btn.saved,
.fav-btn.saved:not(:disabled):hover {
  border-color: #e4c68e;
  background: #fff9ec;
  color: #9a5219;
}
.fav-btn.saved :deep(svg) {
  fill: #e8be6b;
  stroke: #ba6429;
}
.fav-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
.source-meta {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  margin-left: auto;
  font-size: 12px;
  color: #617575;
  min-width: 0;
}
.source-glyph {
  color: #637baa;
  font-size: 13px;
}
.source-meta code {
  font-family: 'Cascadia Code', 'JetBrains Mono', Consolas, monospace;
  font-size: 12px;
  color: #536865;
  overflow-wrap: anywhere;
}

/* Responsive adjustments */
@media (max-width: 960px) {
  .kpi-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    row-gap: 12px;
  }
  .kpi-cell:nth-child(3) {
    padding-left: 0;
    border-left: none;
  }
  .starter-columns {
    grid-template-columns: minmax(0, 1fr);
  }
}
@media (prefers-reduced-motion: reduce) {
  .pulse-dot {
    animation: none;
  }
}
</style>
