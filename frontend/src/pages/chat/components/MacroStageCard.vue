<script setup lang="ts">
import { computed } from 'vue';
import type { ChatProgress } from '@/api/models';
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

function kindOf(p: ChatProgress) {
  return p.kind || 'stage';
}

function isSqlStep(p: ChatProgress) {
  return kindOf(p) === 'sql' || (kindOf(p) === 'guard' && Boolean(p.meta?.sql));
}

const isStandaloneThought = computed(() => kind.value === 'thought');
const isStandaloneRoute = computed(() => kind.value === 'route');
const isMain = computed(() => props.item.actor === 'main');
const isData = computed(() => !isMain.value && (kind.value === 'tool' || props.item.actor === 'data'));

const phaseClass = computed(() => {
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

const chosenEngines = computed(() => {
  const names: string[] = [];
  for (const child of props.children) {
    if (kindOf(child) !== 'route') continue;
    for (const r of child.routes || []) {
      if (r.chosen && !names.includes(r.chosen)) names.push(r.chosen);
    }
  }
  for (const o of meta.value.outcomes || []) {
    const e = o?.engine ? String(o.engine) : '';
    if (e && ['mysql', 'hive', 'hbase'].includes(e) && !names.includes(e)) names.push(e);
  }
  return names;
});

// Unified flow card model: same visual card anatomy, distinct tone per process type.
type FlowCardItem =
  | { type: 'thought'; key: string; data: ChatProgress }
  | { type: 'decision'; key: string; detail: string }
  | { type: 'plan'; key: string; data: ChatProgress }
  | { type: 'route'; key: string; data: ChatProgress }
  | { type: 'sql'; key: string; data: ChatProgress }
  | { type: 'observe'; key: string; data: ChatProgress }
  | { type: 'result'; key: string; text: string }
  | { type: 'note'; key: string; text: string; failed?: boolean };

function toFlowCard(child: ChatProgress): FlowCardItem {
  const k = kindOf(child);
  if (k === 'thought') return { type: 'thought', key: child.call_id, data: child };
  if (k === 'plan') return { type: 'plan', key: child.call_id, data: child };
  if (k === 'route' && child.routes?.length) return { type: 'route', key: child.call_id, data: child };
  if (isSqlStep(child)) return { type: 'sql', key: child.call_id, data: child };
  if (k === 'observe') return { type: 'observe', key: child.call_id, data: child };
  const text = child.detail && child.detail !== child.title ? `${child.title}：${child.detail}` : child.title;
  return { type: 'note', key: child.call_id, text, failed: child.status === 'failed' };
}

const flowCards = computed<FlowCardItem[]>(() => {
  const list: FlowCardItem[] = props.children.map(toFlowCard);
  const stageDetail = String(props.item.detail || '').trim();
  if (!stageDetail || stageDetail === props.item.title) return list;

  if (isMain.value && kind.value === 'stage') {
    // Causal order: model thinks first (AI thought cards), then makes the tool/answer decision.
    const decision: FlowCardItem = { type: 'decision', key: `${props.item.call_id}-decision`, detail: stageDetail };
    let idx = 0;
    while (idx < list.length && list[idx].type === 'thought') idx++;
    list.splice(idx, 0, decision);
    return list;
  }

  // Tool/data stage detail ("返回 N 项…") is an outcome of execution; skip if physical reads already showed it.
  const hasPhysicalRead = list.some(c => c.type === 'observe' && !c.data.meta?.cached);
  if (!hasPhysicalRead) {
    list.push({ type: 'result', key: `${props.item.call_id}-result`, text: prettyDetail(stageDetail) });
  }
  return list;
});

function prettyDetail(text: string) {
  return text
    .replace(/（mysql）/gi, '（MySQL）')
    .replace(/（hive）/gi, '（Hive）')
    .replace(/（hbase）/gi, '（HBase）');
}

function thoughtTone(p: ChatProgress) {
  if (p.thought_source === 'rule') return 'tone-rule';
  if (p.thought_source === 'reasoning') return 'tone-reasoning';
  return 'tone-thought';
}

function thoughtLabel(t: ChatProgress) {
  if (t.thought_source === 'rule') return '规则解析';
  if (t.thought_source === 'reasoning') return '模型推理';
  return 'AI 思考';
}

function thoughtContext(t: ChatProgress) {
  const clean = String(t.title || '')
    .replace(/^AI 思考\s*·?\s*/, '')
    .replace(/^模型推理\s*·?\s*/, '')
    .trim();
  return clean && clean !== thoughtLabel(t) ? clean : '';
}

function thoughtBody(t: ChatProgress) {
  return (t.thought || t.detail || '').trim();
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
  const primary = (m?.[1] || rest).trim();
  const sub = (m?.[2] || '').trim();
  return { label, primary, sub };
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

function observeBodyTitle(p: ChatProgress) {
  if (p.meta?.cached) return `复用读取 ${p.meta.read_id || ''}（${p.meta.engine_label || engineLabelFromTitle(p.title)}）`;
  return p.title.replace(/^物理读取\s*/, '');
}

function engineLabelFromTitle(title: string) {
  const m = title.match(/物理读取\s+([^\s·]+)/);
  return m ? m[1] : '';
}

function obsSubText(p: ChatProgress) {
  if (p.meta?.cached) return `命中本轮 ${p.meta.read_id || ''} 的相同查询结果，未重复访问数据源`;
  const parts: string[] = [];
  if (p.meta?.source) parts.push(String(p.meta.source));
  if (p.meta?.read_ms != null) parts.push(`热读取 ${Math.round(Number(p.meta.read_ms)).toLocaleString('en-US')} ms`);
  if (p.meta?.connect_ms != null) parts.push(`建连 ${Math.round(Number(p.meta.connect_ms)).toLocaleString('en-US')} ms`);
  if (p.meta?.error) parts.push(String(p.meta.error));
  if (parts.length) return parts.join(' · ');
  return p.detail || '';
}

function sqlTables(p: ChatProgress) {
  const tables = p.meta?.tables;
  return Array.isArray(tables) && tables.length ? `（${tables.join('、')}）` : '';
}

const ARG_LABELS: Record<string, string> = {
  metric: '指标', intent: '意图', group_by: '分组', top_n: '数量', direction: '方向',
  stats: '统计', method: '方式', date: '日期',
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
    } else if (ARG_LABELS[k]) {
      push(k, v);
    }
  }
  return out.slice(0, 8);
});

