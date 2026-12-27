<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue';
import type { StageStep } from '@/api/models';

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

const STAGE_META: Record<string, { icon: string; label: string }> = {
  understand: { icon: '🧭', label: '意图识别与规划' },
  clarify_gate: { icon: '🧭', label: '歧义检查' },
  clarify: { icon: '🧭', label: '口径歧义确认' },
  route: { icon: '⊞', label: '路由与数据源' },
  compile: { icon: '⊞', label: '数据源与语义编译' },
  playbook: { icon: '⊞', label: '路由与剧本编排' },
  guard: { icon: '🛡️', label: '6 关 AST 安全护栏' },
  query: { icon: '⚡', label: '只读查询执行' },
  execute_tools: { icon: '⚡', label: '工具执行' },
  analyze: { icon: '📊', label: '特征提取与自动选图' },
  verify: { icon: '✓', label: '结果核验' },
  present: { icon: '✨', label: '深度解读生成' },
};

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
  originMs = typeof props.startedAt === 'number' && props.startedAt > 0 ? props.startedAt : Date.now();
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

type RenderStep = {
  key: string;
  stage: string;
  title: string;
  icon: string;
  status: StageStep['status'];
  elapsed_ms?: number;
  detail?: string;
  tags: string[];
};

const displaySteps = computed<RenderStep[]>(() => {
  if (props.live && props.steps.length === 0) {
    return [
      {
        key: 'init-understand',
        stage: 'understand',
        title: '意图识别与规划',
        icon: '🧭',
        status: 'running',
        detail: '正在解析问题意图与上下文…',
        tags: [],
      },
    ];
  }

  return props.steps.map((s, idx) => {
    const meta = STAGE_META[s.stage] ?? { icon: '•', label: s.stage };
    return {
      key: `${s.stage}-${idx}`,
      stage: s.stage,
      title: s.title?.trim() || meta.label,
      icon: meta.icon,
      status: s.status,
      elapsed_ms: s.elapsed_ms,
      detail: s.detail,
      tags: s.tags ?? [],
    };
  });
});

