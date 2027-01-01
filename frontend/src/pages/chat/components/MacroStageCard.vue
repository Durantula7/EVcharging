<script setup lang="ts">
import { computed } from 'vue';
import type { ChatProgress, RouteDecision } from '@/api/models';
import { engineNames } from '../evidence';
import RouteScoreCards from './RouteScoreCards.vue';

const props = withDefaults(
  defineProps<{
    item: ChatProgress;
    children?: ChatProgress[];
    stages?: string[];
    stepIndex?: number;
  }>(),
  {
    children: () => [],
    stages: undefined,
    stepIndex: undefined,
  },
);

const kind = computed(() => props.item.kind || 'stage');
const meta = computed(() => props.item.meta || {});

const actorMap: Record<string, string> = { main: '主 Agent', data: '数据查询 Agent', tool: '工具', runtime: '系统' };
function actorName(name: ChatProgress['actor']) {
  if (name === 'data' && props.stages && !props.stages.some(s => ['data', 'data_plan', 'sql', 'sql_repair'].includes(s))) return '查询';
  if (name === 'main' && props.stages && !props.stages.includes('main')) return '对话';
  return actorMap[name] ?? name;
}

const isStandaloneThought = computed(() => kind.value === 'thought');
const isStandaloneRoute = computed(() => kind.value === 'route');

const isMain = computed(() => props.item.actor === 'main');
const isData = computed(() => !isMain.value && (kind.value === 'tool' || props.item.actor === 'data'));
const isSystem = computed(() => props.item.actor === 'runtime');

const phaseClass = computed(() => {
  if (isStandaloneThought.value) return 'phase-thought';
  if (isMain.value) {
    const detail = String(props.item.detail || '');
    if (detail.startsWith('证据已足够') || detail.startsWith('判定当前范围') || detail.startsWith('关键条件')) return 'phase-answer';
    return 'phase-main';
  }
  if (isData.value) return 'phase-data';
  return 'phase-system';
});

const macroTitle = computed(() => {
  const t = props.item.title;
  if (t === '核对问题和证据') {
    const detail = String(props.item.detail || '');
    if (detail.startsWith('证据已足够')) return '核验证据与组织回答';
    if (detail.startsWith('决定调用')) return '理解问题与制定规划';
    return '核对问题与证据';
  }
  return t;
});

const actorLabel = computed(() => {
  if (props.item.actor === 'tool' && meta.value.tool === 'query_data') return actorName('data');
  return actorName(props.item.actor);
});

function fmtDur(ms: number) {
  const n = Number(ms);
  if (!Number.isFinite(n)) return '';
  return n < 1000 ? `${Math.round(n)} ms` : `${(n / 1000).toFixed(2)} s`;
}

const durationLabel = computed(() => {
  if (props.item.duration_ms != null) return fmtDur(Number(props.item.duration_ms));
  if (props.item.elapsed_ms != null && kind.value === 'stage') return `累计 ${Math.round(Number(props.item.elapsed_ms))} ms`;
  return '';
});

const thoughtItems = computed(() => props.children.filter(c => (c.kind || 'stage') === 'thought'));
const routeItems = computed(() => props.children.filter((c) => (c.kind || 'stage') === 'route'));
const sqlItems = computed(() =>
  props.children.filter(c => (c.kind || 'stage') === 'sql' || ((c.kind || 'stage') === 'guard' && Boolean(c.meta?.sql))),
);
const otherItems = computed(() =>
  props.children.filter(c => !thoughtItems.value.includes(c) && !routeItems.value.includes(c) && !sqlItems.value.includes(c)),
);

function uniqueRoutes(items: ChatProgress[]): RouteDecision[] {
  const out: RouteDecision[] = [];
  const seen = new Set<string>();
  for (const item of items) {
    for (const r of item.routes || []) {
      const sig = JSON.stringify([
        r.chosen, r.mode, r.reason,
        (r.candidates || []).map(c => [c.engine, c.eligible, c.score_ms, c.reason_code]),
      ]);
      if (!seen.has(sig)) {
        seen.add(sig);
        out.push(r);
      }
    }
  }
  return out;
}

const routeDecisions = computed(() => uniqueRoutes(routeItems.value));

const techCount = computed(() =>
  routeDecisions.value.length + sqlItems.value.length + otherItems.value.length
  + (meta.value.arguments && Object.keys(meta.value.arguments).length ? 1 : 0),
);
const hasTechDetails = computed(() => techCount.value > 0);

