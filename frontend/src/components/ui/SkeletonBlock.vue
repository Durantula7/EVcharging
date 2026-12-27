<script setup lang="ts">
import { computed } from 'vue';

const props = withDefaults(
  defineProps<{
    variant?: 'line' | 'card' | 'chart';
    lines?: number;
    height?: string;
  }>(),
  {
    variant: 'line',
    lines: 3,
    height: undefined,
  },
);

const lineCount = computed(() => Math.max(1, props.lines));
</script>

<template>
  <div
    class="skeleton"
    :class="'skeleton-' + variant"
    :style="height ? { minHeight: height } : undefined"
    aria-hidden="true"
  >
    <template v-if="variant === 'card'">
      <span class="sk-bar sk-short" />
      <span class="sk-bar sk-tall" />
      <span class="sk-bar sk-mid" />
    </template>
    <template v-else-if="variant === 'chart'">
      <div class="sk-chart-bars">
        <span style="height: 36%" />
        <span style="height: 62%" />
        <span style="height: 48%" />
        <span style="height: 82%" />
        <span style="height: 58%" />
        <span style="height: 74%" />
      </div>
    </template>
    <template v-else>
      <span
        v-for="idx in lineCount"
        :key="idx"
        class="sk-bar"
        :class="{ 'sk-tail': lineCount > 1 && idx === lineCount }"
      />
    </template>
  </div>
</template>

<style scoped>
.skeleton {
  display: grid;
  gap: 10px;
  width: 100%;
}

.sk-bar {
  display: block;
  height: 13px;
  border-radius: var(--radius-sm, 6px);
  background: linear-gradient(90deg, var(--bg-subtle, #eef2ef) 0%, #e4ebe6 50%, var(--bg-subtle, #eef2ef) 100%);
  background-size: 200% 100%;
  animation: sk-shimmer 1.6s ease-in-out infinite;
}

.sk-short {
  width: 42%;
  height: 12px;
}

.sk-tall {
  width: 68%;
  height: 26px;
}

.sk-mid {
  width: 54%;
  height: 11px;
}

.sk-tail {
  width: 68%;
}

.skeleton-card {
  padding: 14px 16px;
  border-radius: var(--radius-md, 10px);
  border: 1px solid var(--border-hairline, rgba(25, 47, 50, 0.1));
  background: var(--bg-card, #fffefa);
  gap: 10px;
}

.skeleton-chart {
  min-height: 140px;
  padding: 16px;
  border-radius: var(--radius-md, 10px);
  background: var(--bg-rail, #f7f6f1);
  border: 1px solid var(--border-hairline, rgba(25, 47, 50, 0.08));
  align-content: end;
}

.sk-chart-bars {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  align-items: end;
  gap: 10px;
  height: 92px;
}

.sk-chart-bars span {
  display: block;
  border-radius: 4px 4px 0 0;
  background: linear-gradient(180deg, #dce5df 0%, var(--bg-subtle, #eef2ef) 100%);
  animation: sk-shimmer 1.6s ease-in-out infinite;
}

@keyframes sk-shimmer {
  0% {
    background-position: 200% 0;
  }
  100% {
    background-position: -200% 0;
  }
}
</style>
