<script setup lang="ts">
import { computed, useId } from 'vue';
import { format, type ChartMark, type ChartSpec, type ResultTable } from '@/api/models';
import { getMarkCompatibility, isRatioUnit, MARK_LABELS, resolveDefaultMark } from '../charting/compat';
import { applyViewTransform, type ChartViewConfig } from '../charting/transform';

const props = withDefaults(
  defineProps<{
    table?: ResultTable | null;
    spec?: ChartSpec | null;
    view?: ChartViewConfig | null;
    kind?: ChartMark | 'single' | 'none' | string;
    width?: number;
    height?: number;
  }>(),
  {
    table: null,
    spec: null,
    view: null,
    kind: '',
    width: 84,
    height: 50,
  },
);

const uid = useId();
const areaGradId = `thumb-area-${uid}`;
const lineGradId = `thumb-line-${uid}`;

const PALETTE = ['#087C78', '#5B6B82', '#B26A1E', '#2F9E57', '#4EA59B', '#8A9BB5'];
const BAR_RAMP = ['#087C78', '#2A958B', '#5BB2A8', '#8EC8C1', '#BDDDD8'];

function normalizeKind(raw?: string): ChartMark {
  switch (raw) {
    case 'single':
    case 'kpi':
      return 'kpi';
    case 'bar_horizontal':
      return 'bar_horizontal';
    case 'bar':
      return 'bar';
    case 'line':
      return 'line';
    case 'area':
      return 'area';
    case 'pie':
      return 'pie';
    case 'scatter':
      return 'scatter';
    case 'table':
    default:
      return 'table';
  }
}

const resolvedMark = computed<ChartMark>(() => {
  if (props.table && props.spec && props.table.rows.length > 0) {
    if (props.view?.mark) {
      const compat = getMarkCompatibility(props.table, props.spec);
      const matched = compat.find((c) => c.mark === props.view?.mark);
      if (matched?.enabled) return matched.mark;
    }
    return resolveDefaultMark(props.table, props.spec);
  }
  if (props.view?.mark) return props.view.mark;
  if (props.spec?.mark) return props.spec.mark;
  return normalizeKind(props.kind);
});

const transformed = computed(() => {
  if (!props.table || !props.spec || props.table.rows.length === 0) return null;
  return applyViewTransform(props.table, props.spec, props.view ?? undefined);
});

const thumbLabel = computed(() => {
  const title = props.spec?.title ? `${props.spec.title} · ` : '';
  return `${title}${MARK_LABELS[resolvedMark.value] || '图表预览'}`;
});

// 1. Horizontal Bars (top 5)
const hBars = computed(() => {
  const raw = transformed.value?.series[0]?.values ?? [];
  const nums = raw.filter((v): v is number => typeof v === 'number' && Number.isFinite(v)).slice(0, 5);
  const values = nums.length ? nums : [0.95, 0.78, 0.62, 0.45, 0.3];
  const maxVal = Math.max(...values.map((v) => Math.abs(v)), 1e-9);
  const count = values.length;
  const topPad = 7;
  const availH = 38;
  const gap = 3.2;
  const barH = Math.max(3.5, Math.min(6, (availH - gap * (count - 1)) / count));
  const totalH = count * barH + (count - 1) * gap;
  const startY = topPad + (availH - totalH) / 2;

  return values.map((v, i) => ({
    x: 11,
    y: Number((startY + i * (barH + gap)).toFixed(2)),
    w: Number(Math.max(8, (Math.abs(v) / maxVal) * 89).toFixed(2)),
    h: Number(barH.toFixed(2)),
    fill: BAR_RAMP[Math.min(i, BAR_RAMP.length - 1)],
  }));
});

// 2. Vertical Bars (up to 8 sampled)
const vBars = computed(() => {
  const raw = transformed.value?.series[0]?.values ?? [];
  const valid = raw.filter((v): v is number => typeof v === 'number' && Number.isFinite(v));
  let values: number[];
  if (!valid.length) {
    values = [0.42, 0.68, 0.94, 0.76, 0.54, 0.82, 0.6];
  } else if (valid.length <= 8) {
    values = valid;
  } else {
    values = Array.from({ length: 8 }, (_, i) => {
      const idx = Math.round((i * (valid.length - 1)) / 7);
      return valid[idx];
    });
  }
  const maxVal = Math.max(...values.map((v) => Math.abs(v)), 1e-9);
  const peakIdx = values.reduce((best, v, i) => (v > values[best] ? i : best), 0);
  const count = values.length;
  const leftPad = 10;
  const availW = 92;
  const gap = count > 6 ? 3 : 4.5;
  const barW = Math.max(4, Math.min(11.5, (availW - gap * (count - 1)) / count));
  const totalW = count * barW + (count - 1) * gap;
  const startX = leftPad + (availW - totalW) / 2;
  const baseY = 44;

  return values.map((v, i) => {
    const h = Math.max(4, (Math.abs(v) / maxVal) * 34);
    return {
      x: Number((startX + i * (barW + gap)).toFixed(2)),
      y: Number((baseY - h).toFixed(2)),
      w: Number(barW.toFixed(2)),
      h: Number(h.toFixed(2)),
      fill: i === peakIdx ? '#087C78' : '#72B9B0',
    };
  });
});