const prettyArguments = computed(() => {
  const raw = meta.value.arguments;
  return raw && typeof raw === 'object' ? JSON.stringify(raw, null, 2) : '';
});
</script>

<template>
  <!-- Standalone thought card (used when filtering by thoughts) -->
  <li v-if="isStandaloneThought" class="step-item standalone-item" :data-kind="kind">
    <div class="flow-card thought-block" :class="thoughtTone(item)" data-testid="thought-bubble" :data-thought-source="item.thought_source || 'model'">
      <div class="flow-card-head thought-head">
        <span class="flow-glyph" aria-hidden="true">✦</span>
        <span class="flow-label">{{ thoughtLabel(item) }}</span>
        <span v-if="thoughtContext(item)" class="flow-context">{{ thoughtContext(item) }}</span>
      </div>
      <p class="thought-text">{{ thoughtBody(item) }}</p>
    </div>
  </li>

  <!-- Standalone route card (used when filtering by routes) -->
  <li v-else-if="isStandaloneRoute" class="step-item standalone-item kind-route" :data-kind="kind">
    <div class="flow-card tone-route">
      <div class="flow-card-head">
        <span class="flow-glyph" aria-hidden="true">◎</span>
        <span class="flow-label">选源评分</span>
      </div>
      <RouteScoreCards v-for="(r, idx) in item.routes || []" :key="idx" :route="r" />
    </div>
  </li>

  <!-- Macro stage card: backbone of the agent flow -->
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

      <div v-if="argItems.length" class="arg-chips arg-line">
        <template v-for="(chip, idx) in argItems" :key="chip.key">
          <span v-if="idx" class="arg-sep" aria-hidden="true">·</span>
          <span class="arg-kv" :title="`${chip.label}: ${chip.value}`"><em>{{ chip.label }}</em>{{ chip.value }}</span>
        </template>
      </div>

      <!-- Chronological colored process cards: thought -> decision, plan, route, SQL, reads -->
      <div class="flow-stream" :data-testid="flowCards.length ? 'stage-flow-stream' : undefined">
        <template v-for="card in flowCards" :key="card.key">
          <!-- 1. AI 思考（蓝紫 / 规则暖米 / 推理淡紫） -->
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

          <!-- 2. 决定调用 / 决策结论（品牌青绿） -->
          <div v-else-if="card.type === 'decision'" class="flow-card tone-decision" data-testid="decision-flow">
            <div class="flow-card-head">
              <span class="flow-glyph" aria-hidden="true">➜</span>
              <span class="flow-label">{{ decisionParts(card.detail).label }}</span>
            </div>
            <p class="card-primary">{{ decisionParts(card.detail).primary }}</p>
            <p v-if="decisionParts(card.detail).sub" class="card-sub">{{ decisionParts(card.detail).sub }}</p>
          </div>

          <!-- 3. 数据查询计划（浅天蓝） -->
          <div v-else-if="card.type === 'plan'" class="flow-card tone-plan" data-testid="plan-flow">
            <div class="flow-card-head">
              <span class="flow-glyph" aria-hidden="true">☷</span>
              <span class="flow-label">数据查询计划</span>
              <span v-if="card.data.meta?.expanded_count != null" class="flow-meta">{{ card.data.meta.expanded_count }} 项任务</span>
            </div>
            <ul v-if="card.data.meta?.plans?.length" class="plan-calls">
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

          <!-- 4. 选源评分（浅琥珀包裹白底候选卡） -->
          <div v-else-if="card.type === 'route'" class="flow-card tone-route" data-testid="flow-route">
            <div class="flow-card-head">
              <span class="flow-glyph" aria-hidden="true">◎</span>
              <span class="flow-label">选源评分</span>
              <span class="flow-meta">选择前对比</span>
            </div>
            <RouteScoreCards v-for="(r, idx) in card.data.routes || []" :key="idx" :route="r" />
          </div>

          <!-- 5. SQL 与安全护栏（浅青蓝） -->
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

          <!-- 6. 物理读取 / 缓存复用（柔绿，缓存用灰绿） -->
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
            <p class="card-sub">{{ obsSubText(card.data) }}</p>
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

          <!-- 7. 阶段执行结果汇总（柔绿收尾） -->
          <div v-else-if="card.type === 'result'" class="flow-card tone-result" data-testid="result-flow">
            <div class="flow-card-head">
              <span class="flow-glyph" aria-hidden="true">✓</span>
              <span class="flow-label">执行返回</span>
            </div>
            <p class="card-primary">{{ card.text }}</p>
          </div>

          <!-- 8. 轻量系统/护栏说明（中性灰） -->
          <div v-else class="flow-card tone-note" :class="{ 'card-failed': card.failed }">
            <div class="flow-card-body note-text">{{ card.text }}</div>
          </div>
        </template>
      </div>

      <details v-if="prettyArguments" class="clean-fold raw-args-fold">
        <summary class="clean-summary">
          <span>查看原始参数 JSON</span>
          <svg class="fold-chevron" width="11" height="11" viewBox="0 0 12 12" fill="none" aria-hidden="true">
            <path d="M3 4.5L6 7.5L9 4.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" />
          </svg>
        </summary>
        <pre class="sql-pre">{{ prettyArguments }}</pre>
      </details>
    </div>
  </li>
