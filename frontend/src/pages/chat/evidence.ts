import {
  timeLabel,
  type ChatOutput,
  type ChatTraceStep,
  type Evidence,
  type ResultViewData,
  type RouteCandidate,
  type RouteDecision,
} from '@/api/models';

export type QueryMethodTone = 'teal' | 'amber' | 'blue' | 'neutral';

export type QueryMethodInfo = {
  key: string;
  label: string;
  short: string;
  description: string;
  tone: QueryMethodTone;
};

const QUERY_METHOD_INFO: Record<string, QueryMethodInfo> = {
  semantic: {
    key: 'semantic',
    label: '规则编译 SQL · 认证口径',
    short: '规则编译 SQL',
    description: '由标准指标目录与语义编译器按规则生成 SQL，非模型自由编写。',
    tone: 'teal',
  },
  template: {
    key: 'template',
    label: '固定模板 SQL · 认证口径',
    short: '固定模板 SQL',
    description: '由预置标准查询模板生成 SQL，非模型自由编写。',
    tone: 'teal',
  },
  model_sql: {
    key: 'model_sql',
    label: '模型编写 SQL · 未认证',
    short: '模型编写 SQL',
    description: '由模型根据问题自由编写只读 SQL，已通过只读安全护栏；业务口径未经认证，请结合 SQL 与明细复核。',
    tone: 'amber',
  },
  tool_lookup: {
    key: 'tool_lookup',
    label: 'HBase 点查 · 无 SQL',
    short: 'HBase 点查',
    description: '按声明式行键/前缀访问路径直接读取 HBase，不生成 SQL。',
    tone: 'blue',
  },
  lookup: {
    key: 'lookup',
    label: '业务工具查询',
    short: '工具查询',
    description: '由受控业务工具读取，不生成自由 SQL。',
    tone: 'blue',
  },
  fallback: {
    key: 'fallback',
    label: '本地规则兜底 · 未认证',
    short: '本地规则兜底',
    description: '模型不可用或未形成受控标准口径，由本地规则解析并执行，结果未经模型复核。',
    tone: 'amber',
  },
  analysis: {
    key: 'analysis',
    label: '固定模板 SQL + 内置算子 · 认证口径',
    short: '模板 SQL + 算子',
    description: '先由固定模板 SQL 读取证据，再由受控分析算子按认证口径计算，非模型自由编写。',
    tone: 'teal',
  },
  unknown: {
    key: 'unknown',
    label: '查询方式未记录',
    short: '方式未知',
    description: '该结果未记录查询生成方式。',
    tone: 'neutral',
  },
};

export function queryMethodInfo(method?: string | null): QueryMethodInfo {
  return QUERY_METHOD_INFO[method || 'unknown'] ?? {
    key: String(method || 'unknown'),
    label: String(method || '查询方式未记录'),
    short: String(method || '方式未知'),
    description: '该结果使用了未登记的查询生成方式。',
    tone: 'neutral',
  };
}

export const sourceModes: Record<string, string> = {
  mock: '样例', replay: '业务回放', placeholder: '占位预测', real: '实际数据源',
};

export function provenanceBadge(result?: ResultViewData | null, mode?: string, expected?: string) {
  const modes = mode ? [mode] : [
    ...(result?.sources ?? []).map(s => s.mode),
    ...(result?.evidence ?? []).map(s => s.mode),
  ];
  const freshness = result?.facts?.data_freshness;
  // A combined answer may have historical and live reads. Each receipt keeps
  // its own provenance even when the card headline summarizes a different one.
  const channel = expected === 'forecast' || expected === 'realtime' ? expected :
    expected && ['mysql', 'hive', 'hbase'].includes(expected) ? 'history' : undefined;
  if (channel && channel !== freshness?.channel) {
    return [mode && sourceModes[mode], {history:'历史离线数据',realtime:'实时统计',forecast:'预测数据'}[channel]]
      .filter(Boolean).join(' · ');
  }
  const experiment = result?.facts?.forecast_context?.experiment ?? result?.facts?.model_experiment;
  const model = experiment === 'blind' ? '盲测' : experiment === 'rolling' ? '滚动' : '';
  const tags = modes.filter(m => !freshness || m === 'mock' || m === 'placeholder')
    .map(m => sourceModes[m] ?? '来源未知');
  if (freshness) {
    const label = freshness.badge || {history: '历史数据', realtime: '实时统计', forecast: '预测'}[freshness.channel];
    if (label) tags.push(label);
    if (freshness.channel === 'forecast' && !model) tags.push('模式未知');
  }
  if (!freshness && !model && result?.link?.page === 'forecast') tags.push('预测模式未知');
  if (model && !tags.some(t => t.includes(model))) tags.push(model);
  if (result?.facts?.data_fallback?.kind === 'forecast_baseline') tags.push('预测降级');
  return [...new Set(tags)].join(' · ');
}