// 3. Line / Area (up to 28 sampled points, preserves null gaps, supports 2 series + fault band + peak dot)
const lineGeom = computed(() => {
  const tf = transformed.value;
  const fallback = [24, 21, 18, 22, 32, 46, 54, 51, 59, 72, 92, 81, 63, 48];
  const rawSeriesList =
    tf && tf.series.length > 0 ? tf.series.slice(0, 2).map((s) => s.values) : [fallback];

  const maxLen = Math.max(...rawSeriesList.map((arr) => arr.length), 1);
  const sampleCount = Math.min(maxLen, 28);
  const sampledIndices =
    sampleCount <= 1
      ? [0]
      : Array.from({ length: sampleCount }, (_, i) =>
          Math.round((i * (maxLen - 1)) / (sampleCount - 1)),
        );

  const sampledSeries = rawSeriesList.map((arr) =>
    sampledIndices.map((idx) => {
      const v = arr[idx];
      return typeof v === 'number' && Number.isFinite(v) ? v : null;
    }),
  );

  const allNums = sampledSeries.flat().filter((v): v is number => v !== null);
  const minVal = allNums.length ? Math.min(...allNums) : 0;
  const maxVal = allNums.length ? Math.max(...allNums) : 1;
  const span = maxVal - minVal;

  const left = 8;
  const right = 104;
  const top = 9;
  const bottom = 43.5;

  const xAt = (i: number) =>
    sampleCount <= 1 ? (left + right) / 2 : left + (i / (sampleCount - 1)) * (right - left);
  const yAt = (v: number) =>
    span < 1e-9 ? (top + bottom) / 2 : bottom - ((v - minVal) / span) * (bottom - top);

  const peak: { point: { cx: number; cy: number } | null; val: number } = {
    point: null,
    val: -Infinity,
  };

  const seriesPaths = sampledSeries.map((vals, sIdx) => {
    const strokeSegments: string[] = [];
    const areaSegments: string[] = [];
    let curPts: Array<[number, number]> = [];

    const flush = () => {
      if (curPts.length >= 2) {
        const lineD = curPts
          .map(([x, y], idx) => `${idx === 0 ? 'M' : 'L'}${x.toFixed(1)},${y.toFixed(1)}`)
          .join(' ');
        strokeSegments.push(lineD);
        if (sIdx === 0) {
          const firstX = curPts[0][0].toFixed(1);
          const lastX = curPts[curPts.length - 1][0].toFixed(1);
          areaSegments.push(`${lineD} L${lastX},${bottom} L${firstX},${bottom} Z`);
        }
      } else if (curPts.length === 1) {
        const [x, y] = curPts[0];
        strokeSegments.push(
          `M${(x - 1).toFixed(1)},${y.toFixed(1)} L${(x + 1).toFixed(1)},${y.toFixed(1)}`,
        );
      }
      curPts = [];
    };

    for (let i = 0; i < vals.length; i++) {
      const v = vals[i];
      if (v === null) {
        flush();
      } else {
        const x = xAt(i);
        const y = yAt(v);
        curPts.push([x, y]);
        if (sIdx === 0 && v > peak.val) {
          peak.val = v;
          peak.point = { cx: Number(x.toFixed(1)), cy: Number(y.toFixed(1)) };
        }
      }
    }
    flush();

    return {
      strokeSegments,
      areaSegments,
      stroke: sIdx === 0 ? '#087C78' : '#5B6B82',
      dashed: sIdx > 0,
    };
  });

  // Highlight band (e.g., 2026-09-07 fault window slot 69..80)
  let highlightRect: { x: number; w: number } | null = null;
  const hl = props.view?.fault === false ? undefined : props.spec?.highlights?.[0];
  if (hl && tf && tf.xRawValues.length > 1) {
    const rawNums = tf.xRawValues.map((v) => Number(v));
    const fromNum = Number(hl.from);
    const toNum = Number(hl.to);
    if (Number.isFinite(fromNum) && Number.isFinite(toNum)) {
      const startIdx = rawNums.findIndex((n) => Number.isFinite(n) && n >= fromNum);
      let endIdx = -1;
      for (let i = rawNums.length - 1; i >= 0; i--) {
        if (Number.isFinite(rawNums[i]) && rawNums[i] <= toNum) {
          endIdx = i;
          break;
        }
      }
      if (startIdx >= 0 && endIdx >= startIdx) {
        const denom = Math.max(1, rawNums.length - 1);
        const x1 = left + (startIdx / denom) * (right - left);
        const x2 = left + (endIdx / denom) * (right - left);
        highlightRect = {
          x: Number(x1.toFixed(1)),
          w: Number(Math.max(4.5, x2 - x1).toFixed(1)),
        };
      }
    }
  }

  return { seriesPaths, highlightRect, peakPoint: span > 1e-9 ? peak.point : null };
});

