<script setup lang="ts">
import { computed } from 'vue';
import type { RouteCandidate, RouteDecision } from '@/api/models';
import { engineNames } from '../evidence';

const props = defineProps<{ route: RouteDecision }>();

const REASON_LABELS: Record<string, string> = {
  eligible: '可入选',
  not_allowed: '来源约束不允许',
  shape_unsupported: '无 HBase 访问路径',
  coverage_uncovered: '数据未覆盖',
  coverage_unverified: '覆盖证明未通过',
  over_budget: '预计超出剩余预算',
  source_unavailable: '数据源当前不可用',
  capability_bound: '工具固定业务通道',
  capability_fixed: '工具已绑定固定通道',
  explicit_source: '显式指定来源',
  preferred_source: '偏好来源',
};

const COMPONENT_LABELS: Record<string, string> = {
  base_ms: '基础启动开销',
  scan_ms: '扫描行代价',
  join_ms: 'JOIN 代价',
  join_factor: 'JOIN 规模系数',
  custom_sql_ms: '自定义 SQL 代价',
  cold_start_ms: '冷连接附加开销',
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
  return '纯代价评分';
});

const chosenName = computed(() => engineNames[props.route.chosen ?? ''] ?? props.route.chosen ?? '未知');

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
  if (c.placeholder || c.reason_code === 'not_recorded') return '历史记录未包含该引擎的评分快照。';
  if (c.reason) return c.reason;
  return REASON_LABELS[c.reason_code ?? ''] ?? c.reason_code ?? '不可用';
}

function connLabel(state?: string | null) {
  if (state === 'warm') return '热连接';
  if (state === 'cold') return '冷连接';
  if (state === 'mock') return '本地样例';
  return state || '';
}

function reasonTag(c: CandidateRow) {
  if (isChosen(c)) return '本次选择';
  if (c.reason_code && c.reason_code !== 'eligible') {
    return REASON_LABELS[c.reason_code] ?? c.reason_code;
  }
  return c.eligible === false ? '未入选' : '候选';
}

function componentEntries(c: CandidateRow) {
  const rows: Array<{ label: string; value: string }> = [];
  if (c.cost_ms != null) rows.push({ label: '基础代价（混合后）', value: `${fmtNum(c.cost_ms)} ms` });
  const comps = c.components ?? {};
  for (const key of ['base_ms', 'scan_ms', 'join_ms', 'custom_sql_ms', 'cold_start_ms']) {
    const value = comps[key];
    if (value != null && Number.isFinite(Number(value)) && (key !== 'custom_sql_ms' || Number(value) > 0)) {
      rows.push({ label: COMPONENT_LABELS[key], value: `${fmtNum(value)} ms` });
    }
  }
  if (c.cold_start_ms != null && Number(c.cold_start_ms) > 0 && comps.cold_start_ms == null) {
    rows.push({ label: COMPONENT_LABELS.cold_start_ms, value: `+${fmtNum(c.cold_start_ms)} ms` });
  }
  if (Number(c.pressure_ms) > 0) {
    rows.push({ label: `并发排队压力（在途 ${c.inflight ?? 0}）`, value: `+${fmtNum(c.pressure_ms)} ms` });
  }
  return rows;
}
</script>

<template>
  <div class="route-score-box" data-testid="route-score-cards">
    <div class="route-summary-line">
      <span class="route-mode-pill">{{ modeLabel }}</span>
      <span class="route-chosen-text">选定 <b>{{ chosenName }}</b></span>
      <span v-if="route.cached" class="route-mini-tag">本轮缓存决策</span>
      <span v-if="route.remaining_budget_ms != null" class="route-remaining">
        剩余预算 {{ (Number(route.remaining_budget_ms) / 1000).toFixed(1) }} s
      </span>
    </div>
    <p v-if="route.reason" class="route-reason">{{ route.reason }}</p>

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
          <span class="cand-tag" :class="{ 'tag-chosen': isChosen(c), 'tag-warn': c.eligible === false && c.reason_code === 'source_unavailable' }">
            {{ reasonTag(c) }}
          </span>
        </div>

        <div class="cand-score-row">
          <strong class="cand-score-value">{{ scoreText(c) }}</strong>
          <span class="cand-score-caption">
            {{ c.score_ms == null ? '无评分' : c.eligible === false ? '参考评分 · 未入选' : '综合评分（越低越优）' }}
          </span>
        </div>

        <div class="score-track" aria-hidden="true">
          <div class="score-bar" :class="barClass(c)" :style="{ width: barWidth(c) }" />
        </div>

        <div v-if="c.score_ms != null || c.connection_state || c.access_path_id || (route.resolved_access_path_id && c.engine === 'hbase')" class="cand-chips">
          <span v-if="c.connection_state" class="cand-chip">{{ connLabel(c.connection_state) }}</span>
          <span v-if="Number(c.cold_start_ms) > 0" class="cand-chip chip-warn">
            冷启动 +{{ fmtNum(c.cold_start_ms) }} ms
          </span>
          <span v-else-if="c.connection_state === 'warm'" class="cand-chip chip-ok">热态无冷启动</span>
          <span v-if="c.score_ms != null" class="cand-chip">
            {{ c.cost_source === 'telemetry' ? '实测校准' : '静态先验' }}
          </span>
          <span v-if="c.budget_fit === false" class="cand-chip chip-warn">超剩余预算</span>
          <span v-if="c.access_path_id || (c.engine === 'hbase' && route.resolved_access_path_id)" class="cand-chip chip-mono">
            {{ c.access_path_id || route.resolved_access_path_id }}
          </span>
        </div>

        <p v-if="c.eligible === false" class="cand-exclude" :data-testid="`exclude-${c.engine}`">
          {{ excludeReason(c) }}
        </p>
        <p v-else class="cand-live-facts">
          基础 {{ fmtNum(c.cost_ms) }} ms + 压力 {{ fmtNum(c.pressure_ms ?? 0) }} ms
          <template v-if="c.observed_ms != null"> · EWMA {{ fmtNum(c.observed_ms) }} ms（{{ c.observed_samples ?? 0 }} 次）</template>
        </p>

        <details v-if="!c.placeholder && (c.score_ms != null || c.components)" class="cand-detail">
          <summary>评分构成明细</summary>
          <ul class="breakdown-list">
            <li v-for="item in componentEntries(c)" :key="item.label">
              <span>{{ item.label }}</span>
              <b>{{ item.value }}</b>
            </li>
          </ul>
          <p class="formula-note">
            综合评分 = 基础代价（含冷启动/实测混合） + 并发压力 = <b>{{ scoreText(c) }}</b>
          </p>
          <p v-if="c.observed_ms != null" class="formula-note">
            同类负载实测 EWMA：{{ fmtNum(c.observed_ms) }} ms（{{ c.observed_samples ?? 0 }} 个样本）· 评分桶 {{ c.telemetry_key }}
          </p>
          <p v-if="c.table" class="formula-note">
            HBase 表 {{ c.table }} · 扫描方式 {{ c.scan_kind || 'point' }}<template v-if="c.lookup"> · {{ c.lookup }}</template>
          </p>
        </details>
      </div>
    </div>
  </div>
