import { use, type ComposeOption } from 'echarts/core';
import {
  BarChart,
  LineChart,
  ScatterChart,
  PieChart,
  type BarSeriesOption,
  type LineSeriesOption,
  type ScatterSeriesOption,
  type PieSeriesOption,
} from 'echarts/charts';
import {
  GridComponent,
  TooltipComponent,
  LegendComponent,
  MarkAreaComponent,
  MarkLineComponent,
  MarkPointComponent,
  DatasetComponent,
  type GridComponentOption,
  type TooltipComponentOption,
  type LegendComponentOption,
  type MarkAreaComponentOption,
  type MarkPointComponentOption,
  type DatasetComponentOption,
} from 'echarts/components';
import { CanvasRenderer } from 'echarts/renderers';
import { timeLabel, type ChartHighlight, type ChartSpec, type ResultTable } from '@/api/models';
import { resolveDefaultMark } from './compat';
import { applyViewTransform, type ChartViewConfig } from './transform';
import {
  APPLE_FONT_SANS,
  CHART_PALETTE,
  FAULT_WINDOW_RANGE,
  WARM_GRID_OPTION,
  WARM_LEGEND_OPTION,
  WARM_THEME_COLORS,
  WARM_TOOLTIP_OPTION,
} from './theme';

use([
  BarChart,
  LineChart,
  ScatterChart,
  PieChart,
  GridComponent,
  TooltipComponent,
  LegendComponent,
  MarkAreaComponent,
  MarkLineComponent,
  MarkPointComponent,
  DatasetComponent,
  CanvasRenderer,
]);

export type ChartEChartsOption = ComposeOption<
  | BarSeriesOption
  | LineSeriesOption
  | ScatterSeriesOption
  | PieSeriesOption
  | GridComponentOption
  | TooltipComponentOption
  | LegendComponentOption
  | MarkAreaComponentOption
  | MarkPointComponentOption
  | DatasetComponentOption
>;

export type BuildEChartsOptionInput = {
  table: ResultTable;
  spec: ChartSpec;
  view?: ChartViewConfig;
  date?: string;
};

function isRawRatio(unit?: string | null): boolean {
  return unit?.trim().toLowerCase() === 'ratio';
}

function isPercentUnit(unit?: string | null): boolean {
  const u = unit?.trim().toLowerCase();
  return u === 'ratio' || u === '%' || u === 'percent' || u === 'pct';
}

function scaleForDisplay(val: number | null, unit?: string | null): number | null {
  if (val === null || !Number.isFinite(val)) return null;
  return isRawRatio(unit) ? val * 100 : val;
}

function formatDisplayNumber(val: number | null | undefined, unit?: string | null, digits = 2): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return '—';
  if (isPercentUnit(unit)) {
    return val.toFixed(digits) + '%';
  }
  const formatted = val.toLocaleString('zh-CN', { maximumFractionDigits: digits });
  return unit ? `${formatted} ${unit}` : formatted;
}

function formatAxisNumber(val: number, unit?: string | null): string {
  if (!Number.isFinite(val)) return '—';
  if (isPercentUnit(unit)) {
    return `${val.toFixed(Math.abs(val) < 10 ? 1 : 0)}%`;
  }
  return val.toLocaleString('zh-CN', { maximumFractionDigits: 1 });
}

