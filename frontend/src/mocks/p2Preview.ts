/** Small UI fixtures only. The backend sample ports own all Agent acceptance scenarios. */
import type { ChatOutput, ChatTurnData, ChatTurnRequest } from '@/api/models';

export function p2Preview(req: ChatTurnRequest, date: string, turnId: string): ChatTurnData | null {
  if (req.resume || date !== '2026-09-07') return null;
  const q = req.message.replace(/\s/g, '');
  const curve = /长海路街道.*全天(充电)?负荷/.test(q);
  const compare = /最新.*同期.*(风险|过载)/.test(q) && /长海路街道|这里|最新完整窗口比前五天/.test(q);
  const common = /都有记录|共同网格|排除缺测/.test(q);
  if (!curve && !compare && !common) return null;
  const scope = /长海路街道|这里/.test(q) || common ? {focus: '杨浦区', street: '长海路街道'} : {};
  const outputs: ChatOutput[] = [];

  function item(id: string, title: string, slot: number, answer: string): ChatOutput {
    return {
      result_id: id, title, status: 'ok', query_method: 'unknown', answer,
      sources: [{name: '前端演示', mode: 'mock'}], trace: [],
      window: {date, slot}, link: {page: id === 'risk' ? 'forecast' : 'history', date, slot, ...scope},
      limitations: ['前端交互样例，未调用后端或模型。'],
    };
  }

  if (curve) {
    const rows = Array.from({length: 96}, (_, index) => ({
      slot: index + 1, charge_load_kw: index === 75 ? null : Math.round(180 + 80 * Math.cos((index - 72) / 12)),
    }));
    outputs.push({
      ...item('main', '街道全天负荷', 0, '长海路街道全天 96 个时段，缺测时段保留空白。'),
      map_spec: {
        page: 'history',
        date,
        slot: 73,
        metric: 'charge_load_kw',
        mode: 'grid',
        focus: scope.focus ?? null,
        street: scope.street ?? null,
        grid_id: null,
      },
      table: {columns: [{key: 'slot', label: '时段', role: 'time'},
        {key: 'charge_load_kw', label: '充电负荷', role: 'measure', unit: 'kW'}], rows, row_count: rows.length},
      chart_spec: {title: '街道全天负荷', mark: 'line', unit: 'kW', encoding: {x: 'slot', y: 'charge_load_kw'}},
      follow_up_questions: ['这里最新的负荷比前五天同期怎样？下个时段有风险吗？'],
    });
  } else {
    const values = [[112, 95, 32], [108, 96, 29], [115, 97, 35], [111, 93, 36], [114, 99, 24], [116, 96, null]];
    const rows = values.map((grid, index) => ({
      date: '2026-09-0' + (index + 2),
      charge_load_kw: grid.slice(0, common ? 2 : 3).reduce<number>((sum, v) => sum + (v ?? 0), 0),
    }));
    const current = rows[5].charge_load_kw;
    const baseline = rows.slice(0, 5).reduce((sum, row) => sum + row.charge_load_kw, 0) / 5;
    const change = (current / baseline - 1) * 100;
    const direction = change > 0 ? '上升' : '下降';
    const title = common ? '共同网格对比' : '同期对比';
    outputs.push({
      ...item('comparison', title, 79, (common ? '固定两个共同网格，' : '按每日有记录的网格汇总，') +
        '19:30 的负荷较前五天同期' + direction + Math.abs(change).toFixed(2) + '%。'),
      map_spec: {
        page: 'history',
        date,
        slot: 79,
        metric: 'charge_load_kw',
        mode: 'grid',
        focus: scope.focus ?? null,
        street: scope.street ?? null,
        grid_id: null,
      },
      facts: {days: 5, current_kw: current, baseline_kw: baseline, change_pct: change, direction,
        common_count: common ? 2 : undefined},
      table: {columns: [{key: 'date', label: '日期', role: 'time'},
        {key: 'charge_load_kw', label: '充电负荷', role: 'measure', unit: 'kW'}], rows, row_count: rows.length},
      chart_spec: {mark: 'line', title, unit: 'kW', encoding: {x: 'date', y: 'charge_load_kw'}},
      follow_up_questions: common ? [] : ['只比较六天都有记录的网格呢？'],
    });
    if (compare) {
      const failure = /超时|未发布/.test(q);
      const risk = item('risk', '预测风险', 80, '下一时段的三条预测均未超过额定容量的 90%。');
      const rows = [68, 74, 82].map((load_pct, i) => ({grid_id: (110 + i) + '_122', load_pct}));
      outputs.push(failure ? {...risk, status: 'unavailable', answer: '未获得可核验的预测，无法判断过载。', link: null} : {
        ...risk,
        map_spec: {
          page: 'forecast',
          date,
          slot: 80,
          metric: 'predicted_charge_load_kw',
          mode: 'grid',
          focus: scope.focus ?? null,
          street: scope.street ?? null,
          grid_id: null,
        },
        facts: {overload_count: 0, threshold: .9, grid_count: rows.length},
        table: {columns: [{key: 'grid_id', label: '网格', role: 'dimension'},
          {key: 'load_pct', label: '预测负载率', role: 'measure', unit: '%'}], rows, row_count: rows.length},
        chart_spec: {mark: 'table', title: risk.title, unit: '%', encoding: {x: 'grid_id', y: 'load_pct'}},
      });
    }
  }
  const unmet = outputs.filter(o => o.status !== 'ok').map(o => o.answer);
  return {
    contract_version: 2, session_id: req.session_id, turn_id: turnId, status: unmet.length ? 'partial' : 'answered',
    primary_result_id: outputs[0].result_id, outputs, answer: outputs.map(o => o.answer).join(' '),
    unmet, usage: null, progress: [], follow_up_questions: outputs[0].follow_up_questions ?? [],
  };
}
