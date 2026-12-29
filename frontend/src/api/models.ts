import type { ApiErrorDetail, ApiMeta, QualityFlag } from './client';
export type Value = number | null;
export type Metric = { value: Value; unit: string; quality: QualityFlag };
export type Card = Metric & {
  key: string;
  label: string;
  formula?: string;
  conversion?: string;
  source_table: string;
};
export type Overview = { kpis: Card[]; slot_metrics: Record<string, Metric>; grids_with_pile: number };
export type Grid = { grid_id: string; district: string; street: string; lng: number; lat: number };
export type Detail = { grid: Grid; metrics: Card[]; slot_metrics: Record<string, Metric> };
export type Point = Grid &
  Metric & {
    prediction_only?: boolean;
    actual_kw?: Value;
    risk?: 'overload' | 'queue' | 'normal' | 'missing';
  };
export type Heat = {
  points: Point[];
  color_domain: { max: number };
  unit: string;
  metric: string;
  mode: 'grid' | 'district';
  slot: number;
  date_range?: [string, string] | null;
};
export type Ranked = { name: string; district: string; value: Value };
export type Structure = { group_key: string; count_share: number; capacity_share: number };
export type Series = { points: { slot: number; value: Value }[] };
export type Catalog = {
  history_daily: string[];
  history_slot: string[];
  definitions: { key: string; label: string; unit: string }[];
};
export type Screen = 'history' | 'forecast' | 'realtime';

export type ChatTurnStatus = 'answered' | 'clarify' | 'boundary' | 'partial';
export type ChatMode = 'auto' | 'strict' | 'explore';

export type ChatResume = {
  turn_id: string;
  choice_id?: string | null;
  text?: string | null;
};

export type ClarifyOption = {
  id: string;
  label: string;
  hint?: string;
};

export type ClarifyPayload = {
  question: string;
  reason: string;
  slot?: string | null;
  options: ClarifyOption[];
  allow_free_text?: boolean;
};

export type TableColumn = {
  key: string;
  label: string;
  unit?: string;
  role: 'time' | 'dimension' | 'measure';
};

export type ResultTable = {
  columns: TableColumn[];
  rows: Record<string, unknown>[];
  row_count: number;
  truncated?: boolean;
};

export type ChartMark = 'kpi' | 'line' | 'area' | 'bar' | 'bar_horizontal' | 'scatter' | 'pie' | 'table';

export type ChartEncoding = {
  x?: string | null;
  y?: string | null;
  color?: string | null;
};

export type ChartHighlight = {
  field: string;
  from: number | string;
  to: number | string;
  label: string;
};

export type ChartSpec = {
  mark: ChartMark;
  encoding: ChartEncoding;
  sort?: 'asc' | 'desc' | 'none' | null;
  top_n?: number | null;
  unit?: string;
  title?: string;
  highlights?: ChartHighlight[];
  alternatives?: ChartMark[];
};

export type SemanticMetric = {
  key: string;
  label: string;
  formula?: string;
  unit?: string;
};

export type SemanticSummary = {
  query_spec?: Record<string, unknown>;
  metrics: SemanticMetric[];
  filters?: Record<string, unknown>;
  grain?: string;
  tables?: string[];
  playbook?: string | null;
  certified?: boolean;
};

type TaskRef = {
  batch_id?: number | string | null;
  task_id?: string | null;
  role?: 'main' | 'query' | 'analysis' | null;
  attempt?: number;
};

export type StageStep = TaskRef & {
  step_id?: string | null;
  stage: string;
  status: 'running' | 'ok' | 'failed' | 'skipped';
  elapsed_ms?: number;
  detail?: string;
  title?: string;
  tags?: string[];
  /** Actual execution engine reported by the backend receipt (mysql/hive/hbase/realtime/forecast). */
  engine?: string | null;
};

