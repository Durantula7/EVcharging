<script setup lang="ts">
import { computed, ref } from 'vue';
import type { StageStep } from '@/api/models';
import {
  isVisualResult,
  isVisualTurn,
  projectOutput,
  selectedOutput,
  type TurnNode,
} from '@/stores/chatThread';
import Icon from '@/components/layout/Icon.vue';
import { humanizeClockText } from '../charting/clockFormat';
import { dataNotice } from '../evidence';
import { MARK_LABELS, resolveDefaultMark } from '../charting/compat';
import { isUncertifiedResult } from '../charting/highlights';
import { normalizeSpec } from '../charting/spec';
import InlineCompactTable from './InlineCompactTable.vue';
import MiniChartThumb from './MiniChartThumb.vue';
import {
  formatStepDuration,
  getTagTone,
  normalizeStageSteps,
  STAGE_ICON_PATHS,
} from './StageProgress.vue';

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
  (e: 'pick', turnId: string, output: string): void;
  (e: 'select', turnId: string): void;
  (e: 'toggleFavorite', turnId: string): void;
}>();

// Completed turns default to collapsed 1-line Apple capsule; independent per turn.
const manualExpanded = ref(false);
const isStepsExpanded = computed(() => manualExpanded.value);

const rawSteps = computed<StageStep[]>(() => props.turn.result.steps ?? []);
const normalizedSteps = computed(() => normalizeStageSteps(rawSteps.value));
const selected = computed(() => projectOutput(props.turn));
const hasMultiOutputs = computed(() => (props.turn.result.outputs?.length ?? 0) > 1);
const selectedVisual = computed(() => isVisualTurn(selected.value));
const visual = computed(
  () =>
    isVisualTurn(props.turn) ||
    selectedVisual.value ||
    Boolean(props.turn.result.outputs?.some((o) => isVisualResult(o))) ||
    hasMultiOutputs.value,
);
const normalized = computed(() => normalizeSpec(selected.value.result));
const activeOutputId = computed(
  () =>
    props.turn.view?.selectedOutputId ??
    props.turn.result.primary_output_id ??
    props.turn.result.outputs?.[0]?.output_id ??
    '',
);

const isUncertified = computed(() => isUncertifiedResult(selected.value.result));

const cardTitle = computed(() => {
  const title = normalized.value.spec.title?.trim();
  if (title) return humanizeClockText(title);
  const outputTitle = selectedOutput(props.turn)?.title?.trim();
  if (outputTitle) return humanizeClockText(outputTitle);
  return humanizeClockText(props.turn.question);
});

const visualChartLabel = computed(() => {
  const mark = selected.value.view?.mark ?? resolveDefaultMark(normalized.value.table, normalized.value.spec);
  return MARK_LABELS[mark] || '图表预览';
});

const totalElapsedMs = computed(() =>
  props.turn.result.elapsed_ms ??
    rawSteps.value.reduce((sum, s) => sum + (typeof s.elapsed_ms === 'number' ? s.elapsed_ms : 0), 0),
);

const formattedTotalMs = computed(() =>
  totalElapsedMs.value > 0 ? formatStepDuration(totalElapsedMs.value) : '',
);

const primaryTableTag = computed(() => {
  const actual = selected.value.result.sources?.map(s => s.name);
  if (selected.value.result.outputs?.length && actual?.length) return actual.join('、');
  const tables = props.turn.result.semantic?.tables;
  if (tables?.length) return `⊞ ${tables[0]}`;
  for (const s of rawSteps.value) {
    const found = s.tags?.find((t) => t.startsWith('⊞'));
    if (found) return found;
  }
  return '';
});

