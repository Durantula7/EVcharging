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
  date?: string;
  date_range?: [string, string] | null;
  points: Point[];
  color_domain: { max: number };
  unit: string;
  metric: string;
  mode: 'grid' | 'district';
  slot: number;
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

export type ChatTurnStatus = 'answered' | 'clarify' | 'boundary' | 'partial' | 'failed' | 'cancelled';

export type ChatResume = {
  turn_id: string;
  choice_id?: string | null;
  text?: string | null;
};

export type ChatFollowup = { turn_id: string; choice_id: string };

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
  correction?: string | null;
  metrics: SemanticMetric[];
  filters?: Record<string, unknown>;
  grain?: string;
  tables?: string[];
  certified?: boolean;
};

export type ChatFocus = {turn_id: string; result_id: string};

export type ChatProgressKind =
  | 'stage' | 'thought' | 'plan' | 'tool' | 'route' | 'sql' | 'observe' | 'guard';

export type ChatThoughtSource = 'model' | 'reasoning' | 'rule' | 'system' | '';

export type ChatProgressMeta = {
  tool?: string;
  arguments?: Record<string, unknown>;
  outcomes?: Array<Record<string, unknown>>;
  plans?: string[];
  subtasks?: Array<{
    index: number;
    label: string;
    short?: string;
    kind?: string;
    metric?: string;
    tool?: string;
    scope?: string;
  }>;
  subtask_index?: number;
  subtask_label?: string;
  subagent_index?: number;
  subagent_total?: number;
  expanded_count?: number;
  reconcile?: boolean;
  sql?: string | null;
  tables?: string[];
  read_id?: string | null;
  source?: string | null;
  row_count?: number | null;
  read_ms?: number | null;
  connect_ms?: number | null;
  status?: string;
  cached?: boolean;
  cache_hits?: number;
  engine_label?: string;
  bindings_count?: number;
  is_repair?: boolean;
  parent_call_id?: string;
  purpose?: string;
  chosen?: string;
  mode?: string;
  error?: string;
  [key: string]: unknown;
};

export type ChatProgress = {
  call_id: string;
  actor: 'main' | 'data' | 'tool' | 'runtime';
  title: string;
  status: 'running' | 'ok' | 'failed' | 'skipped';
  elapsed_ms?: number | null;
  duration_ms?: number | null;
  detail?: string;
  kind?: ChatProgressKind;
  thought?: string;
  thought_source?: ChatThoughtSource;
  routes?: RouteDecision[];
  meta?: ChatProgressMeta;
};

export type ChatUsage = {
  calls: number;
  stages: string[];
  tokens: number;
  tokens_reported: boolean;
  failures?: Array<{ stage: string; kind: string }>;
  tool_calls: number;
  reads: number;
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
  archived?: boolean;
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
  archived?: boolean;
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
  contract_version: 2;
  session_id: string;
  message: string;
  context?: ChatTurnContext | Record<string, unknown> | null;
} & (
  | { client_turn_id?: string; focus_ref?: ChatFocus; resume?: ChatResume | null; followup?: never }
  | { client_turn_id: string; followup: ChatFollowup; focus_ref?: never; resume?: never }
);

export type RegionScope = 'city' | 'district' | 'street' | 'grid';
export type Experiment = 'rolling' | 'blind';

export type ChatLink = {
  scope?: RegionScope | null;
  experiment?: Experiment | null;
  date_range?: [string, string] | null;
  page: Screen;
  date?: string;
  slot?: number;
  focus?: string;
  street?: string;
  grid_id?: string;
  metric?: string;
};

export type MapSpec = {
  scope?: RegionScope | null;
  experiment?: Experiment | null;
  page?: Screen;
  date: string;
  date_range?: [string, string] | null;
  slot?: number;
  metric: string;
  mode?: 'grid' | 'district';
  focus?: string | null;
  street?: string | null;
  grid_id?: string | null;
};

export type ReconciliationStatus = 'equal' | 'equal_with_rounding' | 'different' | 'observed_only' | 'incomplete';

export type ReconciliationRead = {
  engine?: string | null;
  read_id?: string | null;
  status?: string | null;
  actual_source?: string | null;
  error?: string | null;
};

export type ReconciliationProof = {
  type: 'batch' | 'snapshot';
  snapshot_id?: string | null;
  batches?: Record<string, { mysql?: string | null; hive?: string | null }>;
} | null;

export type ReconciliationSummary = {
  key_fields?: string[];
  rows_left?: number;
  rows_right?: number;
  matched_keys?: number;
  missing_in_right?: number;
  extra_in_right?: number;
  mismatched_rows?: number;
  precision_differences?: number;
  max_abs_diff?: number;
  max_rel_diff?: number;
};

export type ReconciliationDifference = {
  item?: string | null;
  key?: Record<string, unknown>;
  field?: string;
  left?: unknown;
  right?: unknown;
  kind?: string;
  abs_diff?: number;
  rel_diff?: number;
};

export type ReconciliationItem = {
  id?: string | null;
  kind?: string | null;
  label?: string | null;
  status: ReconciliationStatus;
  comparable?: boolean;
  message?: string;
  message_code?: string | null;
  engines?: { left?: string; right?: string };
  reads?: ReconciliationRead[];
  tables?: string[];
  proof?: ReconciliationProof;
  summary?: ReconciliationSummary;
  differences?: ReconciliationDifference[];
};