</template>

<style scoped>
.route-score-box {
  margin-top: 6px;
  padding: 10px 11px;
  border-radius: 12px;
  background: rgba(248, 251, 249, 0.85);
  border: 1px solid rgba(25, 47, 50, 0.08);
  display: grid;
  gap: 7px;
}

.route-summary-line {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 10px;
  font-size: 12px;
  color: var(--ink-sub, #3d5250);
}

.route-mode-pill {
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(8, 124, 120, 0.1);
  color: var(--teal, #087c78);
  font-weight: 600;
  font-size: 11px;
}

.route-chosen-text b {
  color: var(--ink, #192f32);
}

.route-mini-tag {
  font-size: 11px;
  color: var(--ink-muted, #617575);
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.12));
  border-radius: 999px;
  padding: 1px 7px;
}

.route-remaining {
  margin-left: auto;
  font-size: 11px;
  color: var(--ink-muted, #617575);
  font-variant-numeric: tabular-nums;
}

.route-reason {
  margin: 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--ink, #192f32);
}

.candidate-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(195px, 1fr));
  gap: 8px;
}

.candidate-card {
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.12));
  border-radius: 10px;
  padding: 8px 9px;
  background: var(--card-bg, #fffefa);
  display: grid;
  gap: 5px;
  align-content: start;
}

.candidate-card.chosen {
  border: 1.5px solid var(--teal, #087c78);
  box-shadow: 0 0 0 2px rgba(8, 124, 120, 0.1);
  background: rgba(240, 250, 247, 0.75);
}

.candidate-card.ineligible:not(.placeholder) {
  background: rgba(250, 249, 246, 0.8);
}

.candidate-card.placeholder {
  opacity: 0.65;
  border-style: dashed;
}

.cand-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}

.cand-name {
  font-size: 12.5px;
  color: var(--ink, #192f32);
}

.cand-tag {
  font-size: 10.5px;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(25, 47, 50, 0.06);
  color: var(--ink-muted, #617575);
  white-space: nowrap;
}

.cand-tag.tag-chosen {
  background: var(--teal, #087c78);
  color: #fff;
  font-weight: 600;
}

.cand-tag.tag-warn {
  background: rgba(180, 95, 20, 0.12);
  color: #9a5313;
}

.cand-score-row {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 4px 8px;
}

.cand-score-value {
  font-size: 17px;
  color: var(--ink, #192f32);
  font-variant-numeric: tabular-nums;
}

.chosen .cand-score-value {
  color: var(--teal, #087c78);
}

.cand-score-caption {
  font-size: 10.5px;
  color: var(--ink-muted, #617575);
}

.score-track {
  height: 5px;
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
.bar-candidate { background: #6d8ea0; }
.bar-muted { background: #b7c2c4; }

.cand-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.cand-chip {
  font-size: 10.5px;
  padding: 1px 6px;
  border-radius: 6px;
  background: rgba(25, 47, 50, 0.05);
  color: var(--ink-sub, #3d5250);
}

.chip-warn { background: rgba(180, 95, 20, 0.11); color: #9a5313; }
.chip-ok { background: rgba(8, 124, 120, 0.1); color: var(--teal, #087c78); }
.chip-mono { font-family: var(--font-mono, ui-monospace, monospace); }

.cand-exclude,
.cand-live-facts {
  margin: 0;
  font-size: 11px;
  line-height: 1.45;
  color: var(--ink-muted, #617575);
}

.cand-exclude {
  color: #7a5a35;
}

.cand-detail summary {
  font-size: 11px;
  color: var(--teal, #087c78);
  cursor: pointer;
  user-select: none;
}

.breakdown-list {
  list-style: none;
  margin: 5px 0;
  padding: 0;
  display: grid;
  gap: 3px;
  font-size: 11px;
}

.breakdown-list li {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  color: var(--ink-sub, #3d5250);
}

.formula-note {
  margin: 4px 0 0;
  font-size: 10.5px;
  line-height: 1.45;
  color: var(--ink-muted, #617575);
  overflow-wrap: anywhere;
}
</style>
