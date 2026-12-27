<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import type { StageStep } from '@/api/models';
import { isVisualTurn, type TurnNode } from '@/stores/chatThread';
import Icon from '@/components/layout/Icon.vue';
import { normalizeSpec } from '../charting/spec';
import MiniChartThumb from './MiniChartThumb.vue';

const props = withDefaults(
  defineProps<{
    turn: TurnNode;
    isActive?: boolean;
    isLatest?: boolean;
    disabled?: boolean;
  }>(),
  {
    isActive: false,
    isLatest: false,
    disabled: false,
  },
);

const emit = defineEmits<{
  (e: 'select', turnId: string): void;
  (e: 'toggleFavorite', turnId: string): void;
}>();

const STAGE_META: Record<string, { icon: string; label: string; tone: string }> = {
  understand: { icon: '🧭', label: '意图识别与规划', tone: 'teal' },
  clarify: { icon: '🧭', label: '口径歧义确认', tone: 'amber' },
  clarify_gate: { icon: '🧭', label: '歧义检查', tone: 'amber' },
  route: { icon: '⊞', label: '路由与数据源', tone: 'slate' },
  compile: { icon: '⊞', label: '数据源与语义编译', tone: 'slate' },
  playbook: { icon: '⊞', label: '路由与剧本编排', tone: 'amber' },
  guard: { icon: '🛡️', label: '6 关 AST 安全护栏', tone: 'slate' },
  query: { icon: '⚡', label: '只读查询执行', tone: 'teal' },
  execute_tools: { icon: '⚡', label: '工具执行', tone: 'teal' },
  analyze: { icon: '📊', label: '特征提取与自动选图', tone: 'slate' },
  verify: { icon: '✓', label: '结果核验', tone: 'teal' },
  present: { icon: '✨', label: '深度解读生成', tone: 'amber' },
};

const manualExpanded = ref<boolean | null>(null);

watch(
  () => [props.isActive, props.isLatest] as const,
  () => {
    manualExpanded.value = null;
  },
);

const steps = computed<StageStep[]>(() => props.turn.result.steps ?? []);
const isStepsExpanded = computed(() => manualExpanded.value ?? (props.isActive || props.isLatest));
const visual = computed(() => isVisualTurn(props.turn));
const normalized = computed(() => normalizeSpec(props.turn.result));

const isUncertified = computed(() => {
  const res = props.turn.result;
  if (typeof res.semantic?.certified === 'boolean') {
    return !res.semantic.certified;
  }
  return Boolean(
    res.intent === 'explore' ||
      res.intent === 'open_sql' ||
      res.steps?.some((s) => s.tags?.some((t) => /AI 生成 SQL|开放探索 SQL/.test(t))),
  );
});

const cardTitle = computed(() => {
  const title = normalized.value.spec.title?.trim();
  if (title) return title;
  return props.turn.question;
});

const totalElapsedMs = computed(() =>
  steps.value.reduce((sum, s) => sum + (typeof s.elapsed_ms === 'number' ? s.elapsed_ms : 0), 0),
);

const formattedTotalMs = computed(() => formatDuration(totalElapsedMs.value));

const collapsedSummary = computed(() => {
  const parts: string[] = [];
  const understandStep = steps.value.find((s) => s.stage === 'understand');
  const firstIntentTag = understandStep?.tags?.find((t) => !t.startsWith('⊞'));
  if (firstIntentTag) {
    parts.push(firstIntentTag);
  } else if (props.turn.result.status === 'boundary' || props.turn.result.intent === 'boundary') {
    parts.push('边界说明');
  } else if (props.turn.result.intent === 'chat' || props.turn.result.intent === 'chitchat') {
    parts.push('闲聊直答');
  } else if (props.turn.result.intent === 'concept') {
    parts.push('概念口径');
  }

  let tableTag = '';
  for (const s of steps.value) {
    const found = s.tags?.find((t) => t.startsWith('⊞'));
    if (found) {
      tableTag = found;
      break;
    }
  }
  if (!tableTag && props.turn.result.semantic?.tables?.length) {
    tableTag = `⊞ ${props.turn.result.semantic.tables[0]}`;
  }
  if (tableTag) {
    parts.push(tableTag);
  } else if (!visual.value && steps.value.some((s) => s.tags?.some((t) => t.includes('0 查库')))) {
    parts.push('0 查库');
  }

  return parts;
});

