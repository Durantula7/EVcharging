<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import type { ChatProgress } from '@/api/models';
import ThoughtStepItem from './ThoughtStepItem.vue';

const props = defineProps<{ progress: ChatProgress[]; question?: string; live?: boolean; stages?: string[] }>();
defineEmits<{ cancel: [] }>();

type FilterKey = 'all' | 'thought' | 'route' | 'exec';
const activeFilter = ref<FilterKey>('all');

watch(
  () => props.progress.length,
  () => {
    // Keep the user's chosen filter; reset only if it points to a category with no entries.
    if (activeFilter.value === 'thought' && !props.progress.some(p => (p.kind || 'stage') === 'thought')) {
      activeFilter.value = 'all';
    }
  },
);

const running = computed(() => props.progress.filter(p => p.status === 'running').length);
const thoughtCount = computed(() => props.progress.filter(p => (p.kind || 'stage') === 'thought').length);
const routeCount = computed(() => props.progress.filter(p => (p.kind || 'stage') === 'route').length);
const execCount = computed(() =>
  props.progress.filter(p => ['plan', 'sql', 'observe', 'guard'].includes(p.kind || 'stage')).length,
);
const showFilters = computed(() =>
  props.progress.length >= 6 || thoughtCount.value > 0 || routeCount.value > 0,
);

const filterOptions = computed(() => {
  const options: Array<{ key: FilterKey; label: string }> = [
    { key: 'all', label: `全部 (${props.progress.length})` },
  ];
  if (thoughtCount.value) options.push({ key: 'thought', label: `AI 思考与推理 (${thoughtCount.value})` });
  if (routeCount.value) options.push({ key: 'route', label: `选源评分 (${routeCount.value})` });
  if (execCount.value) options.push({ key: 'exec', label: `SQL 与读取 (${execCount.value})` });
  return options;
});

function matchesFilter(item: ChatProgress, filter: FilterKey) {
  const kind = item.kind || 'stage';
  if (filter === 'all') return true;
  if (filter === 'thought') return kind === 'thought';
  if (filter === 'route') return kind === 'route';
  return ['plan', 'sql', 'observe', 'guard'].includes(kind);
}

const grouping = computed(() => {
  const byId = new Map(props.progress.map(p => [p.call_id, p] as const));
  const childrenMap: Record<string, ChatProgress[]> = {};
  const attached = new Set<string>();

  function hasCycle(startPid: string, childId: string) {
    let cursor: string | undefined = startPid;
    const seen = new Set<string>();
    for (let depth = 0; cursor && depth < 12; depth++) {
      if (cursor === childId) return true;
      if (seen.has(cursor)) return true;
      seen.add(cursor);
      cursor = byId.get(cursor)?.meta?.parent_call_id;
    }
    return false;
  }

  for (const item of props.progress) {
    const pid = item.meta?.parent_call_id;
    if (!pid || pid === item.call_id || !byId.has(pid)) continue;
    if (hasCycle(pid, item.call_id)) continue;
    (childrenMap[pid] ||= []).push(item);
    attached.add(item.call_id);
  }

  const topLevel = props.progress.filter(p => !attached.has(p.call_id));
  return { childrenMap, topLevel };
});

const visibleItems = computed(() =>
  activeFilter.value === 'all'
    ? grouping.value.topLevel
    : props.progress.filter(item => matchesFilter(item, activeFilter.value)),
);
const visibleChildrenMap = computed(() =>
  activeFilter.value === 'all' ? grouping.value.childrenMap : {},
);
</script>

<template>
  <section class="progress" :class="{live}" aria-label="执行记录与思维链">
    <p v-if="question" class="progress-question">{{ question }}</p>
    <header v-if="live">
      <span role="status">{{ running ? running + ' 项正在执行' : '正在等待结果' }}</span>
      <button type="button" @click="$emit('cancel')">停止生成</button>
    </header>

    <div v-if="showFilters && progress.length" class="trace-filters" role="group" aria-label="思维链分类筛选">
      <button
        v-for="opt in filterOptions"
        :key="opt.key"
        type="button"
        class="trace-filter-btn"
        :class="{ active: activeFilter === opt.key }"
        :data-filter="opt.key"
        :aria-pressed="activeFilter === opt.key"
        @click="activeFilter = opt.key"
      >
        {{ opt.label }}
      </button>
    </div>

    <ol v-if="visibleItems.length" class="step-list">
      <ThoughtStepItem
        v-for="item of visibleItems"
        :key="item.call_id"
        :item="item"
        :children-map="visibleChildrenMap"
        :stages="stages"
      />
    </ol>
  </section>
</template>

<style scoped>
.progress { min-width:0; overflow-wrap:anywhere; color:var(--ink-sub, #3d5250); font-size:12px; }
.live { border-radius:14px; padding:14px; background:var(--card-bg, #fffefa); border:1px solid var(--rule, rgba(25,47,50,0.12)); }
.progress-question { margin:0 0 10px; font-size:14px; color:var(--ink, #192f32); }
header { display:flex; align-items:center; justify-content:space-between; gap:8px; color:var(--teal, #087c78); }
header button { border:1px solid var(--rule, rgba(25,47,50,0.14)); border-radius:20px; color:var(--ink, #192f32); padding:6px 12px; background:transparent; cursor:pointer; }
.step-list { padding:0 0 0 6px; margin:6px 0 0; list-style:none; }

.trace-filters {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}

.trace-filter-btn {
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.12));
  border-radius: 999px;
  background: var(--card-bg, #fffefa);
  color: var(--ink-sub, #3d5250);
  font-size: 11px;
  padding: 3px 9px;
  cursor: pointer;
  transition: background-color 0.15s ease, color 0.15s ease, border-color 0.15s ease;
}

.trace-filter-btn:hover {
  border-color: rgba(8, 124, 120, 0.32);
}

.trace-filter-btn.active {
  background: rgba(8, 124, 120, 0.11);
  border-color: rgba(8, 124, 120, 0.35);
  color: var(--teal, #087c78);
  font-weight: 600;
}
</style>
