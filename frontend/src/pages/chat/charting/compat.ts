import type { ChartMark, ChartSpec, ResultTable, TableColumn } from '@/api/models';

export type MarkCompatibilityItem = {
  mark: ChartMark;
  label: string;
  enabled: boolean;
  reason?: string;
  isDefault: boolean;
};

export const MARK_LABELS: Record<ChartMark, string> = {
  kpi: '指标卡',
  bar_horizontal: '条形图',
  bar: '柱状图',
  line: '折线图',
  area: '面积图',
  scatter: '散点图',
  pie: '饼环图',
  table: '数据表',
};

const ALL_MARKS: ChartMark[] = [
  'kpi',
  'bar_horizontal',
  'bar',
  'line',
  'area',
  'scatter',
  'pie',
  'table',
];

const RATIO_UNITS = new Set(['ratio', '%', 'percent', 'pct', 'rate', 'share']);
const NON_ADDITIVE_UNITS = new Set([
  'ratio',
  '%',
  'percent',
  'pct',
  'rate',
  'share',
  'score',
  '分',
  '指数',
  'index',
  'kw/grid',
  '元/kwh',
]);

const NON_ADDITIVE_KEY_RE =
  /(?:^|_)(?:ratio|rate|score|share|pct|percent|wape|mae|rmse|index)(?:$|_)/i;

export function isRatioUnit(unit?: string | null): boolean {
  if (!unit) return false;
  return RATIO_UNITS.has(unit.trim().toLowerCase());
}

export function isAdditiveUnit(unit?: string | null, key?: string | null): boolean {
  if (unit) {
    const normalized = unit.trim().toLowerCase();
    if (NON_ADDITIVE_UNITS.has(normalized)) return false;
  }
  if (key && NON_ADDITIVE_KEY_RE.test(key.trim())) {
    return false;
  }
  return true;
}

export function resolvePrimaryMeasure(table: ResultTable, spec?: ChartSpec | null): TableColumn | undefined {
  const measureCols = table.columns.filter((c) => c.role === 'measure');
  if (spec?.encoding?.y) {
    const matched = measureCols.find((c) => c.key === spec.encoding.y);
    if (matched) return matched;
  }
  return measureCols.length === 1 ? measureCols[0] : undefined;
}

function hasTimeAxis(table: ResultTable, spec: ChartSpec): boolean {
  const timeCols = table.columns.filter((c) => c.role === 'time');
  if (timeCols.length === 0) return false;
  const xKey = spec.encoding?.x;
  const xCol = xKey ? timeCols.find((c) => c.key === xKey) : timeCols[0];
  if (!xCol) return false;
  // Slot rankings are ordered by the metric, not by time: keep the requested
  // horizontal bar instead of letting the time-axis branch force a line/area chart.
  if (spec.mark === 'bar_horizontal') return false;
  if (xCol.key === 'slot' && spec.encoding?.color !== 'date') {
    const slots = table.rows
      .map((row) => Number(row.slot))
      .filter((value) => Number.isFinite(value));
    if (slots.length > 1 && slots.some((value, idx) => idx > 0 && value < slots[idx - 1])) {
      return false;
    }
  }
  return true;
}

function getUniqueXRowCount(table: ResultTable, spec: ChartSpec): number {
  const xKey = spec.encoding?.x;
  if (!xKey) return table.rows.length;
  const seen = new Set<string>();
  for (const row of table.rows) {
    seen.add(String(row[xKey] ?? ''));
  }
  return seen.size;
}

function resolveShapeDefault(
  rowCount: number,
  measureCount: number,
  timeAxis: boolean,
  hasDimension: boolean,
): ChartMark {
  if (rowCount === 0 || measureCount === 0) return 'table';
  if (rowCount === 1 && measureCount === 1) return 'kpi';
  if (timeAxis) return 'area';
  if (hasDimension) return rowCount <= 15 ? 'bar_horizontal' : 'bar';
  return 'table';
}

