<script lang="ts">
import type { StageStep } from '@/api/models';

export type StageTone = 'teal' | 'slate' | 'amber' | 'green' | 'blue';
export type StageIconName =
  | 'compass'
  | 'grid'
  | 'shield'
  | 'bolt'
  | 'chart'
  | 'check'
  | 'sparkle'
  | 'layers'
  | 'dot';

export type StageMeta = {
  label: string;
  tone: StageTone;
  iconName: StageIconName;
};

export type TagTone = 'table' | 'amber' | 'teal' | 'slot';

export type NormalizedStep = {
  key: string;
  stage: string;
  title: string;
  meta: StageMeta;
  status: StageStep['status'];
  elapsed_ms?: number;
  detail?: string;
  tags: string[];
};

export const STAGE_ICON_PATHS: Record<StageIconName, string[]> = {
  compass: [
    'M8 14A6 6 0 1 0 8 2a6 6 0 0 0 0 12Z',
    'M10.4 5.6 9.1 9.1 5.6 10.4 6.9 6.9 10.4 5.6Z',
  ],
  grid: [
    'M2.5 4.2A1.7 1.7 0 0 1 4.2 2.5h7.6a1.7 1.7 0 0 1 1.7 1.7v7.6a1.7 1.7 0 0 1-1.7 1.7H4.2a1.7 1.7 0 0 1-1.7-1.7V4.2Z',
    'M2.5 8h11',
    'M8 2.5v11',
  ],
  layers: [
    'M8 2.4 2.5 5.3 8 8.2l5.5-2.9L8 2.4Z',
    'M2.5 8.1 8 11l5.5-2.9',
    'M2.5 10.7 8 13.6l5.5-2.9',
  ],
  shield: [
    'M8 2.2 3.2 4.2v3.7c0 3 2 5 4.8 5.9 2.8-.9 4.8-2.9 4.8-5.9V4.2L8 2.2Z',
    'M5.9 8.1 7.3 9.5 10.3 6.5',
  ],
  bolt: ['M9 2 3.8 8.8H8L7 14l5.2-6.8H8L9 2Z'],
  chart: ['M2.5 13h11', 'M4.5 13V9', 'M8 13V5.2', 'M11.5 13V7.2'],
  check: ['M3.4 8.3 6.5 11.4 12.8 4.8'],
  sparkle: ['M8 2.2 9.4 6.2 13.4 7.6 9.4 9 8 13 6.6 9 2.6 7.6 6.6 6.2 8 2.2Z'],
  dot: ['M8 10a2 2 0 1 0 0-4 2 2 0 0 0 0 4Z'],
};

export const STAGE_META: Record<string, StageMeta> = {
  understand: { iconName: 'compass', label: '意图识别与规划', tone: 'teal' },
  clarify: { iconName: 'compass', label: '口径歧义确认', tone: 'amber' },
  clarify_gate: { iconName: 'compass', label: '歧义检查', tone: 'amber' },
  route: { iconName: 'grid', label: '路由与数据源', tone: 'slate' },
  compile: { iconName: 'grid', label: '数据源与语义编译', tone: 'slate' },
  playbook: { iconName: 'layers', label: '路由与剧本编排', tone: 'amber' },
  guard: { iconName: 'shield', label: '6 关 AST 安全护栏', tone: 'blue' },
  query: { iconName: 'bolt', label: '只读查询执行', tone: 'teal' },
  execute_tools: { iconName: 'bolt', label: '工具执行', tone: 'teal' },
  analyze: { iconName: 'chart', label: '特征提取与自动选图', tone: 'slate' },
  verify: { iconName: 'check', label: '结果核验', tone: 'green' },
  present: { iconName: 'sparkle', label: '深度解读生成', tone: 'amber' },
};

export function getStageMeta(stage: string): StageMeta {
  return STAGE_META[stage] ?? { iconName: 'dot', label: stage, tone: 'slate' };
}

export function slotToClock(slot: number): string {
  const clamped = Math.max(1, Math.min(96, Math.round(slot)));
  const totalMin = (clamped - 1) * 15;
  const hh = String(Math.floor(totalMin / 60)).padStart(2, '0');
  const mm = String(totalMin % 60).padStart(2, '0');
  return `${hh}:${mm}`;
}

function normalizeClockKey(clock: string): string {
  const m = clock.trim().match(/^(\d{1,2}):(\d{2})$/);
  if (!m) return clock.trim();
  return `${m[1].padStart(2, '0')}:${m[2]}`;
}

