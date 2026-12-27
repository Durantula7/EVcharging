<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue';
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
import QuestionMap from '@/components/map/QuestionMap.vue';
import {
  getMarkCompatibility,
  isAdditiveUnit,
  isRatioUnit,
  resolveDefaultMark,
} from '../charting/compat';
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
const configAnchorRef = ref<HTMLElement | null>(null);
const exportAnchorRef = ref<HTMLElement | null>(null);
const activeTab = ref<EvidenceTab>('map');
const configOpen = ref(false);
const exportMenuOpen = ref(false);
const partialLocalView = ref<ChartViewConfig | undefined>(undefined);

function closePopovers() {
  configOpen.value = false;
  exportMenuOpen.value = false;
}

function isEventInside(event: Event, container: HTMLElement | null): boolean {
  if (!container) return false;
  const path = typeof event.composedPath === 'function' ? event.composedPath() : [];
  if (path.includes(container)) return true;
  const target = event.target as Node | null;
  return Boolean(target && container.contains(target));
}

function handleOutsideInteraction(event: Event) {
  if (configOpen.value && !isEventInside(event, configAnchorRef.value)) {
    configOpen.value = false;
  }
  if (exportMenuOpen.value && !isEventInside(event, exportAnchorRef.value)) {
    exportMenuOpen.value = false;
  }
}

function handleDocumentKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape' && (configOpen.value || exportMenuOpen.value)) {
    closePopovers();
  }
}

onMounted(() => {
  if (typeof document !== 'undefined') {
    document.addEventListener('pointerdown', handleOutsideInteraction);
    document.addEventListener('click', handleOutsideInteraction);
    document.addEventListener('keydown', handleDocumentKeydown);
  }
});

onUnmounted(() => {
  if (typeof document !== 'undefined') {
    document.removeEventListener('pointerdown', handleOutsideInteraction);
    document.removeEventListener('click', handleOutsideInteraction);
    document.removeEventListener('keydown', handleDocumentKeydown);
  }
});

watch(
  () => props.pendingPartial,
  (val) => {
    if (!val) partialLocalView.value = undefined;
  },
);

