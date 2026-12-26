<script setup lang="ts">
import type { ChatMode } from '@/api/models';

defineProps<{
  mode: ChatMode;
  disabled?: boolean;
  isBoundary?: boolean;
}>();

const emit = defineEmits<{
  (e: 'change', mode: ChatMode): void;
  (e: 'reask-explore'): void;
}>();
</script>

<template>
  <div class="mode-toggle-wrap">
    <div class="mode-toggle" role="group" aria-label="问数模式切换">
      <button
        type="button"
        :class="{ active: mode === 'strict' }"
        :aria-pressed="mode === 'strict'"
        :disabled="disabled"
        title="严谨模式：仅使用受控语义层与分析剧本"
        @click="emit('change', 'strict')"
      >
        严谨
      </button>
      <button
        type="button"
        :class="{ active: mode === 'explore' }"
        :aria-pressed="mode === 'explore'"
        :disabled="disabled"
        title="探索模式：允许模型生成自由 SQL（结果标注未认证）"
        @click="emit('change', 'explore')"
      >
        探索
      </button>
    </div>
    <button
      v-if="isBoundary"
      type="button"
      class="reask-explore-btn"
      :disabled="disabled"
      @click="emit('reask-explore')"
    >
      用探索模式重问
    </button>
  </div>
</template>

<style scoped>
.mode-toggle-wrap {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.mode-toggle {
  display: inline-flex;
  padding: 2px;
  border-radius: 7px;
  border: 1px solid #d9e0db;
  background: #f5f7f4;
}
.mode-toggle button {
  font-size: 12px;
  padding: 2px 9px;
  min-height: 24px;
  border-radius: 5px;
  color: #536865;
}
.mode-toggle button.active {
  background: #fffefa;
  color: #087c78;
  font-weight: 600;
  box-shadow: 0 1px 2px rgba(25, 47, 50, 0.08);
}
.reask-explore-btn {
  font-size: 12px;
  padding: 3px 9px;
  min-height: 26px;
  border-radius: 6px;
  border: 1px solid #e6c697;
  background: #fff7ea;
  color: #965b18;
}
.reask-explore-btn:hover:not(:disabled) {
  background: #fdecd2;
}
</style>