const primaryTableTag = computed(() => {
  const tables = props.turn.result.semantic?.tables;
  if (tables?.length) return `⊞ ${tables[0]}`;
  for (const s of steps.value) {
    const found = s.tags?.find((t) => t.startsWith('⊞'));
    if (found) return found;
  }
  return '';
});

const rowCountText = computed(() => {
  const count = normalized.value.table.row_count || normalized.value.table.rows.length;
  return count > 0 ? `${count} 行` : '';
});

const directBadge = computed<{ text: string; tone: 'teal' | 'slate' | 'amber' } | null>(() => {
  const res = props.turn.result;
  const allTags = (res.steps ?? []).flatMap((s) => s.tags ?? []);

  if (
    res.status === 'boundary' ||
    res.intent === 'boundary' ||
    allTags.some((t) => /边界/.test(t))
  ) {
    return { text: '边界说明', tone: 'amber' };
  }
  if (res.intent === 'concept' || allTags.some((t) => /概念口径/.test(t))) {
    return { text: '概念口径', tone: 'slate' };
  }
  if (
    res.intent === 'chat' ||
    res.intent === 'chitchat' ||
    allTags.some((t) => /闲聊直答/.test(t))
  ) {
    return { text: '闲聊直答', tone: 'teal' };
  }
  return null;
});

function stageMeta(stage: string) {
  return STAGE_META[stage] ?? { icon: '•', label: stage, tone: 'slate' };
}

function stepTitle(step: StageStep): string {
  return step.title?.trim() || stageMeta(step.stage).label;
}

function formatDuration(ms?: number): string {
  if (ms == null || !Number.isFinite(ms)) return '';
  if (ms >= 1000) return `${(ms / 1000).toFixed(1)}s`;
  return `${Math.round(ms)}ms`;
}

function tagTone(tag: string): 'table' | 'amber' | 'teal' | 'slot' {
  if (tag.startsWith('⊞')) return 'table';
  if (/AI|探索|剧本|故障|拦截|失败|告警|降级|自动修正|边界/.test(tag)) return 'amber';
  if (/认证|受控语义|承接上轮|已通过|只读|核验通过|DeepSeek/.test(tag)) return 'teal';
  return 'slot';
}

function toggleSteps() {
  manualExpanded.value = !isStepsExpanded.value;
}

function onSelectTurn() {
  if (props.disabled) return;
  emit('select', props.turn.id);
}

function onToggleFavorite() {
  emit('toggleFavorite', props.turn.id);
}
</script>

