<script setup lang="ts">
import { computed } from 'vue';
import type { ChatProgress } from '@/api/models';
import { engineNames } from '../evidence';
import RouteScoreCards from './RouteScoreCards.vue';

const props = withDefaults(
  defineProps<{
    item: ChatProgress;
    childrenMap?: Record<string, ChatProgress[]>;
    stages?: string[];
  }>(),
  {
    childrenMap: () => ({}),
    stages: undefined,
  },
);

const statusText: Record<string, string> = { running: '进行中', ok: '完成', failed: '失败', skipped: '跳过' };
const actorMap: Record<string, string> = { main: '主 Agent', data: '数据查询 Agent', tool: '工具', runtime: '系统' };

const kind = computed(() => props.item.kind || 'stage');
const meta = computed(() => props.item.meta || {});
const children = computed(() => props.childrenMap[props.item.call_id] ?? []);

function actorName(name: ChatProgress['actor']) {
  if (name === 'data' && !props.stages?.some(s => ['data', 'data_plan', 'sql', 'sql_repair'].includes(s))) return '查询';
  if (name === 'main' && !props.stages?.includes('main')) return '对话';
  return actorMap[name] ?? name;
}

const kindBadge = computed(() => {
  switch (kind.value) {
    case 'thought':
      if (props.item.thought_source === 'reasoning') return '模型推理';
      if (props.item.thought_source === 'rule') return '规则解析';
      if (props.item.thought_source === 'system') return '系统说明';
      return 'AI 思考';
    case 'route': return '选源评分';
    case 'plan': return '查询计划';
    case 'sql': return meta.value.is_repair ? 'SQL 修复' : 'SQL 校验';
    case 'observe': return meta.value.cached ? '缓存复用' : '读取观察';
    case 'guard': return '安全护栏';
    default: return '';
  }
});

const showActor = computed(() => !kindBadge.value);
const thoughtText = computed(() => (props.item.thought || props.item.detail || '').trim());
const foldReasoning = computed(() => props.item.thought_source === 'reasoning' && thoughtText.value.length > 420);

const ARG_LABELS: Record<string, string> = {
  metric: '指标', intent: '意图', group_by: '分组', top_n: '数量', direction: '方向',
  stats: '统计', method: '方式', horizon: '步长', objective: '目标', date: '日期',
  date_range: '日期区间', slot: '时段', slot_window: '时段区间', district: '行政区',
  street: '街镇', grid_id: '网格',
};

const SCOPE_KEY_MAP: Record<string, string> = {
  date: 'date', date_range: 'date_range', slot: 'slot', slot_window: 'slot_window',
  district: 'district', street: 'street', grid_id: 'grid_id',
};

function shortVal(value: unknown): string {
  if (Array.isArray(value)) return value.map(v => (typeof v === 'object' && v !== null ? JSON.stringify(v) : String(v))).join('、');
  if (value && typeof value === 'object') {
    const entries = Object.entries(value as Record<string, unknown>).filter(([, v]) => v != null && v !== '');
    return entries.map(([k, v]) => `${ARG_LABELS[k] || k}:${shortVal(v)}`).join(' ');
  }
  return String(value);
}

const argChips = computed(() => {
  const raw = meta.value.arguments;
  if (!raw || typeof raw !== 'object') return [];
  const chips: Array<{ key: string; label: string; value: string }> = [];
  const push = (key: string, value: unknown) => {
    if (value == null || value === '' || (Array.isArray(value) && !value.length)) return;
    const text = shortVal(value);
    chips.push({ key, label: ARG_LABELS[key] || key, value: text.length > 48 ? text.slice(0, 47) + '…' : text });
  };
  for (const [k, v] of Object.entries(raw)) {
    if (k === 'scope' && v && typeof v === 'object') {
      for (const [sk, sv] of Object.entries(v as Record<string, unknown>)) {
        if (SCOPE_KEY_MAP[sk]) push(sk, sv);
      }
    } else if (ARG_LABELS[k]) {
      push(k, v);
    }
  }
  return chips.slice(0, 8);
});

const prettyArguments = computed(() => {
  const raw = meta.value.arguments;
  return raw && typeof raw === 'object' ? JSON.stringify(raw, null, 2) : '';
});

const outcomeChips = computed(() => {
  const outcomes = meta.value.outcomes;
  if (!Array.isArray(outcomes)) return [];
  const labels: Record<string, string> = { ok: '成功', empty: '空结果', partial: '部分', timeout: '超时', failed: '失败' };
  return outcomes.slice(0, 12).map((o, i) => {
    const engine = String(o.engine || '');
    const name = engineNames[engine] ?? engine ?? '来源';
    const status = labels[String(o.status)] ?? String(o.status || '完成');
    const rows = typeof o.rows === 'number' ? ` · ${o.rows} 行` : '';
    return { key: `${i}-${name}`, text: `${name} ${status}${rows}` };
  });
});

