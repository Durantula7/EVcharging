<script setup lang="ts">
import { computed } from 'vue';
import type { ChatProgress } from '@/api/models';
import FlowProcessCard from './FlowProcessCard.vue';
import type { FlowCardItem, FlowSection } from './flowCardTypes';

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
  if (isData.value && Number(meta.value.subagent_total) > 1 && meta.value.subagent_index != null) {
    return `数据子 Agent ${meta.value.subagent_index}`;
  }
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

function prettyDetail(text: string) {
  return text
    .replace(/（mysql）/gi, '（MySQL）')
    .replace(/（hive）/gi, '（Hive）')
    .replace(/（hbase）/gi, '（HBase）');
}

function cardSubtask(c: FlowCardItem): number | undefined {
  if (!('data' in c)) return undefined;
  const v = Number(c.data.meta?.subtask_index);
  return Number.isInteger(v) && v > 0 ? v : undefined;
}

const planSubtasks = computed(() => {
  for (const child of props.children) {
    const list = child.meta?.subtasks;
    if (kindOf(child) === 'plan' && Array.isArray(list) && list.length) return list;
  }
  return [];
});

const flowSections = computed<FlowSection[]>(() => {
  const list: FlowCardItem[] = props.children.map(toFlowCard);
  const stageDetail = String(props.item.detail || '').trim();

  if (isMain.value && kind.value === 'stage' && stageDetail && stageDetail !== props.item.title) {
    // Causal order: AI thoughts first, then the tool/answer decision card.
    let idx = 0;
    while (idx < list.length && list[idx].type === 'thought') idx++;
    list.splice(idx, 0, { type: 'decision', key: `${props.item.call_id}-decision`, detail: stageDetail });
  } else if (stageDetail && stageDetail !== props.item.title) {
    const hasPhysicalRead = list.some(c => c.type === 'observe' && !c.data.meta?.cached);
    if (!hasPhysicalRead) {
      list.push({ type: 'result', key: `${props.item.call_id}-result`, text: prettyDetail(stageDetail) });
    }
  }

  const subIds = new Set<number>();
  for (const c of list) {
    const s = cardSubtask(c);
    if (s != null) subIds.add(s);
  }
  const hasSplit = planSubtasks.value.length > 1 || subIds.size > 1;
  if (!hasSplit) {
    return list.map(card => ({ key: card.key, type: 'card', card }) as FlowSection);
  }

  const pre: FlowSection[] = [];
  const groups = new Map<number, FlowCardItem[]>();
  for (const card of list) {
    const s = cardSubtask(card);
    if (s == null) pre.push({ key: card.key, type: 'card', card });
    else {
      const arr = groups.get(s) || [];
      if (!groups.has(s)) groups.set(s, arr);
      arr.push(card);
    }
  }

  // Add planned subtasks that emitted no events (e.g. validation failure) so split stays complete.
  for (const st of planSubtasks.value) {
    if (!groups.has(st.index)) {
      groups.set(st.index, [{
        type: 'note',
        key: `subtask-${st.index}-empty`,
        text: '本次未产生可执行结果（参数或条件未通过校验）。',
      }]);
    }
  }

  const readOrigin = new Map<string, number>();
  const orderedIds = [...groups.keys()].sort((a, b) => a - b);
  const subSections: FlowSection[] = [];
  for (const idx of orderedIds) {
    const cards = (groups.get(idx) || []).map(c => ({ ...c } as FlowCardItem));
    for (const c of cards) {
      if (c.type === 'observe' && !c.data.meta?.cached && c.data.meta?.read_id) {
        const rid = String(c.data.meta.read_id);
        if (!readOrigin.has(rid)) readOrigin.set(rid, idx);
      }
    }
    let reused = false;
    let reusedFrom: number | undefined;
    let note = '已处理';
    for (const c of cards) {
      if (c.type === 'observe') {
        if (!c.data.meta?.cached) {
          note = '独立物理读取';
          reused = false;
          break;
        }
        reused = true;
        const rid = c.data.meta?.read_id ? String(c.data.meta.read_id) : '';
        const origin = readOrigin.get(rid);
        if (origin && origin !== idx) {
          reusedFrom = origin;
          note = `复用子任务 ${origin} 结果`;
        } else {
          note = '复用本轮缓存';
        }
      }
    }
    for (const c of cards) {
      if (c.type === 'observe' && c.data.meta?.cached && reusedFrom) c.reusedFrom = reusedFrom;
    }
    const label = planSubtasks.value.find(s => s.index === idx)?.label
      || cards.map(cardSubtaskLabel).find(Boolean)
      || `统计子任务 ${idx}`;
    subSections.push({ key: `subtask-${idx}`, type: 'subtask', index: idx, label, note, reused, cards });
  }

  return [...pre, ...subSections];
});