export type PersistedTurnView = {
  dismissed?: boolean;
  selectedOutputId?: string;
  outputs?: Record<string, PersistedTurnView>;
  mark?: ChartMark;
  encoding?: Partial<ChartEncoding>;
  sort?: 'asc' | 'desc' | 'none';
  topN?: number;
  fault?: boolean;
};

export type PersistedSessionSummary = {
  session_id: string;
  title: string;
  turn_count: number;
  created_at: string;
  updated_at: string;
  last_question?: string;
};

export type PersistedTurnRecord = {
  turn_id: string;
  session_id: string;
  turn_index: number;
  question: string;
  date: string;
  status: string;
  result: ChatTurnData;
  view?: PersistedTurnView | null;
  favorite: boolean;
  created_at: string;
  updated_at: string;
};

export type PersistedSessionDetail = {
  pause_turn_id?: string | null;
  session_id: string;
  title: string;
  created_at: string;
  updated_at: string;
  turns: PersistedTurnRecord[];
};

export type VerifyCheck = {
  name: string;
  passed: boolean;
  detail?: string;
};

export type KpiHighlight = {
  label: string;
  value: string;
  sub?: string;
};

export type ChatTurnContext = {
  date?: string;
  page?: Screen;
  slot?: number;
  district?: string;
  street?: string;
  grid_id?: string;
  metric?: string;
};

export type ChatTurnRequest = {
  session_id: string;
  message: string;
  context?: ChatTurnContext | Record<string, unknown> | null;
  resume?: ChatResume | null;
};

export type ChatLink = {
  page: Screen;
  date?: string;
  slot?: number;
  focus?: string;
  street?: string;
  grid_id?: string;
  metric?: string;
};

export type ChatPlanStep = TaskRef & {
  goal?: string;
  depends_on?: string[];
  inputs?: Record<string, unknown>;
  output_id?: string | null;
  step: number;
  tool: string;
  summary: string;
  status?: string;
};

export type ChatTraceStep = TaskRef & {
  trace_id?: string;
  params?: Record<string, unknown>;
  engine?: string | null;
  step?: number;
  tool: string;
  strategy?: string;
  status?: string;
  elapsed_ms?: number;
  row_count?: number | null;
  source?: string | null;
  summary: string;
  sql?: string | null;
};

export type Evidence = {
  evidence_id: string;
  task_id: string;
  expected_source: string;
  actual_source: string;
  mode: string;
  scope: Record<string, unknown>;
  window: Record<string, unknown>;
  coverage: Record<string, unknown>;
  unit?: string;
  rows_ref?: string;
  error?: string;
  metric?: string | null;
  strategy?: string | null;
  certified?: boolean | null;
  question?: string | null;
  engine?: string | null;
};

export type ChatOutput = Omit<ChatTurnData, 'outputs' | 'status' | 'primary_output_id'> & {
  task_id?: string;
  batch_id?: number | string;
  verified?: boolean;
  output_id: string;
  title: string;
  status: 'ok' | 'empty' | 'unavailable' | 'out_of_range' | 'insufficient';
  query_method: 'template' | 'semantic' | 'model_sql' | 'lookup' | 'tool_lookup' | 'analysis' | 'unknown';
  window?: Record<string, unknown>;
  evidence_ids?: string[];
  evidence?: Evidence[];
  facts?: Record<string, unknown>;
  limitations?: string[];
};

export type MapSpec = {
  page: 'history' | 'realtime' | 'forecast';
  date: string;
  date_range?: [string, string] | null;
  slot?: number;
  metric: string;
  mode?: 'grid' | 'district';
  focus?: string | null;
  street?: string | null;
  grid_id?: string | null;
};

