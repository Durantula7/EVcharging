// @vitest-environment jsdom
import { createApp, nextTick } from 'vue';
import { describe, expect, it } from 'vitest';
import type { ChatProgress, ChatTurnData, RouteDecision } from '../src/api/models';
import type { TurnNode } from '../src/stores/chatThread';
import AgentTimelineTurn from '../src/pages/chat/components/AgentTimelineTurn.vue';
import RouteScoreCards from '../src/pages/chat/components/RouteScoreCards.vue';
import StageProgress from '../src/pages/chat/components/StageProgress.vue';

function routeWithScores(): RouteDecision {
  return {
    mode: 'cost',
    chosen: 'hbase',
    score_ms: 90,
    reason: '预计评分 90 ms 为最低，较 mysql 评分 130 ms',
    remaining_budget_ms: 58000,
    candidates: [
      {
        engine: 'mysql', eligible: true, chosen: false, score_ms: 130, cost_ms: 130, pressure_ms: 0,
        cost_source: 'prior', components: { base_ms: 20, scan_ms: 110 },
      },
      {
        engine: 'hive', eligible: true, chosen: false, score_ms: 8000, cost_ms: 8000, pressure_ms: 0,
        cost_source: 'prior', components: { base_ms: 8000, scan_ms: 0 },
      },
      {
        engine: 'hbase', eligible: true, chosen: true, score_ms: 90, cost_ms: 90, pressure_ms: 0,
        cost_source: 'prior', connection_state: 'warm', cold_start_ms: 0,
        access_path_id: 'grid_15min_point', table: 'grid_15min', scan_kind: 'point',
        components: { base_ms: 90 },
      },
    ],
  };
}