watch(
  () => props.visualTurn?.id,
  () => {
    closePopovers();
    activeTab.value = 'map';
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

const rawDetailSpec = computed<ChartSpec>(() => ({
  ...spec.value,
  encoding: { x: spec.value.encoding?.x ?? null, y: spec.value.encoding?.y ?? null, color: null },
  top_n: null,
}));

const rawDetailView = computed<ChartViewConfig | undefined>(() =>
  effectiveView.value?.sort ? { sort: effectiveView.value.sort } : undefined,
);

function formatKpiMetric(val: number, unit?: string): string {
  if (!Number.isFinite(val)) return '—';
  const trimmed = (unit || '').trim();
  if (isRatioUnit(trimmed)) {
    const pct = trimmed.toLowerCase() === 'ratio' ? val * 100 : val;
    return `${pct.toFixed(1)}%`;
  }
  const digits = Math.abs(val) >= 10000 ? 0 : 1;
  const formatted = val.toLocaleString('zh-CN', { maximumFractionDigits: digits });
  return trimmed ? `${formatted} ${trimmed}` : formatted;
}

const kpiHighlights = computed<KpiHighlight[]>(() => {
  const res = activeResult.value;
  if (!res) return [];

  // Priority 1: Backend-computed highlights
  if (Array.isArray(res.highlights) && res.highlights.length > 0) {
    const cleaned = res.highlights
      .filter((item) => item && typeof item.label === 'string' && typeof item.value === 'string' && item.label.trim() && item.value.trim())
      .slice(0, 3)
      .map((item) => ({
        label: item.label.trim(),
        value: item.value.trim(),
        sub: item.sub?.trim() || '',
      }));
    if (cleaned.length > 0) return cleaned;
  }

  // Priority 2: Smart frontend fallback from table + spec
  if (res.chart_type === 'none' || table.value.rows.length === 0) return [];

  const cols = table.value.columns;
  const measureCols = cols.filter((c) => c.role === 'measure');
  if (measureCols.length === 0) return [];

  const targetYKey = effectiveView.value?.encoding?.y ?? spec.value.encoding?.y;
  const yCol =
    measureCols.find((c) => c.key === targetYKey) ??
    measureCols.find((c) => /actual|real/i.test(c.key) || /实际|当日/.test(c.label)) ??
    measureCols[0];
  const targetXKey = effectiveView.value?.encoding?.x ?? spec.value.encoding?.x;
  const xCol =
    cols.find((c) => c.key === targetXKey) ??
    cols.find((c) => c.role === 'time') ??
    cols.find((c) => c.role === 'dimension');

  const yUnit = yCol.unit || spec.value.unit || '';

  // For multi-series long/tidy tables (e.g. actual vs baseline grouped by color/dimension),
  // isolate the primary/actual series so the 3-KPI strip stays consistent with the main curve & prose.
  const explicitColorKey = effectiveView.value?.encoding?.color ?? spec.value.encoding?.color ?? null;
  let seriesCol = explicitColorKey
    ? cols.find((c) => c.key === explicitColorKey && c.key !== xCol?.key && c.key !== yCol.key)
    : undefined;

  if (!seriesCol && xCol) {
    const seenX = new Set<string>();
    let hasDuplicateX = false;
    for (const row of table.value.rows) {
      const k = String(row[xCol.key] ?? '');
      if (seenX.has(k)) {
        hasDuplicateX = true;
        break;
      }
      seenX.add(k);
    }
    if (hasDuplicateX) {
      seriesCol = cols.find(
        (c) => c.role === 'dimension' && c.key !== xCol.key && c.key !== yCol.key,
      );
    }
  }

  let workingRows = table.value.rows;
  if (seriesCol) {
    const seriesNames: string[] = [];
    for (const row of workingRows) {
      const rawName = row[seriesCol.key];
      const name = rawName == null ? '' : String(rawName).trim();
      if (name && !seriesNames.includes(name)) {
        seriesNames.push(name);
      }
    }
    if (seriesNames.length > 1) {
      const preferred =
        seriesNames.find((name) => /实际|actual|real|当日/i.test(name)) ?? seriesNames[0];
      workingRows = workingRows.filter(
        (row) => String(row[seriesCol!.key] ?? '').trim() === preferred,
      );
    }
  }

  const validPoints: Array<{ row: Record<string, unknown>; val: number }> = [];
  for (const row of workingRows) {
    const raw = row[yCol.key];
    if (typeof raw === 'number' && Number.isFinite(raw)) {
      validPoints.push({ row, val: raw });
    }
  }
  if (validPoints.length === 0) return [];

  // Single-row multi-measure fallback (skip 1-row 1-measure to avoid duplicating KpiCard)
  if (validPoints.length === 1) {
    if (measureCols.length >= 2) {
      const row = validPoints[0].row;
      return measureCols
        .filter((c) => typeof row[c.key] === 'number' && Number.isFinite(row[c.key] as number))
        .slice(0, 3)
        .map((c) => ({
          label: c.label,
          value: formatKpiMetric(row[c.key] as number, c.unit || ''),
          sub: '',
        }));
    }
    return [];
  }

  const isTimeSeries =
    xCol?.role === 'time' || xCol?.key === 'slot' || xCol?.key === 'time_label';

  if (isTimeSeries) {
    let peakPoint = validPoints[0];
    let sum = 0;
    for (const pt of validPoints) {
      sum += pt.val;
      if (pt.val > peakPoint.val) peakPoint = pt;
    }
    const avg = sum / validPoints.length;
    const peakToAvg = avg > 0 ? peakPoint.val / avg : null;

    let peakSub = '';
    let peakSlot: number | null = null;
    if (xCol?.key === 'slot' && typeof peakPoint.row.slot === 'number' && Number.isFinite(peakPoint.row.slot)) {
      peakSlot = peakPoint.row.slot;
      peakSub = timeLabel(peakSlot);
    } else if (typeof peakPoint.row.time_label === 'string' && peakPoint.row.time_label) {
      peakSub = peakPoint.row.time_label;
    } else if (xCol && peakPoint.row[xCol.key] != null) {
      peakSub = String(peakPoint.row[xCol.key]);
    }

    let ratioSub = '日内较平稳';
    if (peakToAvg !== null) {
      if (peakSlot !== null && peakSlot >= 69 && peakSlot <= 80 && peakToAvg >= 1.8) {
        ratioSub = '晚高峰集中';
      } else if (peakToAvg >= 2.5) {
        ratioSub = '峰谷分化显著';
      } else if (peakToAvg >= 1.5) {
        ratioSub = '波峰较明显';
      }
    }

    return [
      {
        label: '全天峰值',
        value: formatKpiMetric(peakPoint.val, yUnit),
        sub: peakSub,
      },
      {
        label: '全天均值',
        value: formatKpiMetric(avg, yUnit),
        sub: '',
      },
      peakToAvg !== null
        ? {
            label: '峰均比',
            value: `${peakToAvg.toFixed(1)}×`,
            sub: ratioSub,
          }
        : {
            label: '覆盖时段',
            value: `${validPoints.length} 个`,
            sub: '',
          },
    ];
  }

  // Categorical / Ranking fallback
  const sorted = [...validPoints].sort((a, b) => b.val - a.val);
  const top1 = sorted[0];
  const top2 = sorted[1];
  const sum = sorted.reduce((acc, item) => acc + item.val, 0);
  const avg = sum / sorted.length;

  const top1Name = xCol && top1.row[xCol.key] != null ? String(top1.row[xCol.key]) : '榜首';
  const top2Name = xCol && top2?.row[xCol.key] != null ? String(top2.row[xCol.key]) : '次席';
  const additive = isAdditiveUnit(yUnit, yCol.key);

  const secondKpi: KpiHighlight =
    additive && sorted.length >= 3 && sum > 0
      ? {
          label: '前 3 占比',
          value: `${((sorted.slice(0, 3).reduce((acc, item) => acc + item.val, 0) / sum) * 100).toFixed(1)}%`,
          sub: `共 ${sorted.length} 项`,
        }
      : {
          label: '次席对照',
          value: formatKpiMetric(top2.val, yUnit),
          sub: top2Name,
        };

  return [
    {
      label: '榜首对象',
      value: formatKpiMetric(top1.val, yUnit),
      sub: top1Name,
    },
    secondKpi,
    {
      label: '样本均值',
      value: formatKpiMetric(avg, yUnit),
      sub: `共 ${sorted.length} 项`,
    },
  ];
});

function formatKpiSub(sub?: string): string {
  if (!sub) return '';
  const trimmed = sub.trim();
  if (!trimmed) return '';
  if (trimmed.startsWith('(') || trimmed.startsWith('（')) return trimmed;
  return `(${trimmed})`;
}

function humanizeSlotText(text: string): string {
  if (!text) return '';
  // 1. Strip redundant parenthetical slot tags immediately after a matching HH:MM clock
  //    e.g. "17:45（第72时段）" or "17:45 (slot 72)" -> "17:45" (never "17:45（17:45）")
  let out = text.replace(
    /(?<!\d)(\d{1,2}:\d{2})\s*[（(]\s*(?:第\s*([1-9]|[1-8]\d|9[0-6])\s*时段|slot\s*#?\s*([1-9]|[1-8]\d|9[0-6]))\s*[）)]/gi,
    (full, clock: string, cnSlot?: string, enSlot?: string) => {
      const slotNum = Number(cnSlot ?? enSlot);
      const normalizedClock = clock.length === 4 ? `0${clock}` : clock;
      if (Number.isFinite(slotNum) && timeLabel(slotNum) === normalizedClock) {
        return clock;
      }
      return full;
    },
  );
  // 2. Deduplicate any pre-existing "17:45（17:45）"
  out = out.replace(
    /(?<!\d)(\d{1,2}:\d{2})\s*[（(]\s*(\d{1,2}:\d{2})\s*[）)]/g,
    (full, left: string, right: string) => {
      const l = left.length === 4 ? `0${left}` : left;
      const r = right.length === 4 ? `0${right}` : right;
      return l === r ? left : full;
    },
  );
  // 3. Humanize remaining standalone slot references
  return out
    .replace(/第\s*([1-9]|[1-8]\d|9[0-6])\s*时段/g, (_, num) => timeLabel(Number(num)))
    .replace(/\bslot\s*#?\s*([1-9]|[1-8]\d|9[0-6])\b/gi, (_, num) => timeLabel(Number(num)));
}

const conclusionText = computed(() => {
  const raw = hasPendingVisual.value
    ? props.pendingPartial?.answer?.trim() || ''
    : props.visualTurn?.result.answer?.trim() || '';
  return humanizeSlotText(raw);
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
    <div v-if="showWelcome" class="welcome-canvas">
      <section class="overview-strip apple-card" aria-label="全市运行概览">
        <div class="strip-head">
          <h3>全市运行概览</h3>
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
        <p>在左侧自然语言提问，右侧将实时呈现交互图表、核心指标摘要、数据明细与地理分布。</p>
      </div>

      <div class="starter-columns">
        <section class="starter-group apple-card" aria-label="精选分析示例">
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

        <section class="starter-group apple-card" aria-label="专题分析剧本">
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

    <!-- Active / Streaming Apple Workbench -->
    <div v-else class="studio-shell">
      <div class="studio-scroll">
        <!-- 1. Hero Full-Width Chart Floating Card -->
        <section class="studio-card apple-card" aria-label="主图表工作室">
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
          <!-- 3-KPI Highlight Quick Strip -->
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

          <p v-if="showBaselineNoteDetail" class="baseline-note-bar" role="note">
            <Icon name="alert" :size="13" />
            <span>{{ baselineFallbackNote }}</span>
          </p>
        </section>

        <!-- 3. Bottom 3-Tab Evidence Floating Card -->
        <section class="evidence-tabs-panel apple-card" aria-label="数据明细与证据区">
          <div class="evidence-head">
            <div class="apple-segmented evidence-segmented" role="tablist" aria-label="分析证据切换">
              <button
                type="button"
                role="tab"
                class="seg-btn tab-btn"
                :class="{ active: activeTab === 'map' }"
                :aria-selected="activeTab === 'map'"
                @click="activeTab = 'map'"
              >
                <span>地理分布</span>
                <span v-if="mapOverride" class="tab-dot" title="已联动图表选点" aria-hidden="true" />
              </button>

              <button
                type="button"
                role="tab"
                class="seg-btn tab-btn"
                :class="{ active: activeTab === 'table' }"
                :aria-selected="activeTab === 'table'"
                @click="activeTab = 'table'"
              >
                <span>数据明细</span>
                <small v-if="table.rows.length" class="tab-count">
                  {{ table.row_count || table.rows.length }}
                </small>
              </button>

              <button
                type="button"
                role="tab"
                class="seg-btn tab-btn"
                :class="{ active: activeTab === 'evidence' }"
                :aria-selected="activeTab === 'evidence'"
                @click="activeTab = 'evidence'"
              >
                <span>SQL 与口径</span>
              </button>
            </div>

            <div class="evidence-actions">
              <button
                type="button"
                class="fav-btn"
                :class="{ saved: resolvedFavorite }"
                :disabled="!visualTurn || hasPendingVisual"
                :aria-pressed="resolvedFavorite"
                @click="onToggleFavorite"
              >
                <Icon name="star" :size="14" />
                <span>{{ resolvedFavorite ? '已收藏' : '收藏' }}</span>
              </button>

              <button
                type="button"
                class="jump-btn"
                :disabled="!visualTurn || hasPendingVisual"
                :title="visualTurn?.result.link ? '携带当前区/街道/网格/时段跳转监控大屏' : '跳转监控大屏'"
                @click="onJumpDashboard"
              >
                <span>定位到大屏 →</span>
              </button>
            </div>
          </div>

          <div class="tab-body" role="tabpanel">
            <div v-if="activeTab === 'map'" class="lazy-map-shell">
              <div v-if="mapFocusSummary" class="map-override-bar">
                <Icon name="pin" :size="13" />
                <span>已按图表选点联动：{{ mapFocusSummary }}</span>
              </div>
              <div class="map-frame">
                <QuestionMap :date="effectiveDate" :link="effectiveMapLink" />
              </div>
            </div>

            <template v-else-if="activeTab === 'table'">
              <DataTable :table="table" :spec="rawDetailSpec" :view="rawDetailView" :max-height="290" />
              <div v-if="evidenceFooterText || table.truncated" class="evidence-foot">
                <span v-if="evidenceFooterText" class="source-meta">{{ evidenceFooterText }}</span>
                <span v-if="table.truncated" class="truncated-pill">
                  结果已截断，当前展示前 {{ table.rows.length }} 行
                </span>
              </div>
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
          </div>
        </section>
      </div>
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

/* Welcome / Empty Canvas */
.welcome-canvas {
  flex: 1 1 auto;
  min-width: 0;
  min-height: 0;
  overflow: auto;
  padding: clamp(16px, 2vw, 24px);
  display: flex;
  flex-direction: column;
  gap: 18px;
}

.overview-strip {
  flex-shrink: 0;
  padding: 16px 20px 18px;
}

.strip-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 14px;
}

.strip-head h3 {
  margin: 0;
  font-size: 14.5px;
  font-weight: 600;
  color: var(--ink, #192F32);
  letter-spacing: -0.01em;
}

.strip-date {
  font-size: 12px;
  color: var(--ink-muted, #617575);
  padding: 2px 9px;
  border-radius: var(--radius-pill, 999px);
  background: var(--surface-subtle, #F0EFE9);
}

.kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 0;
}

.kpi-cell {
  padding: 2px 16px;
  border-left: 1px solid var(--rule-soft, rgba(25, 47, 50, 0.06));
}

.kpi-cell:first-child {
  padding-left: 0;
  border-left: none;
}

.kpi-cell dt {
  font-size: 12px;
  font-weight: 500;
  color: var(--ink-muted, #617575);
  margin-bottom: 5px;
}

.kpi-cell dd {
  font-size: clamp(19px, 1.5vw, 23px);
  font-weight: 600;
  line-height: 1.25;
  color: var(--ink, #192F32);
  letter-spacing: -0.02em;
}

.kpi-cell dd small {
  margin-left: 4px;
  font-size: 12px;
  font-weight: 400;
  color: var(--ink-muted, #617575);
}

.welcome-intro {
  flex-shrink: 0;
  padding: 2px 2px 0;
}

.welcome-intro h4 {
  margin: 0 0 4px;
  font-size: 16px;
  font-weight: 600;
  color: var(--ink, #192F32);
  letter-spacing: -0.015em;
}

.welcome-intro p {
  margin: 0;
  font-size: 13px;
  color: var(--ink-muted, #617575);
  line-height: 1.6;
}

.starter-columns {
  flex-shrink: 0;
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
}

.starter-group {
  padding: 15px 16px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.group-head {
  display: flex;
  align-items: center;
  gap: 7px;
  padding-bottom: 9px;
  border-bottom: 1px solid var(--rule-soft, rgba(25, 47, 50, 0.06));
  color: var(--ink, #192F32);
}

.group-head h5 {
  margin: 0;
  font-size: 13.5px;
  font-weight: 600;
}

.group-head span {
  margin-left: auto;
  font-size: 11.5px;
  color: var(--ink-muted, #617575);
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
  padding: 10px 12px;
  border-radius: 12px;
  border: 1px solid var(--rule-soft, rgba(25, 47, 50, 0.06));
  background: var(--rail-bg, #F7F6F1);
  color: var(--ink, #192F32);
  white-space: normal;
  line-height: 1.45;
  cursor: pointer;
  transition: background-color 140ms ease, border-color 140ms ease;
}

.starter-card:not(:disabled):hover {
  border-color: rgba(8, 124, 120, 0.3);
  background: var(--teal-soft, rgba(8, 124, 120, 0.09));
}

.starter-card.playbook:not(:disabled):hover {
  border-color: rgba(178, 106, 30, 0.3);
  background: var(--amber-soft, rgba(178, 106, 30, 0.1));
}

.starter-icon {
  width: 28px;
  height: 28px;
  border-radius: 8px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  margin-top: 1px;
}

.starter-icon.teal {
  background: rgba(8, 124, 120, 0.1);
  color: var(--teal, #087C78);
}

.starter-icon.amber {
  background: rgba(178, 106, 30, 0.12);
  color: var(--amber, #B26A1E);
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
  color: var(--ink, #192F32);
}

.starter-copy span {
  font-size: 12px;
  color: var(--ink-muted, #617575);
}

.starter-arrow {
  flex-shrink: 0;
  margin-top: 6px;
  color: var(--ink-muted, #617575);
  opacity: 0.6;
}

.starter-card:not(:disabled):hover .starter-arrow {
  color: var(--teal, #087C78);
  opacity: 1;
}

.starter-card.playbook:not(:disabled):hover .starter-arrow {
  color: var(--amber, #B26A1E);
  opacity: 1;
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

/* 3. Bottom 3-Tab Evidence Floating Card */
.evidence-tabs-panel {
  flex-shrink: 0;
  min-width: 0;
  overflow: hidden;
}

.evidence-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 12px;
  padding: 12px 16px;
  border-bottom: 1px solid var(--rule-soft, rgba(25, 47, 50, 0.06));
}

.tab-count {
  font-size: 11px;
  font-weight: 600;
  padding: 0 6px;
  border-radius: var(--radius-pill, 999px);
  background: rgba(25, 47, 50, 0.07);
  color: var(--ink-muted, #617575);
  font-variant-numeric: tabular-nums;
}

.tab-btn.active .tab-count {
  background: var(--teal-soft, rgba(8, 124, 120, 0.1));
  color: var(--teal, #087C78);
}

.tab-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--amber, #B26A1E);
}

.evidence-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

.fav-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 5px 12px;
  min-height: 32px;
  border-radius: var(--radius-control, 10px);
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  background: var(--card-bg, #FFFEFA);
  color: var(--ink-sub, #3D5250);
  font-size: 12.5px;
  font-weight: 500;
  white-space: nowrap;
  cursor: pointer;
  transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease;
}

.fav-btn:not(:disabled):hover {
  border-color: var(--rule-strong, rgba(25, 47, 50, 0.14));
  background: var(--rail-bg, #F7F6F1);
  color: var(--ink, #192F32);
}

.fav-btn.saved,
.fav-btn.saved:not(:disabled):hover {
  border-color: rgba(217, 119, 6, 0.34);
  background: #FFF9EC;
  color: var(--amber, #B26A1E);
}

.fav-btn.saved :deep(svg) {
  fill: #F5B841;
  stroke: #B26A1E;
}

.fav-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.jump-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 5px 15px;
  min-height: 32px;
  border-radius: var(--radius-pill, 999px);
  background: var(--teal, #087C78);
  border: 1px solid var(--teal, #087C78);
  color: #FFFEFA;
  font-size: 12.5px;
  font-weight: 600;
  white-space: nowrap;
  cursor: pointer;
  transition: background-color 140ms ease, border-color 140ms ease;
}

.jump-btn:not(:disabled):hover {
  background: var(--teal-hover, #066360);
  border-color: var(--teal-hover, #066360);
}

.jump-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.tab-body {
  padding: 12px 16px 14px;
}

.evidence-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 10px;
  padding-top: 8px;
  border-top: 1px solid var(--rule-soft, rgba(25, 47, 50, 0.06));
}

.source-meta {
  font-size: 11.5px;
  color: var(--ink-muted, #617575);
  font-family: var(--font-mono, "SF Mono", "JetBrains Mono", Consolas, monospace);
}

.truncated-pill {
  padding: 2px 9px;
  border-radius: var(--radius-pill, 999px);
  background: var(--amber-soft, rgba(178, 106, 30, 0.1));
  color: var(--amber, #B26A1E);
  font-size: 11px;
  font-weight: 500;
}

.tab-waiting-note {
  padding: 18px 4px;
  font-size: 13px;
  color: var(--ink-muted, #617575);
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
  padding: 7px 11px;
  border-radius: 10px;
  background: var(--slate-soft, rgba(91, 107, 130, 0.08));
  color: var(--slate, #5B6B82);
  font-size: 12px;
  font-weight: 500;
}

.map-frame {
  min-height: 380px;
  height: clamp(400px, 48vh, 500px);
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  border-radius: 12px;
  overflow: hidden;
  background: var(--card-bg, #FFFEFA);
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

@media (max-width: 720px) {
  .kpi-highlight-strip {
    grid-template-columns: minmax(0, 1fr);
    gap: 10px;
  }
  .kpi-highlight-item {
    padding: 0 0 10px;
    border-left: none;
    border-bottom: 1px solid var(--rule-soft, rgba(25, 47, 50, 0.06));
  }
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
  .evidence-head {
    padding: 10px 12px;
  }
  .tab-body {
    padding: 10px 12px 12px;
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
  .evidence-segmented {
    width: 100%;
  }
  .evidence-segmented .seg-btn {
    flex: 1 1 0;
    padding: 4px 6px;
    font-size: 12px;
  }
  .evidence-actions {
    width: 100%;
    justify-content: flex-end;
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
  .pulse-dot {
    animation: none;
  }
  .apple-pop-enter-active,
  .apple-pop-leave-active,
  .seg-btn,
  .tool-btn,
  .fav-btn,
  .jump-btn,
  .starter-card {
    transition: none;
  }
}
</style>
