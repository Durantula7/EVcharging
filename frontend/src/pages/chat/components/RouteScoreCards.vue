<script setup lang="ts">
import { computed } from 'vue';
import type { RouteCandidate, RouteDecision } from '@/api/models';
import { engineNames } from '../evidence';

const props = defineProps<{ route: RouteDecision }>();

const REASON_LABELS: Record<string, string> = {
  eligible: '可入选',
  not_allowed: '约束未允许',
  shape_unsupported: '无访问路径',
  coverage_uncovered: '数据未覆盖',
  coverage_unverified: '覆盖未验证',
  over_budget: '超剩余预算',
  source_unavailable: '数据源不可用',
  capability_bound: '固定业务通道',
  capability_fixed: '绑定固定通道',
  explicit_source: '显式指定',
  preferred_source: '偏好来源',
};

type CandidateRow = RouteCandidate & { placeholder?: boolean };

const orderedCandidates = computed<CandidateRow[]>(() => {
  const list = props.route.candidates ?? [];
  const byEngine = new Map<string, RouteCandidate>();
  for (const item of list) {
    if (item?.engine && !byEngine.has(item.engine)) byEngine.set(item.engine, item);
  }
  const rows: CandidateRow[] = [];
  for (const engine of ['mysql', 'hive', 'hbase']) {
    const found = byEngine.get(engine);
    if (found) rows.push(found);
    else rows.push({ engine, eligible: false, score_ms: null, reason_code: 'not_recorded', placeholder: true });
  }
  for (const item of list) {
    if (item?.engine && !['mysql', 'hive', 'hbase'].includes(item.engine)) rows.push(item);
  }
  return rows;
});

const maxScore = computed(() => {
  const values = orderedCandidates.value
    .map(c => (c.score_ms != null ? Number(c.score_ms) : 0))
    .filter(v => Number.isFinite(v) && v > 0);
  return values.length ? Math.max(...values) : 1;
});

const modeLabel = computed(() => {
  const mode = props.route.mode;
  if (mode === 'explicit') return '显式指定';
  if (mode === 'preferred') return '偏好来源';
  return '代价评分';
});

function isChosen(c: RouteCandidate) {
  return Boolean(c.chosen || (props.route.chosen && c.engine === props.route.chosen));
}

function fmtNum(v: unknown) {
  const n = Number(v);
  return Number.isFinite(n) ? Math.round(n).toLocaleString('en-US') : '—';
}

function scoreText(c: CandidateRow) {
  return c.score_ms != null ? `${fmtNum(c.score_ms)} ms` : '—';
}

function barWidth(c: CandidateRow) {
  if (c.score_ms == null) return '0%';
  const pct = Math.min(100, Math.max(3, (Number(c.score_ms) / maxScore.value) * 100));
  return `${pct.toFixed(1)}%`;
}

function barClass(c: CandidateRow) {
  if (isChosen(c)) return 'bar-chosen';
  if (c.eligible === false) return 'bar-muted';
  return 'bar-candidate';
}

function excludeReason(c: CandidateRow) {
  if (c.placeholder || c.reason_code === 'not_recorded') return '历史记录未保存该引擎评分。';
  if (c.reason) return c.reason;
  return REASON_LABELS[c.reason_code ?? ''] ?? c.reason_code ?? '不可用';
}

const showScoreHint = computed(() => orderedCandidates.value.some(c => c.score_ms != null));

function shortTag(c: CandidateRow) {
  if (isChosen(c)) return '本次选择';
  if (c.eligible !== false) return '候选';
  return '未入选';
}

function conclusionTag(c: CandidateRow) {
  if (isChosen(c)) return '本次选择';
  if (c.eligible !== false) return '可入选';
  return REASON_LABELS[c.reason_code ?? ''] ?? '未入选';
}

function microFact(c: CandidateRow) {
  if (c.eligible === false) return '';
  const parts = [`代价 ${fmtNum(c.cost_ms)}`];
  if (Number(c.pressure_ms) > 0) parts.push(`压力 +${fmtNum(c.pressure_ms)}`);
  return parts.join(' · ');
}

