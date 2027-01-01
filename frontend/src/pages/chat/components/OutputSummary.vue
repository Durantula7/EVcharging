<script setup lang="ts">
import { OUTPUT_STATUS_LABELS as states } from '../resultStatus';
import { computed } from 'vue';
import type { ChatOutput } from '@/api/models';
import { outputLabel, provenanceBadge, queryMethodInfo } from '../evidence';

const props = defineProps<{
  outputs: ChatOutput[];
  selected: ChatOutput;
  busy: boolean;
  canReference?: boolean;
}>();
defineEmits<{ select: [key: string]; reference: [] }>();

const methodInfo = computed(() => queryMethodInfo(props.selected.query_method));
const sources = computed(() => {
  const sources = props.selected.sources?.length ? props.selected.sources
    : props.selected.evidence?.map(item => ({name: item.actual_source, mode: item.mode})) ?? [];
  return [...new Set(sources.map(s => {
    const evidence = props.selected.evidence?.find(e => e.actual_source === s.name);
    return [provenanceBadge(props.selected, s.mode, evidence?.expected_source), s.name].join(' · ');
  }))].join(' / ');
});
</script>

<template>
  <section class="output-summary" aria-label="本轮结果" aria-live="polite">
    <p v-if="busy" class="overview">已返回 {{ outputs.length }} 项</p>
    <div v-if="outputs.length > 1" class="choices" role="group" aria-label="选择分项结果">
      <button v-for="item of outputs" :key="item.result_id" type="button"
        :aria-pressed="selected.result_id === item.result_id" :data-output="item.result_id"
        @click="$emit('select', item.result_id)">
        {{ outputLabel(item, outputs) }} <small :class="{warn: item.status !== 'ok'}">{{ states[item.status] }}</small>
      </button>
    </div>
    <div class="result-meta">
      <span v-if="outputs.length === 1 && selected.status !== 'ok'" class="warn">{{ states[selected.status] }}</span>
      <span
        class="method-pill"
        :class="`tone-${methodInfo.tone}`"
        :title="methodInfo.description"
        data-testid="query-method-badge"
      >{{ methodInfo.label }}</span>
      <span class="origin" :title="sources">{{ sources || '无读取记录' }}</span>
      <button v-if="canReference && ['ok','partial','empty'].includes(selected.status)" type="button"
        class="reference" @click="$emit('reference')">基于此结果追问</button>
    </div>
  </section>
</template>

<style scoped>
.output-summary { flex: none; padding: 12px clamp(14px, 2vw, 24px) 10px; background: var(--card-bg);
  border-bottom: 1px solid var(--rule); }
.overview { margin: 0 0 6px; font-size: 15px; font-weight: 600; line-height: 1.55; }
.choices, .result-meta { display: flex; align-items: center; gap: 14px; }
.choices { overflow-x: auto; margin-bottom: 9px; border-bottom: 1px solid var(--rule); }
.choices button { flex: none; padding: 8px 2px; font-weight: 600; font-size: 14px;
  color: var(--ink-sub); border-bottom: 3px solid transparent; }
.choices button[aria-pressed=true] { color: var(--teal); border-bottom-color: currentColor; }
.choices small { font-weight: 400; font-size: 11px; }
.warn { color: #a2571e; }
.result-meta { font-size: 12px; color: var(--ink-sub); gap: 10px; white-space: nowrap; }
.method-pill {
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 999px;
  font-weight: 600;
  line-height: 1.35;
}
.method-pill.tone-teal { color: var(--teal); background: rgba(8, 124, 120, 0.10); }
.method-pill.tone-amber { color: var(--amber, #B26A1E); background: rgba(178, 106, 30, 0.12); }
.method-pill.tone-blue { color: #2f5f93; background: rgba(47, 95, 147, 0.10); }
.method-pill.tone-neutral { color: var(--ink-sub); background: rgba(25, 47, 50, 0.07); }
.reference { flex:none; color:var(--teal); font-weight:600; padding:5px 0; }
.origin { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
button:focus-visible { outline: 2px solid var(--teal); outline-offset: -2px; }
@media(max-width: 500px) {
  .choices { gap: 10px; }
  .choices button { font-size: 13px; }
  .overview { font-size: 13px; }
}
</style>