const detailLabel = computed(() => {
  const parts: string[] = [];
  if (routeDecisions.value.length) parts.push('选源评分明细');
  if (sqlItems.value.length) parts.push('SQL 与护栏');
  if (otherItems.value.length) parts.push('执行明细');
  return parts.length ? parts.join('、') : '调用参数与细节';
});

const chosenEngines = computed(() => {
  const names: string[] = [];
  for (const r of routeDecisions.value) {
    if (r.chosen && !names.includes(r.chosen)) names.push(r.chosen);
  }
  for (const o of meta.value.outcomes || []) {
    const e = o?.engine ? String(o.engine) : '';
    if (e && ['mysql', 'hive', 'hbase'].includes(e) && !names.includes(e)) names.push(e);
  }
  return names;
});

function routeStripText(c: { engine: string; score_ms?: number | null; eligible?: boolean } | undefined, engine: string) {
  const name = engineNames[engine] ?? engine;
  if (!c) return `${name} —`;
  if (c.score_ms != null) return `${name} ${Math.round(Number(c.score_ms)).toLocaleString('en-US')}`;
  return `${name} 不参与`;
}

function thoughtHeading(t: ChatProgress) {
  const clean = String(t.title || '')
    .replace(/^AI 思考\s*·?\s*/, '')
    .replace(/^模型推理\s*·?\s*/, '')
    .trim();
  if (t.thought_source === 'rule') return '规则解析 · 未使用模型';
  if (t.thought_source === 'reasoning') return clean && clean !== '任务规划' ? `模型推理 · ${clean}` : '模型推理';
  return clean ? `AI 思考 · ${clean}` : 'AI 思考';
}

function thoughtBody(t: ChatProgress) {
  return (t.thought || t.detail || '').trim();
}

const ARG_LABELS: Record<string, string> = {
  metric: '指标', intent: '意图', group_by: '分组', top_n: '数量', direction: '方向',
  stats: '统计', method: '方式', objective: '目标', date: '日期',
  date_range: '日期区间', slot: '时段', slot_window: '时段区间', district: '行政区',
  street: '街镇', grid_id: '网格',
};

function shortVal(value: unknown): string {
  if (Array.isArray(value)) return value.map(v => String(v)).join('、');
  if (value && typeof value === 'object') return '';
  return String(value);
}

const argItems = computed(() => {
  const raw = meta.value.arguments;
  if (!raw || typeof raw !== 'object') return [];
  const out: Array<{ key: string; label: string; value: string }> = [];
  const push = (k: string, v: unknown) => {
    if (v == null || v === '' || (Array.isArray(v) && !v.length)) return;
    const text = shortVal(v);
    if (!text) return;
    out.push({ key: k, label: ARG_LABELS[k] || k, value: text.length > 34 ? text.slice(0, 33) + '…' : text });
  };
  for (const [k, v] of Object.entries(raw)) {
    if (k === 'scope' && v && typeof v === 'object') {
      for (const [sk, sv] of Object.entries(v as Record<string, unknown>)) {
        if (ARG_LABELS[sk]) push(sk, sv);
      }
    } else if (ARG_LABELS[k] && k !== 'objective') {
      push(k, v);
    }
  }
  return out.slice(0, 7);
});

const prettyArguments = computed(() => {
  const raw = meta.value.arguments;
  return raw && typeof raw === 'object' ? JSON.stringify(raw, null, 2) : '';
});

const showDetail = computed(() => {
  const d = String(props.item.detail || '').trim();
  if (!d || d === props.item.title) return false;
  if (routeDecisions.value.length === 1 && d === routeDecisions.value[0].reason) return false;
  return true;
});

function sqlTables(item: ChatProgress) {
  const tables = item.meta?.tables;
  return Array.isArray(tables) && tables.length ? `（${tables.join('、')}）` : '';
}
</script>