describe('Agent thought chain UI', () => {
  it('renders AI thoughts, native reasoning and rule labels with nesting and filters', async () => {
    const progress: ChatProgress[] = [
      { call_id: 'm1', actor: 'main', kind: 'stage', title: '核对问题和证据', status: 'ok', detail: '决定调用业务数据查询', elapsed_ms: 10 },
      {
        call_id: 't1', actor: 'main', kind: 'thought', thought_source: 'model', title: 'AI 思考 · 任务规划',
        thought: '用户要核对9月1日负荷，选择业务数据查询。', status: 'ok', meta: { parent_call_id: 'm1' },
      },
      {
        call_id: 't2', actor: 'data', kind: 'thought', thought_source: 'reasoning', title: '模型推理 · 查询规划',
        thought: '先比较三类存储引擎的评分，再选择代价最低的通道。', status: 'ok',
      },
      {
        call_id: 't3', actor: 'runtime', kind: 'thought', thought_source: 'rule', title: '规则解析（非模型思考）',
        thought: '本地规则识别指标 veh_count。', status: 'ok',
      },
      { call_id: 'r1', actor: 'data', kind: 'route', title: '选源评分 → HBase', status: 'ok', routes: [routeWithScores()] },
    ];
    const root = document.createElement('div');
    const app = createApp(StageProgress, { progress });
    app.mount(root);
    try {
      const bubbles = root.querySelectorAll('[data-testid="thought-bubble"]');
      expect(bubbles).toHaveLength(3);
      expect(bubbles[0].textContent).toContain('用户要核对9月1日负荷');
      expect(bubbles[0].getAttribute('data-thought-source')).toBe('model');
      expect(bubbles[1].getAttribute('data-thought-source')).toBe('reasoning');
      expect(root.querySelector('.thought-block.tone-rule .flow-label')?.textContent).toContain('规则解析');

      // Only m1 is a main-flow backbone card; unparented thoughts/routes fold into it.
      const topList = root.querySelector('.progress > .step-list')!;
      expect(topList.querySelectorAll(':scope > .step-item')).toHaveLength(1);
      expect(root.querySelector('[data-step-id="m1"]')?.textContent).toContain('用户要核对9月1日负荷');
      expect(root.querySelector('[data-step-id="m1"] .macro-title')?.textContent).toContain('理解问题与制定规划');
      expect(root.querySelector('.step-item .step-item')).toBeNull();

      root.querySelector<HTMLButtonElement>('[data-filter="thought"]')!.click();
      await nextTick();
      const filtered = root.querySelectorAll('.step-item');
      expect(filtered).toHaveLength(3);
      expect(root.querySelector('[data-testid="route-score-cards"]')).toBeNull();

      root.querySelector<HTMLButtonElement>('[data-filter="route"]')!.click();
      await nextTick();
      expect(root.querySelectorAll('.step-item')).toHaveLength(1);
      expect(root.querySelector('[data-testid="route-score-cards"]')).not.toBeNull();

      root.querySelector<HTMLButtonElement>('[data-filter="all"]')!.click();
      await nextTick();
      expect(root.querySelectorAll('[data-testid="thought-bubble"]')).toHaveLength(3);
    } finally {
      app.unmount();
    }
  });

  it('shows pre-selection scores, bars, cold start and exclusion reasons for all three engines', () => {
    const coldRoute: RouteDecision = {
      mode: 'cost',
      chosen: 'mysql',
      score_ms: 186.2,
      reason: '预计评分 186.2 ms 为最低',
      candidates: [
        { engine: 'mysql', eligible: true, chosen: true, score_ms: 186.2, cost_ms: 186.2, pressure_ms: 0, components: { base_ms: 20, scan_ms: 166.2 } },
        { engine: 'hive', eligible: true, chosen: false, score_ms: 8000, cost_ms: 8000, pressure_ms: 0, components: { base_ms: 8000 } },
        {
          engine: 'hbase', eligible: true, chosen: false, score_ms: 1270, cost_ms: 1270, pressure_ms: 0,
          connection_state: 'cold', cold_start_ms: 1200, access_path_id: 'street_point', components: { base_ms: 70, cold_start_ms: 1200 },
        },
      ],
    };
    const root = document.createElement('div');
    const app = createApp(RouteScoreCards, { route: coldRoute });
    app.mount(root);
    try {
      const cards = root.querySelectorAll('.candidate-card');
      expect(cards).toHaveLength(3);
      const hbase = root.querySelector('.candidate-card[data-engine="hbase"]')!;
      expect(hbase.querySelector('.cand-score-value')?.textContent).toContain('1,270 ms');
      expect(hbase.textContent).toContain('冷启动 +1,200 ms');
      expect(hbase.textContent).toContain('冷连接');
      expect(hbase.querySelector('.score-bar')?.getAttribute('style')).toContain('15.9%');

      const mysql = root.querySelector('.candidate-card[data-engine="mysql"]')!;
      expect(mysql.classList.contains('chosen')).toBe(true);
      expect(mysql.textContent).toContain('本次选择');

      // Side-by-side comparison table compares all three engines cleanly.
      const table = root.querySelector('.route-compare-table')!;
      expect(table.textContent).toContain('基础代价');
      expect(table.textContent).toContain('冷启动开销');
      expect(table.textContent).toContain('1,200 ms');
      expect(table.querySelectorAll('th')).toHaveLength(4);
      expect(root.querySelectorAll('.candidate-grid .candidate-card')).toHaveLength(3);
    } finally {
      app.unmount();
    }

    const unsupported: RouteDecision = {
      mode: 'cost', chosen: 'mysql', score_ms: 101,
      candidates: [
        { engine: 'mysql', eligible: true, chosen: true, score_ms: 101 },
        { engine: 'hive', eligible: true, chosen: false, score_ms: 8001 },
        { engine: 'hbase', eligible: false, reason_code: 'shape_unsupported', reason: '当前指标、范围或统计粒度无匹配的 HBase 行键访问路径' },
      ],
    };
    const root2 = document.createElement('div');
    const app2 = createApp(RouteScoreCards, { route: unsupported });
    app2.mount(root2);
    try {
      const hbase = root2.querySelector('.candidate-card[data-engine="hbase"]')!;
      expect(hbase.querySelector('.cand-score-value')?.textContent).toBe('—');
      expect(hbase.querySelector('[data-testid="exclude-hbase"]')?.textContent).toContain('无匹配的 HBase');
    } finally {
      app2.unmount();
    }
  });

  it('summarizes thought chain on collapsed capsule and expands to full trace', async () => {
    const progress: ChatProgress[] = [
      { call_id: 'm1', actor: 'main', kind: 'stage', title: '核对问题和证据', status: 'ok', detail: '决定调用 业务数据查询（全市 · 2026-09-01）', elapsed_ms: 12, duration_ms: 12 },
      {
        call_id: 't1', actor: 'main', kind: 'thought', thought_source: 'model', title: 'AI 思考 · 任务规划',
        thought: '这是模型给出的第一条思考摘要，用于解释为何查询该指标。', status: 'ok', meta: { parent_call_id: 'm1' },
      },
      {
        call_id: 'tool1', actor: 'data', kind: 'tool', title: '查询业务数据', status: 'ok', duration_ms: 80, elapsed_ms: 92,
        meta: { tool: 'query_data', arguments: { scope: { date: '2026-09-01' }, metric: 'charge_load_kw' } },
      },
      { call_id: 'pl1', actor: 'data', kind: 'plan', title: '数据查询计划 · 1 项读取任务', status: 'ok', detail: '计划调用 1 个工具', meta: { parent_call_id: 'tool1', plans: ['query_standard_metric（全市 · 指标 charge_load_kw）'], expanded_count: 1 } },
      { call_id: 'r1', actor: 'data', kind: 'route', title: '选源评分 → HBase', status: 'ok', routes: [routeWithScores()], meta: { parent_call_id: 'tool1' } },
      { call_id: 'ob1', actor: 'data', kind: 'observe', title: '物理读取 HBase · 1 行', status: 'ok', duration_ms: 29.5, meta: { parent_call_id: 'tool1', read_id: 'r1', source: 'cpw:street_15min', sql: 'SELECT 1' } },
    ];
    const result: ChatTurnData = {
      contract_version: 2, session_id: 's1', turn_id: 't-turn', status: 'answered',
      answer: '答案', outputs: [], unmet: [], progress, follow_up_questions: [],
    };
    const turn: TurnNode = {
      id: 't-turn', session: 's1', question: '9月1日负荷', date: '2026-09-01',
      result, favorite: false, time: '10:00',
    } as unknown as TurnNode;

    const root = document.createElement('div');
    const app = createApp(AgentTimelineTurn, { turn });
    app.mount(root);
    try {
      const pill = root.querySelector('.steps-collapsed-pill')!;
      expect(pill.textContent).toContain('思维链');
      expect(pill.textContent).toContain('AI 思考 1');
      expect(pill.textContent).toContain('选源评分 1');
      expect(pill.textContent).toContain('HBase');
      expect(root.querySelector('[data-testid="collapsed-thought-preview"]')?.textContent)
        .toContain('这是模型给出的第一条思考摘要');

      root.querySelector<HTMLButtonElement>('.steps-collapsed-pill')!.click();
      await nextTick();

      expect(root.querySelector('.steps-expanded')).not.toBeNull();
      expect(root.querySelectorAll('.macro-card')).toHaveLength(2);

      // Causal order inside main card: AI thought card precedes the decision card.
      const mainCard = root.querySelectorAll('.macro-card')[0];
      const thoughtEl = mainCard.querySelector('[data-testid="thought-bubble"]') as HTMLElement;
      const decisionEl = mainCard.querySelector('[data-testid="decision-flow"]') as HTMLElement;
      expect(thoughtEl.textContent).toContain('这是模型给出的第一条思考摘要');
      expect(decisionEl).not.toBeNull();
      expect(decisionEl.textContent).toContain('决定调用');
      expect(thoughtEl.compareDocumentPosition(decisionEl) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      expect(mainCard.querySelector('.tone-thought')).not.toBeNull();
      expect(mainCard.querySelector('.tone-decision')).not.toBeNull();

      // Plan, route scores and physical reads are core flow — never wrapped in a collapsed <details>.
      const planEl = root.querySelector('[data-testid="plan-flow"]') as HTMLElement;
      const routeFlow = root.querySelector('[data-testid="flow-route"]') as HTMLElement;
      const observeEl = root.querySelector('[data-testid="observe-flow"]') as HTMLElement;
      expect(planEl).not.toBeNull();
      expect(planEl.classList.contains('tone-plan')).toBe(true);
      expect(planEl.closest('details')).toBeNull();
      expect(planEl.textContent).toContain('query_standard_metric');
      expect(routeFlow).not.toBeNull();
      expect(routeFlow.classList.contains('tone-route')).toBe(true);
      expect(routeFlow.closest('details')).toBeNull();
      expect(routeFlow.querySelector('[data-testid="route-score-cards"]')?.textContent).toContain('HBase');
      expect(observeEl).not.toBeNull();
      expect(observeEl.classList.contains('tone-observe')).toBe(true);
      expect(observeEl.closest('details')).toBeNull();
      expect(observeEl.textContent).toContain('物理读取');
      expect(observeEl.textContent).toContain('HBase · 1 行');
      expect(observeEl.textContent).toContain('cpw:street_15min');
      // Only verbose SQL text and raw parameter JSON stay behind small inner folds.
      const sqlFold = observeEl.querySelector('details') as HTMLDetailsElement;
      expect(sqlFold?.open).toBe(false);
      expect(root.querySelector('.arg-chips')?.textContent).toContain('charge_load_kw');
    } finally {
      app.unmount();
    }
  });
});