<template>
  <article
    class="timeline-turn"
    :class="{ active: isActive, latest: isLatest, visual }"
    :data-turn-id="turn.id"
  >
    <!-- Stage 1: Prompt Node -->
    <div class="rail-row prompt-row">
      <span class="rail-node prompt-dot" aria-hidden="true" />
      <div class="prompt-card">
        <div class="prompt-meta">
          <span class="prompt-role">提问</span>
          <time v-if="turn.time" class="prompt-time">{{ turn.time }}</time>
        </div>
        <p class="prompt-text">{{ turn.question }}</p>
      </div>
    </div>

    <!-- Stage 2: Reasoning & Tool Steps -->
    <div v-if="steps.length" class="rail-row steps-row">
      <template v-if="!isStepsExpanded">
        <span class="rail-node summary-dot" aria-hidden="true" />
        <button
          type="button"
          class="steps-collapsed-pill"
          :aria-expanded="false"
          @click="toggleSteps"
        >
          <span class="pill-count">已完成 {{ steps.length }} 步</span>
          <template v-for="(part, idx) in collapsedSummary" :key="idx">
            <span class="pill-sep">·</span>
            <span :class="{ 'pill-table': part.startsWith('⊞') }">{{ part }}</span>
          </template>
          <span v-if="formattedTotalMs" class="pill-sep">·</span>
          <span v-if="formattedTotalMs" class="pill-ms">{{ formattedTotalMs }}</span>
          <span class="pill-caret" aria-hidden="true">▾</span>
        </button>
      </template>

      <div v-else class="steps-expanded">
        <div class="steps-expanded-bar">
          <span class="steps-bar-label">推理与工具链路 · {{ steps.length }} 步</span>
          <button
            type="button"
            class="steps-collapse-btn"
            :aria-expanded="true"
            @click="toggleSteps"
          >
            <span v-if="formattedTotalMs" class="pill-ms">{{ formattedTotalMs }}</span>
            <span>收起 ▴</span>
          </button>
        </div>

        <ol class="step-list">
          <li
            v-for="(step, idx) in steps"
            :key="`${step.stage}-${idx}`"
            class="step-item"
            :class="[`status-${step.status}`, `tone-${stageMeta(step.stage).tone}`]"
            :title="step.detail || undefined"
          >
            <span class="step-icon" aria-hidden="true">{{ stageMeta(step.stage).icon }}</span>
            <div class="step-body">
              <div class="step-head">
                <span class="step-title">{{ stepTitle(step) }}</span>
                <span v-if="step.status === 'failed'" class="step-status-badge failed">失败</span>
                <span v-else-if="step.status === 'skipped'" class="step-status-badge skipped">跳过</span>
                <span v-if="step.elapsed_ms != null" class="step-ms">
                  {{ formatDuration(step.elapsed_ms) }}
                </span>
              </div>
              <div v-if="step.tags?.length" class="step-tags">
                <span
                  v-for="(tag, tIdx) in step.tags"
                  :key="tIdx"
                  class="step-tag"
                  :class="`tag-${tagTone(tag)}`"
                >
                  {{ tag }}
                </span>
              </div>
              <p v-else-if="step.detail" class="step-detail">{{ step.detail }}</p>
              <p v-if="step.status === 'failed' && step.tags?.length && step.detail" class="step-detail failed">
                {{ step.detail }}
              </p>
            </div>
          </li>
        </ol>
      </div>
    </div>

    <!-- Stage 3: Output Node -->
    <div class="rail-row output-row">
      <span class="rail-node output-dot" :class="{ active: isActive, visual }" aria-hidden="true" />

      <!-- Visual Result Card -->
      <div
        v-if="visual"
        role="button"
        tabindex="0"
        class="result-card"
        :class="{ selected: isActive, disabled }"
        :aria-pressed="isActive"
        @click="onSelectTurn"
        @keydown.enter.prevent="onSelectTurn"
        @keydown.space.prevent="onSelectTurn"
      >
        <div class="card-head">
          <span class="card-title" :title="cardTitle">{{ cardTitle }}</span>
          <span class="trust-badge" :class="isUncertified ? 'ai-sql' : 'certified'">
            {{ isUncertified ? 'AI 生成 SQL' : '认证口径' }}
          </span>
          <button
            type="button"
            class="fav-btn"
            :class="{ saved: turn.favorite }"
            :aria-label="turn.favorite ? '取消收藏' : '收藏'"
            :aria-pressed="turn.favorite"
            :title="turn.favorite ? '取消收藏' : '收藏此分析'"
            @click.stop="onToggleFavorite"
            @keydown.stop
          >
            <Icon name="star" :size="14" />
          </button>
        </div>

        <div class="card-body">
          <MiniChartThumb
            :table="normalized.table"
            :spec="normalized.spec"
            :view="turn.view"
            :kind="turn.result.chart_type"
          />
          <div class="card-summary">
            <p class="card-excerpt">{{ turn.result.answer }}</p>
            <div class="card-foot">
              <span v-if="primaryTableTag" class="card-table-tag">{{ primaryTableTag }}</span>
              <span v-if="rowCountText" class="card-rows">{{ rowCountText }}</span>
              <span v-if="isActive" class="card-active-hint">当前展示</span>
            </div>
          </div>
        </div>
      </div>

      <!-- Direct Reply / Concept / Boundary Bubble -->
      <div
        v-else
        role="button"
        tabindex="0"
        class="direct-bubble"
        :class="{ selected: isActive, boundary: turn.result.status === 'boundary', disabled }"
        :aria-pressed="isActive"
        @click="onSelectTurn"
        @keydown.enter.prevent="onSelectTurn"
        @keydown.space.prevent="onSelectTurn"
      >
        <div class="direct-head">
          <span class="direct-speaker">
            <Icon name="chat" :size="13" />
            <span>沪电助手</span>
          </span>
          <span v-if="directBadge" class="direct-badge" :class="`tone-${directBadge.tone}`">
            {{ directBadge.text }}
          </span>
        </div>
        <p class="direct-answer">{{ turn.result.answer }}</p>
      </div>
    </div>
  </article>