export function formatHumanClockText(raw: string): string {
  if (!raw) return '';
  let text = raw;

  // Strip redundant parenthetical slot annotations right after an existing HH:MM (or HH:MM–HH:MM) clock string
  text = text.replace(
    /(\d{1,2}:\d{2}(?:\s*[-–—~至]\s*\d{1,2}:\d{2})?)\s*[（(]\s*(?:(?:即|对应|为)\s*)?(?:slot\s*[:=#]?\s*\d{1,2}(?:\s*[-–—~至]\s*(?:slot\s*)?\d{1,2})?|第\s*\d{1,2}(?:\s*[-–—~至]\s*\d{1,2})?\s*个?时段|时段\s*[:=#]?\s*\d{1,2}(?:\s*[-–—~至]\s*\d{1,2})?)\s*[）)]/gi,
    '$1',
  );

  // Convert slot ranges like "slot 69-80", "第 69 至 80 时段", "时段 69-80"
  text = text.replace(
    /(?:\bslot\s*[:=#]?\s*(\d{1,2})\s*[-–—~至]\s*(?:slot\s*)?(\d{1,2})\b|第\s*(\d{1,2})\s*[-–—~至]\s*(\d{1,2})\s*个?时段|(?<![0-9:])时段\s*[:=#]?\s*(\d{1,2})\s*[-–—~至]\s*(\d{1,2})\b)/gi,
    (match, s1, e1, s2, e2, s3, e3) => {
      const from = Number(s1 ?? s2 ?? s3);
      const to = Number(e1 ?? e2 ?? e3);
      if (!Number.isInteger(from) || !Number.isInteger(to) || from < 1 || to > 96) {
        return match;
      }
      if (from === 69 && to === 80) return '17:00–20:00';
      return `${slotToClock(from)}–${slotToClock(to)}`;
    },
  );

  // Convert "第 72 时段" / "第72个时段"
  text = text.replace(/第\s*(\d{1,2})\s*个?时段/g, (match, numStr) => {
    const n = Number(numStr);
    return Number.isInteger(n) && n >= 1 && n <= 96 ? slotToClock(n) : match;
  });

  // Convert "slot 72" / "slot72" / "slot=72"
  text = text.replace(/\bslot\s*[:=#]?\s*(\d{1,2})\b/gi, (match, numStr) => {
    const n = Number(numStr);
    return Number.isInteger(n) && n >= 1 && n <= 96 ? slotToClock(n) : match;
  });

  // Convert "时段 72" / "时段=72" (never matches "96 时段" or "5 时段")
  text = text.replace(/(?<![0-9:])时段\s*[:=#]?\s*(\d{1,2})\b/g, (match, numStr) => {
    const n = Number(numStr);
    return Number.isInteger(n) && n >= 1 && n <= 96 ? slotToClock(n) : match;
  });

  // Deduplicate any adjacent identical clock pair such as "17:45（17:45）" or "17:45 (17:45)"
  text = text.replace(
    /(\d{1,2}:\d{2})\s*[（(]\s*(?:(?:即|对应|为)\s*)?(\d{1,2}:\d{2})\s*[）)]/g,
    (match, firstClock: string, secondClock: string) =>
      normalizeClockKey(firstClock) === normalizeClockKey(secondClock) ? firstClock : match,
  );
  text = text.replace(
    /(\d{1,2}:\d{2}\s*[-–—~至]\s*\d{1,2}:\d{2})\s*[（(]\s*\1\s*[）)]/g,
    '$1',
  );
  text = text.replace(
    /(\d{1,2}:\d{2})\s*[，,、/]\s*(\d{1,2}:\d{2})\b/g,
    (match, firstClock: string, secondClock: string) =>
      normalizeClockKey(firstClock) === normalizeClockKey(secondClock) ? firstClock : match,
  );

  return text;
}

export function formatStepDuration(ms?: number): string {
  if (ms == null || !Number.isFinite(ms)) return '';
  if (ms >= 1000) return `${(ms / 1000).toFixed(1)}s`;
  return `${Math.round(ms)}ms`;
}

export function getTagTone(tag: string): TagTone {
  if (tag.startsWith('⊞')) return 'table';
  if (/AI|探索|剧本|故障|拦截|失败|告警|降级|自动修正|自修|边界/.test(tag)) return 'amber';
  if (/认证|受控语义|承接上轮|通过|只读|核验|DeepSeek|3-KPI|秒出|点查命中/.test(tag)) return 'teal';
  return 'slot';
}

const DATE_TAG_RE = /^20\d{2}-(\d{2}-\d{2})$/;
const ROW_COUNT_RE = /^\d+\s*行$/;

function polishSingleTag(stage: string, rawTag: string): string {
  const cleaned = formatHumanClockText(rawTag.trim());
  if (!cleaned) return '';

  if (stage === 'route' || stage === 'compile' || stage === 'playbook') {
    if (/^剧本[:：]\s*/.test(cleaned)) {
      return cleaned.replace(/^剧本[:：]\s*/, '专题剧本 · ');
    }
  }
  if (stage === 'guard') {
    if (cleaned === '白名单表校验') return '18 表白名单';
  }
  if (stage === 'query' || stage === 'execute_tools') {
    if (cleaned === 'MySQL cpw_ro') return 'cpw_ro 只读';
  }
  if (stage === 'analyze') {
    if (cleaned === '故障窗口标注') return '故障窗口 17:00–20:00';
  }
  if (stage === 'verify') {
    const passMatch = cleaned.match(/^(\d+\/\d+)\s*项通过$/);
    if (passMatch) return `${passMatch[1]} 核验通过`;
  }
  if (stage === 'present') {
    if (cleaned === 'DeepSeek 解读') return 'DeepSeek 洞察';
  }
  return cleaned;
}

function compactUnderstandTags(tags: string[], nextStageHasSemantic: boolean): string[] {
  let out = [...tags];

  // Merge date tag + spatial entity tag into "网格 125_120 · 09-07" or "浦东新区 · 09-07"
  const dateIdx = out.findIndex((t) => DATE_TAG_RE.test(t));
  if (dateIdx >= 0) {
    const mmdd = out[dateIdx].match(DATE_TAG_RE)![1];
    const entityIdx = out.findIndex(
      (t, idx) =>
        idx !== dateIdx &&
        (/^(网格|区域|街道)/.test(t) || /(?:区|镇|街道)$/.test(t)) &&
        !t.includes('·'),
    );
    if (entityIdx >= 0) {
      out[entityIdx] = `${out[entityIdx]} · ${mmdd}`;
      out.splice(dateIdx, 1);
    }
  }

  // Drop redundant planner/semantic noise when understand already has >3 tags
  if (out.length > 3) {
    out = out.filter((t) => t !== 'DeepSeek 规划');
  }
  if (nextStageHasSemantic && out.length > 2) {
    out = out.filter((t) => t !== '受控语义层');
  }

  return out;
}

export function normalizeStageSteps(steps: StageStep[]): NormalizedStep[] {
  let prevTags = new Set<string>();
  const seenRowCount = new Set<string>();

  return steps.map((step, idx) => {
    const meta = getStageMeta(step.stage);
    const title = formatHumanClockText(step.title?.trim() || meta.label);
    const detail = step.detail ? formatHumanClockText(step.detail) : undefined;

    const rawTags = (step.tags ?? [])
      .map((t) => polishSingleTag(step.stage, t))
      .filter((t): t is string => Boolean(t));

    // Within-step deduplication
    const uniqueInStep: string[] = [];
    const seenLocal = new Set<string>();
    for (const tag of rawTags) {
      const normKey = tag.replace(/\s+/g, '').toLowerCase();
      if (seenLocal.has(normKey)) continue;
      seenLocal.add(normKey);
      uniqueInStep.push(tag);
    }

    let polished = uniqueInStep;
    if (step.stage === 'understand') {
      const nextStep = steps[idx + 1];
      const nextHasSemantic = Boolean(
        nextStep &&
          (nextStep.stage === 'route' || nextStep.stage === 'compile') &&
          nextStep.tags?.some((t) => t.includes('受控语义层')),
      );
      polished = compactUnderstandTags(polished, nextHasSemantic);
    }

    // Cross-stage deduplication against immediately preceding step (and repeated row counts)
    const filtered = polished.filter((tag) => {
      if (tag.startsWith('⊞')) return true;
      const normKey = tag.replace(/\s+/g, '').toLowerCase();
      if (prevTags.has(normKey)) return false;
      if (ROW_COUNT_RE.test(tag) && seenRowCount.has(normKey)) return false;
      return true;
    });

    // Never leave a step with zero tags if it originally had tags
    const finalTags = filtered.length > 0 ? filtered : polished.slice(0, 1);

    const nextPrev = new Set<string>();
    for (const tag of finalTags) {
      const normKey = tag.replace(/\s+/g, '').toLowerCase();
      nextPrev.add(normKey);
      if (ROW_COUNT_RE.test(tag)) {
        seenRowCount.add(normKey);
      }
    }
    prevTags = nextPrev;

    return {
      key: `${step.stage}-${idx}`,
      stage: step.stage,
      title,
      meta,
      status: step.status,
      elapsed_ms: step.elapsed_ms,
      detail,
      tags: finalTags,
    };
  });
}
</script>

<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue';

const props = withDefaults(
  defineProps<{
    steps: StageStep[];
    live?: boolean;
    hasPartial?: boolean;
    question?: string;
    startedAt?: number;
  }>(),
  {
    live: false,
    hasPartial: false,
    question: '',
  },
);

const emit = defineEmits<{
  (e: 'cancel'): void;
  (e: 'abort'): void;
}>();

const elapsedSec = ref(0);
let timerId: ReturnType<typeof setInterval> | null = null;
let originMs = Date.now();

function stopTimer() {
  if (timerId !== null) {
    clearInterval(timerId);
    timerId = null;
  }
}

function startTimer() {
  stopTimer();
  originMs =
    typeof props.startedAt === 'number' && props.startedAt > 0 ? props.startedAt : Date.now();
  elapsedSec.value = Math.max(0, (Date.now() - originMs) / 1000);
  timerId = setInterval(() => {
    elapsedSec.value = Math.max(0, (Date.now() - originMs) / 1000);
  }, 100);
}

watch(
  () => [props.live, props.startedAt] as const,
  ([isLive]) => {
    if (isLive) {
      startTimer();
    } else {
      stopTimer();
    }
  },
  { immediate: true },
);

onUnmounted(() => {
  stopTimer();
});

const formattedElapsed = computed(() => `${elapsedSec.value.toFixed(1)}s`);

const displaySteps = computed<NormalizedStep[]>(() => {
  if (props.live && props.steps.length === 0) {
    return [
      {
        key: 'init-understand',
        stage: 'understand',
        title: '意图识别与规划',
        meta: getStageMeta('understand'),
        status: 'running',
        detail: '正在解析问题意图与上下文…',
        tags: [],
      },
    ];
  }
  return normalizeStageSteps(props.steps);
});

function onCancel() {
  emit('cancel');
  emit('abort');
}
</script>

<template>
  <div class="stage-progress" :class="{ live }" :role="live ? 'status' : undefined" aria-live="polite">
    <!-- User question bubble echoing settled active turn style -->
    <div v-if="live && question" class="live-prompt-row">
      <div class="live-prompt-bubble">
        <p class="live-prompt-text">{{ question }}</p>
      </div>
    </div>

    <!-- Streaming header bar -->
    <div v-if="live" class="working-bar">
      <span class="working-status">
        <span class="working-spinner" aria-hidden="true" />
        <span class="working-label">推理与工具链路</span>
        <span class="working-sep" aria-hidden="true">·</span>
        <span class="working-time">{{ formattedElapsed }}</span>
      </span>
      <button type="button" class="cancel-btn" @click="onCancel">取消</button>
    </div>

    <!-- Compact Apple-polished step cards -->
    <ol class="stage-rail">
      <li
        v-for="item in displaySteps"
        :key="item.key"
        class="stage-node"
        :class="[`status-${item.status}`, `tone-${item.meta.tone}`]"
        :title="item.detail || undefined"
      >
        <span class="node-icon" :class="{ pulsing: item.status === 'running' }" aria-hidden="true">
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
            <path v-for="(d, pIdx) in STAGE_ICON_PATHS[item.meta.iconName]" :key="pIdx" :d="d" />
          </svg>
        </span>

        <div class="node-body">
          <div class="node-head">
            <span class="node-title">{{ item.title }}</span>
            <span v-if="item.status === 'failed'" class="node-status-badge failed">失败</span>
            <span v-else-if="item.status === 'skipped'" class="node-status-badge skipped">跳过</span>
            <small v-if="item.elapsed_ms != null && item.status !== 'running'" class="node-ms">
              {{ formatStepDuration(item.elapsed_ms) }}
            </small>
            <small v-else-if="item.status === 'running'" class="node-running-label">
              <span class="running-dot" aria-hidden="true" />
              执行中
            </small>
          </div>

          <div v-if="item.tags.length" class="node-tags">
            <span
              v-for="(tag, tIdx) in item.tags"
              :key="tIdx"
              class="node-tag"
              :class="`tag-${getTagTone(tag)}`"
            >
              {{ tag }}
            </span>
          </div>
          <p v-else-if="item.detail" class="node-detail">{{ item.detail }}</p>
          <p v-if="item.status === 'failed' && item.tags.length && item.detail" class="node-detail failed">
            {{ item.detail }}
          </p>
        </div>
      </li>
    </ol>

    <div v-if="live && hasPartial" class="partial-hint">
      <span class="partial-dot" aria-hidden="true" />
      <span>图表已生成，正在撰写深度解读…</span>
    </div>
  </div>
</template>

<style scoped>
.stage-progress {
  position: relative;
  display: grid;
  gap: 8px;
  font-family: var(--font-sans, -apple-system, BlinkMacSystemFont, 'SF Pro Text', 'PingFang SC', 'Microsoft YaHei', sans-serif);
  font-variant-numeric: tabular-nums;
}

.stage-progress.live {
  padding: 2px 0 6px;
}

/* Active user question bubble (matches settled active turn) */
.live-prompt-row {
  display: flex;
  justify-content: flex-end;
}

.live-prompt-bubble {
  max-width: 88%;
  padding: 8px 13px;
  border-radius: 16px 16px 4px 16px;
  background: var(--teal, #087c78);
  color: #fffefa;
  box-shadow: 0 2px 10px rgba(8, 124, 120, 0.18);
}

.live-prompt-text {
  margin: 0;
  font-size: 13px;
  line-height: 1.48;
  font-weight: 500;
  color: #fffefa;
  overflow-wrap: anywhere;
}

/* Streaming bar with live timer + Apple pill Cancel button */
.working-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 2px 2px 0;
}

.working-status {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 11.5px;
  color: var(--ink-muted, #617575);
}

.working-spinner {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--teal, #087c78);
  box-shadow: 0 0 0 3px var(--teal-soft, rgba(8, 124, 120, 0.11));
  animation: apple-pulse 1.5s ease-in-out infinite;
}

.working-label {
  font-weight: 600;
  color: var(--ink-sub, #3d5250);
}

.working-sep {
  color: var(--ink-muted, #617575);
  opacity: 0.6;
}

.working-time {
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
  font-size: 11px;
  font-weight: 600;
  color: var(--teal, #087c78);
}

.cancel-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 2px 10px;
  min-height: 24px;
  border-radius: var(--radius-pill, 999px);
  border: 1px solid var(--rule-strong, rgba(25, 47, 50, 0.14));
  background: var(--card-bg, #fffefa);
  color: var(--fault-ink, #d93829);
  font-size: 11.5px;
  font-weight: 500;
  cursor: pointer;
  transition: background-color 0.15s ease, border-color 0.15s ease;
}

.cancel-btn:hover {
  background: var(--fault-bg, rgba(255, 59, 48, 0.08));
  border-color: rgba(217, 56, 41, 0.35);
}

.cancel-btn:focus-visible {
  outline: 2px solid var(--teal, #087c78);
  outline-offset: 2px;
}

/* Compact Apple step cards (identical visual grammar to AgentTimelineTurn expanded cards) */
.stage-rail {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 6px;
}

.stage-node {
  display: flex;
  align-items: flex-start;
  gap: 9px;
  padding: 7px 10px;
  border-radius: 12px;
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  background: var(--card-bg, #fffefa);
  box-shadow: 0 1px 2px rgba(25, 47, 50, 0.03);
  transition: border-color 0.18s ease, box-shadow 0.18s ease, background-color 0.18s ease;
}

.stage-node.status-running {
  border-color: rgba(8, 124, 120, 0.36);
  background: var(--card-bg, #fffefa);
  box-shadow: 0 0 0 2.5px var(--teal-soft, rgba(8, 124, 120, 0.09)), 0 2px 8px rgba(8, 124, 120, 0.07);
}

.stage-node.status-failed {
  border-color: rgba(217, 56, 41, 0.28);
  background: #fff9f6;
}

.stage-node.status-skipped {
  opacity: 0.76;
}

.node-icon {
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

.stage-node.tone-teal .node-icon {
  background: var(--teal-soft, rgba(8, 124, 120, 0.09));
  color: var(--teal, #087c78);
}

.stage-node.tone-slate .node-icon {
  background: var(--slate-soft, rgba(91, 107, 130, 0.10));
  color: var(--slate, #5b6b82);
}

.stage-node.tone-blue .node-icon {
  background: rgba(59, 114, 196, 0.10);
  color: #3567b3;
}

.stage-node.tone-green .node-icon {
  background: rgba(52, 199, 89, 0.12);
  color: #1f8a42;
}

.stage-node.tone-amber .node-icon {
  background: var(--amber-soft, rgba(178, 106, 30, 0.10));
  color: var(--amber, #b26a1e);
}

.stage-node.status-failed .node-icon {
  background: var(--fault-bg, rgba(255, 59, 48, 0.10));
  color: var(--fault-ink, #d93829);
}

.node-icon.pulsing {
  animation: icon-breathe 1.6s ease-in-out infinite;
}

.node-body {
  flex: 1;
  min-width: 0;
  display: grid;
  gap: 4px;
}

.node-head {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.node-title {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--ink, #192f32);
  line-height: 1.3;
  letter-spacing: -0.005em;
}

.status-failed .node-title {
  color: var(--fault-ink, #d93829);
}

.node-status-badge {
  font-size: 10px;
  padding: 1px 6px;
  border-radius: var(--radius-pill, 999px);
  font-weight: 600;
  line-height: 1.35;
}

.node-status-badge.failed {
  background: var(--fault-bg, rgba(255, 59, 48, 0.10));
  color: var(--fault-ink, #d93829);
}

.node-status-badge.skipped {
  background: var(--surface-subtle, #f0efe9);
  color: var(--ink-muted, #617575);
}

.node-ms {
  margin-left: auto;
  font-size: 11px;
  color: var(--ink-muted, #617575);
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
  flex-shrink: 0;
}

.node-running-label {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 11px;
  font-weight: 600;
  color: var(--teal, #087c78);
  flex-shrink: 0;
}

.running-dot {
  width: 5.5px;
  height: 5.5px;
  border-radius: 50%;
  background: var(--teal, #087c78);
  animation: apple-pulse 1.3s ease-in-out infinite;
}

.node-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.node-tag {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: var(--radius-pill, 999px);
  font-size: 11px;
  line-height: 1.35;
  border: 1px solid transparent;
  overflow-wrap: anywhere;
}

.node-tag.tag-table {
  color: #42597a;
  background: var(--slate-soft, rgba(91, 107, 130, 0.09));
  border-color: rgba(91, 107, 130, 0.18);
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
  font-weight: 600;
}

.node-tag.tag-slot {
  color: var(--ink-sub, #3d5250);
  background: var(--surface-subtle, #f0efe9);
  border-color: var(--rule-soft, rgba(25, 47, 50, 0.07));
}

.node-tag.tag-teal {
  color: #076c68;
  background: var(--teal-soft, rgba(8, 124, 120, 0.09));
  border-color: rgba(8, 124, 120, 0.18);
}

.node-tag.tag-amber {
  color: var(--amber, #b26a1e);
  background: var(--amber-soft, rgba(178, 106, 30, 0.09));
  border-color: rgba(178, 106, 30, 0.20);
  font-weight: 500;
}

.node-detail {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.42;
  color: var(--ink-muted, #617575);
  overflow-wrap: anywhere;
}

.node-detail.failed {
  color: var(--fault-ink, #d93829);
}

/* Partial visual ready banner */
.partial-hint {
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 7px 11px;
  border-radius: 12px;
  border: 1px solid rgba(8, 124, 120, 0.20);
  background: var(--teal-soft, rgba(8, 124, 120, 0.09));
  color: var(--teal, #087c78);
  font-size: 12px;
  font-weight: 500;
}

.partial-dot {
  width: 6.5px;
  height: 6.5px;
  border-radius: 50%;
  background: var(--teal, #087c78);
  flex-shrink: 0;
  animation: apple-pulse 1.3s ease-in-out infinite;
}

@keyframes apple-pulse {
  0%,
  100% {
    opacity: 1;
    transform: scale(1);
  }
  50% {
    opacity: 0.42;
    transform: scale(0.8);
  }
}

@keyframes icon-breathe {
  0%,
  100% {
    box-shadow: 0 0 0 0 rgba(8, 124, 120, 0.22);
  }
  50% {
    box-shadow: 0 0 0 4px rgba(8, 124, 120, 0);
  }
}

@media (prefers-reduced-motion: reduce) {
  .working-spinner,
  .node-icon.pulsing,
  .running-dot,
  .partial-dot {
    animation: none;
  }

  .stage-node,
  .cancel-btn {
    transition: none;
  }
}
</style>