</template>

<style scoped>
/* Macro backbone card + rail */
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

.macro-card:last-child { padding-bottom: 2px; }
.macro-card:last-child:before { display: none; }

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

.macro-rail-node.phase-main { background: rgba(8, 124, 120, 0.1); color: var(--teal, #087c78); }
.macro-rail-node.phase-answer { background: rgba(22, 138, 98, 0.12); color: #168a62; border-color: rgba(22, 138, 98, 0.2); }
.macro-rail-node.phase-data { background: rgba(45, 96, 168, 0.09); color: #2d60a8; border-color: rgba(45, 96, 168, 0.16); }
.macro-rail-node.phase-system { background: rgba(25, 47, 50, 0.05); color: var(--ink-muted, #617575); border-color: rgba(25, 47, 50, 0.1); }

.macro-body {
  flex: 1;
  min-width: 0;
  background: #ffffff;
  border: 1px solid rgba(25, 47, 50, 0.075);
  border-radius: 14px;
  padding: 13px 14px;
  box-shadow: 0 1px 2px rgba(20, 42, 42, 0.03), 0 4px 14px rgba(20, 42, 42, 0.025);
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}

.macro-card.running .macro-body { border-color: rgba(8, 124, 120, 0.34); box-shadow: 0 0 0 3px rgba(8, 124, 120, 0.07); }
.macro-card.failed .macro-body { border-color: rgba(162, 87, 30, 0.3); background: #fffdf9; }

.macro-header { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }
.macro-titles { min-width: 0; display: grid; gap: 3px; }
.macro-actor-row { display: flex; align-items: center; gap: 8px; }
.macro-actor { font-size: 11px; font-weight: 600; letter-spacing: 0.03em; }
.macro-actor.phase-main { color: var(--teal, #087c78); }
.macro-actor.phase-data { color: #2d60a8; }
.macro-actor.phase-answer { color: #168a62; }
.macro-actor.phase-system { color: var(--ink-muted, #617575); }

.live-indicator { display: inline-flex; align-items: center; gap: 4px; font-size: 10.5px; color: var(--teal, #087c78); }
.live-indicator i { width: 5px; height: 5px; border-radius: 50%; background: var(--teal, #087c78); box-shadow: 0 0 0 3px rgba(8, 124, 120, 0.15); }
.macro-title { margin: 0; font-size: 14px; font-weight: 650; line-height: 1.4; color: var(--ink, #192f32); letter-spacing: -0.01em; }
.macro-meta { display: flex; align-items: center; gap: 7px; flex-shrink: 0; margin-top: 2px; }

.status-icon { display: inline-flex; align-items: center; color: var(--teal, #087c78); }
.status-icon.failed { color: #a2571e; }
.status-icon.skipped { color: var(--ink-muted, #617575); }

.spinner { width: 12px; height: 12px; border: 2px solid rgba(8, 124, 120, 0.2); border-top-color: var(--teal, #087c78); border-radius: 50%; animation: spin 0.8s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }

.dash-icon { color: var(--ink-muted, #617575); font-size: 12px; }
.macro-duration { font-size: 11.5px; color: var(--ink-muted, #617575); font-variant-numeric: tabular-nums; white-space: nowrap; }

/* Unified colored process cards */
.flow-stream {
  margin-top: 10px;
  display: grid;
  gap: 8px;
  align-items: start;
}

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

.card-primary { margin: 0; font-size: 12.5px; font-weight: 600; line-height: 1.5; color: var(--ink, #192f32); overflow-wrap: anywhere; }
.card-sub { margin: 3px 0 0; font-size: 11.5px; line-height: 1.5; color: var(--ink-sub, #3d5250); overflow-wrap: anywhere; }
.thought-text { margin: 0; font-size: 12.5px; line-height: 1.6; color: var(--ink, #192f32); white-space: pre-wrap; overflow-wrap: anywhere; }

/* Tones per process type */
.tone-thought { --fc-bg: #f0f3fd; --fc-border: #dce4fb; --fc-label: #4558b0; }
.tone-reasoning { --fc-bg: #f6f0fd; --fc-border: #e8d8f8; --fc-label: #7540ab; }
.tone-rule { --fc-bg: #fbf6ea; --fc-border: #efe1bf; --fc-label: #8a6926; }
.tone-decision { --fc-bg: #e9f8f3; --fc-border: #c8eae0; --fc-label: #07756e; }
.tone-plan { --fc-bg: #edf5fe; --fc-border: #d2e6fb; --fc-label: #2b60a8; }
.tone-route { --fc-bg: #fdf7ec; --fc-border: #f1e2bf; --fc-label: #94611a; padding: 10px 11px; }
.tone-sql { --fc-bg: #eef8fa; --fc-border: #cfebf0; --fc-label: #197283; }
.tone-observe { --fc-bg: #eef8f1; --fc-border: #d1ecd9; --fc-label: #1f7a4b; }
.tone-cache { --fc-bg: #f3f6f4; --fc-border: #e1e8e4; --fc-label: #5b7370; }
.tone-cache .card-primary { font-weight: 500; color: var(--ink-sub, #3d5250); font-size: 12px; }
.tone-result { --fc-bg: #eff9f3; --fc-border: #d4eddd; --fc-label: #1d7a4b; }
.tone-note { --fc-bg: #f5f7f7; --fc-border: #e6ecec; --fc-label: #667a7b; padding: 7px 10px; }

.card-failed { --fc-bg: #fdf2ec; --fc-border: #f2d6c5; --fc-label: #a2571e; }

/* Keep RouteScoreCards clean inside the amber wrapper */
.tone-route :deep(.route-score-box) { gap: 8px; }
.tone-route :deep(.candidate-card) { box-shadow: none; }
.tone-route :deep(.candidate-card.chosen) { border-color: rgba(8, 124, 120, 0.45); }
.tone-route :deep(.route-reason) { color: #5d4b2d; }

/* Plan items */
.plan-calls {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 4px;
}
.plan-calls li { line-height: 1.5; overflow-wrap: anywhere; }
.plan-tool-name { font-size: 12.5px; font-weight: 600; color: var(--ink, #192f32); margin-right: 7px; }
.plan-tool-code { font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, monospace); font-size: 10.5px; color: #4f739c; background: rgba(255, 255, 255, 0.7); padding: 1px 5px; border-radius: 4px; margin-right: 4px; }
.plan-tool-args { font-size: 11.5px; color: var(--ink-sub, #3d5250); }
.sql-title { font-weight: 600; }

.note-text { font-size: 11.5px; line-height: 1.5; color: var(--ink-sub, #3d5250); }

.arg-line { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 7px; margin-top: 8px; font-size: 11px; line-height: 1.45; color: var(--ink-muted, #617575); }
.arg-sep { color: rgba(25, 47, 50, 0.2); }
.arg-kv em { font-style: normal; color: var(--ink-muted, #617575); margin-right: 4px; opacity: 0.8; }

.clean-fold { margin-top: 4px; }
.sql-inline-fold { margin-top: 4px; }
.clean-summary { list-style: none; display: inline-flex; align-items: center; gap: 4px; cursor: pointer; user-select: none; font-size: 11px; color: var(--fc-label, var(--ink-muted, #617575)); line-height: 1.4; opacity: 0.88; }
.clean-summary::-webkit-details-marker { display: none; }
.clean-summary:hover { opacity: 1; text-decoration: underline; text-underline-offset: 3px; }
.fold-chevron { transition: transform 0.15s ease; }
.clean-fold[open] > .clean-summary .fold-chevron { transform: rotate(180deg); }

.raw-args-fold { margin-top: 8px; }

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

/* Standalone cards for filtered views */
.standalone-item { list-style: none; margin: 0 0 8px; padding: 0; border: 0; }
.standalone-item:before { display: none; }
.thought-block.standalone { padding: 11px 13px; }
</style>
