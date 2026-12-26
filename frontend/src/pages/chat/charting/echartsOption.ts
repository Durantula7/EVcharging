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
  DatasetComponent,
  type GridComponentOption,
  type TooltipComponentOption,
  type LegendComponentOption,
  type MarkAreaComponentOption,
  type DatasetComponentOption,
} from 'echarts/components';
import { CanvasRenderer } from 'echarts/renderers';
import { timeLabel, type ChartHighlight, type ChartSpec, type ResultTable } from '@/api/models';
import { resolveDefaultMark } from './compat';
import { applyViewTransform, type ChartViewConfig } from './transform';
import {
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

function inferDateFromData(table: ResultTable, spec: ChartSpec, explicitDate?: string): string {
  if (explicitDate) return explicitDate;
  const rowDate = table.rows[0]?.date ?? table.rows[0]?.data_date;
  if (typeof rowDate === 'string' && rowDate) return rowDate;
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

  if (
    activeHighlights.length === 0 &&
    date === FAULT_WINDOW_RANGE.date &&
    xField === 'slot'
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
          label: h.label,
        });
      } else if (xField === 'slot' || (xField === 'time_label' && h.field === 'slot')) {
        const startLabel = timeLabel(h.from);
        const endLabel = timeLabel(h.to);
        if (categories.includes(startLabel) && categories.includes(endLabel)) {
          areas.push({ start: startLabel, end: endLabel, label: h.label });
        }
      }
    } else {
      const start = String(h.from);
      const end = String(h.to);
      if (categories.includes(start) && categories.includes(end)) {
        areas.push({ start, end, label: h.label });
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
      position: 'insideTop',
      color: WARM_THEME_COLORS.faultText,
      fontSize: 11,
    },
    data: areas.map((a) => [
      { name: a.label, xAxis: a.start },
      { xAxis: a.end },
    ]),
  };
}

function makeAreaGradient(hexColor: string) {
  return {
    type: 'linear' as const,
    x: 0,
    y: 0,
    x2: 0,
    y2: 1,
    colorStops: [
      { offset: 0, color: `${hexColor}44` },
      { offset: 1, color: `${hexColor}05` },
    ],
  };
}

