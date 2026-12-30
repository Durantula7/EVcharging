import { timeLabel, type ChartEncoding, type ChartMark, type ChartSpec, type ResultTable, type TableColumn } from '@/api/models';
import { isAdditiveUnit, isRatioUnit } from './compat';

export type ChartViewConfig = {
  mark?: ChartMark;
  encoding?: Partial<ChartEncoding>;
  sort?: 'asc' | 'desc' | 'none';
  topN?: number;
  fault?: boolean;
};

export type TransformedSeries = {
  name: string;
  field: string;
  unit: string;
  values: (number | null)[];
};

export type TransformedData = {
  columns: TableColumn[];
  rows: Record<string, unknown>[];
  xField: string | null;
  yField: string | null;
  yFields: string[];
  colorField: string | null;
  categories: string[];
  xRawValues: unknown[];
  series: TransformedSeries[];
  unit: string;
  additive: boolean;
  isRatio: boolean;
  truncatedToOther: boolean;
};

function toFiniteNumber(val: unknown): number | null {
  if (typeof val === 'number' && Number.isFinite(val)) return val;
  return null;
}

function formatCategory(
  val: unknown,
  xCol?: TableColumn,
  row?: Record<string, unknown>,
  includeDate = false,
): string {
  if (val === null || val === undefined) return '—';
  if (xCol?.key === 'slot' && typeof val === 'number' && Number.isFinite(val)) {
    const time = timeLabel(val);
    const date = includeDate && typeof row?.date === 'string' ? row.date.trim() : '';
    return date ? `${date} ${time}` : time;
  }
  return String(val);
}

function compareRowsByMetric(
  a: Record<string, unknown>,
  b: Record<string, unknown>,
  metricKey: string,
  direction: 'asc' | 'desc',
): number {
  const va = toFiniteNumber(a[metricKey]);
  const vb = toFiniteNumber(b[metricKey]);
  if (va === null && vb === null) return 0;
  if (va === null) return 1;
  if (vb === null) return -1;
  return direction === 'asc' ? va - vb : vb - va;
}

function aggregateTailRow(
  tailRows: Record<string, unknown>[],
  xKey: string,
  measureCols: TableColumn[],
): Record<string, unknown> {
  const otherRow: Record<string, unknown> = { [xKey]: '其他' };
  for (const col of measureCols) {
    let sum = 0;
    let hasNumber = false;
    for (const row of tailRows) {
      const n = toFiniteNumber(row[col.key]);
      if (n !== null) {
        sum += n;
        hasNumber = true;
      }
    }
    otherRow[col.key] = hasNumber ? sum : null;
  }
  return otherRow;
}

function pivotByColor(
  table: ResultTable,
  xCol: TableColumn,
  yCol: TableColumn,
  colorCol: TableColumn,
): { columns: TableColumn[]; rows: Record<string, unknown>[]; seriesCols: TableColumn[] } {
  const seriesOrder: string[] = [];
  const xOrder: unknown[] = [];
  const xKeySet = new Set<string>();
  const buckets = new Map<string, Record<string, unknown>>();

  for (const row of table.rows) {
    const rawX = row[xCol.key];
    const xMapKey = String(rawX ?? '');
    const colorVal = String(row[colorCol.key] ?? '默认');
    if (!seriesOrder.includes(colorVal)) {
      seriesOrder.push(colorVal);
    }
    if (!xKeySet.has(xMapKey)) {
      xKeySet.add(xMapKey);
      xOrder.push(rawX);
      const entry: Record<string, unknown> = { [xCol.key]: rawX };
      if (xCol.key === 'slot' && 'time_label' in row) {
        entry.time_label = row.time_label;
      }
      buckets.set(xMapKey, entry);
    }
    const bucket = buckets.get(xMapKey)!;
    const nextVal = toFiniteNumber(row[yCol.key]);
    const prevVal = toFiniteNumber(bucket[colorVal]);
    if (nextVal !== null) {
      bucket[colorVal] = prevVal !== null && isAdditiveUnit(yCol.unit, yCol.key) ? prevVal + nextVal : nextVal;
    } else if (!(colorVal in bucket)) {
      bucket[colorVal] = null;
    }
  }

  const pivotedRows = xOrder.map((rawX) => {
    const bucket = buckets.get(String(rawX ?? ''))!;
    for (const s of seriesOrder) {
      if (!(s in bucket)) {
        bucket[s] = null;
      }
    }
    return bucket;
  });

  if (xCol.key === 'slot') {
    pivotedRows.sort((a, b) => (Number(a[xCol.key]) || 0) - (Number(b[xCol.key]) || 0));
  }

  const seriesCols: TableColumn[] = seriesOrder.map((name) => ({
    key: name,
    label: name,
    unit: yCol.unit || '',
    role: 'measure',
  }));

  return {
    columns: [xCol, ...seriesCols],
    rows: pivotedRows,
    seriesCols,
  };
}