export type ChatTurnData = {
  snapshot?: {
    saved?: boolean;
    context?: ChatTurnContext;
    question?: string;
    model_usage?: {calls: number; stages: string[]; tokens: number; tokens_reported: boolean};
  };
  graph_version?: string | null;
  parent_output_id?: string | null;
  primary_output_id?: string | null;
  elapsed_ms?: number | null;
  outputs?: ChatOutput[];
  session_id?: string;
  turn_id?: string;
  intent?: string;
  parent_turn_id?: string | null;
  mode?: ChatMode | 'mock';
  status?: ChatTurnStatus;
  answer: string;
  link: ChatLink | null;
  map_spec?: MapSpec | null;
  sources: { name: string; source_type?: string; data_time?: string | null; mode: string }[];
  chart_type?: 'single' | 'line' | 'bar_horizontal' | 'table' | 'none';
  plan?: ChatPlanStep[];
  trace: ChatTraceStep[];
  sql?: string | null;
  follow_up_questions?: string[];
  chart?: {
    title: string;
    unit: string;
    rows?: Record<string, unknown>[];
    columns?: { key: string; label: string; unit?: string }[];
    points?: { slot: number; time_label?: string; value: Value }[];
  } | null;
  clarify?: ClarifyPayload | null;
  table?: ResultTable | null;
  chart_spec?: ChartSpec | null;
  semantic?: SemanticSummary | null;
  steps?: StageStep[];
  checks?: VerifyCheck[];
  highlights?: KpiHighlight[];
};

export type Answer = ChatTurnData;

export type ChatStreamEvent =
  | {
      type: 'start';
      request_id: string;
      session_id: string;
      turn_id: string;
      parent_turn_id?: string | null;
      parent_output_id?: string | null;
      mode?: ChatMode | 'mock';
    }
  | ({
      type: 'step';
    } & StageStep)
  | {
      type: 'plan';
      plan: ChatPlanStep[];
    }
  | {
      type: 'trace';
      step?: ChatTraceStep;
      trace?: ChatTraceStep;
    }
  | {
      type: 'partial';
      output?: ChatOutput;
      table?: ResultTable | null;
      chart_spec?: ChartSpec | null;
      answer?: string;
    }
  | {
      type: 'answer_delta';
      delta: string;
    }
  | {
      type: 'answer_replace';
      answer: string;
    }
  | {
      type: 'heartbeat';
      t: string | number;
    }
  | {
      type: 'final';
      meta: ApiMeta;
      data: ChatTurnData;
    }
  | {
      type: 'error';
      error: ApiErrorDetail;
    };
export const timeLabel = (slot: number) =>
  slot === 0
    ? '全天'
    : String(Math.floor((slot - 1) / 4)).padStart(2, '0') +
      ':' +
      String(((slot - 1) % 4) * 15).padStart(2, '0');
export function format(v: Value | undefined, unit = '', digits = 1) {
  if (v == null || !Number.isFinite(v)) return '—';
  if (unit === 'ratio') return (100 * v).toFixed(2) + '%';
  return v.toLocaleString('zh-CN', { maximumFractionDigits: digits });
}
export const dailyKeys = [
  'energy_kwh',
  'avg_charge_load_kw',
  'load_ratio',
  'avg_veh_count',
  'avg_charging_veh_count',
  'pile_count',
];
export const slotKeys = [
  'charge_load_kw',
  'load_ratio',
  'veh_count',
  'charging_veh_count',
  'station_load_kw',
  'pv_gen_kw',
];
export function normalizeMetric(slot: number, metric: string) {
  const keys = slot ? slotKeys : dailyKeys;
  if (keys.includes(metric)) return metric;
  const i = (slot ? dailyKeys : slotKeys).indexOf(metric);
  if (slot)
    return (
      ['charge_load_kw', 'charge_load_kw', 'load_ratio', 'veh_count', 'charging_veh_count'][i] || keys[0]
    );
  return ['energy_kwh', 'load_ratio', 'avg_veh_count', 'avg_charging_veh_count'][i] || keys[0];
}

export type SupplyRow = Grid & { score: number; pile_count: number; quality: QualityFlag };
export type Supply = { items: SupplyRow[]; formula: string; scope_note: string };
