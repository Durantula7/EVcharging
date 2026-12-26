<script setup lang="ts">
import { computed } from 'vue';
import type { ChartMark, ChartSpec, ResultTable } from '@/api/models';
import { getMarkCompatibility } from '../charting/compat';

const props = defineProps<{
  table: ResultTable;
  spec: ChartSpec;
  activeMark: ChartMark;
}>();

const emit = defineEmits<{
  (e: 'select', mark: ChartMark): void;
}>();

const items = computed(() => getMarkCompatibility(props.table, props.spec));
</script>

<template>
  <div class="variant-strip" role="toolbar" aria-label="图表变体切换">
    <button
      v-for="item in items"
      :key="item.mark"
      type="button"
      class="variant-btn"
      :class="{ active: item.mark === activeMark }"
      :disabled="!item.enabled"
      :aria-pressed="item.mark === activeMark"
      :title="item.reason || item.label"
      @click="emit('select', item.mark)"
    >
      {{ item.label }}
    </button>
  </div>
</template>

<style scoped>
.variant-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin: 6px 0;
}
.variant-btn {
  font-size: 12px;
  padding: 3px 9px;
  min-height: 26px;
  border-radius: 6px;
  border: 1px solid #d9e0db;
  background: #fffefa;
  color: #425957;
  transition: background-color 0.15s ease, border-color 0.15s ease, color 0.15s ease;
}
.variant-btn:hover:not(:disabled) {
  border-color: #75b9ad;
  color: #087c78;
  background: #edf6f3;
}
.variant-btn.active {
  border-color: #087c78;
  background: #e6f4f0;
  color: #087c78;
  font-weight: 600;
}
.variant-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
  background: #f5f6f3;
  color: #7b8d8a;
}
</style>
