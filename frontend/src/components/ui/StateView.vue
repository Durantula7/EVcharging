<script setup lang="ts">
import { computed } from 'vue';
import Icon from '@/components/layout/Icon.vue';

const props = withDefaults(
  defineProps<{
    state: 'loading' | 'empty' | 'error';
    message?: string;
    retryLabel?: string;
    compact?: boolean;
  }>(),
  {
    message: undefined,
    retryLabel: '重试',
    compact: false,
  },
);

const emit = defineEmits<{
  retry: [];
}>();

const resolvedMessage = computed(() => {
  if (props.message) return props.message;
  if (props.state === 'loading') return '正在加载数据…';
  if (props.state === 'error') return '数据加载失败，请稍后重试';
  return '当前范围暂无数据';
});
</script>

<template>
  <div
    class="state-view"
    :class="['state-' + state, { compact }]"
    :role="state === 'error' ? 'alert' : 'status'"
    :aria-live="state === 'loading' ? 'polite' : undefined"
  >
    <span v-if="state === 'loading'" class="state-spinner" aria-hidden="true" />
    <Icon v-else-if="state === 'error'" name="alert" :size="compact ? 18 : 22" class="state-icon" />
    <Icon v-else name="grid" :size="compact ? 18 : 22" class="state-icon" />

    <p class="state-message">{{ resolvedMessage }}</p>

    <button
      v-if="state === 'error'"
      type="button"
      class="state-retry"
      @click="emit('retry')"
    >
      {{ retryLabel }}
    </button>
    <slot v-else-if="state === 'empty'" name="action" />
  </div>
</template>

<style scoped>
.state-view {
  display: grid;
  justify-items: center;
  align-content: center;
  text-align: center;
  gap: 12px;
  padding: 24px 18px;
  min-height: 112px;
  border-radius: var(--radius-md, 10px);
  color: var(--ink-muted, #617575);
}

.state-view.compact {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: center;
  min-height: 0;
  padding: 10px 14px;
  gap: 10px;
  text-align: left;
}

.state-error {
  color: var(--danger, #c63b2b);
  background: var(--danger-soft, rgba(198, 59, 43, 0.08));
  border: 1px solid rgba(198, 59, 43, 0.22);
}

.state-message {
  font-size: var(--text-base, 14px);
  line-height: 1.5;
  overflow-wrap: anywhere;
}

.state-view.compact .state-message {
  font-size: var(--text-sm, 13px);
}

.state-icon {
  flex-shrink: 0;
  opacity: 0.85;
}

.state-spinner {
  width: 20px;
  height: 20px;
  border-radius: 50%;
  border: 2px solid var(--border-strong, rgba(25, 47, 50, 0.18));
  border-top-color: var(--accent, #087c78);
  animation: state-spin 0.8s linear infinite;
  flex-shrink: 0;
}

.state-view.compact .state-spinner {
  width: 16px;
  height: 16px;
}

.state-retry {
  padding: 5px 14px;
  font-size: var(--text-sm, 13px);
  font-weight: 600;
  color: var(--danger, #c63b2b);
  background: var(--bg-card, #fffefa);
  border: 1px solid rgba(198, 59, 43, 0.28);
  border-radius: var(--radius-sm, 6px);
}

.state-retry:not(:disabled):hover {
  background: #fdece8;
  color: #a12c1f;
}

@keyframes state-spin {
  to {
    transform: rotate(360deg);
  }
}
</style>