const windowKinds: Record<string, string> = {
  latest_completed: '最新完整窗', fixed_window: '指定时段', range: '区间', window: '单时段', day: '按日',
};
export function sourceDetail(result?: ResultViewData | null, detail = false) {
  const f = result?.facts?.data_freshness;
  if (!f) return '';
  const running = f.stream_state === 'running' && f.window_kind === 'latest_completed';
  const nature = f.data_mode === 'replay' && (detail || !running) ? '业务时间回放' :
    f.data_mode === 'live' ? '实时采集' : '';
  return [nature, windowKinds[f.window_kind ?? ''], f.source_table].filter(Boolean).join(' · ');
}

export function dataNotice(outputs: ChatOutput[] = []) {
  return [...new Set(outputs.map(result => provenanceBadge(result)).filter(Boolean))].join('、');
}

export const engineNames: Record<string, string> = {
  mysql: 'MySQL', hive: 'Hive', hbase: 'HBase', realtime: '实时统计', forecast: '预测结果',
  unknown: '来源未知',
};

// A read ID belongs to one turn. Historical references can reuse the same ID.
export function uniqueReads<T extends Pick<ChatTraceStep, 'read_id' | 'status'>>(items: T[]) {
  const seen = new Set<string>();
  return items.filter(({ read_id, status }) => {
    if (!read_id || status === 'skipped') return true;
    if (seen.has(read_id)) return false;
    seen.add(read_id);
    return true;
  });
}

export function hbaseKey(trace: ChatTraceStep) {
  if (trace.engine !== 'hbase') return '';
  const { rowkey, row_prefix } = trace.params ?? {};
  return rowkey ? '行键 ' + rowkey : row_prefix ? '扫描前缀 ' + row_prefix : '';
}

export function routeSummary(route?: RouteDecision | null) {
  if (!route?.chosen) return '';
  const mode = route.mode === 'explicit' ? '显式指定'
    : route.mode === 'preferred' ? '偏好来源' : '代价评分';
  const chosen = engineNames[route.chosen] ?? route.chosen;
  const score = route.score_ms != null ? ` · 评分 ${Math.round(Number(route.score_ms))} ms` : '';
  const path = route.access_path_id ? ` · 路径 ${route.access_path_id}` : '';
  const cost = route.cost_source === 'telemetry' ? ' · 实测校准' : '';
  const cached = route.cached ? ' · 本轮复用' : '';
  const reason = route.reason ? ` · ${route.reason}` : '';
  return `${mode} → ${chosen}${score}${path}${cost}${cached}${reason}`;
}

export function routeCandidateSummary(candidate: RouteCandidate) {
  const name = engineNames[candidate.engine] ?? candidate.engine;
  if (candidate.eligible === false) {
    return `${name}：未入选（${candidate.reason || candidate.reason_code || '不可用'}）`;
  }
  const parts: string[] = [];
  if (candidate.score_ms != null) parts.push(`评分 ${Math.round(Number(candidate.score_ms))} ms`);
  const cold = Number(candidate.cold_start_ms ?? 0);
  const base = candidate.components?.base_ms;
  if (cold > 0) parts.push(`冷启动 +${Math.round(cold)} ms`);
  else if (candidate.connection_state === 'warm' && base != null) parts.push(`热态 ${Math.round(Number(base))} ms`);
  if (candidate.cost_source === 'telemetry') parts.push('实测校准');
  else if (candidate.cost_source === 'prior') parts.push('静态先验');
  return `${name}：${parts.join(' · ')}`;
}

export function outputLabel(item: ChatOutput, outputs: ChatOutput[]) {
  if (!outputs.some(o => o.result_id !== item.result_id && o.title === item.title)) return item.title;
  const sources = (item.trace ?? []).map(t => engineNames[t.engine ?? '']).filter(Boolean);
  return [...new Set(sources), item.title].join(' · ');
}
const labels: Record<string, string> = {
  district: '行政区', street: '街道', grid_id: '网格', date: '日期', data_date: '业务日期',
  slot: '时段', days: '天数', horizon: '预测步长', rows: '来源行数', start_date: '起始日', end_date: '截止日',
  valid_count: '有效配对数', expected_count: '应测数', paired_kw: '配对预测负荷', full_total_kw: '全量预测负荷',
  grid_count: '范围网格', observed_count: '有效网格', missing_count: '缺测网格', observed_by_day: '每日有效网格',
  read_rows: '实际读取行数', observed_windows: '有效时段', expected_windows: '预期时段',
  window_kind: '窗口类型', live_state: '实时链路状态', finalization: '收尾核对',
  experiment: '预测模式', run_id: '运行编号', stream_state: '运行状态',
  model: '模型', model_name: '模型', issued_at: '发布时间', batch_id: '发布批次', issued_before: '发布截止',
  origin_slot: '起算时段', origin_date: '起算日期', target_slots: '目标时段', target_date: '目标日期',
  window_start: '窗口开始', window_end: '窗口结束', timezone: '时区', completed: '窗口已完成', stale: '数据已过期',
  top_n: '排名数', threshold: '阈值', metric: '指标', count_of: '计数对象', op: '比较方式',
};

