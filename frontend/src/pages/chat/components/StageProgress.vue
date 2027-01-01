<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import type { ChatProgress } from '@/api/models';
import MacroStageCard from './MacroStageCard.vue';

const props = defineProps<{ progress: ChatProgress[]; question?: string; live?: boolean; stages?: string[] }>();
defineEmits<{ cancel: [] }>();

type FilterKey = 'all' | 'thought' | 'route' | 'exec';
const activeFilter = ref<FilterKey>('all');

watch(
  () => props.progress.length,
  () => {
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
    { key: 'all', label: `全部 ${props.progress.length}` },
  ];
  if (thoughtCount.value) options.push({ key: 'thought', label: `AI 思考 ${thoughtCount.value}` });
  if (routeCount.value) options.push({ key: 'route', label: `选源评分 ${routeCount.value}` });
  if (execCount.value) options.push({ key: 'exec', label: `SQL 与读取 ${execCount.value}` });
  return options;
});

function matchesFilter(item: ChatProgress, filter: FilterKey) {
  const kind = item.kind || 'stage';
  if (filter === 'all') return true;
  if (filter === 'thought') return kind === 'thought';
  if (filter === 'route') return kind === 'route';
  return ['plan', 'sql', 'observe', 'guard'].includes(kind);
}

function isBackboneStage(item: ChatProgress) {
  const kind = item.kind || 'stage';
  return kind === 'tool' || (kind === 'stage' && item.actor !== 'runtime');
}

const grouping = computed(() => {
  const byId = new Map(props.progress.map(p => [p.call_id, p] as const));
  const directChildren: Record<string, ChatProgress[]> = {};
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

  let lastBackboneId: string | undefined;
  for (const item of props.progress) {
    const pid = item.meta?.parent_call_id;
    if (pid && pid !== item.call_id && byId.has(pid) && !hasCycle(pid, item.call_id)) {
      (directChildren[pid] ||= []).push(item);
      attached.add(item.call_id);
      continue;
    }
    if (!isBackboneStage(item)) {
      if (lastBackboneId) {
        // System/runtime notes, unparented thoughts and reads belong to the current stage.
        (directChildren[lastBackboneId] ||= []).push(item);
        attached.add(item.call_id);
        continue;
      }
    } else {
      lastBackboneId = item.call_id;
    }
  }

  // Flatten all descendants under each top-level card so nested groups never create bullet soup.
  const descendantsMap: Record<string, ChatProgress[]> = {};
  const collect = (id: string, seen: Set<string>): ChatProgress[] => {
    const out: ChatProgress[] = [];
    for (const child of directChildren[id] || []) {
      if (seen.has(child.call_id)) continue;
      seen.add(child.call_id);
      out.push(child, ...collect(child.call_id, seen));
    }
    return out;
  };

  const topLevel = props.progress.filter(p => !attached.has(p.call_id));
  for (const item of topLevel) {
    descendantsMap[item.call_id] = collect(item.call_id, new Set([item.call_id]));
  }

  const stepNumbers: Record<string, number> = {};
  let n = 0;
  for (const item of topLevel) {
    const kind = item.kind || 'stage';
    if (kind !== 'thought' && kind !== 'route') stepNumbers[item.call_id] = ++n;
  }

  return { descendantsMap, topLevel, stepNumbers };
});

const visibleItems = computed(() =>
  activeFilter.value === 'all'
    ? grouping.value.topLevel
    : props.progress.filter(item => matchesFilter(item, activeFilter.value)),
);
</script>

<template>
  <section class="progress" :class="{live}" aria-label="思维链主流程">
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

    <ol v-if="visibleItems.length" class="step-list macro-list" :class="{ 'is-filtered': activeFilter !== 'all' }">
      <MacroStageCard
        v-for="item of visibleItems"
        :key="item.call_id"
        :item="item"
        :children="activeFilter === 'all' ? (grouping.descendantsMap[item.call_id] || []) : []"
        :stages="stages"
        :step-index="activeFilter === 'all' ? grouping.stepNumbers[item.call_id] : undefined"
      />
    </ol>
  </section>
</template>

<style scoped>
.progress { min-width:0; overflow-wrap:anywhere; color:var(--ink-sub, #3d5250); font-size:12px; }
.live { border-radius:16px; padding:14px 14px 10px; background:rgba(255,254,250,0.7); border:1px solid rgba(25,47,50,0.09); }
.progress-question { margin:0 0 10px; font-size:14px; color:var(--ink, #192f32); font-weight:600; }
header { display:flex; align-items:center; justify-content:space-between; gap:8px; color:var(--teal, #087c78); margin-bottom:8px; }
header button { border:1px solid rgba(25,47,50,0.14); border-radius:20px; color:var(--ink, #192f32); padding:5px 12px; background:transparent; cursor:pointer; font-size:12px; }

.step-list { padding:0; margin:10px 0 0; list-style:none; }
.macro-list.is-filtered { display:grid; gap:8px; }

/* Segmented filter control instead of heavy outlined pills */
.trace-filters {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 2px;
  margin-top: 6px;
  padding: 3px;
  border-radius: 10px;
  background: rgba(25, 47, 50, 0.05);
}

.trace-filter-btn {
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--ink-muted, #617575);
  font-size: 11.5px;
  line-height: 1.4;
  padding: 4px 11px;
  cursor: pointer;
  transition: background-color 0.15s ease, color 0.15s ease, box-shadow 0.15s ease;
}

.trace-filter-btn:hover {
  color: var(--ink, #192f32);
}

.trace-filter-btn.active {
  background: #ffffff;
  color: var(--ink, #192f32);
  font-weight: 600;
  box-shadow: 0 1px 3px rgba(20, 42, 42, 0.08);
}

@media (prefers-reduced-motion: reduce) {
  .trace-filter-btn { transition: none; }
}
</style>
