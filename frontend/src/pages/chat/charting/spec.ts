import {
  timeLabel,
  type ChartHighlight,
  type ChartMark,
  type ChartSpec,
  type ResultViewData,
  type ResultTable,
  type TableColumn,
} from '@/api/models';

export type NormalizedChartData = {
  table: ResultTable;
  spec: ChartSpec;
};

export function rankPartition(result?: ResultViewData | null): 'date' | 'district' | null {
  const keys = result?.semantic?.query_spec?.partition_by;
  return Array.isArray(keys) && keys.length === 1 && (keys[0] === 'date' || keys[0] === 'district')
    ? keys[0] : null;
}

const TIME_KEYS = new Set(['slot', 'time_label', 'date', 'data_date', 'window_start', 'window_end', 'time']);

const KNOWN_LABELS: Record<string, string> = {
  slot: '时段',
  time_label: '时刻',
  date: '日期',
  data_date: '日期',
  district: '行政区',
  street: '街道',
  grid_id: '网格',
  label: '名称',
  series: '系列',
  group_key: '分组',
  group_rank: '组内名次',
  metric_key: '指标',
  value: '数值',
  pile_count: '充电桩数',
  piled_grid_count: '有桩网格数',
  grid_count: '网格数',
  capacity_kw: '装机容量',
  energy_kwh: '日充电量',
  charge_load_kw: '充电负荷',
  avg_charge_load_kw: '平均充电负荷',
  peak_load_kw: '峰值负荷',
  load_ratio: '负载率',
  veh_count: '车辆数',
  avg_veh_count: '日均车辆数',
  charging_veh_count: '在充车辆数',
  avg_charging_veh_count: '日均在充车辆数',
  gap_score: '缺口评分',
  idle_score: '闲置评分',
  demand_score: '需求评分',
  supply_score: '供给评分',
  pressure_score: '压力评分',
  missing_rate: '缺测率',
  actual_kw: '实际负荷',
  baseline_kw: '基线负荷',
};

function sanitizeValue(v: unknown): unknown {
  if (typeof v === 'number') {
    return Number.isFinite(v) ? v : null;
  }
  return v;
}

function sanitizeRows(rows: Record<string, unknown>[]): Record<string, unknown>[] {
  return rows.map((row) => {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(row)) {
      out[k] = sanitizeValue(v);
    }
    return out;
  });
}

function inferRole(key: string, rows: Record<string, unknown>[], explicitUnit?: string): TableColumn['role'] {
  if (TIME_KEYS.has(key)) return 'time';
  if (key === 'group_rank') return 'dimension';
  if (explicitUnit) return 'measure';
  for (const row of rows) {
    const val = row[key];
    if (val === null || val === undefined) continue;
    if (typeof val === 'number') return 'measure';
    if (typeof val === 'string') return 'dimension';
  }
  return 'dimension';
}

function normalizeColumns(
  columns: Partial<TableColumn>[] | undefined,
  rows: Record<string, unknown>[],
  fallbackUnit = '',
): TableColumn[] {
  if (columns && columns.length > 0) {
    return columns
      .filter((col): col is Partial<TableColumn> & { key: string } => Boolean(col.key))
      .map((col, idx) => {
        const key = col.key;
        const unit = col.unit ?? (idx === columns.length - 1 ? fallbackUnit : '');
        const role = col.role ?? inferRole(key, rows, col.unit);
        return {
          key,
          label: col.label || KNOWN_LABELS[key] || key,
          unit: unit || '',
          role,
        };
      });
  }

  const first = rows[0];
  if (!first) return [];

  return Object.keys(first).map((key) => {
    const role = inferRole(key, rows);
    return {
      key,
      label: KNOWN_LABELS[key] || key,
      unit: role === 'measure' ? fallbackUnit : '',
      role,
    };
  });
}

function mapLegacyMark(chartType: ResultViewData['chart_type']): ChartMark {
  switch (chartType) {
    case 'single':
      return 'kpi';
    case 'line':
      return 'area';
    case 'bar_horizontal':
      return 'bar_horizontal';
    case 'table':
    case 'none':
    default:
      return 'table';
  }
}

function defaultEncodingForTable(table: ResultTable, primary?: unknown): ChartSpec['encoding'] {
  const timeCol = table.columns.find((c) => c.role === 'time');
  const dimCol = table.columns.find((c) => c.role === 'dimension');
  const measures = table.columns.filter((c) => c.role === 'measure');
  const measureCol = measures.find(c => c.key === primary) ??
    (table.rows.length === 1 && measures.length > 1 ? undefined : measures[0]);
  return {
    x: timeCol?.key ?? dimCol?.key ?? null,
    y: measureCol?.key ?? null,
    color: null,
  };
}

function normalizeHighlights(highlights: ChartHighlight[] | undefined): ChartHighlight[] {
  if (!Array.isArray(highlights)) return [];
  return highlights.filter((h) => h && typeof h.field === 'string' && h.from !== undefined && h.to !== undefined);
}