const observeFacts = computed(() => {
  if (kind.value !== 'observe') return [];
  const facts: string[] = [];
  if (meta.value.read_id) facts.push(String(meta.value.read_id));
  if (meta.value.source) facts.push(String(meta.value.source));
  if (meta.value.read_ms != null) facts.push(`读取 ${Math.round(Number(meta.value.read_ms))} ms`);
  if (meta.value.connect_ms != null) facts.push(`连接 ${Math.round(Number(meta.value.connect_ms))} ms`);
  return facts;
});
</script>

<template>
  <li
    class="step-item"
    :class="[item.status, `kind-${kind}`]"
    :data-kind="kind"
    :data-step-id="item.call_id"
  >
    <div class="headline">
      <span v-if="showActor" class="actor">{{ actorName(item.actor) }}</span>
      <span v-else class="kind-pill" :class="[`pill-${kind}`, { 'pill-rule': kind === 'thought' && item.thought_source === 'rule' }]">{{ kindBadge }}</span>
      <strong>{{ item.title }}</strong>
      <span v-if="kind !== 'thought'" class="status-label">{{ statusText[item.status] }}</span>
      <span v-if="item.duration_ms != null" class="time">{{ item.duration_ms }} ms</span>
      <span v-else-if="kind === 'stage' && item.elapsed_ms != null" class="time">累计 {{ item.elapsed_ms }} ms</span>
    </div>

    <!-- AI thought / model reasoning / honest local-rule explanation -->
    <div
      v-if="kind === 'thought'"
      class="thought-bubble"
      :class="`src-${item.thought_source || 'model'}`"
      data-testid="thought-bubble"
      :data-thought-source="item.thought_source || 'model'"
    >
      <details v-if="foldReasoning" class="reasoning-fold">
        <summary>展开完整模型推理（{{ thoughtText.length }} 字）</summary>
        <p class="thought-text">{{ thoughtText }}</p>
      </details>
      <p v-else class="thought-text">{{ thoughtText }}</p>
    </div>

    <p v-if="item.detail && item.detail !== item.title && kind !== 'thought'" class="step-detail">{{ item.detail }}</p>

    <!-- Pre-selection candidate scores: MySQL / Hive / HBase -->
    <div v-if="kind === 'route' && item.routes?.length" class="route-step-body">
      <RouteScoreCards v-for="(r, idx) in item.routes" :key="idx" :route="r" />
    </div>

    <!-- Planned calls -->
    <ul v-if="kind === 'plan' && meta.plans?.length" class="plan-list">
      <li v-for="(p, idx) in meta.plans" :key="idx">{{ p }}</li>
    </ul>

    <!-- Tool arguments -->
    <div v-if="argChips.length" class="arg-chips">
      <span v-for="chip in argChips" :key="chip.key" class="arg-chip" :title="`${chip.label}: ${chip.value}`">
        <em>{{ chip.label }}</em>{{ chip.value }}
      </span>
      <details v-if="prettyArguments" class="mini-fold">
        <summary>参数</summary>
        <pre class="mini-pre">{{ prettyArguments }}</pre>
      </details>
    </div>

    <!-- Read observation facts -->
    <div v-if="observeFacts.length" class="observe-facts">
      <span v-for="fact in observeFacts" :key="fact">{{ fact }}</span>
    </div>

    <!-- Tool outcomes -->
    <div v-if="outcomeChips.length" class="outcome-chips">
      <span v-for="o in outcomeChips" :key="o.key">{{ o.text }}</span>
    </div>

    <!-- SQL text stays collapsible so long statements never flood the timeline -->
    <details v-if="meta.sql" class="sql-fold">
      <summary>查看 SQL<template v-if="meta.tables?.length">（{{ meta.tables.join('、') }}）</template></summary>
      <pre class="sql-code">{{ meta.sql }}</pre>
    </details>

    <ol v-if="children.length" class="step-list sub-step-list">
      <ThoughtStepItem
        v-for="child in children"
        :key="child.call_id"
        :item="child"
        :children-map="childrenMap"
        :stages="stages"
      />
    </ol>
  </li>
</template>

<style scoped>
.step-list {
  padding: 0 0 0 6px;
  margin: 6px 0 0;
  list-style: none;
}

.step-item {
  position: relative;
  padding: 5px 0 9px 14px;
  border-left: 1px solid var(--rule, rgba(25, 47, 50, 0.14));
  min-width: 0;
}

.step-item:last-child {
  border-color: transparent;
  padding-bottom: 2px;
}

