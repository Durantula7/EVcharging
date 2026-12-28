<script setup lang="ts">
import { computed } from 'vue';
import type { ChatOutput } from '@/api/models';
import { sourceModes } from '../evidence';

const props = defineProps<{
  outputs: ChatOutput[];
  selected: ChatOutput;
  busy: boolean;
  overview?: string;
}>();
defineEmits<{ select: [key: string] }>();

const states = {ok: '已完成', empty: '无记录', unavailable: '不可用', out_of_range: '超出范围', insufficient: '证据不足'};
const methods: Record<string, string> = {
  template: '标准模板',
  semantic: '语义编译',
  model_sql: '模型 SQL',
  lookup: '工具点查',
  tool_lookup: '工具点查',
  analysis: '证据分析',
  unknown: '未记录查询方式',
};
const sources = computed(() => {
  return [...new Set(props.selected.sources.map(s => [sourceModes[s.mode] ?? s.mode, s.name].join(' · ')))].join(' / ');
});
const summary = computed(() => {
  const parts = props.outputs.map(item => {
    if (item.status !== 'ok') return item.title + states[item.status];
    const f = item.facts;
    if (item.output_id === 'comparison' && typeof f?.change_pct === 'number') {
      return `${f.common_count ? '共同网格' : '实测负荷'}较前 ${f.days} 天同期${f.direction} ${Math.abs(f.change_pct).toFixed(2)}%`;
    }
    if (item.output_id === 'risk' && typeof f?.overload_count === 'number') {
      const horizon = Number(item.window?.horizon ?? 1);
      const unit = horizon === 1 ? '网格' : '网格时段';
      const prefix = horizon === 1 ? '下一时段' : `未来 ${horizon} 段`;
      const queueCount = typeof f.queue_count === 'number' ? f.queue_count : 0;
      const overloadText = f.overload_count ? `预计 ${f.overload_count} 个${unit}过载` : '未预测到过载';
      return queueCount ? `${prefix}${overloadText}、${queueCount} 个${unit}排队` : `${prefix}${overloadText}`;
    }
    return item.title + states.ok;
  });
  return parts.length ? parts.join('，') + '。' : props.overview;
});
</script>

<template>
  <section class="output-summary" aria-label="本轮结果" aria-live="polite">
    <p v-if="busy" class="overview">已返回 {{ outputs.length }} 项，其他任务仍在执行</p>
    <p v-else-if="outputs.length > 1" class="overview">{{ summary }}</p>
    <div v-if="outputs.length > 1" class="choices" role="group" aria-label="选择分项结果">
      <button v-for="item of outputs" :key="item.output_id" type="button"
        :aria-pressed="selected.output_id === item.output_id" :data-output="item.output_id"
        @click="$emit('select', item.output_id)">
        {{ item.title }} <small :class="{warn: item.status !== 'ok'}">{{ states[item.status] }}</small>
      </button>
    </div>
    <div class="result-meta">
      <span class="method-pill">{{ methods[selected.query_method] ?? selected.query_method }}</span>
      <span class="origin" :title="sources">{{ sources || '无读取记录' }}</span>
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
.method-pill { color: var(--teal); font-weight: 600; }
.origin { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
button:focus-visible { outline: 2px solid var(--teal); outline-offset: -2px; }
@media(max-width: 500px) {
  .choices { gap: 10px; }
  .choices button { font-size: 13px; }
  .overview { font-size: 13px; }
}
</style>