<template>
  <!-- Standalone thought card (used when filtering by thoughts) -->
  <li v-if="isStandaloneThought" class="step-item standalone-item kind-thought" :data-kind="kind">
    <div class="thought-block standalone" :class="`src-${item.thought_source || 'model'}`" data-testid="thought-bubble" :data-thought-source="item.thought_source || 'model'">
      <div class="thought-head"><span class="thought-glyph" aria-hidden="true">✦</span><span>{{ thoughtHeading(item) }}</span></div>
      <p class="thought-text">{{ thoughtBody(item) }}</p>
    </div>
  </li>

  <!-- Standalone route card (used when filtering by routes) -->
  <li v-else-if="isStandaloneRoute" class="step-item standalone-item kind-route" :data-kind="kind">
    <div class="standalone-head">
      <span class="standalone-label">选源评分</span>
      <span v-if="durationLabel" class="macro-duration">{{ durationLabel }}</span>
    </div>
    <RouteScoreCards v-for="(r, idx) in item.routes || []" :key="idx" :route="r" />
  </li>

  <!-- Macro stage card: clear backbone of the agent flow -->
  <li
    v-else
    class="step-item macro-card"
    :class="[item.status, phaseClass]"
    :data-kind="kind"
    :data-step-id="item.call_id"
  >
    <div class="macro-rail-node" :class="phaseClass" aria-hidden="true">
      <span v-if="stepIndex != null" class="node-num">{{ stepIndex }}</span>
      <svg v-else width="16" height="16" viewBox="0 0 20 20" fill="none">
        <circle cx="10" cy="10" r="3.2" stroke="currentColor" stroke-width="1.5" />
      </svg>
    </div>

    <div class="macro-body">
      <div class="macro-header">
        <div class="macro-titles">
          <div class="macro-actor-row">
            <span class="macro-actor" :class="phaseClass">{{ actorLabel }}</span>
            <span v-if="item.status === 'running'" class="live-indicator"><i />实时执行中</span>
          </div>
          <h4 class="macro-title">{{ macroTitle }}</h4>
        </div>

        <div class="macro-meta">
          <span v-if="chosenEngines.length && !routeDecisions.length" class="chosen-source-badge">
            {{ chosenEngines.map(e => engineNames[e] ?? e).join(' / ') }}
          </span>
          <span class="status-icon" :class="item.status" :title="item.status === 'ok' ? '完成' : item.status === 'running' ? '进行中' : item.status === 'failed' ? '失败' : '跳过'" aria-hidden="true">
            <svg v-if="item.status === 'ok'" width="15" height="15" viewBox="0 0 16 16" fill="none">
              <circle cx="8" cy="8" r="6.5" stroke="currentColor" stroke-width="1.4" />
              <path d="M5.2 8.2L7.2 10.1L10.8 6.2" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" />
            </svg>
            <svg v-else-if="item.status === 'failed'" width="15" height="15" viewBox="0 0 16 16" fill="none">
              <circle cx="8" cy="8" r="6.5" stroke="currentColor" stroke-width="1.4" />
              <path d="M8 4.8V8.6M8 10.9V11.1" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" />
            </svg>
            <i v-else-if="item.status === 'running'" class="spinner" />
            <span v-else class="dash-icon">—</span>
          </span>
          <span v-if="durationLabel" class="macro-duration">{{ durationLabel }}</span>
        </div>
      </div>

      <p v-if="showDetail" class="macro-summary">{{ item.detail }}</p>

      <div v-if="argItems.length" class="arg-chips arg-line">
        <template v-for="(chip, idx) in argItems" :key="chip.key">
          <span v-if="idx" class="arg-sep" aria-hidden="true">·</span>
          <span class="arg-kv" :title="`${chip.label}: ${chip.value}`"><em>{{ chip.label }}</em>{{ chip.value }}</span>
        </template>
      </div>

      <!-- Route score glance strip: always readable at a glance before expanding -->
      <div v-for="(r, idx) in routeDecisions.slice(0, 2)" :key="'strip-' + idx" class="route-strip">
        <span class="route-strip-label">选源评分</span>
        <template v-for="engine in ['mysql', 'hive', 'hbase']" :key="engine">
          <span class="route-strip-sep" aria-hidden="true" />
          <span
            class="route-strip-val"
            :class="{ 'is-chosen': r.chosen === engine }"
          >{{ routeStripText(r.candidates?.find(c => c.engine === engine), engine) }}<small v-if="r.candidates?.find(c => c.engine === engine)?.score_ms != null"> ms</small></span>
        </template>
      </div>

      <!-- AI thoughts stay directly visible inside the owning stage -->
      <div class="thought-list">
        <div
          v-for="t in thoughtItems"
          :key="t.call_id"
          class="thought-block"
          :class="`src-${t.thought_source || 'model'}`"
          data-testid="thought-bubble"
          :data-thought-source="t.thought_source || 'model'"
        >
          <div class="thought-head">
            <span class="thought-glyph" aria-hidden="true">✦</span>
            <span>{{ thoughtHeading(t) }}</span>
          </div>
          <details v-if="t.thought_source === 'reasoning' && thoughtBody(t).length > 420" class="clean-fold">
            <summary class="clean-summary">展开完整推理（{{ thoughtBody(t).length }} 字）</summary>
            <p class="thought-text">{{ thoughtBody(t) }}</p>
          </details>
          <p v-else class="thought-text">{{ thoughtBody(t) }}</p>
        </div>
      </div>

      <!-- Secondary technical details: clean progressive disclosure -->
      <details v-if="hasTechDetails" class="clean-fold stage-tech-fold">
        <summary class="clean-summary tech-summary">
          <span>查看{{ detailLabel }}</span>
          <svg class="fold-chevron" width="12" height="12" viewBox="0 0 12 12" fill="none" aria-hidden="true">
            <path d="M3 4.5L6 7.5L9 4.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" />
          </svg>
        </summary>

        <div class="tech-body">
          <section v-if="routeDecisions.length" class="tech-section">
            <h5 class="tech-heading">选源评分对比</h5>
            <div v-for="(r, idx) in routeDecisions" :key="'full-r-' + idx" class="tech-route-item">
              <RouteScoreCards :route="r" />
            </div>
          </section>

          <section v-if="sqlItems.length" class="tech-section">
            <h5 class="tech-heading">SQL 与安全护栏</h5>
            <div v-for="s in sqlItems" :key="s.call_id" class="tech-row">
              <div class="tech-row-head">
                <strong>{{ s.title }}</strong>
                <span v-if="s.duration_ms != null" class="tech-time">{{ fmtDur(s.duration_ms) }}</span>
              </div>
              <p v-if="s.detail && s.detail !== s.title" class="tech-desc">{{ s.detail }}</p>
              <details v-if="s.meta?.sql" class="clean-fold">
                <summary class="clean-summary">查看 SQL{{ sqlTables(s) }}</summary>
                <pre class="sql-pre">{{ s.meta.sql }}</pre>
              </details>
            </div>
          </section>

          <section v-if="otherItems.length" class="tech-section">
            <h5 class="tech-heading">计划与读取明细</h5>
            <div v-for="o in otherItems" :key="o.call_id" class="tech-row">
              <div class="tech-row-head">
                <strong>{{ o.title }}</strong>
                <span v-if="o.duration_ms != null" class="tech-time">{{ fmtDur(o.duration_ms) }}</span>
              </div>
              <p v-if="o.detail && o.detail !== o.title" class="tech-desc">{{ o.detail }}</p>
              <ul v-if="o.meta?.plans?.length" class="tech-list">
                <li v-for="(p, idx) in o.meta.plans" :key="idx">{{ p }}</li>
              </ul>
              <details v-if="o.meta?.sql" class="clean-fold">
                <summary class="clean-summary">查看 SQL{{ sqlTables(o) }}</summary>
                <pre class="sql-pre">{{ o.meta.sql }}</pre>
              </details>
            </div>
          </section>

          <section v-if="prettyArguments" class="tech-section">
            <details class="clean-fold">
              <summary class="clean-summary">查看调用参数 JSON</summary>
              <pre class="sql-pre">{{ prettyArguments }}</pre>
            </details>
          </section>
        </div>
      </details>
    </div>
  </li>