// 4. KPI display
const kpiDisplay = computed(() => {
  const tf = transformed.value;
  const firstRow = props.table?.rows?.[0];
  const rawVal =
    tf?.series[0]?.values?.[0] ??
    (firstRow && typeof firstRow.value === 'number' ? firstRow.value : undefined);
  const unit = tf?.unit || props.spec?.unit || '';

  if (rawVal == null || !Number.isFinite(rawVal)) {
    return { valueText: '—', unitText: unit && !isRatioUnit(unit) ? unit : '', fontSize: 16 };
  }

  let valueText: string;
  let unitText = unit && !isRatioUnit(unit) ? unit : '';

  if (isRatioUnit(unit)) {
    valueText = format(rawVal, 'ratio');
    unitText = '';
  } else if (Math.abs(rawVal) >= 1_000_000) {
    valueText = `${(rawVal / 10_000).toFixed(1)}万`;
  } else if (Math.abs(rawVal) >= 100_000) {
    valueText = `${(rawVal / 10_000).toFixed(2)}万`;
  } else {
    valueText = format(rawVal, unit, Math.abs(rawVal) >= 100 ? 1 : 2);
  }

  const fontSize = valueText.length > 8 ? 12 : valueText.length > 6 ? 14 : 16;
  return { valueText, unitText, fontSize };
});

// 5. Pie / Donut ring
const pieSlices = computed(() => {
  const raw = transformed.value?.series[0]?.values ?? [];
  const nums = raw
    .filter((v): v is number => typeof v === 'number' && Number.isFinite(v) && v > 0)
    .slice(0, 6);
  const values = nums.length ? nums : [42, 28, 18, 12];
  const total = values.reduce((acc, v) => acc + v, 0) || 1;
  const r = 14.5;
  const c = 2 * Math.PI * r;
  let offset = 0;

  return values.map((v, i) => {
    const frac = v / total;
    const len = Math.max(0.5, frac * c);
    const slice = {
      dash: `${len.toFixed(2)} ${c.toFixed(2)}`,
      offset: Number((-offset).toFixed(2)),
      color: PALETTE[i % PALETTE.length],
    };
    offset += len;
    return slice;
  });
});

// 6. Scatter dots
const scatterDots = computed(() => {
  const tf = transformed.value;
  if (!tf || tf.series.length === 0) {
    return [
      { cx: 18, cy: 38, fill: '#087C78' },
      { cx: 30, cy: 31, fill: '#087C78' },
      { cx: 42, cy: 26, fill: '#5B6B82' },
      { cx: 54, cy: 34, fill: '#087C78' },
      { cx: 66, cy: 20, fill: '#5B6B82' },
      { cx: 78, cy: 17, fill: '#087C78' },
      { cx: 92, cy: 12, fill: '#B26A1E' },
    ];
  }

  const xArr = tf.series.length >= 2 ? tf.series[0].values : tf.series[0].values.map((_, i) => i + 1);
  const yArr = tf.series.length >= 2 ? tf.series[1].values : tf.series[0].values;

  const pairs: Array<[number, number]> = [];
  const len = Math.min(xArr.length, yArr.length);
  const step = Math.max(1, Math.ceil(len / 24));
  for (let i = 0; i < len; i += step) {
    const xv = xArr[i];
    const yv = yArr[i];
    if (typeof xv === 'number' && Number.isFinite(xv) && typeof yv === 'number' && Number.isFinite(yv)) {
      pairs.push([xv, yv]);
    }
  }
  if (!pairs.length) {
    return [{ cx: 56, cy: 26, fill: '#087C78' }];
  }

  const xs = pairs.map((p) => p[0]);
  const ys = pairs.map((p) => p[1]);
  const minX = Math.min(...xs);
  const maxX = Math.max(...xs);
  const minY = Math.min(...ys);
  const maxY = Math.max(...ys);
  const spanX = maxX - minX || 1;
  const spanY = maxY - minY || 1;

  return pairs.map(([x, y], i) => ({
    cx: Number((14 + ((x - minX) / spanX) * 86).toFixed(1)),
    cy: Number((42 - ((y - minY) / spanY) * 32).toFixed(1)),
    fill: i % 3 === 0 ? '#5B6B82' : '#087C78',
  }));
});
</script>