</template>

<style scoped>
.timeline-turn {
  position: relative;
  display: grid;
  gap: 8px;
  padding: 2px 0 14px;
  font-variant-numeric: tabular-nums;
}

/* Vertical 2px left spine connecting Prompt -> Steps -> Output */
.timeline-turn::before {
  content: '';
  position: absolute;
  left: 9px;
  top: 14px;
  bottom: 24px;
  width: 2px;
  background: #d9e0db;
  border-radius: 1px;
  transition: background-color 0.16s ease;
}

.timeline-turn.active::before {
  background: #93c7bf;
}

.rail-row {
  position: relative;
  padding-left: 26px;
  min-width: 0;
}

.rail-node {
  position: absolute;
  left: 4px;
  top: 10px;
  width: 12px;
  height: 12px;
  border-radius: 50%;
  background: #f6f8f6;
  border: 2px solid #96ada9;
  z-index: 1;
}

.prompt-dot {
  background: #6c8783;
  border-color: #f6f8f6;
  box-shadow: 0 0 0 1.5px #9db5b0;
}

.timeline-turn.active .prompt-dot {
  background: #087c78;
  box-shadow: 0 0 0 1.5px #087c78;
}

.summary-dot {
  top: 9px;
  left: 6px;
  width: 8px;
  height: 8px;
  background: #fffefa;
  border-color: #637baa;
}

.output-dot {
  top: 14px;
  left: 5px;
  width: 10px;
  height: 10px;
  background: #fffefa;
  border-color: #7d9b97;
}

.output-dot.visual {
  border-color: #087c78;
}

.output-dot.active {
  background: #087c78;
  border-color: #087c78;
}

/* Stage 1: Prompt Card */
.prompt-card {
  background: #eef4f2;
  border: 1px solid #d9e0db;
  border-radius: 10px;
  padding: 8px 11px;
}

.timeline-turn.active .prompt-card {
  background: #e7f3f0;
  border-color: #bedad4;
}

.prompt-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 3px;
}

.prompt-role {
  font-size: 11px;
  font-weight: 600;
  color: #486360;
  letter-spacing: 0.02em;
}