function formatMs(ms?: number): string {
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

function onCancel() {
  emit('cancel');
  emit('abort');
}
</script>

<template>
  <div class="stage-progress" :class="{ live }" :role="live ? 'status' : undefined">
    <!-- Optional Prompt Node when rendered directly as the pending timeline item -->
    <div v-if="live && question" class="live-prompt-row">
      <span class="live-prompt-dot" aria-hidden="true" />
      <div class="live-prompt-card">
        <span class="live-prompt-role">提问</span>
        <p class="live-prompt-text">{{ question }}</p>
      </div>
    </div>

    <ol class="stage-rail">
      <li
        v-for="item in displaySteps"
        :key="item.key"
        class="stage-node"
        :class="'status-' + item.status"
        :title="item.detail || undefined"
      >
        <span class="node-marker" aria-hidden="true">
          <template v-if="item.status === 'ok'">✓</template>
          <template v-else-if="item.status === 'failed'">!</template>
          <template v-else-if="item.status === 'skipped'">–</template>
          <span v-else class="pulse-core" />
        </span>

        <div class="node-content">
          <div class="node-head">
            <span class="node-icon" aria-hidden="true">{{ item.icon }}</span>
            <span class="node-title">{{ item.title }}</span>
            <small v-if="item.elapsed_ms != null && item.status !== 'running'" class="node-ms">
              {{ formatMs(item.elapsed_ms) }}
            </small>
            <small v-else-if="item.status === 'running'" class="node-running-label">执行中</small>
          </div>

          <div v-if="item.tags.length" class="node-tags">
            <span
              v-for="(tag, tIdx) in item.tags"
              :key="tIdx"
              class="node-tag"
              :class="`tag-${tagTone(tag)}`"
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

    <div v-if="live" class="working-bar">
      <span class="working-status">
        <span class="working-spinner" aria-hidden="true" />
        <span class="working-label">working...</span>
        <span class="working-time">{{ formattedElapsed }}</span>
      </span>
      <button type="button" class="cancel-btn" @click="onCancel">取消</button>
    </div>
  </div>
</template>

<style scoped>
.stage-progress {
  position: relative;
  font-variant-numeric: tabular-nums;
}

.stage-progress.live {
  display: grid;
  gap: 8px;
  padding: 10px 11px;
  border: 1px solid #cfe0da;
  border-radius: 10px;
  background: #f6f8f6;
}

/* Optional Prompt Node inside live pending card */
.live-prompt-row {
  position: relative;
  padding-left: 24px;
}

.live-prompt-dot {
  position: absolute;
  left: 3px;
  top: 9px;
  width: 10px;
  height: 10px;
  border-radius: 50%;
  background: #087c78;
  box-shadow: 0 0 0 2px #e5f3ef;
}

.live-prompt-card {
  background: #e7f3f0;
  border: 1px solid #c5dfd9;
  border-radius: 9px;
  padding: 7px 10px;
}

.live-prompt-role {
  display: block;
  font-size: 10.5px;
  font-weight: 600;
  color: #466360;
  margin-bottom: 2px;
}

.live-prompt-text {
  margin: 0;
  font-size: 13px;
  line-height: 1.48;
  color: #192f32;
  font-weight: 500;
  overflow-wrap: anywhere;
}

/* Vertical 2px Rail */
.stage-rail {
  position: relative;
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 7px;
}

.stage-rail::before {
  content: '';
  position: absolute;
  left: 7px;
  top: 10px;
  bottom: 10px;
  width: 2px;
  background: #d5dfda;
  border-radius: 1px;
}

.stage-node {
  position: relative;
  padding-left: 24px;
  min-width: 0;
}

.node-marker {
  position: absolute;
  left: 0;
  top: 6px;
  width: 16px;
  height: 16px;
  border-radius: 50%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 10px;
  font-weight: 700;
  line-height: 1;
  background: #fffefa;
  border: 1.5px solid #b6c8c3;
  color: #536865;
  z-index: 1;
}

.status-ok .node-marker {
  background: #e6f5f1;
  border-color: #087c78;
  color: #087c78;
}

.status-running .node-marker {
  background: #e4f5f1;
  border-color: #087c78;
}

.pulse-core {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #087c78;
  animation: rail-pulse 1.3s ease-in-out infinite;
}

.status-failed .node-marker {
  background: #fdece7;
  border-color: #ce6744;
  color: #a7492f;
}

.status-skipped .node-marker {
  background: #f1f4f2;
  border-color: #c1ccc8;
  color: #7c908d;
}

.node-content {
  display: grid;
  gap: 4px;
  padding: 5px 9px;
  border-radius: 8px;
  border: 1px solid #e1e8e4;
  background: #fffefa;
}

.stage-progress:not(.live) .node-content {
  padding: 4px 8px;
  background: #faf9f5;
}

.status-running .node-content {
  border-color: #88c5bc;
  background: #f2faf8;
}

.status-failed .node-content {
  border-color: #e6bfb2;
  background: #fdf6f3;
}

.status-skipped .node-content {
  opacity: 0.8;
}

.node-head {
  display: flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
}

.node-icon {
  font-size: 11px;
  line-height: 1;
  flex-shrink: 0;
}

.node-title {
  font-size: 12px;
  font-weight: 600;
  color: #243f3e;
  line-height: 1.35;
}

.status-failed .node-title {
  color: #a7492f;
}

.node-ms {
  margin-left: auto;
  font-size: 11px;
  color: #687c7a;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  flex-shrink: 0;
}

.node-running-label {
  margin-left: auto;
  font-size: 10.5px;
  font-weight: 600;
  color: #087c78;
  flex-shrink: 0;
}

.node-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.node-tag {
  display: inline-flex;
  align-items: center;
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 11px;
  line-height: 1.4;
  border: 1px solid transparent;
  overflow-wrap: anywhere;
}

.node-tag.tag-table {
  color: #465f8f;
  background: #edf2fa;
  border-color: #cdd8ec;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-weight: 600;
}

.node-tag.tag-slot {
  color: #4a6382;
  background: #f2f5f9;
  border-color: #dae2ec;
}

.node-tag.tag-teal {
  color: #087c78;
  background: #e9f6f3;
  border-color: #c2e1da;
}

.node-tag.tag-amber {
  color: #a3521e;
  background: #fdf3ea;
  border-color: #eccaa6;
  font-weight: 500;
}

.node-detail {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.45;
  color: #5d7270;
  overflow-wrap: anywhere;
}

.node-detail.failed {
  color: #a7492f;
}

/* Partial ready hint */
.partial-hint {
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 6px 9px;
  margin-left: 24px;
  border-radius: 8px;
  border: 1px solid #c3e2dc;
  background: #eaf6f3;
  color: #0e6763;
  font-size: 12px;
  font-weight: 500;
}

.partial-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #087c78;
  flex-shrink: 0;
  animation: rail-pulse 1.3s ease-in-out infinite;
}

/* Bottom Data Formulator working... X.Xs status bar */
.working-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding-top: 6px;
  border-top: 1px solid #dde5e0;
  font-size: 12px;
}

.working-status {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: #435c59;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}

.working-spinner {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: #087c78;
  animation: rail-pulse 1.1s ease-in-out infinite;
}

.working-label {
  color: #3b5856;
  font-weight: 500;
}

.working-time {
  color: #087c78;
  font-weight: 600;
}

.cancel-btn {
  font-size: 12px;
  padding: 2px 9px;
  min-height: 24px;
  border: 1px solid #d9e0db;
  border-radius: 6px;
  color: #99462c;
  background: #fffefa;
}

.cancel-btn:hover {
  background: #fdf2ee;
  border-color: #ce6744;
  color: #99462c;
}

@keyframes rail-pulse {
  0%,
  100% {
    opacity: 1;
    transform: scale(1);
  }
  50% {
    opacity: 0.45;
    transform: scale(0.78);
  }
}
</style>
