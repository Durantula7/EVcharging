<script setup lang="ts">
import type { TurnNode } from '@/stores/chatThread';
import Icon from '@/components/layout/Icon.vue';

defineProps<{
  node: TurnNode;
  depth: number;
  selected: boolean;
  disabled?: boolean;
}>();

const emit = defineEmits<{
  (e: 'open', id: string): void;
  (e: 'fork', id: string): void;
}>();
</script>

<template>
  <div
    class="turn"
    :class="{ selected, 'is-branch': depth > 0 }"
    :style="{ '--depth': String(depth) }"
  >
    <button
      type="button"
      class="turn-view"
      :disabled="disabled"
      :aria-pressed="selected"
      @click="emit('open', node.id)"
    >
      <time>{{ node.time }}</time>
      <span class="turn-q">{{ node.question }}</span>
      <Icon v-if="node.favorite" name="save" :size="12" class="turn-fav" />
      <Icon name="arrow" :size="14" />
    </button>
    <button
      type="button"
      class="fork"
      title="从此节点分叉追问"
      :disabled="disabled"
      @click="emit('fork', node.id)"
    >
      分叉
    </button>
  </div>
</template>

<style scoped>
.turn {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: center;
  gap: 4px;
  padding-left: calc(var(--depth, 0) * 14px);
  position: relative;
}
.turn.is-branch::before {
  content: '';
  position: absolute;
  left: calc(var(--depth, 0) * 14px - 8px);
  top: 4px;
  bottom: 4px;
  width: 2px;
  border-radius: 2px;
  background: #cde0db;
}
.turn-view {
  display: flex;
  align-items: center;
  gap: 7px;
  width: 100%;
  min-width: 0;
  text-align: left;
  padding: 5px 8px;
  min-height: 30px;
  border-radius: 6px;
  font-size: 13px;
  color: #425957;
}
.turn-view time {
  font-size: 11px;
  color: #607270;
  flex-shrink: 0;
}
.turn-q {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.turn-fav {
  color: #ba8a38;
  flex-shrink: 0;
}
.turn-view:hover:not(:disabled) {
  color: #087c78;
  background: #edf6f3;
}
.turn.selected .turn-view {
  color: #087c78;
  background: #e6f4f0;
  font-weight: 600;
}
.fork {
  font-size: 11px;
  padding: 3px 7px;
  min-height: 24px;
  border-radius: 5px;
  border: 1px solid #d9e0db;
  background: #fffefa;
  color: #536865;
  flex-shrink: 0;
}
.fork:hover:not(:disabled) {
  border-color: #75b9ad;
  color: #087c78;
  background: #edf6f3;
}
</style>
