import { format, timeLabel, type Answer } from '@/api/models';
import type { Day, Frame } from './index';
import { questions } from '@/pages/chat/questions';
export type ChatInput = {
  message: string;
  session_id: string;
  context?: { date?: string; grid_id?: string; slot?: number };
};
type Load = <T>(date: string, key: string | number) => Promise<T>;
const context = new Map<string, { date: string; grid?: string; slot?: number }>();

// Local demonstrations only. Always read values from the same fixtures as the map.
export async function sampleAnswer(input: ChatInput, load: Load): Promise<Answer> {
  const question = input.message.trim();
  const previous = context.get(input.session_id);
  const date = input.context?.date || previous?.date || '2026-09-07';
  const day = await load<Day>(date, 'day');
  const sources = [{ name: '课程 CSV · ' + date, mode: 'mock' }];
  const basic = { sources, trace: [], plan: [], sql: null };
  const link = { date, page: 'history' as const, slot: 0, metric: 'energy_kwh' };
  const examples = questions.map((q) => q.text);
  const sample = examples.findIndex((q) => q === question);
  const grid = question.match(/\d+_\d+/)?.[0] || input.context?.grid_id || previous?.grid;
  const hour = question.replace(/\s+/g, '').match(/(\d{1,2})(?:点|:|：)(\d{1,2})?/);
  const slot = hour
    ? Number(hour[1]) * 4 + Math.floor(Number(hour[2] || 0) / 15) + 1
    : previous?.slot || input.context?.slot;
  const number = question.match(/(?:前|最高的|最多的)\s*(\d+)/);
  const next = () => context.set(input.session_id, { date });
  if (sample === 0 || /^(全市|上海市).*(负荷曲线|负荷趋势|负荷如何变化)/.test(question)) {
    next();
    const points = day.curves.city.map((v, i) => ({
      slot: i + 1,
      time_label: timeLabel(i + 1),
      value: v[0],
    }));
    const peak = points.reduce((best, p) => ((p.value ?? -1) > (best.value ?? -1) ? p : best));
    return {
      ...basic,
      answer: '全市充电负荷在 ' + peak.time_label + ' 达到当日峰值 ' + format(peak.value) + ' kW。',
      chart_type: 'line',
      chart: { title: '全市日内充电负荷', unit: 'kW', points },
      link: { ...link, slot: peak.slot, metric: 'charge_load_kw' },
      follow_up_questions: [examples[1], examples[3]],
    };
  }
  if (sample === 1 || /^(全市|上海市|日充电量).*(充电量|最高).*(区|排名)/.test(question)) {
    next();
    const sums = new Map<string, number>();
    for (const g of day.grids) sums.set(g.district, (sums.get(g.district) || 0) + (g.energy_kwh ?? 0));
    const rows = [...sums]
      .map(([label, value]) => ({ label, value }))
      .sort((a, b) => b.value - a.value)
      .slice(0, Math.max(1, Math.min(16, Number(number?.[1] || 5))));
    return {
      ...basic,
      answer: rows[0].label + ' 的日充电量最高，达到 ' + format(rows[0].value) + ' kWh。',
      chart_type: 'bar_horizontal',
      chart: { title: '行政区日充电量排名', unit: 'kWh', rows },
      link: { ...link, focus: rows[0].label },
      follow_up_questions: [examples[0], examples[2]],
    };
  }
  if (sample === 2 || /^(全市|上海市).*(多少根充电桩|桩数|充电桩总数)/.test(question)) {
    next();
    const value = day.grids.reduce((sum, g) => sum + g.pile_count, 0);
    return {
      ...basic,
      answer: '上海市共有 ' + format(value) + ' 根充电桩。',
      chart_type: 'single',
      chart: { title: '全市充电桩总数', unit: '根', rows: [{ label: '全市', value }] },
      link: { ...link, metric: 'pile_count' },
      follow_up_questions: [examples[1], examples[3]],
    };
  }
  if (grid && slot && (/负荷|功率/.test(question) || (hour && /呢/.test(question)))) {
    const row = day.grids.find((g) => g.grid_id === grid);
    if (!row || slot < 1 || slot > 96 || Number(hour?.[2] || 0) > 59)
      throw Error('没有找到对应的网格或时段，请检查输入。');
    const value = row.pile_count ? (await load<Frame>(date, slot))[grid]?.[0] : 0;
    context.set(input.session_id, { date, slot, grid });
    const title = row.district + ' · ' + row.street + ' · ' + timeLabel(slot);
    return {
      ...basic,
      answer:
        value == null
          ? '该网格在此时段缺测。'
          : '网格 ' + grid + ' 在 ' + timeLabel(slot) + ' 的充电负荷为 ' + format(value) + ' kW。',
      chart_type: 'single',
      chart: { title, unit: 'kW', rows: [{ label: grid, value }] },
      link: {
        ...link,
        focus: row.district,
        street: row.street,
        grid_id: grid,
        slot,
        metric: 'charge_load_kw',
      },
      follow_up_questions: [timeLabel(slot === 96 ? 95 : slot + 1) + ' 呢？', examples[0]],
    };
  }
  throw Error('本地演示支持下方推荐问题和网格分时查询。自由问数需要连接后端。');
}