.prompt-time {
  font-size: 11px;
  color: #687b79;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}

.prompt-text {
  margin: 0;
  font-size: 13.5px;
  line-height: 1.5;
  color: #192f32;
  font-weight: 500;
  overflow-wrap: anywhere;
}

/* Stage 2: Collapsed Steps Pill */
.steps-collapsed-pill {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
  max-width: 100%;
  padding: 4px 10px;
  min-height: 26px;
  border-radius: 999px;
  border: 1px solid #d9e0db;
  background: #fffefa;
  color: #465d5b;
  font-size: 11.5px;
  line-height: 1.35;
  text-align: left;
  cursor: pointer;
  transition: border-color 0.15s ease, background-color 0.15s ease;
}

.steps-collapsed-pill:hover {
  border-color: #79b8ac;
  background: #f2f9f7;
  color: #087c78;
}

.pill-count {
  font-weight: 600;
  color: #2c4a47;
}

.pill-sep {
  color: #9bb0ac;
}

.pill-table {
  color: #4a6291;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11px;
  font-weight: 600;
}

.pill-ms {
  color: #677b79;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11px;
}

.pill-caret {
  color: #6a7f7d;
  font-size: 10px;
  margin-left: 1px;
}

/* Stage 2: Expanded Steps List */
.steps-expanded {
  display: grid;
  gap: 6px;
}

.steps-expanded-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.steps-bar-label {
  font-size: 11px;
  font-weight: 600;
  color: #5b716f;
  letter-spacing: 0.02em;
}

.steps-collapse-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 1px 6px;
  min-height: 20px;
  border-radius: 5px;
  font-size: 11px;
  color: #5c7270;
  background: transparent;
}

.steps-collapse-btn:hover {
  background: #eaf2ef;
  color: #087c78;
}

.step-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 6px;
}

.step-item {
  position: relative;
  display: flex;
  align-items: flex-start;
  gap: 7px;
  padding: 6px 9px;
  border-radius: 8px;
  border: 1px solid #e2e8e4;
  background: #fffefa;
}

.step-item.status-failed {
  border-color: #e6bfb2;
  background: #fdf6f3;
}

.step-item.status-skipped {
  opacity: 0.78;
}

.step-icon {
  width: 20px;
  height: 20px;
  border-radius: 6px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 11px;
  line-height: 1;
  flex-shrink: 0;
  background: #f1f5f3;
  color: #294a47;
  margin-top: 1px;
}

.step-item.tone-slate .step-icon {
  background: #edf1f8;
  color: #637baa;
  font-weight: 700;
}

.step-item.tone-teal .step-icon {
  background: #e8f5f2;
  color: #087c78;
  font-weight: 700;
}

.step-item.tone-amber .step-icon {
  background: #fdf3ea;
  color: #ba6429;
}

.step-body {
  flex: 1;
  min-width: 0;
  display: grid;
  gap: 4px;
}

