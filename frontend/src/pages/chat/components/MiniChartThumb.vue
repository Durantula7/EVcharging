<script setup lang="ts">
import { computed } from 'vue';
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
    width: 108,
    height: 52,
  },
);

const PALETTE = ['#087c78', '#637baa', '#ba6429', '#4da69b', '#879cc2', '#d7965d'];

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
  const topPad = 6;
  const availH = 40;
  const gap = 3;
  const barH = Math.max(3.5, Math.min(6.5, (availH - gap * (count - 1)) / count));
  const totalH = count * barH + (count - 1) * gap;
  const startY = topPad + (availH - totalH) / 2;

  return values.map((v, i) => ({
    x: 12,
    y: Number((startY + i * (barH + gap)).toFixed(2)),
    w: Number(Math.max(8, (Math.abs(v) / maxVal) * 88).toFixed(2)),
    h: Number(barH.toFixed(2)),
    fill: i === 0 ? '#087c78' : i === 1 ? '#36968c' : '#79bdb4',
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
  const barW = Math.max(4, Math.min(12, (availW - gap * (count - 1)) / count));
  const totalW = count * barW + (count - 1) * gap;
  const startX = leftPad + (availW - totalW) / 2;
  const baseY = 45;

  return values.map((v, i) => {
    const h = Math.max(4, (Math.abs(v) / maxVal) * 35);
    return {
      x: Number((startX + i * (barW + gap)).toFixed(2)),
      y: Number((baseY - h).toFixed(2)),
      w: Number(barW.toFixed(2)),
      h: Number(h.toFixed(2)),
      fill: i === peakIdx ? '#087c78' : '#6cb4aa',
    };
  });
});

// 3. Line / Area (up to 24 sampled points, preserves null gaps, supports 2 series + fault band)
const lineGeom = computed(() => {
  const tf = transformed.value;
  const fallback = [26, 22, 19, 24, 34, 48, 56, 52, 61, 74, 88, 79, 64, 52];
  const rawSeriesList =
    tf && tf.series.length > 0
      ? tf.series.slice(0, 2).map((s) => s.values)
      : [fallback];

  const maxLen = Math.max(...rawSeriesList.map((arr) => arr.length), 1);
  const sampleCount = Math.min(maxLen, 24);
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
  const top = 8;
  const bottom = 44;

  const xAt = (i: number) =>
    sampleCount <= 1
      ? (left + right) / 2
      : left + (i / (sampleCount - 1)) * (right - left);
  const yAt = (v: number) =>
    span < 1e-9 ? (top + bottom) / 2 : bottom - ((v - minVal) / span) * (bottom - top);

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
        strokeSegments.push(`M${(x - 1).toFixed(1)},${y.toFixed(1)} L${(x + 1).toFixed(1)},${y.toFixed(1)}`);
      }
      curPts = [];
    };

    vals.forEach((v, i) => {
      if (v === null) {
        flush();
      } else {
        curPts.push([xAt(i), yAt(v)]);
      }
    });
    flush();

    return {
      strokeSegments,
      areaSegments,
      stroke: sIdx === 0 ? '#087c78' : '#637baa',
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
          w: Number(Math.max(4, x2 - x1).toFixed(1)),
        };
      }
    }
  }

  return { seriesPaths, highlightRect };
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
  const r = 15;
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
      { cx: 18, cy: 38, fill: '#087c78' },
      { cx: 30, cy: 31, fill: '#087c78' },
      { cx: 42, cy: 26, fill: '#637baa' },
      { cx: 54, cy: 34, fill: '#087c78' },
      { cx: 66, cy: 20, fill: '#637baa' },
      { cx: 78, cy: 17, fill: '#087c78' },
      { cx: 92, cy: 12, fill: '#ba6429' },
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
    return [{ cx: 56, cy: 26, fill: '#087c78' }];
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
    fill: i % 3 === 0 ? '#637baa' : '#087c78',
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
    <rect x="0.5" y="0.5" width="111" height="51" rx="5.5" fill="#faf9f5" stroke="#e2e8e4" />

    <!-- Horizontal bar chart -->
    <g v-if="resolvedMark === 'bar_horizontal'">
      <line x1="11.5" y1="6" x2="11.5" y2="46" stroke="#d5dfda" stroke-width="1" />
      <rect
        v-for="(bar, idx) in hBars"
        :key="idx"
        :x="bar.x"
        :y="bar.y"
        :width="bar.w"
        :height="bar.h"
        rx="1.8"
        :fill="bar.fill"
      />
    </g>

    <!-- Vertical bar chart -->
    <g v-else-if="resolvedMark === 'bar'">
      <line x1="8" y1="45.5" x2="104" y2="45.5" stroke="#d5dfda" stroke-width="1" />
      <rect
        v-for="(bar, idx) in vBars"
        :key="idx"
        :x="bar.x"
        :y="bar.y"
        :width="bar.w"
        :height="bar.h"
        rx="1.5"
        :fill="bar.fill"
      />
    </g>

    <!-- Line / Area chart -->
    <g v-else-if="resolvedMark === 'line' || resolvedMark === 'area'">
      <line x1="8" y1="16" x2="104" y2="16" stroke="#ebf0ed" stroke-width="0.8" />
      <line x1="8" y1="30" x2="104" y2="30" stroke="#ebf0ed" stroke-width="0.8" />
      <line x1="8" y1="44" x2="104" y2="44" stroke="#d5dfda" stroke-width="1" />
      <rect
        v-if="lineGeom.highlightRect"
        :x="lineGeom.highlightRect.x"
        y="7"
        :width="lineGeom.highlightRect.w"
        height="37"
        fill="rgba(206, 103, 68, 0.18)"
      />
      <template v-for="(s, sIdx) in lineGeom.seriesPaths" :key="sIdx">
        <path
          v-for="(areaD, aIdx) in resolvedMark === 'area' ? s.areaSegments : []"
          :key="'a-' + aIdx"
          :d="areaD"
          fill="rgba(8, 124, 120, 0.14)"
        />
        <path
          v-for="(strokeD, lIdx) in s.strokeSegments"
          :key="'l-' + lIdx"
          :d="strokeD"
          :stroke="s.stroke"
          :stroke-width="sIdx === 0 ? 1.8 : 1.25"
          :stroke-dasharray="s.dashed ? '2.5 2' : undefined"
          stroke-linecap="round"
          stroke-linejoin="round"
        />
      </template>
    </g>

    <!-- KPI card -->
    <g v-else-if="resolvedMark === 'kpi'">
      <rect x="10" y="9" width="22" height="2.6" rx="1.3" fill="#087c78" />
      <text
        x="10"
        y="31"
        :font-size="kpiDisplay.fontSize"
        font-weight="700"
        fill="#087c78"
        font-family="ui-sans-serif, system-ui, 'Microsoft YaHei', sans-serif"
      >
        {{ kpiDisplay.valueText }}
      </text>
      <text
        v-if="kpiDisplay.unitText"
        x="10"
        y="43"
        font-size="9.5"
        fill="#607270"
        font-family="ui-sans-serif, system-ui, 'Microsoft YaHei', sans-serif"
      >
        {{ kpiDisplay.unitText }}
      </text>
    </g>

    <!-- Pie / Donut chart -->
    <g v-else-if="resolvedMark === 'pie'">
      <circle cx="34" cy="26" r="15" stroke="#e9efec" stroke-width="6.5" />
      <circle
        v-for="(slice, idx) in pieSlices"
        :key="idx"
        cx="34"
        cy="26"
        r="15"
        :stroke="slice.color"
        stroke-width="6.5"
        :stroke-dasharray="slice.dash"
        :stroke-dashoffset="slice.offset"
        transform="rotate(-90 34 26)"
      />
      <rect x="60" y="14" width="6" height="4" rx="1" fill="#087c78" />
      <rect x="70" y="14.5" width="28" height="3" rx="1.5" fill="#d3ded9" />
      <rect x="60" y="24" width="6" height="4" rx="1" fill="#637baa" />
      <rect x="70" y="24.5" width="22" height="3" rx="1.5" fill="#d3ded9" />
      <rect x="60" y="34" width="6" height="4" rx="1" fill="#ba6429" />
      <rect x="70" y="34.5" width="17" height="3" rx="1.5" fill="#d3ded9" />
    </g>

    <!-- Scatter plot -->
    <g v-else-if="resolvedMark === 'scatter'">
      <line x1="12" y1="8" x2="12" y2="44" stroke="#d5dfda" stroke-width="1" />
      <line x1="12" y1="44" x2="104" y2="44" stroke="#d5dfda" stroke-width="1" />
      <circle
        v-for="(pt, idx) in scatterDots"
        :key="idx"
        :cx="pt.cx"
        :cy="pt.cy"
        r="2.4"
        :fill="pt.fill"
        fill-opacity="0.84"
      />
    </g>

    <!-- Table wireframe -->
    <g v-else>
      <rect x="8" y="8" width="96" height="8" rx="2" fill="#e9f1ee" />
      <rect x="12" y="11" width="26" height="2.2" rx="1.1" fill="#637baa" fill-opacity="0.7" />
      <rect x="76" y="11" width="22" height="2.2" rx="1.1" fill="#087c78" fill-opacity="0.7" />
      <line x1="8" y1="22" x2="104" y2="22" stroke="#e4ebe7" stroke-width="1" />
      <line x1="8" y1="31" x2="104" y2="31" stroke="#e4ebe7" stroke-width="1" />
      <line x1="8" y1="40" x2="104" y2="40" stroke="#e4ebe7" stroke-width="1" />
      <rect x="12" y="17.5" width="32" height="2.2" rx="1.1" fill="#b7c6c2" />
      <rect x="82" y="17.5" width="16" height="2.2" rx="1.1" fill="#66aba1" />
      <rect x="12" y="26.5" width="24" height="2.2" rx="1.1" fill="#b7c6c2" />
      <rect x="78" y="26.5" width="20" height="2.2" rx="1.1" fill="#66aba1" />
      <rect x="12" y="35.5" width="36" height="2.2" rx="1.1" fill="#b7c6c2" />
      <rect x="84" y="35.5" width="14" height="2.2" rx="1.1" fill="#66aba1" />
      <rect x="12" y="43.5" width="28" height="2.2" rx="1.1" fill="#b7c6c2" />
      <rect x="80" y="43.5" width="18" height="2.2" rx="1.1" fill="#66aba1" />
    </g>
  </svg>
</template>

<style scoped>
.mini-chart-thumb {
  display: block;
  flex-shrink: 0;
  font-variant-numeric: tabular-nums;
}
</style>
