<script setup lang="ts">
import { computed } from 'vue';
import type { FlowCardItem } from './flowCardTypes';
import RouteScoreCards from './RouteScoreCards.vue';
import { queryMethodInfo } from '../evidence';

const props = defineProps<{ card: FlowCardItem }>();

function planMethod(data: any) {
  const generation = data?.meta?.generation;
  return generation ? queryMethodInfo(generation) : null;
}
function planMethodLabel(data: any) {
  return planMethod(data)?.short || '';
}
function planMethodTone(data: any) {
  return planMethod(data)?.tone || 'neutral';
}
function planMethodDescription(data: any) {
  return planMethod(data)?.description || '';
}

function fmtDur(ms: number) {
  const n = Number(ms);
  if (!Number.isFinite(n)) return '';
  return n < 1000 ? `${Math.round(n)} ms` : `${(n / 1000).toFixed(2)} s`;
}

const thoughtData = computed(() => (props.card.type === 'thought' ? props.card.data : null));

function thoughtTone(p = thoughtData.value!) {
  if (p?.thought_source === 'rule') return 'tone-rule';
  if (p?.thought_source === 'reasoning') return 'tone-reasoning';
  return 'tone-thought';
}

function thoughtLabel(p = thoughtData.value!) {
  if (p?.thought_source === 'rule') return '规则解析';
  if (p?.thought_source === 'reasoning') return '模型推理';
  return 'AI 思考';
}

function thoughtContext(p = thoughtData.value!) {
  const clean = String(p?.title || '')
    .replace(/^AI 思考\s*·?\s*/, '')
    .replace(/^模型推理\s*·?\s*/, '')
    .trim();
  return clean && clean !== thoughtLabel(p) ? clean : '';
}

function thoughtBody(p = thoughtData.value!) {
  return (p?.thought || p?.detail || '').trim();
}

function decisionParts(detail: string) {
  let label = '决策说明';
  let rest = detail;
  if (detail.startsWith('决定调用')) {
    label = '决定调用';
    rest = detail.replace(/^决定调用\s*/, '');
  } else if (detail.startsWith('证据已足够')) {
    label = '核验结论';
  }
  const m = rest.match(/^([^（]+)(?:（([\s\S]*)）)?$/);
  return { label, primary: (m?.[1] || rest).trim(), sub: (m?.[2] || '').trim() };
}

function parseCall(text: string) {
  const m = text.match(/^([a-zA-Z_]+)（([\s\S]*)）$/);
  if (!m) return { tool: '', label: text, args: '' };
  const labels: Record<string, string> = {
    query_standard_metric: '标准指标统计',
    submit_read_query: '自定义只读查询',
  };
  return { tool: m[1], label: labels[m[1]] || m[1], args: m[2] };
}

function subtasksFor(p: any) {
  const list = p?.meta?.subtasks;
  return Array.isArray(list) ? list : [];
}

function sharedScope(p: any) {
  const list = subtasksFor(p);
  const scopes = list.map((s: any) => s?.scope).filter(Boolean);
  if (scopes.length && scopes.every((s: string) => s === scopes[0])) return scopes[0];
  return '';
}

function observeBodyTitle(p: any) {
  if (p.meta?.cached) return `复用读取 ${p.meta.read_id || ''}（${p.meta.engine_label || ''}）`.replace(/（）$/, '');
  return p.title.replace(/^物理读取\s*/, '');
}

function obsSubText(card: Extract<FlowCardItem, { type: 'observe' }>) {
  const p = card.data;
  if (p.meta?.cached) {
    if (card.reusedFrom) return `复用子任务 ${card.reusedFrom} 的汇总窗口结果（同一 SQL），未重复访问数据源`;
    return `命中本轮 ${p.meta.read_id || ''} 的相同查询结果，未重复访问数据源`;
  }
  const parts: string[] = [];
  if (p.meta?.source) parts.push(String(p.meta.source));
  if (p.meta?.read_ms != null) parts.push(`热读取 ${Math.round(Number(p.meta.read_ms)).toLocaleString('en-US')} ms`);
  if (p.meta?.connect_ms != null) parts.push(`建连 ${Math.round(Number(p.meta.connect_ms)).toLocaleString('en-US')} ms`);
  if (p.meta?.error) parts.push(String(p.meta.error));
  if (parts.length) return parts.join(' · ');
  return p.detail || '';
}

function sqlTables(p: any) {
  const tables = p.meta?.tables;
  return Array.isArray(tables) && tables.length ? `（${tables.join('、')}）` : '';
}
</script>