export function applyViewTransform(
  table: ResultTable,
  spec: ChartSpec,
  view?: ChartViewConfig,
): TransformedData {
  const columns = table.columns;
  const timeCol = columns.find((c) => c.role === 'time');
  const dimCol = columns.find((c) => c.role === 'dimension');
  const measureCols = columns.filter((c) => c.role === 'measure');

  const xField =
    view?.encoding?.x !== undefined
      ? view.encoding.x
      : spec.encoding?.x !== undefined
        ? spec.encoding.x
        : (timeCol?.key ?? dimCol?.key ?? null);

  const yField =
    view?.encoding?.y !== undefined
      ? view.encoding.y
      : spec.encoding?.y !== undefined
        ? spec.encoding.y
        : (measureCols[0]?.key ?? null);

  const colorField =
    view?.encoding?.color !== undefined
      ? view.encoding.color
      : spec.encoding?.color !== undefined
        ? spec.encoding.color
        : null;

  const xCol = columns.find((c) => c.key === xField);
  const yCol = columns.find((c) => c.key === yField) ?? measureCols[0];
  const colorCol = colorField ? columns.find((c) => c.key === colorField) : undefined;

  const effectiveUnit = yCol?.unit || spec.unit || '';
  const additive = isAdditiveUnit(effectiveUnit, yCol?.key ?? yField);
  const ratio = isRatioUnit(effectiveUnit);

  let workingColumns = [...columns];
  let workingRows = table.rows.map((r) => ({ ...r }));
  let activeMeasureCols: TableColumn[] = [];
  let pairedComparison = false;

  if (colorCol && xCol && yCol && colorCol.key !== xCol.key && colorCol.key !== yCol.key) {
    const pivoted = pivotByColor(table, xCol, yCol, colorCol);
    workingColumns = pivoted.columns;
    workingRows = pivoted.rows;
    activeMeasureCols = pivoted.seriesCols;
  } else {
    // Check if there are multiple measure columns in a wide table (e.g. actual_kw + baseline_kw)
    const userForcedY = Boolean(view?.encoding?.y);
    const actual = measureCols.find(c => c.key === 'actual_kw');
    const paired = measureCols.find(c => c.key === 'paired_predicted_kw')
      ?? measureCols.find(c => c.key === 'predicted_kw');
    if (!userForcedY && xCol?.key === 'slot' && actual && paired) {
      // The forecast total includes unobserved grids. It belongs in the table only.
      activeMeasureCols = [{ ...actual, label: '实际负荷' }, { ...paired, label: '预测负荷' }];
      pairedComparison = true;
    } else if (!userForcedY && !spec.encoding?.y && measureCols.length > 1) {
      activeMeasureCols = measureCols;
    } else if (yCol) {
      activeMeasureCols = [yCol];
    } else {
      activeMeasureCols = measureCols;
    }
  }

  const sortDirection = view?.sort ?? spec.sort ?? 'none';
  const primarySeriesKey = activeMeasureCols[0]?.key ?? yField;

  if (sortDirection !== 'none' && primarySeriesKey) {
    workingRows.sort((a, b) => compareRowsByMetric(a, b, primarySeriesKey, sortDirection));
  }

  const topN = view?.topN ?? spec.top_n ?? undefined;
  let truncatedToOther = false;
  if (typeof topN === 'number' && Number.isFinite(topN) && topN > 0 && workingRows.length > topN) {
    const n = Math.floor(topN);
    const head = workingRows.slice(0, n);
    const tail = workingRows.slice(n);
    if (additive && xCol && xCol.role !== 'time' && tail.length > 0) {
      head.push(aggregateTailRow(tail, xCol.key, activeMeasureCols));
      truncatedToOther = true;
    }
    workingRows = head;
  }

  const distinctDates = new Set(
    workingRows
      .map((r) => (typeof r.date === 'string' ? r.date.trim() : ''))
      .filter(Boolean),
  );
  const includeDateInSlotLabel = spec.mark === 'bar_horizontal' || distinctDates.size > 1;
  const xRawValues = xCol ? workingRows.map((r) => r[xCol.key]) : workingRows.map((_, i) => i + 1);
  const categories = xCol
    ? workingRows.map((r) => formatCategory(r[xCol.key], xCol, r, includeDateInSlotLabel))
    : workingRows.map((_, i) => String(i + 1));

  // Gaps belong to the paired curves. Keep the source values in the detail table.
  const seriesRows = pairedComparison
    ? workingRows.map(row => row.valid_count === 0 || row.paired_count === 0 ||
        activeMeasureCols.some(col => toFiniteNumber(row[col.key]) === null) ? null : row)
    : workingRows;
  const series: TransformedSeries[] = activeMeasureCols.map((mCol) => ({
    name: mCol.label || mCol.key,
    field: mCol.key,
    unit: mCol.unit || effectiveUnit,
    values: seriesRows.map((r) => toFiniteNumber(r?.[mCol.key])),
  }));

  return {
    columns: workingColumns,
    rows: workingRows,
    xField: xCol?.key ?? null,
    yField: activeMeasureCols[0]?.key ?? null,
    yFields: activeMeasureCols.map((c) => c.key),
    colorField: colorCol?.key ?? null,
    categories,
    xRawValues,
    series,
    unit: effectiveUnit,
    additive,
    isRatio: ratio,
    truncatedToOther,
  };
}