<template>
  <svg
    class="mini-chart-thumb"
    :width="width"
    :height="height"
    viewBox="0 0 112 52"
    fill="none"
    role="img"
    :aria-label="thumbLabel"
    :data-mark="resolvedMark"
  >
    <defs>
      <linearGradient :id="areaGradId" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="#087C78" stop-opacity="0.22" />
        <stop offset="100%" stop-color="#087C78" stop-opacity="0.02" />
      </linearGradient>
      <linearGradient :id="lineGradId" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="#087C78" stop-opacity="0.11" />
        <stop offset="100%" stop-color="#087C78" stop-opacity="0.0" />
      </linearGradient>
    </defs>

    <rect
      x="0.5"
      y="0.5"
      width="111"
      height="51"
      rx="8.5"
      fill="#F3F2EC"
      stroke="rgba(25, 47, 50, 0.08)"
    />

    <!-- Horizontal bar chart -->
    <g v-if="resolvedMark === 'bar_horizontal'">
      <line x1="10.5" y1="7" x2="10.5" y2="45" stroke="rgba(25, 47, 50, 0.10)" stroke-width="1" />
      <rect
        v-for="(bar, idx) in hBars"
        :key="idx"
        :x="bar.x"
        :y="bar.y"
        :width="bar.w"
        :height="bar.h"
        rx="2"
        :fill="bar.fill"
      />
    </g>

    <!-- Vertical bar chart -->
    <g v-else-if="resolvedMark === 'bar'">
      <line x1="8" y1="44.5" x2="104" y2="44.5" stroke="rgba(25, 47, 50, 0.10)" stroke-width="1" />
      <rect
        v-for="(bar, idx) in vBars"
        :key="idx"
        :x="bar.x"
        :y="bar.y"
        :width="bar.w"
        :height="bar.h"
        rx="2"
        :fill="bar.fill"
      />
    </g>

    <!-- Line / Area chart -->
    <g v-else-if="resolvedMark === 'line' || resolvedMark === 'area'">
      <line x1="8" y1="18" x2="104" y2="18" stroke="rgba(25, 47, 50, 0.055)" stroke-width="0.8" />
      <line x1="8" y1="31" x2="104" y2="31" stroke="rgba(25, 47, 50, 0.055)" stroke-width="0.8" />
      <line x1="8" y1="43.5" x2="104" y2="43.5" stroke="rgba(25, 47, 50, 0.10)" stroke-width="0.9" />
      <rect
        v-if="lineGeom.highlightRect"
        :x="lineGeom.highlightRect.x"
        y="7.5"
        :width="lineGeom.highlightRect.w"
        height="36"
        rx="2"
        fill="rgba(217, 56, 41, 0.11)"
      />
      <template v-for="(s, sIdx) in lineGeom.seriesPaths" :key="sIdx">
        <path
          v-for="(areaD, aIdx) in s.areaSegments"
          :key="'a-' + aIdx"
          :d="areaD"
          :fill="resolvedMark === 'area' ? `url(#${areaGradId})` : `url(#${lineGradId})`"
        />
        <path
          v-for="(strokeD, lIdx) in s.strokeSegments"
          :key="'l-' + lIdx"
          :d="strokeD"
          :stroke="s.stroke"
          :stroke-width="sIdx === 0 ? 1.85 : 1.25"
          :stroke-dasharray="s.dashed ? '2.5 2' : undefined"
          stroke-linecap="round"
          stroke-linejoin="round"
        />
      </template>
      <circle
        v-if="lineGeom.peakPoint"
        :cx="lineGeom.peakPoint.cx"
        :cy="lineGeom.peakPoint.cy"
        r="2.4"
        fill="#087C78"
        stroke="#FFFEFA"
        stroke-width="1"
      />
    </g>

    <!-- KPI card -->
    <g v-else-if="resolvedMark === 'kpi'">
      <rect x="11" y="10" width="20" height="2.6" rx="1.3" fill="#087C78" />
      <text
        x="11"
        y="31"
        :font-size="kpiDisplay.fontSize"
        font-weight="700"
        fill="#192F32"
        font-family="-apple-system, BlinkMacSystemFont, 'SF Pro Text', 'PingFang SC', 'Microsoft YaHei', sans-serif"
      >
        {{ kpiDisplay.valueText }}
      </text>
      <text
        v-if="kpiDisplay.unitText"
        x="11"
        y="43"
        font-size="9.5"
        fill="#617575"
        font-family="-apple-system, BlinkMacSystemFont, 'SF Pro Text', 'PingFang SC', 'Microsoft YaHei', sans-serif"
      >
        {{ kpiDisplay.unitText }}
      </text>
    </g>

    <!-- Pie / Donut chart -->
    <g v-else-if="resolvedMark === 'pie'">
      <circle cx="34" cy="26" r="14.5" stroke="rgba(25, 47, 50, 0.07)" stroke-width="6.2" />
      <circle
        v-for="(slice, idx) in pieSlices"
        :key="idx"
        cx="34"
        cy="26"
        r="14.5"
        :stroke="slice.color"
        stroke-width="6.2"
        :stroke-dasharray="slice.dash"
        :stroke-dashoffset="slice.offset"
        transform="rotate(-90 34 26)"
      />
      <rect x="59" y="14" width="6" height="4" rx="1.5" fill="#087C78" />
      <rect x="69" y="14.5" width="29" height="3" rx="1.5" fill="rgba(25, 47, 50, 0.15)" />
      <rect x="59" y="24" width="6" height="4" rx="1.5" fill="#5B6B82" />
      <rect x="69" y="24.5" width="23" height="3" rx="1.5" fill="rgba(25, 47, 50, 0.15)" />
      <rect x="59" y="34" width="6" height="4" rx="1.5" fill="#B26A1E" />
      <rect x="69" y="34.5" width="17" height="3" rx="1.5" fill="rgba(25, 47, 50, 0.15)" />
    </g>

    <!-- Scatter plot -->
    <g v-else-if="resolvedMark === 'scatter'">
      <line x1="12" y1="8" x2="12" y2="44" stroke="rgba(25, 47, 50, 0.10)" stroke-width="1" />
      <line x1="12" y1="44" x2="104" y2="44" stroke="rgba(25, 47, 50, 0.10)" stroke-width="1" />
      <circle
        v-for="(pt, idx) in scatterDots"
        :key="idx"
        :cx="pt.cx"
        :cy="pt.cy"
        r="2.4"
        :fill="pt.fill"
        fill-opacity="0.86"
      />
    </g>

    <!-- Table wireframe -->
    <g v-else>
      <rect x="8" y="8" width="96" height="8" rx="2.5" fill="rgba(8, 124, 120, 0.10)" />
      <rect x="12" y="11" width="26" height="2.2" rx="1.1" fill="#5B6B82" fill-opacity="0.7" />
      <rect x="76" y="11" width="22" height="2.2" rx="1.1" fill="#087C78" fill-opacity="0.75" />
      <line x1="8" y1="22" x2="104" y2="22" stroke="rgba(25, 47, 50, 0.07)" stroke-width="1" />
      <line x1="8" y1="31" x2="104" y2="31" stroke="rgba(25, 47, 50, 0.07)" stroke-width="1" />
      <line x1="8" y1="40" x2="104" y2="40" stroke="rgba(25, 47, 50, 0.07)" stroke-width="1" />
      <rect x="12" y="17.5" width="32" height="2.2" rx="1.1" fill="rgba(25, 47, 50, 0.18)" />
      <rect x="82" y="17.5" width="16" height="2.2" rx="1.1" fill="#4BA399" />
      <rect x="12" y="26.5" width="24" height="2.2" rx="1.1" fill="rgba(25, 47, 50, 0.18)" />
      <rect x="78" y="26.5" width="20" height="2.2" rx="1.1" fill="#4BA399" />
      <rect x="12" y="35.5" width="36" height="2.2" rx="1.1" fill="rgba(25, 47, 50, 0.18)" />
      <rect x="84" y="35.5" width="14" height="2.2" rx="1.1" fill="#4BA399" />
      <rect x="12" y="43.5" width="28" height="2.2" rx="1.1" fill="rgba(25, 47, 50, 0.18)" />
      <rect x="80" y="43.5" width="18" height="2.2" rx="1.1" fill="#4BA399" />
    </g>
  </svg>
</template>

<style scoped>
.mini-chart-thumb {
  display: block;
  flex-shrink: 0;
  border-radius: 9px;
  font-variant-numeric: tabular-nums;
}
</style>