function coldFact(c: CandidateRow) {
  if (c.eligible === false) return '';
  if (Number(c.cold_start_ms) > 0) return `冷连接 · 冷启动 +${fmtNum(c.cold_start_ms)} ms`;
  if (c.connection_state === 'warm') return '热连接 · 无冷启动';
  return '';
}

function hasBreakdown(c: CandidateRow) {
  return !c.placeholder && (c.score_ms != null || Boolean(c.reason_code));
}

function cellCost(c: CandidateRow) {
  return c.cost_ms != null ? `${fmtNum(c.cost_ms)} ms` : '—';
}

function cellCold(c: CandidateRow) {
  if (c.cold_start_ms != null && Number(c.cold_start_ms) > 0) return `+${fmtNum(c.cold_start_ms)} ms`;
  if (c.connection_state === 'warm') return '0 ms（热态）';
  return '—';
}

function cellPressure(c: CandidateRow) {
  return c.pressure_ms != null ? `${fmtNum(c.pressure_ms)} ms` : '—';
}

function cellSource(c: CandidateRow) {
  if (c.cost_source === 'telemetry') return '实测校准';
  if (c.cost_source === 'prior') return '静态先验';
  return '—';
}

function cellConn(c: CandidateRow) {
  const state = c.connection_state === 'warm' ? '热连接' : c.connection_state === 'cold' ? '冷连接' : '';
  const path = c.access_path_id || '';
  if (state && path) return `${state} · ${path}`;
  return state || path || (c.table || '—');
}
</script>

