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
  capability_bound: '固定通道',
  capability_fixed: '固定通道',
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

const chosenName = computed(() => engineNames[props.route.chosen ?? ''] ?? props.route.chosen ?? '');
const modeLabel = computed(() => {
  if (props.route.mode === 'explicit') return '显式指定';
  if (props.route.mode === 'preferred') return '偏好来源';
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
  return `${Math.min(100, Math.max(4, (Number(c.score_ms) / maxScore.value) * 100)).toFixed(1)}%`;
}

function barClass(c: CandidateRow) {
  if (isChosen(c)) return 'bar-chosen';
  if (c.eligible === false) return 'bar-muted';
  return 'bar-candidate';
}

function tagText(c: CandidateRow) {
  if (isChosen(c)) return '本次选择';
  return c.eligible === false ? '未入选' : '候选';
}

function shortReasonTag(c: CandidateRow) {
  if (c.placeholder) return '无记录';
  return REASON_LABELS[c.reason_code ?? ''] ?? '不可用';
}

function excludeReason(c: CandidateRow) {
  if (c.placeholder || c.reason_code === 'not_recorded') return '历史记录未包含该引擎的评分快照。';
  if (c.reason) return c.reason;
  return REASON_LABELS[c.reason_code ?? ''] ?? c.reason_code ?? '不可用';
}

function microNote(c: CandidateRow) {
  if (c.eligible === false) return '';
  if (c.cold_start_ms != null && Number(c.cold_start_ms) > 0) return `冷连接 · 冷启动 +${fmtNum(c.cold_start_ms)} ms`;
  if (c.connection_state === 'warm' && c.cold_start_ms != null) return '热连接';
  return '';
}

const hasMicroNotes = computed(() => orderedCandidates.value.some(c => microNote(c)));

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
  if (c.cost_source === 'prior') return '先验';
  return '—';
}

function cellConn(c: CandidateRow) {
  const state = c.connection_state === 'warm' ? '热连接' : c.connection_state === 'cold' ? '冷连接' : '';
  const path = c.access_path_id || '';
  if (state && path) return `${state} · ${path}`;
  return state || path || c.table || '—';
}

const hasExcluded = computed(() => orderedCandidates.value.some(c => c.eligible === false));
</script>

<template>
  <div class="route-compact-card" data-testid="route-score-cards">
    <div class="rc-head">
      <span class="rc-glyph" aria-hidden="true">◎</span>
      <span class="rc-label">选源评分</span>
      <span class="rc-head-meta">{{ modeLabel }}<template v-if="chosenName"> · 选 {{ chosenName }}</template></span>
    </div>

    <div class="rc-cols">
      <div
        v-for="c in orderedCandidates"
        :key="c.engine"
        class="rc-col"
        :class="{ chosen: isChosen(c), ineligible: c.eligible === false }"
        :data-engine="c.engine"
        :data-score="c.score_ms ?? ''"
        :title="c.eligible === false ? excludeReason(c) : `${engineNames[c.engine]} 评分 ${scoreText(c)}`"
      >
        <div class="rc-top">
          <b class="rc-name">{{ engineNames[c.engine] ?? c.engine }}</b>
          <span class="rc-tag" :class="{ on: isChosen(c) }">{{ tagText(c) }}</span>
        </div>
        <div class="rc-num-row">
          <strong class="rc-score" :class="{ empty: c.score_ms == null }">{{ scoreText(c) }}</strong>
          <span v-if="c.score_ms == null && c.eligible === false" class="rc-short-reason">{{ shortReasonTag(c) }}</span>
        </div>
        <div class="rc-track" aria-hidden="true">
          <div class="score-bar" :class="barClass(c)" :style="{ width: barWidth(c) }" />
        </div>
        <p v-if="hasMicroNotes && microNote(c)" class="rc-micro" :class="{ warn: Number(c.cold_start_ms) > 0 }">{{ microNote(c) }}</p>
      </div>
    </div>

    <div class="rc-foot">
      <span v-if="route.reason" class="rc-reason" :title="route.reason">{{ route.reason }}</span>
      <details class="clean-fold rc-more">
        <summary class="clean-summary">
          <span>明细</span>
          <svg class="fold-chevron" width="11" height="11" viewBox="0 0 12 12" fill="none" aria-hidden="true">
            <path d="M3 4.5L6 7.5L9 4.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" />
          </svg>
        </summary>
        <div class="rc-more-body">
          <ul v-if="hasExcluded" class="rc-reasons">
            <li v-for="c in orderedCandidates.filter(x => x.eligible === false)" :key="'ex-' + c.engine" :data-testid="`exclude-${c.engine}`">
              <b>{{ engineNames[c.engine] ?? c.engine }}</b>：{{ excludeReason(c) }}
            </li>
          </ul>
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
                  <td v-for="c in orderedCandidates" :key="'s-' + c.engine" :class="{ 'col-chosen': isChosen(c) }">{{ scoreText(c) }}</td>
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
              </tbody>
            </table>
          </div>
        </div>
      </details>
    </div>
  </div>