const rowCount = computed(() => {
  const fromTable = normalized.value.table.row_count || normalized.value.table.rows.length;
  if (fromTable > 0) return fromTable;
  for (const s of rawSteps.value) {
    for (const tag of s.tags ?? []) {
      const m = tag.match(/^(\d+)\s*行$/);
      if (m) return Number(m[1]);
    }
  }
  return 0;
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
  if (res.status === 'clarify' || res.intent === 'clarify') {
    return { text: '口径确认', tone: 'amber' };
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

const capsuleSource = computed<{ text: string; isTable: boolean } | null>(() => {
  if (primaryTableTag.value) {
    const suffix = rowCount.value > 0 ? ` (${rowCount.value}行)` : '';
    return { text: `${primaryTableTag.value}${suffix}`, isTable: true };
  }
  if (directBadge.value) {
    return { text: directBadge.value.text, isTable: false };
  }
  const understandStep = normalizedSteps.value.find((s) => s.stage === 'understand');
  const firstTag = understandStep?.tags?.find((t) => !t.startsWith('⊞'));
  if (firstTag) {
    return { text: firstTag, isTable: false };
  }
  if (!visual.value && rawSteps.value.some((s) => s.tags?.some((t) => t.includes('0 查库')))) {
    return { text: '0 查库', isTable: false };
  }
  return null;
});

const fullAnswer = computed(() =>
  humanizeClockText(props.turn.result.answer || selected.value.result.answer || '').trim(),
);

const cleanDirectAnswer = computed(() =>
  humanizeClockText(props.turn.result.answer || selected.value.result.answer || ''),
);

function toggleSteps() {
  manualExpanded.value = !manualExpanded.value;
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
    <!-- Stage 1: Right-aligned Apple conversational question bubble -->
    <div class="prompt-row">
      <div class="prompt-bubble" :title="turn.time ? `提问时间 ${turn.time}` : undefined">
        <p class="prompt-text">{{ turn.question }}</p>
      </div>
    </div>

    <!-- Stage 2: Reasoning & Tool Steps (Default 1-line Apple capsule -> Expanded compact step cards) -->
    <div v-if="normalizedSteps.length && (visual || turn.result.trace?.length || turn.result.plan?.length)" class="steps-row">
      <button
        v-if="!isStepsExpanded"
        type="button"
        class="steps-collapsed-pill"
        :aria-expanded="false"
        :aria-label="`展开执行记录，共 ${normalizedSteps.length} 步`"
        @click="toggleSteps"
      >
        <span class="capsule-main">
          <span class="capsule-spark" aria-hidden="true">✦</span>
          <span class="capsule-title">执行记录</span>
          <span class="pill-sep" aria-hidden="true">·</span>
          <span class="pill-count">{{ normalizedSteps.length }} 步</span>
          <template v-if="capsuleSource">
            <span class="pill-sep" aria-hidden="true">·</span>
            <span
              class="capsule-source"
              :class="{ 'pill-table': capsuleSource.isTable }"
              :title="capsuleSource.text"
            >
              {{ capsuleSource.text }}
            </span>
          </template>
          <template v-if="formattedTotalMs">
            <span class="pill-sep" aria-hidden="true">·</span>
            <span class="pill-ms">{{ formattedTotalMs }}</span>
          </template>
        </span>
        <span class="capsule-toggle">
          <span>展开</span>
          <span class="pill-caret" aria-hidden="true">▾</span>
        </span>
      </button>

      <div v-else class="steps-expanded">
        <div class="steps-expanded-bar">
          <span class="steps-bar-label">
            <span class="capsule-spark" aria-hidden="true">✦</span>
            <span>执行记录 · {{ normalizedSteps.length }} 步</span>
          </span>
          <button
            type="button"
            class="steps-collapse-btn"
            :aria-expanded="true"
            @click="toggleSteps"
          >
            <span v-if="formattedTotalMs" class="pill-ms">{{ formattedTotalMs }}</span>
            <span>收起</span>
            <span class="pill-caret" aria-hidden="true">▴</span>
          </button>
        </div>

        <ol class="step-list">
          <li
            v-for="step in normalizedSteps"
            :key="step.key"
            class="step-item"
            :class="[`status-${step.status}`, `tone-${step.meta.tone}`]"
            :title="step.detail || undefined"
          >
            <span class="step-icon" aria-hidden="true">
              <svg
                width="13.5"
                height="13.5"
                viewBox="0 0 16 16"
                fill="none"
                stroke="currentColor"
                stroke-width="1.5"
                stroke-linecap="round"
                stroke-linejoin="round"
              >
                <path v-for="(d, pIdx) in STAGE_ICON_PATHS[step.meta.iconName]" :key="pIdx" :d="d" />
              </svg>
            </span>

            <div class="step-body">
              <div class="step-head">
                <span class="step-title">{{ step.title }}</span>
                <span v-if="step.status === 'failed'" class="step-status-badge failed">失败</span>
                <span v-else-if="step.status === 'skipped'" class="step-status-badge skipped">跳过</span>
                <span v-if="step.elapsed_ms != null" class="step-ms">
                  {{ formatStepDuration(step.elapsed_ms) }}
                </span>
              </div>
              <div v-if="step.tags.length" class="step-tags">
                <span
                  v-for="(tag, tIdx) in step.tags"
                  :key="tIdx"
                  class="step-tag"
                  :class="`tag-${getTagTone(tag)}`"
                >
                  {{ tag }}
                </span>
              </div>
              <p v-if="step.detail && step.detail !== step.title && (!step.tags.length || step.status === 'failed' || step.stage === 'observe')"
                 class="step-detail" :class="{failed: step.status === 'failed'}">
                {{ step.detail }}
              </p>
            </div>
          </li>
        </ol>
      </div>
    </div>

    <!-- Stage 3: Complete Polished Answer + Inline Compact Preview -->
    <div class="output-row">
      <p v-if="turn.interrupted" role="status" class="interrupted-note">
        仅保留已核验的分项，服务器保存状态未确认。
      </p>
      <!-- Visual / Data Result Card -->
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
            <span class="trust-dot" aria-hidden="true" />
            <span>{{ dataNotice(turn.result.outputs) ||
              (isUncertified ? 'AI 生成 SQL' : selected.result.semantic?.certified ? '认证口径' : '查询记录') }}</span>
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
            <Icon name="star" :size="13" />
          </button>
        </div>

        <p v-if="fullAnswer" class="card-answer" data-testid="turn-full-answer">
          {{ fullAnswer }}
        </p>

        <InlineCompactTable
          :outputs="turn.result.outputs"
          :selected-output-id="activeOutputId"
          :table="normalized.table"
          :spec="normalized.spec"
          :disabled="disabled"
          @select-output="(outputId) => emit('pick', turn.id, outputId)"
        />

        <div v-if="selectedVisual" class="card-visual-bar">
          <MiniChartThumb
            :table="normalized.table"
            :spec="normalized.spec"
            :view="selected.view"
            :kind="selected.result.chart_type"
            :width="72"
            :height="40"
          />
          <div class="visual-meta">
            <span class="visual-kind">{{ visualChartLabel }}</span>
            <span v-if="rowCount > 0" class="visual-rows">{{ rowCount }} 行数据</span>
          </div>
          <span class="visual-cta" :class="{ active: isActive }">
            {{ isActive ? '查看图表与证据' : '展开图表' }}
          </span>
        </div>
      </div>

      <!-- Non-Visual: Direct Reply / Concept / Boundary / Clarify Card -->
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
        <p class="direct-answer">{{ cleanDirectAnswer }}</p>
      </div>
    </div>
  </article>
</template>

<style scoped>
.timeline-turn {
  display: grid;
  gap: 8px;
  padding: 2px 0 14px;
  font-family: var(--font-sans, -apple-system, BlinkMacSystemFont, 'SF Pro Text', 'PingFang SC', 'Microsoft YaHei', sans-serif);
  font-variant-numeric: tabular-nums;
}

.interrupted-note {
  margin: 0 0 8px;
  font-size: 13px;
  color: var(--ink-sub);
}

.prompt-row,
.steps-row,
.output-row {
  min-width: 0;
}

/* Stage 1: Right-aligned Apple conversational question bubble */
.prompt-row {
  display: flex;
  justify-content: flex-end;
}

.prompt-bubble {
  max-width: 88%;
  padding: 8px 13px;
  border-radius: 16px 16px 4px 16px;
  background: #eae9e2;
  color: var(--ink, #192f32);
  transition: background-color 0.16s ease, color 0.16s ease, box-shadow 0.16s ease;
}

.timeline-turn.active .prompt-bubble {
  background: var(--teal, #087c78);
  color: #fffefa;
  box-shadow: 0 2px 10px rgba(8, 124, 120, 0.18);
}

.prompt-text {
  margin: 0;
  font-size: 13px;
  line-height: 1.48;
  font-weight: 500;
  color: inherit;
  overflow-wrap: anywhere;
}

/* Stage 2A: Default collapsed 1-line Apple capsule */
.steps-collapsed-pill {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  min-height: 32px;
  padding: 5px 12px;
  border-radius: var(--radius-pill, 999px);
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  background: var(--card-bg, #fffefa);
  color: var(--ink-muted, #617575);
  font-size: 11.5px;
  line-height: 1.3;
  text-align: left;
  cursor: pointer;
  box-shadow: 0 1px 2px rgba(25, 47, 50, 0.03);
  transition: border-color 0.15s ease, background-color 0.15s ease, box-shadow 0.15s ease;
}

.steps-collapsed-pill:hover {
  border-color: rgba(8, 124, 120, 0.32);
  background: #f8fbf9;
  box-shadow: 0 2px 6px rgba(8, 124, 120, 0.07);
}

.steps-collapsed-pill:hover .capsule-toggle {
  color: var(--teal, #087c78);
}

.steps-collapsed-pill:focus-visible {
  outline: 2px solid var(--teal, #087c78);
  outline-offset: 2px;
}

.capsule-main {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 5px;
  overflow: hidden;
  white-space: nowrap;
}

.capsule-spark {
  color: var(--teal, #087c78);
  font-size: 11px;
  line-height: 1;
  flex-shrink: 0;
}

.capsule-title {
  font-weight: 600;
  color: var(--ink-sub, #3d5250);
  flex-shrink: 0;
}

.pill-sep {
  color: rgba(25, 47, 50, 0.24);
  flex-shrink: 0;
}

.pill-count {
  color: var(--ink-sub, #3d5250);
  font-weight: 500;
  flex-shrink: 0;
}

.capsule-source {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--ink-muted, #617575);
}

.pill-table {
  color: #42597a;
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
  font-size: 11px;
  font-weight: 600;
}

.pill-ms {
  color: var(--ink-muted, #617575);
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
  font-size: 11px;
  flex-shrink: 0;
}

.capsule-toggle {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  flex-shrink: 0;
  font-size: 11.5px;
  font-weight: 500;
  color: var(--ink-muted, #617575);
  transition: color 0.15s ease;
}

.pill-caret {
  font-size: 10px;
  line-height: 1;
}

/* Stage 2B: Expanded Apple-polished step cards */
.steps-expanded {
  display: grid;
  gap: 6px;
  animation: steps-expand-in 160ms cubic-bezier(0.22, 1, 0.36, 1) both;
}

@keyframes steps-expand-in {
  from {
    opacity: 0;
    transform: translateY(-4px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

.steps-expanded-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 2px 3px 0;
}

.steps-bar-label {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--ink-sub, #3d5250);
}

.steps-collapse-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 8px;
  min-height: 22px;
  border-radius: var(--radius-pill, 999px);
  border: 1px solid transparent;
  background: transparent;
  color: var(--ink-muted, #617575);
  font-size: 11.5px;
  font-weight: 500;
  cursor: pointer;
  transition: background-color 0.15s ease, color 0.15s ease;
}

.steps-collapse-btn:hover {
  background: var(--teal-soft, rgba(8, 124, 120, 0.09));
  color: var(--teal, #087c78);
}

.steps-collapse-btn:focus-visible {
  outline: 2px solid var(--teal, #087c78);
  outline-offset: 2px;
}

.step-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 6px;
}

.step-item {
  display: flex;
  align-items: flex-start;
  gap: 9px;
  padding: 7px 10px;
  border-radius: 12px;
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  background: var(--card-bg, #fffefa);
  box-shadow: 0 1px 2px rgba(25, 47, 50, 0.03);
}

.step-item.status-failed {
  border-color: rgba(217, 56, 41, 0.28);
  background: #fff9f6;
}

.step-item.status-skipped {
  opacity: 0.76;
}

.step-icon {
  width: 24px;
  height: 24px;
  border-radius: 7px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  background: var(--surface-subtle, #f0efe9);
  color: var(--ink-sub, #3d5250);
}

.step-item.tone-teal .step-icon {
  background: var(--teal-soft, rgba(8, 124, 120, 0.09));
  color: var(--teal, #087c78);
}

.step-item.tone-slate .step-icon {
  background: var(--slate-soft, rgba(91, 107, 130, 0.10));
  color: var(--slate, #5b6b82);
}

.step-item.tone-blue .step-icon {
  background: rgba(59, 114, 196, 0.10);
  color: #3567b3;
}

.step-item.tone-green .step-icon {
  background: rgba(52, 199, 89, 0.12);
  color: #1f8a42;
}

.step-item.tone-amber .step-icon {
  background: var(--amber-soft, rgba(178, 106, 30, 0.10));
  color: var(--amber, #b26a1e);
}

.step-item.status-failed .step-icon {
  background: var(--fault-bg, rgba(255, 59, 48, 0.10));
  color: var(--fault-ink, #d93829);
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
  font-size: 12.5px;
  font-weight: 600;
  color: var(--ink, #192f32);
  line-height: 1.3;
  letter-spacing: -0.005em;
}

.step-item.status-failed .step-title {
  color: var(--fault-ink, #d93829);
}

.step-status-badge {
  font-size: 10px;
  padding: 1px 6px;
  border-radius: var(--radius-pill, 999px);
  font-weight: 600;
  line-height: 1.35;
}

.step-status-badge.failed {
  background: var(--fault-bg, rgba(255, 59, 48, 0.10));
  color: var(--fault-ink, #d93829);
}

.step-status-badge.skipped {
  background: var(--surface-subtle, #f0efe9);
  color: var(--ink-muted, #617575);
}

.step-ms {
  margin-left: auto;
  font-size: 11px;
  color: var(--ink-muted, #617575);
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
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
  padding: 2px 8px;
  border-radius: var(--radius-pill, 999px);
  font-size: 11px;
  line-height: 1.35;
  border: 1px solid transparent;
  max-width: 100%;
  overflow-wrap: anywhere;
}

.step-tag.tag-table {
  color: #42597a;
  background: var(--slate-soft, rgba(91, 107, 130, 0.09));
  border-color: rgba(91, 107, 130, 0.18);
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
  font-weight: 600;
}

.step-tag.tag-slot {
  color: var(--ink-sub, #3d5250);
  background: var(--surface-subtle, #f0efe9);
  border-color: var(--rule-soft, rgba(25, 47, 50, 0.07));
}

.step-tag.tag-teal {
  color: #076c68;
  background: var(--teal-soft, rgba(8, 124, 120, 0.09));
  border-color: rgba(8, 124, 120, 0.18);
}

.step-tag.tag-amber {
  color: var(--amber, #b26a1e);
  background: var(--amber-soft, rgba(178, 106, 30, 0.09));
  border-color: rgba(178, 106, 30, 0.20);
  font-weight: 500;
}

.step-detail {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.42;
  color: var(--ink-muted, #617575);
  overflow-wrap: anywhere;
}

.step-detail.failed {
  color: var(--fault-ink, #d93829);
}

/* Stage 3A: Visual / Data Result Card */
.result-card {
  display: grid;
  gap: 10px;
  padding: 12px 13px;
  border-radius: var(--radius-subcard, 14px);
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  background: var(--card-bg, #fffefa);
  box-shadow: var(--shadow-card, 0 1px 2px rgba(25, 47, 50, 0.04), 0 6px 20px rgba(25, 47, 50, 0.04));
  cursor: pointer;
  transition: border-color 0.16s ease, box-shadow 0.16s ease, background-color 0.16s ease;
}

.result-card:hover:not(.disabled):not(.selected) {
  border-color: rgba(8, 124, 120, 0.34);
  box-shadow: 0 2px 6px rgba(25, 47, 50, 0.05), 0 8px 22px rgba(25, 47, 50, 0.05);
}

.result-card:focus-visible {
  outline: 2px solid var(--teal, #087c78);
  outline-offset: 2px;
}

.result-card.selected {
  border: 2px solid var(--teal, #087c78);
  padding: 11px 12px;
  background: var(--card-bg, #fffefa);
  box-shadow:
    0 0 0 3px var(--teal-ring, rgba(8, 124, 120, 0.16)),
    0 4px 14px rgba(8, 124, 120, 0.08);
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

.card-answer {
  margin: 0;
  font-size: 13.5px;
  line-height: 1.65;
  color: var(--ink, #173d46);
  white-space: pre-line;
  overflow-wrap: anywhere;
}

.card-visual-bar {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 6px 8px;
  border-radius: 10px;
  border: 1px solid var(--rule-soft, rgba(25, 47, 50, 0.06));
  background: var(--surface-subtle, #edf4f4);
  min-width: 0;
}

.visual-meta {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
  flex: 1;
}

.visual-kind {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink, #173d46);
}

.visual-rows {
  font-size: 11px;
  color: var(--ink-muted, #586e75);
}

.visual-cta {
  flex-shrink: 0;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--ink-sub, #385961);
  white-space: nowrap;
}

.visual-cta.active {
  color: var(--teal, #007873);
}

.card-title {
  flex: 1;
  min-width: 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--ink, #192f32);
  letter-spacing: -0.01em;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.trust-badge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
  font-size: 10.5px;
  font-weight: 500;
  padding: 1.5px 7px;
  border-radius: var(--radius-pill, 999px);
  line-height: 1.35;
}

.trust-dot {
  width: 5.5px;
  height: 5.5px;
  border-radius: 50%;
  flex-shrink: 0;
}

.trust-badge.certified {
  color: #076c68;
  background: var(--teal-soft, rgba(8, 124, 120, 0.09));
}

.trust-badge.certified .trust-dot {
  background: var(--apple-green, #34c759);
}

.trust-badge.ai-sql {
  color: var(--amber, #b26a1e);
  background: var(--amber-soft, rgba(178, 106, 30, 0.10));
}

.trust-badge.ai-sql .trust-dot {
  background: #e5851a;
}

.fav-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  padding: 0;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--ink-muted, #617575);
  opacity: 0.65;
  flex-shrink: 0;
  cursor: pointer;
  transition: opacity 0.15s ease, background-color 0.15s ease, color 0.15s ease;
}

.result-card:hover .fav-btn,
.result-card.selected .fav-btn,
.fav-btn.saved,
.fav-btn:focus-visible {
  opacity: 1;
}

.fav-btn:hover {
  background: var(--surface-subtle, #f0efe9);
  color: var(--amber, #b26a1e);
}

.fav-btn:focus-visible {
  outline: 2px solid var(--teal, #087c78);
  outline-offset: 1px;
}

.fav-btn.saved {
  color: #d4891c;
}

.fav-btn.saved :deep(svg) {
  fill: #f4c65d;
}

/* Stage 3B: Direct Reply / Concept / Boundary Card */
.direct-bubble {
  display: grid;
  gap: 6px;
  padding: 10px 13px;
  border-radius: var(--radius-subcard, 14px);
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  background: var(--card-bg, #fffefa);
  box-shadow: var(--shadow-card, 0 1px 2px rgba(25, 47, 50, 0.04), 0 6px 20px rgba(25, 47, 50, 0.04));
  cursor: pointer;
  transition: border-color 0.16s ease, box-shadow 0.16s ease, background-color 0.16s ease;
}

.direct-bubble:hover:not(.disabled):not(.selected) {
  border-color: rgba(8, 124, 120, 0.32);
}

.direct-bubble:focus-visible {
  outline: 2px solid var(--teal, #087c78);
  outline-offset: 2px;
}

.direct-bubble.selected {
  border: 2px solid var(--teal, #087c78);
  padding: 9px 12px;
  box-shadow: 0 0 0 3px var(--teal-ring, rgba(8, 124, 120, 0.16));
}

.direct-bubble.boundary {
  border-color: rgba(178, 106, 30, 0.25);
  background: #fffbf2;
}

.direct-bubble.disabled {
  cursor: default;
  opacity: 0.85;
}

.direct-head {
  display: flex;
  align-items: center;
  gap: 6px;
}

.direct-speaker {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12px;
  font-weight: 600;
  color: var(--teal, #087c78);
}

.direct-badge {
  font-size: 10.5px;
  padding: 1.5px 7px;
  border-radius: var(--radius-pill, 999px);
  font-weight: 500;
  line-height: 1.35;
}

.direct-badge.tone-teal {
  color: #076c68;
  background: var(--teal-soft, rgba(8, 124, 120, 0.09));
}

.direct-badge.tone-amber {
  color: var(--amber, #b26a1e);
  background: var(--amber-soft, rgba(178, 106, 30, 0.10));
}

.direct-badge.tone-slate {
  color: #42597a;
  background: var(--slate-soft, rgba(91, 107, 130, 0.10));
}

.direct-answer {
  margin: 0;
  font-size: 13px;
  line-height: 1.58;
  color: var(--ink, #192f32);
  white-space: pre-line;
  overflow-wrap: anywhere;
}

@media (prefers-reduced-motion: reduce) {
  .steps-expanded {
    animation: none;
  }
  .prompt-bubble,
  .steps-collapsed-pill,
  .capsule-toggle,
  .steps-collapse-btn,
  .result-card,
  .fav-btn,
  .direct-bubble {
    transition: none;
  }
}
</style>