<template>
  <div class="route-score-box" data-testid="route-score-cards">
    <div class="route-meta-line">
      <span class="route-mode">{{ modeLabel }}<template v-if="showScoreHint"> · 分数越低越优</template></span>
      <span v-if="route.cached" class="route-cached">复用本轮决策</span>
      <span v-if="route.remaining_budget_ms != null" class="route-budget">
        剩余预算 {{ (Number(route.remaining_budget_ms) / 1000).toFixed(1) }} s
      </span>
    </div>

    <div class="candidate-grid">
      <div
        v-for="c in orderedCandidates"
        :key="c.engine"
        class="candidate-card"
        :class="{ chosen: isChosen(c), ineligible: c.eligible === false, placeholder: c.placeholder }"
        :data-engine="c.engine"
        :data-score="c.score_ms ?? ''"
        :data-eligible="c.eligible !== false"
      >
        <div class="cand-head">
          <b class="cand-name">{{ engineNames[c.engine] ?? c.engine }}</b>
          <span class="cand-tag" :class="{ 'tag-chosen': isChosen(c) }">{{ shortTag(c) }}</span>
        </div>

        <div class="cand-score-block">
          <strong class="cand-score-value">{{ scoreText(c) }}</strong>
          <span class="cand-score-caption">{{ c.score_ms == null ? '未参与评分' : c.eligible === false ? '参考评分' : '综合评分' }}</span>
        </div>

        <div class="score-track" aria-hidden="true">
          <div class="score-bar" :class="barClass(c)" :style="{ width: barWidth(c) }" />
        </div>

        <p v-if="microFact(c)" class="cand-micro">{{ microFact(c) }}</p>
        <p v-if="coldFact(c)" class="cand-cold" :class="{ 'cold-warn': Number(c.cold_start_ms) > 0 }">{{ coldFact(c) }}</p>
        <p
          v-if="c.eligible === false"
          class="cand-exclude"
          :title="excludeReason(c)"
          :data-testid="`exclude-${c.engine}`"
        >
          {{ excludeReason(c) }}
        </p>
        <p v-else-if="c.budget_fit === false" class="cand-cold cold-warn">超出当前剩余预算</p>
      </div>
    </div>

    <p v-if="route.reason" class="route-reason">{{ route.reason }}</p>

    <details v-if="orderedCandidates.some(hasBreakdown)" class="clean-fold route-breakdown-fold">
      <summary class="clean-summary">
        <span>三引擎评分构成对比</span>
        <svg class="fold-chevron" width="12" height="12" viewBox="0 0 12 12" fill="none" aria-hidden="true">
          <path d="M3 4.5L6 7.5L9 4.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" />
        </svg>
      </summary>
      <div class="table-wrap">
        <table class="route-compare-table">
          <thead>
            <tr>
              <th>评分项</th>
              <th v-for="c in orderedCandidates" :key="c.engine" :class="{ 'col-chosen': isChosen(c) }">
                {{ engineNames[c.engine] ?? c.engine }}
              </th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td>综合评分</td>
              <td v-for="c in orderedCandidates" :key="'s-' + c.engine" :class="{ 'col-chosen': isChosen(c), strong: isChosen(c) }">
                {{ scoreText(c) }}
              </td>
            </tr>
            <tr>
              <td>基础代价</td>
              <td v-for="c in orderedCandidates" :key="'b-' + c.engine">{{ cellCost(c) }}</td>
            </tr>
            <tr>
              <td>冷启动开销</td>
              <td v-for="c in orderedCandidates" :key="'c-' + c.engine">{{ cellCold(c) }}</td>
            </tr>
            <tr>
              <td>并发压力</td>
              <td v-for="c in orderedCandidates" :key="'p-' + c.engine">{{ cellPressure(c) }}</td>
            </tr>
            <tr>
              <td>代价来源</td>
              <td v-for="c in orderedCandidates" :key="'src-' + c.engine">{{ cellSource(c) }}</td>
            </tr>
            <tr>
              <td>连接与路径</td>
              <td v-for="c in orderedCandidates" :key="'path-' + c.engine" class="cell-wrap">{{ cellConn(c) }}</td>
            </tr>
            <tr>
              <td>候选结论</td>
              <td v-for="c in orderedCandidates" :key="'r-' + c.engine" class="cell-wrap" :title="c.eligible === false ? excludeReason(c) : ''">
                {{ conclusionTag(c) }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-for="c in orderedCandidates.filter(x => x.observed_ms != null)" :key="'ewma-' + c.engine" class="ewma-note">
        {{ engineNames[c.engine] ?? c.engine }} 同类负载实测 EWMA {{ fmtNum(c.observed_ms) }} ms（{{ c.observed_samples ?? 0 }} 个样本）
      </p>
    </details>
  </div>
</template>

<style scoped>
.route-score-box {
  display: grid;
  gap: 9px;
  min-width: 0;
}

.route-meta-line {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 11px;
  color: var(--ink-muted, #617575);
}

.route-mode {
  font-weight: 600;
  color: var(--ink-sub, #3d5250);
  letter-spacing: 0.02em;
}

.route-cached {
  padding: 1px 6px;
  border-radius: 4px;
  background: rgba(25, 47, 50, 0.06);
  font-size: 10.5px;
}

.route-budget {
  margin-left: auto;
  font-variant-numeric: tabular-nums;
}

.candidate-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
}

.candidate-card {
  border: 1px solid rgba(25, 47, 50, 0.1);
  border-radius: 11px;
  padding: 10px 11px;
  background: #ffffff;
  display: grid;
  gap: 6px;
  align-content: start;
  min-width: 0;
}

.candidate-card.chosen {
  border-color: rgba(8, 124, 120, 0.5);
  background: rgba(244, 251, 249, 0.95);
  box-shadow: 0 1px 3px rgba(8, 124, 120, 0.06);
}

.candidate-card.ineligible {
  background: rgba(249, 250, 249, 0.85);
}

.candidate-card.placeholder {
  opacity: 0.6;
  border-style: dashed;
}

.cand-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 4px;
}

.cand-name {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--ink, #192f32);
}

.cand-tag {
  font-size: 10.5px;
  color: var(--ink-muted, #617575);
  white-space: nowrap;
}

.cand-tag.tag-chosen {
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--teal, #087c78);
  color: #fff;
  font-weight: 600;
  font-size: 10px;
}

.cand-score-block {
  display: grid;
  gap: 1px;
}

.cand-score-value {
  font-size: 20px;
  line-height: 1.25;
  font-weight: 700;
  letter-spacing: -0.02em;
  color: var(--ink, #192f32);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.chosen .cand-score-value {
  color: var(--teal, #087c78);
}

.cand-score-caption {
  font-size: 10.5px;
  color: var(--ink-muted, #617575);
}

.score-track {
  height: 4px;
  border-radius: 999px;
  background: rgba(25, 47, 50, 0.07);
  overflow: hidden;
}

.score-bar {
  height: 100%;
  border-radius: 999px;
  transition: width 0.25s ease;
}

.bar-chosen { background: var(--teal, #087c78); }
.bar-candidate { background: #7a97a3; }
.bar-muted { background: #c4cdcf; }

.cand-micro,
.cand-cold {
  margin: 0;
  font-size: 10.5px;
  line-height: 1.4;
  color: var(--ink-sub, #3d5250);
  font-variant-numeric: tabular-nums;
}

.cold-warn {
  color: #9a5a18;
  font-weight: 500;
}

.cand-exclude {
  margin: 0;
  font-size: 11px;
  line-height: 1.45;
  color: #7b654c;
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.route-reason {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--ink-sub, #3d5250);
}

.clean-fold {
  border-top: 1px dashed rgba(25, 47, 50, 0.1);
  padding-top: 6px;
}

.clean-summary {
  list-style: none;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  cursor: pointer;
  user-select: none;
  font-size: 11.5px;
  color: var(--ink-muted, #617575);
}

.clean-summary::-webkit-details-marker {
  display: none;
}

.clean-summary:hover {
  color: var(--teal, #087c78);
}

.fold-chevron {
  transition: transform 0.15s ease;
}

.clean-fold[open] > .clean-summary .fold-chevron {
  transform: rotate(180deg);
}

.table-wrap {
  margin-top: 7px;
  overflow-x: auto;
  border: 1px solid rgba(25, 47, 50, 0.08);
  border-radius: 9px;
  background: #ffffff;
}

.route-compare-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 11px;
  color: var(--ink-sub, #3d5250);
  font-variant-numeric: tabular-nums;
}

.route-compare-table th,
.route-compare-table td {
  padding: 6px 9px;
  text-align: left;
  border-bottom: 1px solid rgba(25, 47, 50, 0.06);
  vertical-align: top;
}

.route-compare-table tr:last-child td {
  border-bottom: none;
}

.route-compare-table th {
  background: rgba(248, 250, 249, 0.9);
  font-weight: 600;
  color: var(--ink, #192f32);
  white-space: nowrap;
}

.route-compare-table td:first-child {
  color: var(--ink-muted, #617575);
  white-space: nowrap;
}

.route-compare-table .col-chosen {
  color: var(--teal, #087c78);
  background: rgba(8, 124, 120, 0.03);
}

.route-compare-table td.strong {
  font-weight: 700;
}

.route-compare-table td.cell-wrap {
  max-width: 150px;
  overflow-wrap: anywhere;
}

.ewma-note {
  margin: 5px 0 0;
  font-size: 10.5px;
  color: var(--ink-muted, #617575);
}

@media (max-width: 640px) {
  .candidate-grid { gap: 6px; }
  .candidate-card { padding: 8px 8px; border-radius: 10px; gap: 5px; }
  .cand-name { font-size: 12px; }
  .cand-tag { font-size: 10px; }
  .cand-tag.tag-chosen { padding: 1px 5px; font-size: 9.5px; }
  .cand-score-value { font-size: 17px; letter-spacing: -0.03em; }
  .cand-score-caption { font-size: 10px; }
  .cand-micro, .cand-cold { font-size: 10px; }
  .cand-exclude { font-size: 10.5px; -webkit-line-clamp: 4; }
  .route-compare-table th, .route-compare-table td { padding: 5px 6px; font-size: 10.5px; }
  .route-compare-table td.cell-wrap { max-width: 96px; }
}

@media (max-width: 370px) {
  .candidate-grid { grid-template-columns: 1fr; }
}
</style>
