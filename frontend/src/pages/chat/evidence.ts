import { timeLabel, type ChatOutput, type ChatTraceStep, type Evidence } from '@/api/models';

export const sourceModes: Record<string, string> = {
  mock: '样例', replay: '业务回放', placeholder: '占位预测', real: '实际数据源',
};

export function dataNotice(outputs: ChatOutput[] = []) {
  const modes = new Set(outputs.flatMap(output => [
    ...(output.sources ?? []).map(source => source.mode),
    ...(output.evidence ?? []).map(evidence => evidence.mode),
  ]));
  return [...modes].filter(mode => mode !== 'real').map(mode => sourceModes[mode] ?? mode).join('、');
}

export const engineNames: Record<string, string> = {
  mysql: 'MySQL', hive: 'Hive', hbase: 'HBase', realtime: '实时统计', forecast: '预测结果',
  unknown: 'SQL 查询',
};
const labels: Record<string, string> = {
  district: '行政区', street: '街道', grid_id: '网格', date: '日期', data_date: '业务日期',
  slot: '时段', days: '天数', horizon: '预测步长', rows: '来源行数', start_date: '起始日', end_date: '截止日',
  grid_count: '范围网格', observed_count: '有效网格', missing_count: '缺测网格', observed_by_day: '每日有效网格',
  model: '模型', model_name: '模型', issued_at: '发布时间', batch_id: '发布批次', issued_before: '发布截止',
  origin_slot: '起算时段', origin_date: '起算日期', target_slots: '目标时段', target_date: '目标日期',
  window_start: '窗口开始', window_end: '窗口结束', timezone: '时区', completed: '窗口已完成', stale: '数据已过期',
  top_n: '排名数', threshold: '阈值', metric: '指标', count_of: '计数对象', op: '比较方式',
};

function valueText(key: string, value: unknown): string {
  if (value == null) return '未知';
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
  if (trace.status === 'failed') return '读取未成功 · ' + trace.summary;
  const p = trace.params ?? {};
  if (trace.tool === 'hbase_lookup') {
    const key = p.grid_id || [p.district, p.street, p.date].filter(Boolean).join('|');
    return (p.lookup_type === 'street_15min' ? '按街道和日期扫描 96 个时段' : '按业务主键读取快照') +
      (key ? ' · ' + key : '');
  }
  if (trace.tool === 'realtime_stats' && p.query === 'completed') return '读取指定范围内最近一个已完成的 15 分钟窗口，排除未结束的窗口。';
  if (trace.tool === 'forecast_lookup' && p.query === 'published') return '按起算窗口读取已发布的滚动预测，核对模型批次、容量和过载规则。';
  return trace.summary;
}