function cardSubtaskLabel(c: FlowCardItem) {
  return 'data' in c ? c.data.meta?.subtask_label : undefined;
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
    <FlowProcessCard :card="{ type: 'thought', key: item.call_id, data: item }" />
  </li>

  <!-- Standalone route card (used when filtering by routes) -->
  <li v-else-if="isStandaloneRoute" class="step-item standalone-item kind-route" :data-kind="kind">
    <FlowProcessCard :card="{ type: 'route', key: item.call_id, data: item }" />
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
            <span v-if="Number(meta.subagent_total) > 1 && isData" class="parallel-tag">并行 {{ meta.subagent_index }}/{{ meta.subagent_total }}</span>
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

      <div class="flow-stream" data-testid="stage-flow-stream">
        <template v-for="sec in flowSections" :key="sec.key">
          <!-- Subtask group: clearly separates split statistics tasks -->
          <div v-if="sec.type === 'subtask'" class="subtask-group" :data-subtask-index="sec.index" :data-reused="sec.reused">
            <div class="subtask-head">
              <span class="subtask-badge">子任务 {{ sec.index }}</span>
              <span class="subtask-name">{{ sec.label }}</span>
              <span class="subtask-state" :class="{ reused: sec.reused }">{{ sec.note }}</span>
            </div>
            <div class="subtask-body">
              <FlowProcessCard v-for="c in sec.cards" :key="c.key" :card="c" />
            </div>
          </div>

          <FlowProcessCard v-else :card="sec.card" />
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
.macro-actor-row { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }
.macro-actor { font-size: 11px; font-weight: 600; letter-spacing: 0.03em; }
.macro-actor.phase-main { color: var(--teal, #087c78); }
.macro-actor.phase-data { color: #2d60a8; }
.macro-actor.phase-answer { color: #168a62; }
.macro-actor.phase-system { color: var(--ink-muted, #617575); }

.parallel-tag {
  font-size: 10px;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(45, 96, 168, 0.1);
  color: #2d60a8;
}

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

.arg-line { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 7px; margin-top: 8px; font-size: 11px; line-height: 1.45; color: var(--ink-muted, #617575); }
.arg-sep { color: rgba(25, 47, 50, 0.2); }
.arg-kv em { font-style: normal; color: var(--ink-muted, #617575); margin-right: 4px; opacity: 0.8; }

.flow-stream { margin-top: 10px; display: grid; gap: 8px; align-items: start; }

/* Subtask groups inside the data-agent stage */
.subtask-group {
  border: 1px solid rgba(45, 96, 168, 0.14);
  background: rgba(246, 249, 253, 0.65);
  border-radius: 12px;
  padding: 8px 9px 9px;
  display: grid;
  gap: 7px;
  min-width: 0;
}

.subtask-group[data-reused="true"] {
  border-color: rgba(25, 47, 50, 0.09);
  background: rgba(248, 250, 249, 0.75);
}

.subtask-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  padding: 0 1px;
}

.subtask-badge {
  font-size: 10.5px;
  font-weight: 700;
  padding: 1px 7px;
  border-radius: 999px;
  background: rgba(43, 96, 168, 0.12);
  color: #2b60a8;
}

.subtask-group[data-reused="true"] .subtask-badge {
  background: rgba(25, 47, 50, 0.08);
  color: var(--ink-sub, #3d5250);
}

.subtask-name { font-size: 12px; font-weight: 650; color: var(--ink, #192f32); }

.subtask-state {
  margin-left: auto;
  font-size: 10.5px;
  color: #1f7a4b;
  font-weight: 600;
}
.subtask-state.reused { color: var(--ink-muted, #617575); font-weight: 500; }

.subtask-body { display: grid; gap: 7px; min-width: 0; }

.clean-fold { margin-top: 8px; }
.clean-summary { list-style: none; display: inline-flex; align-items: center; gap: 4px; cursor: pointer; user-select: none; font-size: 11px; color: var(--ink-muted, #617575); line-height: 1.4; }
.clean-summary::-webkit-details-marker { display: none; }
.clean-summary:hover { color: var(--teal, #087c78); }
.fold-chevron { transition: transform 0.15s ease; }
.clean-fold[open] > .clean-summary .fold-chevron { transform: rotate(180deg); }
.raw-args-fold { padding-top: 7px; border-top: 1px solid rgba(25, 47, 50, 0.06); }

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

.standalone-item { list-style: none; margin: 0 0 8px; padding: 0; border: 0; }
.standalone-item:before { display: none; }
</style>