export function normalizeSpec(result: ResultViewData): NormalizedChartData {
  if (result.table) {
    const sanitizedRows = sanitizeRows(Array.isArray(result.table.rows) ? result.table.rows : []);
    const fallbackUnit = result.chart_spec?.unit || result.chart?.unit || '';
    const columns = normalizeColumns(result.table.columns, sanitizedRows, fallbackUnit);
    const table: ResultTable = {
      columns,
      rows: sanitizedRows,
      row_count: result.table.row_count ?? sanitizedRows.length,
      truncated: Boolean(result.table.truncated),
    };

    if (result.chart_spec) {
      const defaults = defaultEncodingForTable(table, result.facts?.primary_metric);
      const supplied = result.chart_spec.encoding;
      const y = supplied?.y === undefined || table.rows.length === 1 && supplied.y == null
        ? defaults.y : supplied.y;
      // Archived scalar cards may have named the measure as both axes.
      const x = supplied?.x === undefined || supplied.x === y || (table.rows.length === 1 && !defaults.x)
        ? defaults.x : supplied.x;
      const specUnit =
        result.chart_spec.unit ||
        columns.find((c) => c.key === result.chart_spec?.encoding?.y)?.unit ||
        columns.find((c) => c.role === 'measure')?.unit ||
        fallbackUnit;
      const spec: ChartSpec = {
        mark: result.chart_spec.mark || mapLegacyMark(result.chart_type),
        encoding: {
          x: x === y ? null : x,
          y,
          color: supplied?.color !== undefined ? supplied.color : defaults.color,
        },
        sort: result.chart_spec.sort ?? 'none',
        top_n: result.chart_spec.top_n ?? null,
        unit: specUnit,
        title: result.chart_spec.title ?? result.chart?.title ?? '',
        highlights: normalizeHighlights(result.chart_spec.highlights),
        alternatives: Array.isArray(result.chart_spec.alternatives) ? [...result.chart_spec.alternatives] : [],
      };
      return { table, spec };
    }

    const defaults = defaultEncodingForTable(table, result.facts?.primary_metric);
    const measureUnit = columns.find((c) => c.role === 'measure')?.unit || fallbackUnit;
    return {
      table,
      spec: {
        mark: mapLegacyMark(result.chart_type),
        encoding: defaults,
        sort: 'none',
        top_n: null,
        unit: measureUnit,
        title: result.chart?.title ?? '',
        highlights: [],
        alternatives: [],
      },
    };
  }

  const chart = result.chart;
  const chartType = result.chart_type;
  if (!chart || chartType === 'none') {
    return {
      table: { columns: [], rows: [], row_count: 0, truncated: false },
      spec: {
        mark: 'table',
        encoding: { x: null, y: null, color: null },
        sort: 'none',
        top_n: null,
        unit: '',
        title: chart?.title ?? '',
        highlights: [],
        alternatives: [],
      },
    };
  }

  const unit = chart.unit || '';

  if (chartType === 'line' && Array.isArray(chart.points)) {
    const rows = sanitizeRows(
      chart.points.map((p) => ({
        slot: p.slot,
        time_label: p.time_label || timeLabel(p.slot),
        value: p.value,
      })),
    );
    const table: ResultTable = {
      columns: [
        { key: 'slot', label: '时段', unit: '', role: 'time' },
        { key: 'value', label: chart.title || '数值', unit, role: 'measure' },
      ],
      rows,
      row_count: rows.length,
      truncated: false,
    };
    return {
      table,
      spec: {
        mark: 'area',
        encoding: { x: 'slot', y: 'value', color: null },
        sort: 'none',
        top_n: null,
        unit,
        title: chart.title || '',
        highlights: [],
        alternatives: ['line', 'area', 'bar', 'table'],
      },
    };
  }

  if (chartType === 'single') {
    const rawRows = sanitizeRows(Array.isArray(chart.rows) ? chart.rows : []);
    const first = rawRows[0];
    const hasLabelValue = first ? 'value' in first : true;
    const columns: TableColumn[] = hasLabelValue
      ? [
          { key: 'label', label: '指标', unit: '', role: 'dimension' },
          { key: 'value', label: chart.title || '数值', unit, role: 'measure' },
        ]
      : normalizeColumns(chart.columns, rawRows, unit);
    const table: ResultTable = {
      columns,
      rows: rawRows,
      row_count: rawRows.length,
      truncated: false,
    };
    const defaults = defaultEncodingForTable(table, result.facts?.primary_metric);
    return {
      table,
      spec: {
        mark: 'kpi',
        encoding: defaults,
        sort: 'none',
        top_n: null,
        unit,
        title: chart.title || '',
        highlights: [],
        alternatives: ['kpi', 'table'],
      },
    };
  }

  if (chartType === 'bar_horizontal') {
    const rawRows = sanitizeRows(Array.isArray(chart.rows) ? chart.rows : []);
    const first = rawRows[0];
    const columns: TableColumn[] =
      first && 'label' in first && 'value' in first
        ? [
            { key: 'label', label: '名称', unit: '', role: 'dimension' },
            { key: 'value', label: chart.title || '数值', unit, role: 'measure' },
          ]
        : normalizeColumns(chart.columns, rawRows, unit);
    const table: ResultTable = {
      columns,
      rows: rawRows,
      row_count: rawRows.length,
      truncated: false,
    };
    const defaults = defaultEncodingForTable(table, result.facts?.primary_metric);
    return {
      table,
      spec: {
        mark: rawRows.length <= 15 ? 'bar_horizontal' : 'bar',
        encoding: defaults,
        sort: 'desc',
        top_n: rawRows.length > 0 ? rawRows.length : null,
        unit,
        title: chart.title || '',
        highlights: [],
        alternatives: ['bar_horizontal', 'bar', 'pie', 'table'],
      },
    };
  }

  // Legacy 'table' or fallback with rows/columns
  const rawRows = sanitizeRows(Array.isArray(chart.rows) ? chart.rows : []);
  const columns = normalizeColumns(chart.columns, rawRows, unit);
  const table: ResultTable = {
    columns,
    rows: rawRows,
    row_count: rawRows.length,
    truncated: false,
  };
  const defaults = defaultEncodingForTable(table, result.facts?.primary_metric);
  return {
    table,
    spec: {
      mark: 'table',
      encoding: defaults,
      sort: 'none',
      top_n: null,
      unit,
      title: chart.title || '',
      highlights: [],
      alternatives: ['table'],
    },
  };
}