</template>

<style scoped>
/* Macro card + connecting rail */
.macro-card {
  position: relative;
  display: flex;
  gap: 12px;
  align-items: stretch;
  min-width: 0;
  padding: 0 0 14px 0;
  margin: 0;
  list-style: none;
  border: 0;
}

.macro-card:before {
  content: '';
  position: absolute;
  left: 15px;
  top: 34px;
  bottom: 0;
  width: 2px;
  background: rgba(25, 47, 50, 0.09);
  border-radius: 2px;
}

.macro-card:last-child {
  padding-bottom: 2px;
}

.macro-card:last-child:before {
  display: none;
}

.macro-rail-node {
  position: relative;
  z-index: 1;
  flex-shrink: 0;
  width: 32px;
  height: 32px;
  margin-top: 11px;
  border-radius: 10px;
  display: flex;
  align-items: center;
  justify-content: center;
  background: #eef6f4;
  color: var(--teal, #087c78);
  border: 1px solid rgba(8, 124, 120, 0.14);
  font-size: 13px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}

.macro-rail-node.phase-main {
  background: rgba(8, 124, 120, 0.1);
  color: var(--teal, #087c78);
}

.macro-rail-node.phase-answer {
  background: rgba(22, 138, 98, 0.12);
  color: #168a62;
  border-color: rgba(22, 138, 98, 0.2);
}

.macro-rail-node.phase-data {
  background: rgba(45, 96, 168, 0.09);
  color: #2d60a8;
  border-color: rgba(45, 96, 168, 0.16);
}

.macro-rail-node.phase-system {
  background: rgba(25, 47, 50, 0.05);
  color: var(--ink-muted, #617575);
  border-color: rgba(25, 47, 50, 0.1);
}

.macro-body {
  flex: 1;
  min-width: 0;
  background: #ffffff;
  border: 1px solid rgba(25, 47, 50, 0.075);
  border-radius: 14px;
  padding: 13px 15px;
  box-shadow: 0 1px 2px rgba(20, 42, 42, 0.03), 0 4px 14px rgba(20, 42, 42, 0.025);
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}

.macro-card.running .macro-body {
  border-color: rgba(8, 124, 120, 0.34);
  box-shadow: 0 0 0 3px rgba(8, 124, 120, 0.07);
}

.macro-card.failed .macro-body {
  border-color: rgba(162, 87, 30, 0.3);
  background: #fffdf9;
}

.macro-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
}

.macro-titles {
  min-width: 0;
  display: grid;
  gap: 3px;
}

.macro-actor-row {
  display: flex;
  align-items: center;
  gap: 8px;
}

.macro-actor {
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.03em;
}

.macro-actor.phase-main { color: var(--teal, #087c78); }
.macro-actor.phase-data { color: #2d60a8; }
.macro-actor.phase-answer { color: #168a62; }
.macro-actor.phase-system { color: var(--ink-muted, #617575); }

.live-indicator {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 10.5px;
  color: var(--teal, #087c78);
}

.live-indicator i {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--teal, #087c78);
  box-shadow: 0 0 0 3px rgba(8, 124, 120, 0.15);
}

.macro-title {
  margin: 0;
  font-size: 14px;
  font-weight: 650;
  line-height: 1.4;
  color: var(--ink, #192f32);
  letter-spacing: -0.01em;
}

.macro-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
  margin-top: 2px;
}

.chosen-source-badge {
  font-size: 11px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(8, 124, 120, 0.09);
  color: var(--teal, #087c78);
  font-variant-numeric: tabular-nums;
}

.status-icon {
  display: inline-flex;
  align-items: center;
  color: var(--teal, #087c78);
}

.status-icon.failed { color: #a2571e; }
.status-icon.skipped { color: var(--ink-muted, #617575); }

.spinner {
  width: 12px;
  height: 12px;
  border: 2px solid rgba(8, 124, 120, 0.2);
  border-top-color: var(--teal, #087c78);
  border-radius: 50%;
  animation: spin 0.8s linear infinite;
}

@keyframes spin { to { transform: rotate(360deg); } }

.dash-icon {
  color: var(--ink-muted, #617575);
  font-size: 12px;
}

.macro-duration {
  font-size: 11.5px;
  color: var(--ink-muted, #617575);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.macro-summary {
  margin: 8px 0 0;
  font-size: 12.5px;
  line-height: 1.55;
  color: var(--ink-sub, #3d5250);
  overflow-wrap: anywhere;
}

/* Clean dot-separated parameter line (no chip boxes) */
.arg-line {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 7px;
  margin-top: 6px;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--ink, #192f32);
}

.arg-sep {
  color: rgba(25, 47, 50, 0.25);
}

.arg-kv em {
  font-style: normal;
  color: var(--ink-muted, #617575);
  margin-right: 5px;
}

/* Glanceable inline route score strip */
.route-strip {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 7px;
  margin-top: 9px;
  padding: 6px 10px;
  border-radius: 8px;
  background: rgba(244, 247, 246, 0.9);
  font-size: 11.5px;
  color: var(--ink-sub, #3d5250);
  font-variant-numeric: tabular-nums;
}

.route-strip-label {
  font-weight: 600;
  color: var(--ink-muted, #617575);
  font-size: 11px;
  margin-right: 2px;
}

.route-strip-sep {
  width: 1px;
  height: 11px;
  background: rgba(25, 47, 50, 0.12);
}

.route-strip-val {
  font-weight: 500;
  color: var(--ink, #192f32);
}

.route-strip-val small {
  font-weight: 400;
  color: var(--ink-muted, #617575);
  font-size: 10.5px;
}

.route-strip-val.is-chosen {
  color: var(--teal, #087c78);
  font-weight: 700;
}

.route-strip-val.is-chosen small {
  color: var(--teal, #087c78);
}

/* Thoughts: refined soft block, no double title */
.thought-list {
  display: grid;
  gap: 7px;
  margin-top: 9px;
}

.thought-block {
  padding: 8px 11px;
  border-radius: 10px;
  background: rgba(243, 246, 252, 0.95);
  border: 1px solid rgba(77, 99, 184, 0.09);
}

.thought-block.src-reasoning {
  background: rgba(247, 243, 253, 0.95);
  border-color: rgba(111, 66, 180, 0.12);
}

.thought-block.src-rule {
  background: rgba(251, 247, 236, 0.95);
  border-color: rgba(154, 123, 54, 0.14);
}

.thought-head {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 10.5px;
  font-weight: 600;
  color: #4558a8;
  margin-bottom: 4px;
}

.src-reasoning .thought-head { color: #6a42a8; }
.src-rule .thought-head { color: #8a6926; }

.thought-glyph {
  font-size: 11px;
}

.thought-text {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.65;
  color: var(--ink, #192f32);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.src-rule .thought-text {
  color: #4a4232;
}

/* Clean progressive disclosure */
.clean-fold {
  margin-top: 8px;
}

.stage-tech-fold {
  padding-top: 8px;
  border-top: 1px solid rgba(25, 47, 50, 0.07);
}

.clean-summary {
  list-style: none;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
  user-select: none;
  font-size: 11.5px;
  color: var(--ink-muted, #617575);
  line-height: 1.4;
}

.clean-summary::-webkit-details-marker {
  display: none;
}

.clean-summary:hover {
  color: var(--teal, #087c78);
}

.tech-summary {
  font-weight: 500;
}

.tech-count {
  padding: 0 5px;
  border-radius: 4px;
  background: rgba(25, 47, 50, 0.06);
  font-size: 10.5px;
  font-variant-numeric: tabular-nums;
}

.fold-chevron {
  transition: transform 0.15s ease;
}

.clean-fold[open] > .clean-summary .fold-chevron {
  transform: rotate(180deg);
}

.tech-body {
  margin-top: 10px;
  display: grid;
  gap: 12px;
  padding: 10px 11px;
  border-radius: 10px;
  background: rgba(248, 250, 249, 0.85);
  border: 1px solid rgba(25, 47, 50, 0.06);
}

.tech-section {
  display: grid;
  gap: 7px;
  min-width: 0;
}

.tech-heading {
  margin: 0;
  font-size: 11px;
  font-weight: 600;
  color: var(--ink-sub, #3d5250);
}

.tech-route-item + .tech-route-item {
  padding-top: 10px;
  border-top: 1px dashed rgba(25, 47, 50, 0.1);
}

.tech-row {
  padding: 7px 0;
  border-bottom: 1px dashed rgba(25, 47, 50, 0.08);
  display: grid;
  gap: 3px;
}

.tech-row:last-child {
  border-bottom: 0;
  padding-bottom: 0;
}

.tech-row-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
}

.tech-row-head strong {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink, #192f32);
}

.tech-time {
  font-size: 11px;
  color: var(--ink-muted, #617575);
  font-variant-numeric: tabular-nums;
}

.tech-desc {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--ink-sub, #3d5250);
  overflow-wrap: anywhere;
}

.tech-list {
  list-style: none;
  margin: 3px 0 0;
  padding: 0;
  font-size: 11px;
  line-height: 1.55;
  color: var(--ink-sub, #3d5250);
}

.tech-list li {
  position: relative;
  padding-left: 11px;
}

.tech-list li:before {
  content: '';
  position: absolute;
  left: 0;
  top: 7px;
  width: 4px;
  height: 4px;
  border-radius: 50%;
  background: rgba(25, 47, 50, 0.32);
}

.sql-pre {
  margin: 6px 0 0;
  padding: 8px 10px;
  border-radius: 8px;
  background: #f2f5f4;
  color: #1f3336;
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
  font-size: 11px;
  line-height: 1.55;
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 240px;
  overflow: auto;
}

/* Standalone cards for filtered views */
.standalone-item {
  list-style: none;
  margin: 0 0 8px;
  padding: 0;
  border: 0;
}

.standalone-item:before {
  display: none;
}

.standalone-item.standalone {
  margin-top: 0;
}

.thought-block.standalone {
  padding: 11px 13px;
  border-radius: 12px;
}

.kind-route.standalone-item {
  padding: 12px 13px;
  border-radius: 12px;
  background: var(--card-bg, #ffffff);
  border: 1px solid rgba(25, 47, 50, 0.09);
}

.standalone-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 8px;
}

.standalone-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink, #192f32);
}
</style>