export function getMarkCompatibility(table: ResultTable, spec: ChartSpec): MarkCompatibilityItem[] {
  const rowCount = table.rows.length;
  const measureCols = table.columns.filter((c) => c.role === 'measure');
  const dimCols = table.columns.filter((c) => c.role === 'dimension');
  const timeCols = table.columns.filter((c) => c.role === 'time');
  const measureCount = measureCols.length;
  const timeAxis = hasTimeAxis(table, spec);
  const hasDimension = dimCols.length > 0 || (!timeAxis && table.columns.length > 0);
  const primaryMeasure = resolvePrimaryMeasure(table, spec);
  const primaryKey = primaryMeasure?.key ?? spec.encoding?.y ?? null;
  const primaryUnit = primaryMeasure?.unit || spec.unit || '';
  const additive = isAdditiveUnit(primaryUnit, primaryKey);
  const xUniqueCount = getUniqueXRowCount(table, spec);

  const defaultMark = resolveShapeDefault(rowCount, measureCount, timeAxis, hasDimension);

  if (rowCount === 0 || measureCount === 0) {
    return ALL_MARKS.map((mark) => ({
      mark,
      label: MARK_LABELS[mark],
      enabled: mark === 'table',
      reason: mark === 'table' ? undefined : rowCount === 0 ? '暂无数据可供绘图' : '缺少数值度量列',
      isDefault: mark === 'table',
    }));
  }

  // Multiple values need an explicit primary metric before we can pick a KPI.
  if (rowCount === 1) {
    return ALL_MARKS.map((mark) => {
      const enabled = mark === 'table' || (mark === 'kpi' && Boolean(primaryMeasure));
      let reason: string | undefined;
      if (!enabled) {
        reason = primaryMeasure ? '单行结果只支持指标卡和数据表' : '单行多指标未指定主值，请查看数据表';
      }
      return {
        mark,
        label: MARK_LABELS[mark],
        enabled,
        reason,
        isDefault: mark === (primaryMeasure ? 'kpi' : 'table'),
      };
    });
  }

  // Case 2: Time axis + measure(s)
  if (timeAxis) {
    return ALL_MARKS.map((mark) => {
      let enabled = false;
      let reason: string | undefined;
      if (mark === 'line' || mark === 'area' || mark === 'bar' || mark === 'table') {
        enabled = true;
      } else if (mark === 'scatter') {
        if (measureCount >= 2) {
          enabled = true;
        } else {
          reason = '散点图至少需要 2 个数值度量列';
        }
      } else if (mark === 'kpi') {
        reason = '时间序列包含多时段数据，不支持单值指标卡';
      } else if (mark === 'bar_horizontal') {
        reason = '时间序列更适合折线图、面积图或柱状图';
      } else if (mark === 'pie') {
        reason = '时间序列不适合使用饼环图展示';
      }
      return {
        mark,
        label: MARK_LABELS[mark],
        enabled,
        reason,
        isDefault: mark === defaultMark,
      };
    });
  }

  // Case 3: Dimension + measure(s)
  const pieCategoryCount = xUniqueCount || rowCount;
  const allNonNegative =
    primaryKey !== null &&
    table.rows.every((row) => {
      const v = row[primaryKey];
      return v === null || v === undefined || (typeof v === 'number' && Number.isFinite(v) && v >= 0);
    });

  return ALL_MARKS.map((mark) => {
    let enabled = false;
    let reason: string | undefined;
    if (mark === 'bar_horizontal' || mark === 'bar' || mark === 'table') {
      enabled = true;
    } else if (mark === 'scatter') {
      if (measureCount >= 2) {
        enabled = true;
      } else {
        reason = '散点图至少需要 2 个数值度量列';
      }
    } else if (mark === 'pie') {
      if (!additive) {
        reason = '比值、负载率或评分等非可加指标不能用于饼环图';
      } else if (pieCategoryCount > 8) {
        reason = '类别超过 8 项时饼环图难以辨识，建议改用条形图';
      } else if (!allNonNegative) {
        reason = '存在负值，不能使用饼环图';
      } else {
        enabled = true;
      }
    } else if (mark === 'kpi') {
      reason = '多行维度数据不支持单值指标卡';
    } else if (mark === 'line' || mark === 'area') {
      reason = timeCols.length === 0 ? '非时间维度不支持折线图或面积图' : '当前维度不支持该图形';
    }

    return {
      mark,
      label: MARK_LABELS[mark],
      enabled,
      reason,
      isDefault: mark === defaultMark,
    };
  });
}

export function resolveDefaultMark(table: ResultTable, spec: ChartSpec, saved?: ChartMark): ChartMark {
  const compat = getMarkCompatibility(table, spec);
  if (saved && compat.some(item => item.enabled && item.mark === saved)) return saved;
  if (table.rows.length === 1) return compat.find(item => item.isDefault)?.mark ?? 'table';
  const requested = compat.find((item) => item.mark === spec.mark);
  if (requested?.enabled) {
    return requested.mark;
  }
  return compat.find((item) => item.isDefault && item.enabled)?.mark ?? 'table';
}