function valueText(key: string, value: unknown): string {
  if (value == null) return '未知';
  if (key === 'window_kind') return windowKinds[String(value)] ?? String(value);
  if (key === 'finalization') return value === 'overdue' ? '超时' : '进行中';
  if (key === 'experiment') return value === 'blind' ? '整日盲测' : value === 'rolling' ? '滚动预测' : '未知';
  if (typeof value === 'boolean') return value ? '是' : '否';
  if (Array.isArray(value)) {
    return value.length ? value.map(item => valueText(key === 'target_slots' ? 'slot' : '', item)).join('、') : '无';
  }
  if (typeof value === 'object') {
    return Object.entries(value).map(([k, v]) => (k.startsWith('2026-') ? k.slice(5) : k) + ' ' + String(v)).join(' · ');
  }
  if (typeof value === 'number' && (key === 'slot' || key === 'origin_slot')) {
    return value ? timeLabel(value) + '（第 ' + value + ' 段）' : '全天';
  }
  return String(value).replace(/^(\d{4}-\d\d-\d\d)T(\d\d:\d\d):00\+08:00$/, '$1 $2');
}

export function fields(values: Record<string, unknown> = {}) {
  return Object.entries(values)
    .filter(([, v]) => v !== null && v !== undefined && v !== '')
    .map(([k, v]) => ({ key: labels[k] ?? k, value: valueText(k, v) }));
}

export function windowLabel(evidence: Evidence) {
  const w = evidence.window ?? {};
  const periods = Array.isArray(w.target_slots) ? w.target_slots : [];
  const start = Number(periods[0] ?? w.slot);
  const end = Number(periods[periods.length - 1] ?? start);
  const day = w.target_date ?? w.date;
  const scope = Object.values(evidence.scope ?? {}).filter(Boolean).join(' / ') || '全市';
  const time = start > 0 && end <= 96 ? timeLabel(start) + '–' + timeLabel(end + 1) : '';
  return [scope, day, time, w.completed ? '已完成' : '', w.stale ? '已过期' : ''].filter(Boolean).join(' · ');
}

export function readDescription(trace: ChatTraceStep) {
  if (trace.status === 'skipped') return trace.summary;
  if (trace.status === 'failed') return ['读取未成功', trace.summary, hbaseKey(trace)].filter(Boolean).join(' · ');
  const p = trace.params ?? {};
  if (trace.tool === 'hbase_lookup' && (!trace.engine || trace.engine === 'hbase')) {
    const scope = [p.grid_id || p.district, p.street, p.date].filter(Boolean);
    const slot = typeof p.slot === 'number' ? p.slot : null;
    if (slot) scope.push(`${timeLabel(slot)}（第 ${slot} 段）`);
    const labels: Record<string, string> = {
      grid_15min: slot ? '网格分时点查' : '按网格和日期扫描分时记录',
      grid_latest: '读取网格最新日快照',
      street_15min: '按街道和日期扫描分时记录',
      street_daily: '读取街道日汇总',
      district_15min: slot ? '区县分时点查' : '按区和日期扫描分时记录',
      district_daily: '读取区县日汇总',
      city_15min: slot ? '全市分时点查' : '按全市和日期扫描分时记录',
      city_daily: '读取全市日汇总',
    };
    const label = labels[String(p.lookup_type)];
    if (label) return [label, ...scope, hbaseKey(trace)].filter(Boolean).join(' · ');
  }
  if (trace.tool === 'realtime_stats' && p.query === 'completed') return '读取指定范围内最近一个已完成的 15 分钟窗口，排除未结束的窗口。';
  if (trace.tool === 'forecast_lookup' && p.query === 'published') return '读取已发布的' +
    (p.experiment === 'blind' ? '盲测' : p.experiment === 'rolling' ? '滚动' : '') + '预测，核对模型批次、容量和过载规则。';
  return trace.summary;
}