<template>
  <!-- AI 思考（蓝紫 / 规则暖米 / 推理淡紫） -->
  <div
    v-if="card.type === 'thought'"
    class="flow-card thought-block"
    :class="thoughtTone(card.data)"
    data-testid="thought-bubble"
    :data-thought-source="card.data.thought_source || 'model'"
  >
    <div class="flow-card-head thought-head">
      <span class="flow-glyph" aria-hidden="true">✦</span>
      <span class="flow-label">{{ thoughtLabel(card.data) }}</span>
      <span v-if="thoughtContext(card.data)" class="flow-context">{{ thoughtContext(card.data) }}</span>
    </div>
    <details v-if="card.data.thought_source === 'reasoning' && thoughtBody(card.data).length > 420" class="clean-fold">
      <summary class="clean-summary">展开完整推理（{{ thoughtBody(card.data).length }} 字）</summary>
      <p class="thought-text">{{ thoughtBody(card.data) }}</p>
    </details>
    <p v-else class="thought-text">{{ thoughtBody(card.data) }}</p>
  </div>

  <!-- 决定调用 / 决策结论（品牌青绿） -->
  <div v-else-if="card.type === 'decision'" class="flow-card tone-decision" data-testid="decision-flow">
    <div class="flow-card-head">
      <span class="flow-glyph" aria-hidden="true">➜</span>
      <span class="flow-label">{{ decisionParts(card.detail).label }}</span>
    </div>
    <p class="card-primary">{{ decisionParts(card.detail).primary }}</p>
    <p v-if="decisionParts(card.detail).sub" class="card-sub">{{ decisionParts(card.detail).sub }}</p>
  </div>

  <!-- 数据查询计划（浅天蓝） -->
  <div v-else-if="card.type === 'plan'" class="flow-card tone-plan" data-testid="plan-flow">
    <div class="flow-card-head">
      <span class="flow-glyph" aria-hidden="true">☷</span>
      <span class="flow-label">数据查询计划</span>
      <span
        v-if="planMethodLabel(card.data)"
        class="plan-method-chip"
        :class="`tone-${planMethodTone(card.data)}`"
        :title="planMethodDescription(card.data)"
        data-testid="plan-generation-badge"
      >{{ planMethodLabel(card.data) }}</span>
      <span class="flow-meta">{{ subtasksFor(card.data).length > 1 ? `拆分 ${subtasksFor(card.data).length} 个子任务` : `${card.data.meta?.expanded_count ?? 1} 项任务` }}</span>
    </div>

    <!-- Split subtasks list: make task splitting explicit -->
    <template v-if="subtasksFor(card.data).length > 1">
      <ul class="subtask-plan-list" data-testid="subtask-plan-list">
        <li v-for="st in subtasksFor(card.data)" :key="st.index" class="subtask-plan-item">
          <span class="stp-index">{{ st.index }}</span>
          <span class="stp-label">{{ st.label }}</span>
          <span v-if="st.kind" class="stp-kind">{{ st.kind }}</span>
        </li>
      </ul>
      <p v-if="sharedScope(card.data)" class="card-sub plan-shared-scope">共同范围：{{ sharedScope(card.data) }}</p>
    </template>

    <ul v-else-if="card.data.meta?.plans?.length" class="plan-calls">
      <li v-for="(p, idx) in card.data.meta.plans" :key="idx">
        <template v-if="parseCall(p).tool">
          <span class="plan-tool-name">{{ parseCall(p).label }}</span>
          <span class="plan-tool-code">{{ parseCall(p).tool }}</span>
          <span v-if="parseCall(p).args" class="plan-tool-args">（{{ parseCall(p).args }}）</span>
        </template>
        <template v-else>{{ p }}</template>
      </li>
    </ul>
    <p v-else class="card-sub">{{ card.data.detail }}</p>
  </div>

  <!-- 选源评分（紧凑卡，直接由 RouteScoreCards 渲染同规格卡片框） -->
  <div v-else-if="card.type === 'route'" class="route-slot" data-testid="flow-route">
    <RouteScoreCards v-for="(r, idx) in card.data.routes || []" :key="idx" :route="r" />
  </div>

  <!-- SQL 与安全护栏（浅青蓝） -->
  <div v-else-if="card.type === 'sql'" class="flow-card tone-sql" :class="{ 'card-failed': card.data.status === 'failed' }" data-testid="sql-flow">
    <div class="flow-card-head">
      <span class="flow-glyph" aria-hidden="true">⌘</span>
      <span class="flow-label">{{ card.data.meta?.is_repair ? 'SQL 修复' : 'SQL 护栏' }}</span>
      <span v-if="card.data.duration_ms != null" class="flow-meta">{{ fmtDur(card.data.duration_ms) }}</span>
    </div>
    <p class="card-primary sql-title">{{ card.data.title }}</p>
    <p v-if="card.data.detail && card.data.detail !== card.data.title" class="card-sub">{{ card.data.detail }}</p>
    <details v-if="card.data.meta?.sql" class="clean-fold sql-inline-fold">
      <summary class="clean-summary">
        <span>查看 SQL<template v-if="sqlTables(card.data)">{{ sqlTables(card.data) }}</template></span>
        <svg class="fold-chevron" width="11" height="11" viewBox="0 0 12 12" fill="none" aria-hidden="true">
          <path d="M3 4.5L6 7.5L9 4.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" />
        </svg>
      </summary>
      <pre class="sql-pre">{{ card.data.meta.sql }}</pre>
    </details>
  </div>

  <!-- 物理读取 / 缓存复用（柔绿，缓存用灰绿） -->
  <div
    v-else-if="card.type === 'observe'"
    class="flow-card tone-observe"
    :class="{ 'tone-cache': card.data.meta?.cached, 'card-failed': card.data.status === 'failed' }"
    data-testid="observe-flow"
  >
    <div class="flow-card-head">
      <span class="flow-glyph" aria-hidden="true">{{ card.data.meta?.cached ? '↺' : '✓' }}</span>
      <span class="flow-label">{{ card.data.meta?.cached ? '缓存复用' : '物理读取' }}</span>
      <span v-if="card.data.duration_ms != null" class="flow-meta">{{ fmtDur(card.data.duration_ms) }}</span>
    </div>
    <p class="card-primary obs-line">{{ observeBodyTitle(card.data) }}</p>
    <p class="card-sub">{{ obsSubText(card) }}</p>
    <details v-if="card.data.meta?.sql" class="clean-fold sql-inline-fold">
      <summary class="clean-summary">
        <span>查看 SQL</span>
        <svg class="fold-chevron" width="11" height="11" viewBox="0 0 12 12" fill="none" aria-hidden="true">
          <path d="M3 4.5L6 7.5L9 4.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" />
        </svg>
      </summary>
      <pre class="sql-pre">{{ card.data.meta.sql }}</pre>
    </details>
  </div>

  <!-- 执行返回（无物理读取时的结果汇总） -->
  <div v-else-if="card.type === 'result'" class="flow-card tone-result" data-testid="result-flow">
    <div class="flow-card-head">
      <span class="flow-glyph" aria-hidden="true">✓</span>
      <span class="flow-label">执行返回</span>
    </div>
    <p class="card-primary">{{ card.text }}</p>
  </div>

  <!-- 轻量说明（中性灰） -->
  <div v-else class="flow-card tone-note" :class="{ 'card-failed': card.failed }">
    <div class="note-text">{{ card.text }}</div>
  </div>