.step-item:before {
  content: '';
  border-radius: 50%;
  width: 7px;
  height: 7px;
  background: var(--teal, #087c78);
  position: absolute;
  top: 11px;
  left: -4px;
}

.step-item.failed:before { background: #a2571e; }
.step-item.running:before { box-shadow: 0 0 0 3px #11897926; }
.step-item.skipped:before { background: var(--ink-sub, #3d5250); }

.kind-thought:before { background: #4d63b8; }
.kind-thought:has(.src-rule):before { background: #9a7b36; }
.kind-route:before { background: #256b8e; }

.pill-rule {
  background: rgba(154, 123, 54, 0.14) !important;
  color: #85651f !important;
}

.headline {
  display: flex;
  align-items: baseline;
  gap: 6px;
  flex-wrap: wrap;
  line-height: 1.45;
}

.headline strong {
  flex: 1 1 auto;
  min-width: 6em;
  color: var(--ink, #192f32);
  font-weight: 600;
}

.actor {
  color: var(--teal, #087c78);
  font-weight: 500;
  flex-shrink: 0;
}

.kind-pill {
  font-size: 10.5px;
  line-height: 1.5;
  padding: 0 6px;
  border-radius: 5px;
  background: rgba(8, 124, 120, 0.09);
  color: var(--teal, #087c78);
  font-weight: 600;
  flex-shrink: 0;
}

.pill-thought {
  background: rgba(77, 99, 184, 0.12);
  color: #3f54a3;
}

.pill-route { background: rgba(37, 107, 142, 0.11); color: #256b8e; }
.pill-observe { background: rgba(25, 47, 50, 0.07); color: var(--ink-sub, #3d5250); }
.pill-plan { background: rgba(8, 124, 120, 0.1); color: var(--teal, #087c78); }

.status-label {
  color: var(--ink-muted, #617575);
  font-size: 11px;
  flex-shrink: 0;
}

.failed .status-label,
.failed strong {
  color: #a2571e;
}

.time {
  font-variant-numeric: tabular-nums;
  color: var(--ink-muted, #617575);
  font-size: 11px;
  flex-shrink: 0;
}

.step-detail {
  margin: 3px 0 0;
  line-height: 1.55;
  color: var(--ink-sub, #3d5250);
  overflow-wrap: anywhere;
}

.thought-bubble {
  margin-top: 5px;
  padding: 7px 10px;
  border-radius: 9px;
  background: rgba(77, 99, 184, 0.06);
  border-left: 3px solid #4d63b8;
}

.thought-bubble.src-rule {
  background: rgba(154, 123, 54, 0.08);
  border-left-color: #9a7b36;
}

.thought-bubble.src-reasoning {
  background: rgba(111, 66, 180, 0.07);
  border-left-color: #6f42b4;
}

.thought-text {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--ink, #192f32);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.reasoning-fold summary {
  font-size: 11.5px;
  color: #3f54a3;
  cursor: pointer;
}

.reasoning-fold .thought-text {
  margin-top: 5px;
}

.plan-list {
  margin: 4px 0 0;
  padding-left: 18px;
  font-size: 11.5px;
  line-height: 1.55;
  color: var(--ink-sub, #3d5250);
}

.arg-chips,
.outcome-chips {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px;
  margin-top: 5px;
}

.arg-chip {
  font-size: 11px;
  padding: 1px 7px;
  border-radius: 6px;
  background: rgba(25, 47, 50, 0.05);
  color: var(--ink, #192f32);
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.arg-chip em {
  font-style: normal;
  color: var(--ink-muted, #617575);
  margin-right: 5px;
}

.outcome-chips span {
  font-size: 11px;
  padding: 1px 7px;
  border-radius: 999px;
  background: rgba(8, 124, 120, 0.08);
  color: var(--teal, #087c78);
}

.mini-fold {
  font-size: 11px;
}

.mini-fold summary {
  color: var(--teal, #087c78);
  cursor: pointer;
}

.mini-pre,
.sql-code {
  margin: 4px 0 0;
  padding: 7px 9px;
  border-radius: 8px;
  background: #f4f6f5;
  color: var(--ink, #192f32);
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
  font-size: 11px;
  line-height: 1.5;
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 260px;
  overflow: auto;
}

.observe-facts {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 2px;
  font-size: 10.5px;
  color: var(--ink-muted, #617575);
}

.sql-fold {
  margin-top: 5px;
}

.sql-fold summary {
  font-size: 11.5px;
  color: var(--teal, #087c78);
  cursor: pointer;
}

.sub-step-list {
  margin-top: 6px;
  padding-left: 10px;
  border-left: 1px dashed rgba(8, 124, 120, 0.18);
}
</style>
