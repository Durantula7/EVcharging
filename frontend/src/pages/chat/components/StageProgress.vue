<script setup lang="ts">
import { computed } from 'vue';
import type { StageStep } from '@/api/models';

const props = withDefaults(
  defineProps<{
    steps: StageStep[];
    live?: boolean;
  }>(),
  { live: false },
);

const emit = defineEmits<{
  (e: 'abort'): void;
}>();

const STAGE_LABELS: Record<string, string> = {
  understand: '意图理解',
  clarify_gate: '歧义检查',
  clarify: '歧义检查',
  route: '路径规划',
  compile: '语义编译',
  playbook: '剧本编排',
  guard: '安全护栏',
  query: '取数执行',
  execute_tools: '工具执行',
  analyze: '指标分析',
  verify: '结果核验',
  present: '结论生成',
};

const CANONICAL_7 = ['understand', 'compile', 'guard', 'query', 'analyze', 'verify', 'present'];

type DisplayStep = {
  stage: string;
  label: string;
  status: StageStep['status'] | 'waiting';
  elapsed_ms?: number;
  detail?: string;
};

const displaySteps = computed<DisplayStep[]>(() => {
  const byStage = new Map(props.steps.map((s) => [s.stage, s]));

  if (!props.live) {
    return props.steps.map((s) => ({
      stage: s.stage,
      label: STAGE_LABELS[s.stage] || s.stage,
      status: s.status,
      elapsed_ms: s.elapsed_ms,
      detail: s.detail,
    }));
  }

  const out: DisplayStep[] = [];
  const seen = new Set<string>();

  for (const s of props.steps) {
    seen.add(s.stage);
    out.push({
      stage: s.stage,
      label: STAGE_LABELS[s.stage] || s.stage,
      status: s.status,
      elapsed_ms: s.elapsed_ms,
      detail: s.detail,
    });
  }

  const hasCompileOrPlaybook = seen.has('compile') || seen.has('playbook');
  const hasQuery = seen.has('query') || seen.has('execute_tools');

  for (const stage of CANONICAL_7) {
    if (seen.has(stage)) continue;
    if (stage === 'compile' && hasCompileOrPlaybook) continue;
    if (stage === 'query' && hasQuery) continue;
    if (byStage.has(stage)) continue;
    out.push({
      stage,
      label: STAGE_LABELS[stage] || stage,
      status: 'waiting',
    });
  }

  return out;
});

function statusText(status: DisplayStep['status']): string {
  switch (status) {
    case 'running':
      return '进行中';
    case 'ok':
      return '完成';
    case 'failed':
      return '失败';
    case 'skipped':
      return '跳过';
    default:
      return '等待';
  }
}
</script>

<template>
  <div class="stage-progress" :class="{ live }">
    <div v-if="live" class="stage-header">
      <span>执行链路进度</span>
      <button type="button" class="abort-btn" @click="emit('abort')">取消</button>
    </div>
    <ol class="stage-list">
      <li
        v-for="item in displaySteps"
        :key="item.stage"
        class="stage-item"
        :class="'status-' + item.status"
      >
        <span class="stage-dot" aria-hidden="true" />
        <span class="stage-name">{{ item.label }}</span>
        <span class="stage-badge">{{ statusText(item.status) }}</span>
        <small v-if="item.elapsed_ms != null && item.status !== 'waiting'" class="stage-ms">
          {{ Math.round(item.elapsed_ms) }} ms
        </small>
        <span v-if="item.detail" class="stage-detail">{{ item.detail }}</span>
      </li>
    </ol>
  </div>
</template>

<style scoped>
.stage-progress {
  margin-top: 8px;
}
.stage-progress.live {
  padding: 10px 12px;
  border: 1px solid #d9e0db;
  border-radius: 8px;
  background: #faf9f5;
}
.stage-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
  font-size: 12px;
  font-weight: 600;
  color: #425957;
}
.abort-btn {
  font-size: 12px;
  padding: 2px 8px;
  border: 1px solid #d9e0db;
  border-radius: 5px;
  color: #99462c;
  background: #fffefa;
}
.abort-btn:hover {
  background: #fdf2ee;
  border-color: #ce6744;
}
.stage-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 5px;
}
.stage-item {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: #536865;
}
.stage-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #c5d5d0;
  flex-shrink: 0;
}
.stage-name {
  font-weight: 600;
  color: #294a47;
}
.stage-badge {
  font-size: 11px;
  padding: 0 6px;
  border-radius: 999px;
  background: #eef2ef;
  color: #566b69;
}
.stage-ms {
  font-size: 11px;
  color: #6b7b7a;
}
.stage-detail {
  color: #607270;
  overflow-wrap: anywhere;
}
.status-running .stage-dot {
  background: #087c78;
}
.status-running .stage-badge {
  background: #e2f3ef;
  color: #087c78;
}
.status-ok .stage-dot {
  background: #1d8f75;
}
.status-ok .stage-badge {
  background: #eaf7f2;
  color: #155d5c;
}
.status-failed .stage-dot {
  background: #ce6744;
}
.status-failed .stage-name,
.status-failed .stage-detail {
  color: #a7492f;
}
.status-failed .stage-badge {
  background: #fdece7;
  color: #a7492f;
  font-weight: 600;
}
.status-skipped .stage-dot {
  background: #b9c3c0;
}
.status-waiting {
  opacity: 0.65;
}
</style>