</template>

<style scoped>
.flow-card {
  --fc-bg: #f4f6f6;
  --fc-border: #e3e9e9;
  --fc-label: #5f7374;
  border-radius: 11px;
  border: 1px solid var(--fc-border);
  background: var(--fc-bg);
  padding: 9px 12px;
  min-width: 0;
}

.flow-card-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
  margin-bottom: 5px;
}

.flow-glyph { color: var(--fc-label); font-size: 11px; line-height: 1; flex-shrink: 0; }
.flow-label { font-size: 11px; font-weight: 650; color: var(--fc-label); letter-spacing: 0.01em; }
.flow-context { font-size: 11px; color: var(--fc-label); opacity: 0.78; }
.flow-context:before { content: '·'; margin-right: 5px; opacity: 0.6; }
.flow-meta { margin-left: auto; font-size: 10.5px; color: var(--fc-label); opacity: 0.8; font-variant-numeric: tabular-nums; }
.plan-method-chip {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 10.5px;
  font-weight: 600;
  line-height: 1.45;
  white-space: nowrap;
}
.plan-method-chip.tone-teal { color: #076c68; background: rgba(8, 124, 120, 0.12); }
.plan-method-chip.tone-amber { color: var(--amber, #b26a1e); background: rgba(178, 106, 30, 0.14); }
.plan-method-chip.tone-blue { color: #2f5f93; background: rgba(47, 95, 147, 0.12); }
.plan-method-chip.tone-neutral { color: var(--ink-sub, #3d5250); background: rgba(25, 47, 50, 0.08); }

.card-primary { margin: 0; font-size: 12.5px; font-weight: 600; line-height: 1.5; color: var(--ink, #192f32); overflow-wrap: anywhere; }
.card-sub { margin: 3px 0 0; font-size: 11.5px; line-height: 1.5; color: var(--ink-sub, #3d5250); overflow-wrap: anywhere; }
.thought-text { margin: 0; font-size: 12.5px; line-height: 1.6; color: var(--ink, #192f32); white-space: pre-wrap; overflow-wrap: anywhere; }

.tone-thought { --fc-bg: #f0f3fd; --fc-border: #dce4fb; --fc-label: #4558b0; }
.tone-reasoning { --fc-bg: #f6f0fd; --fc-border: #e8d8f8; --fc-label: #7540ab; }
.tone-rule { --fc-bg: #fbf6ea; --fc-border: #efe1bf; --fc-label: #8a6926; }
.tone-decision { --fc-bg: #e9f8f3; --fc-border: #c8eae0; --fc-label: #07756e; }
.tone-plan { --fc-bg: #edf5fe; --fc-border: #d2e6fb; --fc-label: #2b60a8; }
.tone-sql { --fc-bg: #eef8fa; --fc-border: #cfebf0; --fc-label: #197283; }
.tone-observe { --fc-bg: #eef8f1; --fc-border: #d1ecd9; --fc-label: #1f7a4b; }
.tone-cache { --fc-bg: #f3f6f4; --fc-border: #e1e8e4; --fc-label: #5b7370; }
.tone-cache .card-primary { font-weight: 500; color: var(--ink-sub, #3d5250); font-size: 12px; }
.tone-result { --fc-bg: #eff9f3; --fc-border: #d4eddd; --fc-label: #1d7a4b; }
.tone-note { --fc-bg: #f5f7f7; --fc-border: #e6ecec; --fc-label: #667a7b; padding: 7px 10px; }
.card-failed { --fc-bg: #fdf2ec; --fc-border: #f2d6c5; --fc-label: #a2571e; }

/* Subtasks inside blue plan card */
.subtask-plan-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 5px;
}

.subtask-plan-item {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  color: var(--ink, #192f32);
  line-height: 1.4;
}

.stp-index {
  flex-shrink: 0;
  width: 19px;
  height: 19px;
  border-radius: 6px;
  background: rgba(43, 96, 168, 0.13);
  color: #2b60a8;
  font-size: 10.5px;
  font-weight: 700;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-variant-numeric: tabular-nums;
}

.stp-label {
  font-weight: 600;
  font-size: 12px;
}

.stp-kind {
  margin-left: auto;
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, monospace);
  font-size: 10px;
  color: #557aa6;
}

.plan-shared-scope {
  margin-top: 6px;
  padding-top: 5px;
  border-top: 1px dashed rgba(43, 96, 168, 0.18);
  font-size: 11px;
}

.plan-calls { list-style: none; margin: 0; padding: 0; display: grid; gap: 4px; }
.plan-calls li { line-height: 1.5; overflow-wrap: anywhere; }
.plan-tool-name { font-size: 12.5px; font-weight: 600; color: var(--ink, #192f32); margin-right: 7px; }
.plan-tool-code { font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, monospace); font-size: 10.5px; color: #4f739c; background: rgba(255, 255, 255, 0.7); padding: 1px 5px; border-radius: 4px; margin-right: 4px; }
.plan-tool-args { font-size: 11.5px; color: var(--ink-sub, #3d5250); }
.sql-title { font-weight: 600; }
.note-text { font-size: 11.5px; line-height: 1.5; color: var(--ink-sub, #3d5250); }

.route-slot { display: grid; gap: 8px; min-width: 0; }

.clean-fold { margin-top: 4px; }
.sql-inline-fold { margin-top: 4px; }
.clean-summary { list-style: none; display: inline-flex; align-items: center; gap: 4px; cursor: pointer; user-select: none; font-size: 11px; color: var(--fc-label, var(--ink-muted, #617575)); line-height: 1.4; opacity: 0.88; }
.clean-summary::-webkit-details-marker { display: none; }
.clean-summary:hover { opacity: 1; text-decoration: underline; text-underline-offset: 3px; }
.fold-chevron { transition: transform 0.15s ease; }
.clean-fold[open] > .clean-summary .fold-chevron { transform: rotate(180deg); }

.sql-pre {
  margin: 6px 0 0;
  padding: 8px 10px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.88);
  border: 1px solid rgba(25, 47, 50, 0.07);
  color: #1f3336;
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
  font-size: 11px;
  line-height: 1.55;
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 240px;
  overflow: auto;
}
</style>