export function buildEChartsOption({
  table,
  spec,
  view,
  date,
}: BuildEChartsOptionInput): ChartEChartsOption {
  const mark = view?.mark ?? resolveDefaultMark(table, spec);
  const transformed = applyViewTransform(table, spec, view);

  if (mark === 'kpi' || mark === 'table' || transformed.rows.length === 0) {
    return {
      animation: false,
      backgroundColor: WARM_THEME_COLORS.surface,
      color: [...CHART_PALETTE],
    };
  }

  const effectiveDate = inferDateFromData(table, spec, date);
  const showFault = view?.fault !== false;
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
          return `${item.name ?? ''}\n${formatDisplayNumber(item.value, primary?.unit ?? transformed.unit)} (${item.percent ?? 0}%)`;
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
          radius: ['42%', '70%'],
          center: ['50%', '46%'],
          avoidLabelOverlap: true,
          label: {
            color: WARM_THEME_COLORS.ink,
            fontSize: 12,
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
      grid: { ...WARM_GRID_OPTION, top: 20, bottom: 26 },
      tooltip: {
        ...WARM_TOOLTIP_OPTION,
        trigger: 'item',
        formatter: (params: unknown) => {
          const item = params as { name?: string; value?: [number | null, number | null] };
          const vx = item.value?.[0];
          const vy = item.value?.[1];
          return `${item.name ?? ''}\n${xMeasure.label}: ${formatDisplayNumber(vx, xMeasure.unit)}\n${yMeasure.label}: ${formatDisplayNumber(vy, yMeasure.unit)}`;
        },
      },
      xAxis: {
        type: 'value',
        name: xMeasure.label,
        nameLocation: 'middle',
        nameGap: 22,
        nameTextStyle: { color: WARM_THEME_COLORS.inkDim, fontSize: 11 },
        axisLabel: {
          color: WARM_THEME_COLORS.axisLabel,
          fontSize: 11,
          formatter: (v: number) => formatDisplayNumber(v, xMeasure.unit, 1),
        },
        splitLine: { lineStyle: { color: WARM_THEME_COLORS.gridline, type: 'dashed' } },
      },
      yAxis: {
        type: 'value',
        name: yMeasure.label,
        nameTextStyle: { color: WARM_THEME_COLORS.inkDim, fontSize: 11 },
        axisLabel: {
          color: WARM_THEME_COLORS.axisLabel,
          fontSize: 11,
          formatter: (v: number) => formatDisplayNumber(v, yMeasure.unit, 1),
        },
        splitLine: { lineStyle: { color: WARM_THEME_COLORS.gridline, type: 'dashed' } },
      },
      series: [
        {
          name: `${xMeasure.label} vs ${yMeasure.label}`,
          type: 'scatter',
          symbolSize: 10,
          itemStyle: { color: WARM_THEME_COLORS.primary, opacity: 0.85 },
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
      barMaxWidth: 20,
      itemStyle: {
        color: CHART_PALETTE[sIdx % CHART_PALETTE.length],
        borderRadius: [0, 4, 4, 0],
      },
      data: s.values.map((v, rIdx) => ({
        value: scaleForDisplay(v, s.unit),
        rawRow: transformed.rows[rIdx],
      })),
    }));

    return {
      ...baseOption,
      grid: { ...WARM_GRID_OPTION, top: showLegend ? 28 : 10, bottom: 10 },
      legend: showLegend ? WARM_LEGEND_OPTION : undefined,
      tooltip: {
        ...WARM_TOOLTIP_OPTION,
        trigger: 'axis',
        axisPointer: { type: 'shadow' },
        valueFormatter: (value) =>
          formatDisplayNumber(typeof value === 'number' ? value : null, primaryUnit),
      },
      xAxis: {
        type: 'value',
        splitNumber: 4,
        axisLabel: {
          color: WARM_THEME_COLORS.axisLabel,
          fontSize: 11,
          formatter: (v: number) => formatDisplayNumber(v, primaryUnit, 1),
        },
        splitLine: { lineStyle: { color: WARM_THEME_COLORS.gridline, type: 'dashed' } },
      },
      yAxis: {
        type: 'category',
        inverse: true,
        axisLine: { lineStyle: { color: WARM_THEME_COLORS.axisLine } },
        axisTick: { show: false },
        axisLabel: { color: WARM_THEME_COLORS.ink, fontSize: 12 },
        data: transformed.categories,
      },
      series: barSeries,
    };
  }

  // Vertical Bar / Line / Area
  const showLegend = transformed.series.length > 1;
  const primaryUnit = transformed.series[0]?.unit ?? transformed.unit;
  const isLineLike = mark === 'line' || mark === 'area';

  const cartesianSeries: (BarSeriesOption | LineSeriesOption)[] = transformed.series.map((s, sIdx) => {
    const color = CHART_PALETTE[sIdx % CHART_PALETTE.length];
    const data = s.values.map((v, rIdx) => ({
      value: scaleForDisplay(v, s.unit),
      rawRow: transformed.rows[rIdx],
    }));

    if (mark === 'bar') {
      const barOpts: BarSeriesOption = {
        name: s.name,
        type: 'bar',
        barMaxWidth: 26,
        itemStyle: {
          color,
          borderRadius: [4, 4, 0, 0],
        },
        data,
        ...(sIdx === 0 && markArea ? { markArea } : {}),
      };
      return barOpts;
    }

    const lineOpts: LineSeriesOption = {
      name: s.name,
      type: 'line',
      connectNulls: false,
      showSymbol: transformed.categories.length <= 24,
      symbolSize: 5,
      lineStyle: { width: 2, color },
      itemStyle: { color },
      ...(mark === 'area' ? { areaStyle: { color: makeAreaGradient(color) } } : {}),
      data,
      ...(sIdx === 0 && markArea ? { markArea } : {}),
    };
    return lineOpts;
  });

  return {
    ...baseOption,
    grid: { ...WARM_GRID_OPTION, top: showLegend ? 32 : 16, bottom: 10 },
    legend: showLegend ? WARM_LEGEND_OPTION : undefined,
    tooltip: {
      ...WARM_TOOLTIP_OPTION,
      trigger: 'axis',
      valueFormatter: (value) =>
        formatDisplayNumber(typeof value === 'number' ? value : null, primaryUnit),
    },
    xAxis: {
      type: 'category',
      boundaryGap: !isLineLike,
      axisLine: { lineStyle: { color: WARM_THEME_COLORS.axisLine } },
      axisTick: { show: false },
      axisLabel: { color: WARM_THEME_COLORS.axisLabel, hideOverlap: true, fontSize: 11 },
      data: transformed.categories,
    },
    yAxis: {
      type: 'value',
      splitNumber: 4,
      axisLabel: {
        color: WARM_THEME_COLORS.axisLabel,
        fontSize: 11,
        formatter: (v: number) => formatDisplayNumber(v, primaryUnit, 1),
      },
      splitLine: { lineStyle: { color: WARM_THEME_COLORS.gridline, type: 'dashed' } },
    },
    series: cartesianSeries,
  };
}
