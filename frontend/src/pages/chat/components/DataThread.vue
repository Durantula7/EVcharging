<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue';
import type { TurnNode } from '@/stores/chatThread';
import ThreadNodeItem from './ThreadNode.vue';

const props = defineProps<{
  nodes: TurnNode[];
  activeId: string;
  disabled?: boolean;
}>();

const emit = defineEmits<{
  (e: 'open', id: string): void;
  (e: 'fork', id: string): void;
}>();

const expanded = ref(false);
const isWide = ref(false);
let mql: MediaQueryList | undefined;

function updateWide(matches: boolean) {
  isWide.value = matches;
}

function onMediaChange(e: MediaQueryListEvent) {
  updateWide(e.matches);
}

onMounted(() => {
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    mql = window.matchMedia('(min-width: 1440px)');
    updateWide(mql.matches);
    mql.addEventListener?.('change', onMediaChange);
  }
});

onUnmounted(() => {
  mql?.removeEventListener?.('change', onMediaChange);
});

const treeItems = computed(() => {
  const idSet = new Set(props.nodes.map((n) => n.id));
  const depthMap = new Map<string, number>();
  return props.nodes.map((node) => {
    const depth =
      node.parentId && idSet.has(node.parentId)
        ? Math.min((depthMap.get(node.parentId) ?? 0) + 1, 4)
        : 0;
    depthMap.set(node.id, depth);
    return { node, depth };
  });
});

function onSummaryClick() {
  if (!isWide.value) {
    expanded.value = !expanded.value;
  }
}
</script>

<template>
  <aside v-if="nodes.length" class="data-thread" aria-label="数据脉络">
    <details class="conversation-log" :open="isWide || expanded">
      <summary @click.prevent="onSummaryClick">
        <span class="summary-wide">数据脉络 · {{ nodes.length }} 轮</span>
        <span class="summary-compact">本次对话 · {{ nodes.length }} 轮</span>
      </summary>
      <div class="thread-list">
        <ThreadNodeItem
          v-for="item in treeItems"
          :key="item.node.id"
          :node="item.node"
          :depth="item.depth"
          :selected="item.node.id === activeId"
          :disabled="disabled"
          @open="emit('open', $event)"
          @fork="emit('fork', $event)"
        />
      </div>
    </details>
  </aside>
</template>

<style scoped>
.data-thread {
  min-width: 0;
  min-height: 0;
  background: #faf9f5;
  border-top: 1px solid #d9e0db;
  padding: 0 var(--gutter, 18px);
}
.conversation-log {
  font-size: 13px;
  color: #536865;
}
.conversation-log[open] {
  padding-bottom: 8px;
}
summary {
  cursor: pointer;
  padding: 8px 0;
  color: #435b58;
  font-weight: 500;
  list-style: none;
}
summary::-webkit-details-marker {
  display: none;
}
.summary-wide {
  display: none;
}
.thread-list {
  display: grid;
  gap: 4px;
}
@media (min-width: 1440px) {
  .data-thread {
    border-top: none;
    border-left: 1px solid #d9e0db;
    padding: 12px 14px;
    overflow-y: auto;
    background: #f7f8f4;
  }
  summary {
    cursor: default;
    padding: 0 0 10px;
    margin-bottom: 8px;
    border-bottom: 1px solid #d9e0db;
    font-size: 13px;
    font-weight: 600;
    color: #294a47;
  }
  .summary-wide {
    display: inline;
  }
  .summary-compact {
    display: none;
  }
}
</style>