function hexToRgba(hexColor: string, alpha: number): string {
  const clean = hexColor.replace('#', '');
  if (clean.length !== 6) return `rgba(8, 124, 120, ${alpha})`;
  const r = Number.parseInt(clean.slice(0, 2), 16);
  const g = Number.parseInt(clean.slice(2, 4), 16);
  const b = Number.parseInt(clean.slice(4, 6), 16);
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

function makeVerticalGradient(hexColor: string, topAlpha: number, bottomAlpha = 0) {
  return {
    type: 'linear' as const,
    x: 0,
    y: 0,
    x2: 0,
    y2: 1,
    colorStops: [
      { offset: 0, color: hexToRgba(hexColor, topAlpha) },
      { offset: 1, color: hexToRgba(hexColor, bottomAlpha) },
    ],
  };
}

function normalizeFaultLabel(label: string): string {
  return label.replace(/(\d{2}:\d{2})\s*-\s*(\d{2}:\d{2})/g, '$1–$2');
}

function inferDateFromData(table: ResultTable, spec: ChartSpec, explicitDate?: string): string {
  const dates = new Set(table.rows.map(row => row.date ?? row.data_date).filter(Boolean));
  if (dates.size > 1) return '';
  if (dates.size) return String([...dates][0]);
  if (explicitDate) return explicitDate;
  if (spec.title?.includes('2026-09-07') || spec.title?.includes('9月7日') || spec.title?.includes('09-07')) {
    return FAULT_WINDOW_RANGE.date;
  }
  return '';
}

function resolveHighlightBounds(
  highlights: ChartHighlight[],
  xField: string | null,
  xRawValues: unknown[],
  categories: string[],
  date: string,
): { start: string; end: string; label: string }[] {
  const activeHighlights = [...highlights];
  const slotValues = xRawValues.map((v) => (typeof v === 'number' ? v : Number(v)));
  const orderedSlotCurve =
    slotValues.length > 1 &&
    slotValues.every((value) => Number.isFinite(value)) &&
    slotValues.every((value, idx) => idx === 0 || value >= slotValues[idx - 1]);

  if (
    activeHighlights.length === 0 &&
    date === FAULT_WINDOW_RANGE.date &&
    xField === 'slot' &&
    orderedSlotCurve
  ) {
    activeHighlights.push({
      field: 'slot',
      from: FAULT_WINDOW_RANGE.fromSlot,
      to: FAULT_WINDOW_RANGE.toSlot,
      label: FAULT_WINDOW_RANGE.label,
    });
  }

  const areas: { start: string; end: string; label: string }[] = [];

  for (const h of activeHighlights) {
    if (xField && h.field && h.field !== xField && !(xField === 'time_label' && h.field === 'slot')) {
      continue;
    }

    if (typeof h.from === 'number' && typeof h.to === 'number') {
      const numericSlots = xRawValues.map((v) => (typeof v === 'number' ? v : Number.NaN));
      const matchedIndices: number[] = [];
      numericSlots.forEach((s, idx) => {
        if (Number.isFinite(s) && s >= Number(h.from) && s <= Number(h.to)) {
          matchedIndices.push(idx);
        }
      });

      if (matchedIndices.length > 0) {
        const firstIdx = matchedIndices[0];
        const lastIdx = matchedIndices[matchedIndices.length - 1];
        areas.push({
          start: categories[firstIdx],
          end: categories[lastIdx],
          label: normalizeFaultLabel(h.label),
        });
      } else if (xField === 'slot' || (xField === 'time_label' && h.field === 'slot')) {
        const startLabel = timeLabel(h.from);
        const endLabel = timeLabel(h.to);
        if (categories.includes(startLabel) && categories.includes(endLabel)) {
          areas.push({ start: startLabel, end: endLabel, label: normalizeFaultLabel(h.label) });
        }
      }
    } else {
      const start = String(h.from);
      const end = String(h.to);
      if (categories.includes(start) && categories.includes(end)) {
        areas.push({ start, end, label: normalizeFaultLabel(h.label) });
      }
    }
  }

  return areas;
}

function buildFaultMarkArea(
  highlights: ChartHighlight[],
  xField: string | null,
  xRawValues: unknown[],
  categories: string[],
  date: string,
): MarkAreaComponentOption | undefined {
  const areas = resolveHighlightBounds(highlights, xField, xRawValues, categories, date);
  if (areas.length === 0) return undefined;

  return {
    silent: true,
    itemStyle: {
      color: WARM_THEME_COLORS.faultArea,
    },
    label: {
      show: true,
      position: 'top',
      distance: 8,
      color: WARM_THEME_COLORS.faultText,
      fontSize: 11,
      fontWeight: 600,
      fontFamily: APPLE_FONT_SANS,
      backgroundColor: WARM_THEME_COLORS.faultPillBg,
      borderColor: WARM_THEME_COLORS.faultPillBorder,
      borderWidth: 1,
      borderRadius: 999,
      padding: [3, 9],
    },
    data: areas.map((a) => [
      { name: a.label, xAxis: a.start },
      { xAxis: a.end },
    ]),
  };
}

function buildPeakMarkPoint(
  scaledValues: (number | null)[],
  categories: string[],
  unit: string | undefined,
  color: string,
): MarkPointComponentOption | undefined {
  let peakIdx = -1;
  let peakVal = -Infinity;

  for (let i = 0; i < scaledValues.length; i += 1) {
    const val = scaledValues[i];
    if (val !== null && Number.isFinite(val) && val > peakVal) {
      peakVal = val;
      peakIdx = i;
    }
  }

  if (peakIdx < 0 || !Number.isFinite(peakVal)) return undefined;

  const peakCategory = categories[peakIdx] || '';
  const peakText = formatDisplayNumber(peakVal, unit);
  const fullLabel = peakCategory ? `${peakText} (${peakCategory})` : peakText;
  const placeLeft = peakIdx >= categories.length * 0.55;

  return {
    silent: true,
    symbol: 'circle',
    symbolSize: 10,
    itemStyle: {
      color,
      borderColor: WARM_THEME_COLORS.surface,
      borderWidth: 2.5,
      shadowBlur: 8,
      shadowColor: hexToRgba(color, 0.3),
    },
    label: {
      show: true,
      position: placeLeft ? 'left' : 'right',
      distance: 10,
      formatter: fullLabel,
      color: WARM_THEME_COLORS.ink,
      fontSize: 11.5,
      fontWeight: 600,
      fontFamily: APPLE_FONT_SANS,
      backgroundColor: 'rgba(255, 254, 250, 0.95)',
      borderColor: 'rgba(25, 47, 50, 0.10)',
      borderWidth: 1,
      borderRadius: 999,
      padding: [4, 10],
      shadowBlur: 12,
      shadowColor: 'rgba(25, 47, 50, 0.10)',
      shadowOffsetY: 2,
    },
    data: [
      {
        name: '峰值',
        coord: [peakIdx, peakVal],
        value: peakVal,
      },
    ],
  };
}

export function buildEChartsOption({
  table,
  spec,
  view,
  date,
}: BuildEChartsOptionInput): ChartEChartsOption {
  const mark = resolveDefaultMark(table, spec, view?.mark);
  const transformed = applyViewTransform(table, spec, view);

  if (mark === 'kpi' || mark === 'table' || transformed.rows.length === 0) {
    return {
      animation: false,
      backgroundColor: WARM_THEME_COLORS.surface,
      color: [...CHART_PALETTE],
    };
  }

  const pivotDate = transformed.colorField === 'date';
  const faultIndex = pivotDate ? transformed.series.findIndex(s => s.field === FAULT_WINDOW_RANGE.date) : 0;
  const effectiveDate = pivotDate ? transformed.series[faultIndex]?.field : inferDateFromData(table, spec, date);
  const showFault = view?.fault !== false && effectiveDate === FAULT_WINDOW_RANGE.date;
  const markArea = showFault
    ? buildFaultMarkArea(
        spec.highlights ?? [],
        transformed.xField,
        transformed.xRawValues,
        transformed.categories,
        effectiveDate,
      )
    : undefined;

  const baseOption: ChartEChartsOption = {
    animation: false,
    backgroundColor: WARM_THEME_COLORS.surface,
    color: [...CHART_PALETTE],
    textStyle: {
      color: WARM_THEME_COLORS.ink,
      fontFamily: APPLE_FONT_SANS,
    },
  };

  // Pie / Donut
  if (mark === 'pie') {
    const primary = transformed.series[0];
    const pieData = transformed.categories.map((name, idx) => ({
      name,
      value: scaleForDisplay(primary?.values[idx] ?? null, primary?.unit ?? transformed.unit) ?? 0,
      rawRow: transformed.rows[idx],
    }));

    return {
      ...baseOption,
      tooltip: {
        ...WARM_TOOLTIP_OPTION,
        trigger: 'item',
        formatter: (params: unknown) => {
          const item = params as { name?: string; value?: number; percent?: number };
          return `<div style="font-weight:600;margin-bottom:3px;">${item.name ?? ''}</div><div>${formatDisplayNumber(item.value, primary?.unit ?? transformed.unit)} <span style="color:#617575;">(${item.percent ?? 0}%)</span></div>`;
        },
      },
      legend: {
        ...WARM_LEGEND_OPTION,
        orient: 'horizontal',
        bottom: 0,
        top: undefined,
        right: undefined,
      },
      series: [
        {
          name: primary?.name || spec.title || '分布',
          type: 'pie',
          radius: ['46%', '72%'],
          center: ['50%', '45%'],
          avoidLabelOverlap: true,
          itemStyle: {
            borderRadius: 6,
            borderColor: WARM_THEME_COLORS.surface,
            borderWidth: 2,
          },
          label: {
            color: WARM_THEME_COLORS.ink,
            fontSize: 12,
            fontFamily: APPLE_FONT_SANS,
          },
          data: pieData,
        },
      ],
    };
  }

  // Scatter (requires >= 2 measures)
  if (mark === 'scatter') {
    const measureCols = table.columns.filter((c) => c.role === 'measure');
    const xMeasure = measureCols.find((c) => c.key === view?.encoding?.x) ?? measureCols[0];
    const yMeasure =
      measureCols.find((c) => c.key === (view?.encoding?.y ?? transformed.yField) && c.key !== xMeasure?.key) ??
      measureCols[1] ??
      measureCols[0];

    const scatterPoints = transformed.rows.map((row, idx) => {
      const rawX = typeof row[xMeasure.key] === 'number' ? (row[xMeasure.key] as number) : null;
      const rawY = typeof row[yMeasure.key] === 'number' ? (row[yMeasure.key] as number) : null;
      return {
        name: transformed.categories[idx],
        value: [scaleForDisplay(rawX, xMeasure.unit), scaleForDisplay(rawY, yMeasure.unit)],
        rawRow: row,
      };
    });

    return {
      ...baseOption,
      grid: { ...WARM_GRID_OPTION, top: 22, bottom: 28 },
      tooltip: {
        ...WARM_TOOLTIP_OPTION,
        trigger: 'item',
        formatter: (params: unknown) => {
          const item = params as { name?: string; value?: [number | null, number | null] };
          const vx = item.value?.[0];
          const vy = item.value?.[1];
          return `<div style="font-weight:600;margin-bottom:4px;">${item.name ?? ''}</div><div>${xMeasure.label}：<b>${formatDisplayNumber(vx, xMeasure.unit)}</b></div><div>${yMeasure.label}：<b>${formatDisplayNumber(vy, yMeasure.unit)}</b></div>`;
        },
      },
      xAxis: {
        type: 'value',
        name: xMeasure.label,
        nameLocation: 'middle',
        nameGap: 24,
        nameTextStyle: { color: WARM_THEME_COLORS.inkDim, fontSize: 11, fontFamily: APPLE_FONT_SANS },
        axisLine: { lineStyle: { color: WARM_THEME_COLORS.axisLine } },
        axisTick: { show: false },
        axisLabel: {
          color: WARM_THEME_COLORS.axisLabel,
          fontSize: 11,
          fontFamily: APPLE_FONT_SANS,
          formatter: (v: number) => formatAxisNumber(v, xMeasure.unit),
        },
        splitLine: { lineStyle: { color: WARM_THEME_COLORS.gridline, width: 1 } },
      },
      yAxis: {
        type: 'value',
        name: yMeasure.label,
        nameTextStyle: { color: WARM_THEME_COLORS.inkDim, fontSize: 11, fontFamily: APPLE_FONT_SANS },
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: {
          color: WARM_THEME_COLORS.axisLabel,
          fontSize: 11,
          fontFamily: APPLE_FONT_SANS,
          formatter: (v: number) => formatAxisNumber(v, yMeasure.unit),
        },
        splitLine: { lineStyle: { color: WARM_THEME_COLORS.gridline, width: 1 } },
      },
      series: [
        {
          name: `${xMeasure.label} vs ${yMeasure.label}`,
          type: 'scatter',
          symbolSize: 10,
          itemStyle: {
            color: WARM_THEME_COLORS.primary,
            opacity: 0.86,
            borderColor: WARM_THEME_COLORS.surface,
            borderWidth: 1.5,
          },
          data: scatterPoints,
        },
      ],
    };
  }

  // Horizontal Bar
  if (mark === 'bar_horizontal') {
    const showLegend = transformed.series.length > 1;
    const primaryUnit = transformed.series[0]?.unit ?? transformed.unit;

    const barSeries: BarSeriesOption[] = transformed.series.map((s, sIdx) => ({
      name: s.name,
      type: 'bar',
      barMaxWidth: 22,
      label: {
        show: !showLegend && s.values.length <= 20,
        position: 'right',
        color: WARM_THEME_COLORS.ink,
        fontSize: 11,
        formatter: ({value}) => formatDisplayNumber(
          typeof value === 'number' ? value : null, isPercentUnit(s.unit) ? s.unit : '',
        ),
      },
      itemStyle: {
        color: CHART_PALETTE[sIdx % CHART_PALETTE.length],
        borderRadius: [0, 6, 6, 0],
      },
      data: s.values.map((v, rIdx) => ({
        value: scaleForDisplay(v, s.unit),
        rawRow: transformed.rows[rIdx],
      })),
    }));

    return {
      ...baseOption,
      grid: { ...WARM_GRID_OPTION, top: showLegend ? 30 : 12, bottom: 10, right: showLegend ? 34 : 84 },
      legend: showLegend ? WARM_LEGEND_OPTION : undefined,
      tooltip: {
        ...WARM_TOOLTIP_OPTION,
        trigger: 'axis',
        axisPointer: {
          type: 'shadow',
          shadowStyle: { color: 'rgba(8, 124, 120, 0.05)' },
        },
        valueFormatter: (value) =>
          formatDisplayNumber(typeof value === 'number' ? value : null, primaryUnit),
      },
      xAxis: {
        type: 'value',
        splitNumber: 4,
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: {
          color: WARM_THEME_COLORS.axisLabel,
          fontSize: 11,
          fontFamily: APPLE_FONT_SANS,
          formatter: (v: number) => formatAxisNumber(v, primaryUnit),
        },
        splitLine: { lineStyle: { color: WARM_THEME_COLORS.gridline, width: 1 } },
      },
      yAxis: {
        type: 'category',
        inverse: true,
        axisLine: { lineStyle: { color: WARM_THEME_COLORS.axisLine } },
        axisTick: { show: false },
        axisLabel: {
          color: WARM_THEME_COLORS.ink,
          fontSize: 12,
          fontFamily: APPLE_FONT_SANS,
          margin: 10,
        },
        data: transformed.categories,
      },
      series: barSeries,
    };
  }

  // Vertical Bar / Line / Area
  const showLegend = transformed.series.length > 1;
  const primaryUnit = transformed.series[0]?.unit ?? transformed.unit;
  const isLineLike = mark === 'line' || mark === 'area';
  const xCol = table.columns.find((c) => c.key === transformed.xField);
  const isTimeSeries =
    xCol?.role === 'time' || transformed.xField === 'slot' || transformed.xField === 'time_label';
  const isFullDaySlots = transformed.xField === 'slot' && transformed.categories.length === 96;
  const matchedPrimaryIdx = transformed.series.findIndex(
    (s) => /实际|actual|real|当日/i.test(s.name) || /actual|real/i.test(s.field),
  );
  const primarySeriesIdx = matchedPrimaryIdx >= 0 ? matchedPrimaryIdx : 0;
  const reference = isLineLike && transformed.xField === 'date'
    ? spec.highlights?.find(h => h.field === transformed.series[primarySeriesIdx]?.field &&
        h.field === 'charge_load_kw' && typeof h.from === 'number' && h.from === h.to)
    : undefined;

  const cartesianSeries: (BarSeriesOption | LineSeriesOption)[] = transformed.series.map((s, sIdx) => {
    const color = CHART_PALETTE[sIdx % CHART_PALETTE.length];
    const scaledVals = s.values.map((v) => scaleForDisplay(v, s.unit));
    const data = scaledVals.map((value, rIdx) => ({
      value,
      rawRow: transformed.rows[rIdx],
    }));

    if (mark === 'bar') {
      const barOpts: BarSeriesOption = {
        name: s.name,
        type: 'bar',
        barMaxWidth: 26,
        itemStyle: {
          color,
          borderRadius: [6, 6, 0, 0],
        },
        data,
        ...(sIdx === faultIndex && markArea ? { markArea } : {}),
      };
      return barOpts;
    }

    const peakMarkPoint =
      sIdx === primarySeriesIdx && !reference && isTimeSeries && transformed.categories.length >= 4
        ? buildPeakMarkPoint(scaledVals, transformed.categories, s.unit || primaryUnit, color)
        : undefined;

    const areaStyle =
      mark === 'area'
        ? { color: makeVerticalGradient(color, transformed.series.length > 1 ? 0.2 : 0.28, 0.01) }
        : sIdx === primarySeriesIdx
          ? { color: makeVerticalGradient(color, transformed.series.length > 1 ? 0.08 : 0.14, 0) }
          : undefined;

    const lineOpts: LineSeriesOption = {
      name: s.name,
      type: 'line',
      smooth: reference ? false : isTimeSeries ? 0.26 : 0.16,
      connectNulls: false,
      showSymbol: transformed.categories.length <= 20,
      symbol: 'circle',
      symbolSize: 5,
      lineStyle: {
        width: 2.2,
        color,
        cap: 'round',
        join: 'round',
      },
      itemStyle: {
        color,
        borderColor: WARM_THEME_COLORS.surface,
        borderWidth: 1.5,
      },
      emphasis: {
        focus: 'series',
        itemStyle: {
          borderWidth: 2,
          shadowBlur: 8,
          shadowColor: hexToRgba(color, 0.28),
        },
      },
      ...(areaStyle ? { areaStyle } : {}),
      data,
      ...(sIdx === faultIndex && markArea ? { markArea } : {}),
      ...(peakMarkPoint ? { markPoint: peakMarkPoint } : {}),
      ...(reference && sIdx === primarySeriesIdx ? {
        markLine: {
          symbol: 'none', silent: true,
          data: [{ yAxis: Number(reference.from) }],
          lineStyle: { color: '#93621f', type: 'dashed' as const, width: 1.5 },
          label: { position: 'insideStartBottom' as const, color: '#815311', backgroundColor: '#fffaf0',
            padding: [3, 5], formatter: reference.label + '  ' + formatDisplayNumber(Number(reference.from), primaryUnit) },
        },
      } : {}),
    };
    return lineOpts;
  });

  const topPadding = showLegend ? (markArea ? 54 : 34) : markArea ? 40 : 18;

  return {
    ...baseOption,
    grid: { ...WARM_GRID_OPTION, top: topPadding, bottom: 8, right: isLineLike ? 32 : 12 },
    legend: showLegend ? WARM_LEGEND_OPTION : undefined,
    tooltip: {
      ...WARM_TOOLTIP_OPTION,
      trigger: 'axis',
      axisPointer: isLineLike
        ? {
            type: 'line',
            lineStyle: {
              color: 'rgba(8, 124, 120, 0.28)',
              width: 1,
              type: 'dashed',
            },
          }
        : {
            type: 'shadow',
            shadowStyle: { color: 'rgba(8, 124, 120, 0.05)' },
          },
      valueFormatter: (value) =>
        formatDisplayNumber(typeof value === 'number' ? value : null, primaryUnit),
    },
    xAxis: {
      type: 'category',
      boundaryGap: !isLineLike,
      axisLine: { lineStyle: { color: WARM_THEME_COLORS.axisLine } },
      axisTick: { show: false },
      axisLabel: {
        color: WARM_THEME_COLORS.axisLabel,
        hideOverlap: true,
        fontSize: 11,
        fontFamily: APPLE_FONT_SANS,
        margin: 10,
        formatter: (value: string) => /^\d{4}-\d{2}-\d{2}$/.test(value) ? value.slice(5) : value,
        ...(isFullDaySlots
          ? {
              interval: (index: number) => index % 16 === 0 || index === 95,
            }
          : {}),
      },
      data: transformed.categories,
    },
    yAxis: {
      type: 'value',
      scale: Boolean(reference) && mark === 'line',
      splitNumber: 4,
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: {
        color: WARM_THEME_COLORS.axisLabel,
        fontSize: 11,
        fontFamily: APPLE_FONT_SANS,
        margin: 10,
        formatter: (v: number) => formatAxisNumber(v, primaryUnit),
      },
      splitLine: { lineStyle: { color: WARM_THEME_COLORS.gridline, width: 1 } },
    },
    series: cartesianSeries,
  };
}