</template>

<style scoped>
/* Same card frame rhythm as .flow-card: single card, no nested white cards */
.route-compact-card {
  border-radius: 11px;
  border: 1px solid #f1e2bf;
  background: #fdf7ec;
  padding: 9px 12px;
  min-width: 0;
  display: grid;
  gap: 7px;
}

.rc-head {
  display: flex;
  align-items: center;
  gap: 5px;
  margin-bottom: 1px;
}

.rc-glyph { color: #94611a; font-size: 11px; line-height: 1; }
.rc-label { font-size: 11px; font-weight: 650; color: #94611a; letter-spacing: 0.01em; }
.rc-head-meta { margin-left: auto; font-size: 10.5px; color: #94611a; opacity: 0.85; }

.rc-cols {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
  align-items: start;
}

.rc-col {
  min-width: 0;
  padding: 6px 8px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.72);
  border: 1px solid rgba(148, 97, 26, 0.1);
  display: grid;
  gap: 4px;
}

.rc-col.chosen {
  background: #ffffff;
  border-color: rgba(8, 124, 120, 0.38);
}

.rc-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 4px;
}

.rc-name { font-size: 11.5px; font-weight: 600; color: var(--ink, #192f32); }
.rc-col.ineligible .rc-name { color: var(--ink-muted, #617575); }

.rc-tag { font-size: 10px; color: var(--ink-muted, #617575); white-space: nowrap; }
.rc-tag.on { color: var(--teal, #087c78); font-weight: 700; }

.rc-num-row {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 2px 6px;
}

.rc-score {
  font-size: 15px;
  font-weight: 700;
  color: var(--ink, #192f32);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.rc-col.chosen .rc-score { color: var(--teal, #087c78); }
.rc-score.empty { color: rgba(97, 117, 117, 0.55); font-weight: 600; }

.rc-short-reason { font-size: 10px; color: #8b6d44; }

.rc-track {
  height: 3px;
  border-radius: 999px;
  background: rgba(25, 47, 50, 0.07);
  overflow: hidden;
}

.score-bar { height: 100%; border-radius: 999px; transition: width 0.25s ease; }
.bar-chosen { background: var(--teal, #087c78); }
.bar-candidate { background: #8aa3ae; }
.bar-muted { background: #cbd3d5; }

.rc-micro { margin: 0; font-size: 10px; color: var(--ink-sub, #3d5250); line-height: 1.35; }
.rc-micro.warn { color: #9a5a18; }

.rc-foot {
  display: grid;
  gap: 2px;
  padding-top: 1px;
  min-width: 0;
}

.rc-reason {
  display: block;
  font-size: 11px;
  color: #5d4b2d;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}

.rc-more { min-width: 0; margin-top: 0; }
.clean-summary { list-style: none; display: inline-flex; align-items: center; gap: 3px; cursor: pointer; user-select: none; font-size: 10.5px; color: #94611a; opacity: 0.88; }
.clean-summary::-webkit-details-marker { display: none; }
.clean-summary:hover { opacity: 1; }
.fold-chevron { transition: transform 0.15s ease; }
.clean-fold[open] > .clean-summary .fold-chevron { transform: rotate(180deg); }

.rc-more-body { margin-top: 7px; display: grid; gap: 7px; }

.rc-reasons { list-style: none; margin: 0; padding: 0; display: grid; gap: 3px; font-size: 11px; line-height: 1.45; color: #5d4b2d; }

.table-wrap { overflow-x: auto; border: 1px solid rgba(25, 47, 50, 0.08); border-radius: 8px; background: #ffffff; }
.route-compare-table { width: 100%; border-collapse: collapse; font-size: 10.5px; color: var(--ink-sub, #3d5250); font-variant-numeric: tabular-nums; }
.route-compare-table th, .route-compare-table td { padding: 5px 7px; text-align: left; border-bottom: 1px solid rgba(25, 47, 50, 0.06); vertical-align: top; }
.route-compare-table tr:last-child td { border-bottom: none; }
.route-compare-table th { background: rgba(248, 250, 249, 0.95); font-weight: 600; color: var(--ink, #192f32); white-space: nowrap; }
.route-compare-table td:first-child { color: var(--ink-muted, #617575); white-space: nowrap; }
.route-compare-table .col-chosen { color: var(--teal, #087c78); background: rgba(8, 124, 120, 0.03); font-weight: 600; }
.route-compare-table td.cell-wrap { max-width: 105px; overflow-wrap: anywhere; }

@media (max-width: 370px) {
  .rc-cols { grid-template-columns: 1fr; }
  .rc-foot { flex-direction: column; align-items: flex-start; }
}
</style>