export type ReconciliationReport = {
  status: ReconciliationStatus;
  comparable: boolean;
  message: string;
  message_code?: string;
  scope_note?: string;
  items: ReconciliationItem[];
  differences?: ReconciliationDifference[];
  summary?: {
    items?: number;
    counts?: Record<string, number>;
    left_rows?: number;
    right_rows?: number;
    mismatched_rows?: number;
  };
};

export type ChatRead = {
  read_id: string;
  cache_hits?: number;
  call_id: string;
  engine: string;
  method: string;
  status: string;
  source?: string | null;
  row_count?: number | null;
  duration_ms?: number | null;
  read_ms?: number | null;
  connect_ms?: number | null;
  sql?: string | null;
};

export type ChatTraceStep = {
  read_id?: string | null;
  task_id?: string | null;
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
  route?: RouteDecision | null;
};

export type RouteCandidate = {
  engine: string;
  eligible?: boolean;
  chosen?: boolean;
  cost_ms?: number | null;
  score_ms?: number | null;
  observed_ms?: number | null;
  observed_samples?: number | null;
  cost_source?: 'prior' | 'telemetry' | string | null;
  telemetry_key?: string | null;
  pressure_ms?: number | null;
  inflight?: number | null;
  pool_waiting?: boolean;
  pool_wait_ms?: number | null;
  budget_fit?: boolean;
  access_path_id?: string | null;
  lookup?: string | null;
  table?: string | null;
  scan_kind?: string | null;
  connection_state?: 'warm' | 'cold' | 'mock' | string | null;
  cold_start_ms?: number | null;
  cold_start_source?: string | null;
  components?: Record<string, number | null>;
  reason_code?: string | null;
  reason?: string | null;
};

export type RouteDecision = {
  mode?: 'explicit' | 'preferred' | 'cost' | string;
  chosen?: string;
  reason_code?: string | null;
  reason?: string | null;
  cost_ms?: number | null;
  score_ms?: number | null;
  cost_source?: 'prior' | 'telemetry' | string | null;
  pressure_ms?: number | null;
  remaining_budget_ms?: number | null;
  budget_exceeded?: boolean;
  cached?: boolean;
  access_path_id?: string | null;
  resolved_access_path_id?: string | null;
  hbase_table?: string | null;
  scan_kind?: string | null;
  hbase_connection?: 'warm' | 'cold' | 'mock' | string | null;
  hbase_cold_start_ms?: number | null;
  candidates?: RouteCandidate[];
};

export type Evidence = {
  evidence_id: string;
  task_id?: string;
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
  route?: RouteDecision | null;
};

export type ResultViewData = {
  evidence?: Evidence[];
  limitations?: string[];
  result_id?: string;
  status?: string;
  query_method?: string;
  facts?: Record<string, unknown> & {
    data_freshness?: {
      channel: 'history' | 'realtime' | 'forecast';
      badge?: string;
      stream_state?: string;
      live_state?: string;
      finalization?: 'pending' | 'overdue';
      stale?: boolean;
      run_id?: string;
      data_mode?: 'history' | 'live' | 'replay' | 'forecast' | 'mock' | 'placeholder';
      window_kind?: string;
      source_table?: string;
      source_tables?: string[];
      is_realtime?: boolean;
      is_historical?: boolean;
    };
    model_experiment?: Experiment;
    forecast_context?: {experiment: Experiment; model_name?: string; batch_id?: string; scope?: RegionScope} & Record<string, unknown>;
    data_fallback?: {kind: string; note?: string; reason?: string};
  };
  window?: Record<string, unknown>;
  answer: string;
  link: ChatLink | null;
  map_spec?: MapSpec | null;
  sources: { name: string; source_type?: string; data_time?: string | null; mode: string }[];
  chart_type?: 'single' | 'line' | 'bar_horizontal' | 'table' | 'none';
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
  table?: ResultTable | null;
  chart_spec?: ChartSpec | null;
  semantic?: SemanticSummary | null;
  checks?: VerifyCheck[];
  highlights?: KpiHighlight[];
  reconciliation?: ReconciliationReport | null;
  reconciliation_requested?: boolean;
};

export type Answer = ResultViewData;

export type ChatOutput = ResultViewData & {
  result_id: string;
  title: string;
  status: 'ok' | 'empty' | 'unavailable' | 'out_of_range' | 'insufficient' | 'partial'
    | 'rejected' | 'timeout' | 'unsupported' | 'unverified';
  query_method: 'template' | 'semantic' | 'model_sql' | 'tool_lookup' | 'lookup' | 'fallback' | 'analysis' | 'unknown';
  evidence_ids?: string[];
};

export type ChatTurnData = {
  contract_version: 2;
  archived?: boolean;
  session_id: string;
  turn_id: string;
  status: ChatTurnStatus;
  answer: string;
  outputs: ChatOutput[];
  primary_result_id?: string | null;
  unmet: string[];
  clarify?: ClarifyPayload | null;
  usage: ChatUsage | null;
  read_log?: ChatRead[];
  progress: ChatProgress[];
  elapsed_ms?: number | null;
  follow_up_questions: string[];
  reconciliation?: ReconciliationReport | null;
  reconciliation_requested?: boolean;
};

export type ChatStreamEvent = {
  request_id: string;
  session_id: string;
  turn_id: string;
} & (
  | {type: 'start'; contract_version: 2}
  | {type: 'progress'; progress: ChatProgress}
  | {type: 'result'; output: ChatOutput}
  | {type: 'heartbeat'}
  | {type: 'final'; meta: ApiMeta; data: ChatTurnData}
  | {type: 'error'; error: ApiErrorDetail}
);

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