.step-head {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.step-title {
  font-size: 12px;
  font-weight: 600;
  color: #243f3e;
  line-height: 1.35;
}

.step-status-badge {
  font-size: 10px;
  padding: 0 5px;
  border-radius: 999px;
  font-weight: 600;
}

.step-status-badge.failed {
  background: #fbe8e2;
  color: #a7492f;
}

.step-status-badge.skipped {
  background: #eef2ef;
  color: #667b79;
}

.step-ms {
  margin-left: auto;
  font-size: 11px;
  color: #687c7a;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  flex-shrink: 0;
}

.step-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.step-tag {
  display: inline-flex;
  align-items: center;
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 11px;
  line-height: 1.4;
  border: 1px solid transparent;
  max-width: 100%;
  overflow-wrap: anywhere;
}

.step-tag.tag-table {
  color: #465f8f;
  background: #edf2fa;
  border-color: #cdd8ec;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-weight: 600;
}

.step-tag.tag-slot {
  color: #4a6382;
  background: #f2f5f9;
  border-color: #dae2ec;
}

.step-tag.tag-teal {
  color: #087c78;
  background: #e9f6f3;
  border-color: #c2e1da;
}

.step-tag.tag-amber {
  color: #a3521e;
  background: #fdf3ea;
  border-color: #eccaa6;
  font-weight: 500;
}

.step-detail {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.45;
  color: #5d7270;
  overflow-wrap: anywhere;
}

.step-detail.failed {
  color: #a7492f;
}

/* Stage 3A: Visual Result Card */
.result-card {
  display: grid;
  gap: 8px;
  padding: 10px 11px;
  border-radius: 10px;
  border: 1px solid #d9e0db;
  background: #fffefa;
  cursor: pointer;
  transition: border-color 0.15s ease, background-color 0.15s ease;
}

.result-card:hover:not(.disabled) {
  border-color: #6eb3a8;
  background: #fbfdfc;
}

.result-card:focus-visible {
  outline: 2px solid #087c78;
  outline-offset: 1px;
}

.result-card.selected {
  border: 2px solid #087c78;
  background: #eff8f6;
  padding: 9px 10px;
}

.result-card.disabled {
  cursor: default;
  opacity: 0.85;
}

.card-head {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.card-title {
  flex: 1;
  min-width: 0;
  font-size: 13px;
  font-weight: 600;
  color: #1c3638;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.trust-badge {
  flex-shrink: 0;
  font-size: 10.5px;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 999px;
  line-height: 1.45;
  border: 1px solid transparent;
}

.trust-badge.certified {
  color: #087c78;
  background: #e6f4f0;
  border-color: #bee0d8;
}

.trust-badge.ai-sql {
  color: #ba6429;
  background: #fdf3ea;
  border-color: #eccaa6;
}

.fav-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  padding: 0;
  border-radius: 6px;
  color: #7c918e;
  flex-shrink: 0;
}

.fav-btn:hover {
  background: #eef5f2;
  color: #ba6429;
}

.fav-btn.saved {
  color: #c5822a;
}

.fav-btn.saved :deep(svg) {
  fill: #f0c975;
}

.card-body {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  min-width: 0;
}

.card-summary {
  flex: 1;
  min-width: 0;
  display: grid;
  gap: 5px;
}

.card-excerpt {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.48;
  color: #354c4a;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  overflow-wrap: anywhere;
}

.card-foot {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-size: 11px;
  color: #647977;
}

.card-table-tag {
  color: #536b99;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 10.5px;
}

.card-rows {
  color: #667b79;
}

.card-active-hint {
  margin-left: auto;
  color: #087c78;
  font-weight: 600;
}

/* Stage 3B: Direct Reply / Concept / Boundary Bubble */
.direct-bubble {
  display: grid;
  gap: 5px;
  padding: 9px 11px;
  border-radius: 10px;
  border: 1px solid #dfe6e1;
  background: #fffefa;
  cursor: pointer;
  transition: border-color 0.15s ease, background-color 0.15s ease;
}

.direct-bubble:hover:not(.disabled) {
  border-color: #93c4bc;
}

.direct-bubble:focus-visible {
  outline: 2px solid #087c78;
  outline-offset: 1px;
}

.direct-bubble.selected {
  border-color: #087c78;
  background: #f3faf8;
}

.direct-bubble.boundary {
  border-color: #e6cca8;
  background: #fffaf2;
}

.direct-head {
  display: flex;
  align-items: center;
  gap: 6px;
}

.direct-speaker {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 11.5px;
  font-weight: 600;
  color: #087c78;
}

.direct-badge {
  font-size: 10.5px;
  padding: 0 6px;
  border-radius: 999px;
  font-weight: 500;
}

.direct-badge.tone-teal {
  color: #087c78;
  background: #e9f6f3;
  border: 1px solid #c2e1da;
}

.direct-badge.tone-amber {
  color: #a3521e;
  background: #fdf3ea;
  border: 1px solid #eccaa6;
}

.direct-badge.tone-slate {
  color: #465f8f;
  background: #edf2fa;
  border: 1px solid #cdd8ec;
}

.direct-answer {
  margin: 0;
  font-size: 13px;
  line-height: 1.62;
  color: #21393b;
  white-space: pre-line;
  overflow-wrap: anywhere;
}
</style>
