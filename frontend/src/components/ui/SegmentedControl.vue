<script setup lang="ts" generic="T extends string | number">
import { ref } from 'vue';

export interface SegmentOption<V extends string | number = string> {
  value: V;
  label: string;
  disabled?: boolean;
  title?: string;
  dot?: string;
}

const props = withDefaults(
  defineProps<{
    modelValue: T;
    options: ReadonlyArray<SegmentOption<T>>;
    role?: 'group' | 'tablist';
    ariaLabel?: string;
    size?: 'sm' | 'md';
  }>(),
  {
    role: 'group',
    ariaLabel: undefined,
    size: 'md',
  },
);

const emit = defineEmits<{
  'update:modelValue': [value: T];
}>();

const buttons = ref<HTMLButtonElement[]>([]);

function selectOption(opt: SegmentOption<T>) {
  if (opt.disabled) return;
  emit('update:modelValue', opt.value);
}

function onKeyDown(e: KeyboardEvent, currentIndex: number) {
  const enabledIndices = props.options
    .map((o, idx) => (o.disabled ? -1 : idx))
    .filter((idx) => idx >= 0);
  if (!enabledIndices.length) return;

  const pos = enabledIndices.indexOf(currentIndex);
  let nextPos = pos;

  if (e.key === 'ArrowRight' || e.key === 'ArrowDown') {
    nextPos = (pos + 1) % enabledIndices.length;
  } else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') {
    nextPos = (pos - 1 + enabledIndices.length) % enabledIndices.length;
  } else if (e.key === 'Home') {
    nextPos = 0;
  } else if (e.key === 'End') {
    nextPos = enabledIndices.length - 1;
  } else {
    return;
  }

  e.preventDefault();
  const targetIdx = enabledIndices[nextPos];
  const targetOpt = props.options[targetIdx];
  if (targetOpt) {
    emit('update:modelValue', targetOpt.value);
    buttons.value[targetIdx]?.focus();
  }
}
</script>

<template>
  <div
    class="seg-control"
    :class="'seg-' + size"
    :role="role"
    :aria-label="ariaLabel"
  >
    <button
      v-for="(opt, idx) in options"
      :key="String(opt.value)"
      ref="buttons"
      type="button"
      class="seg-btn"
      :class="{ active: modelValue === opt.value }"
      :role="role === 'tablist' ? 'tab' : undefined"
      :aria-selected="role === 'tablist' ? modelValue === opt.value : undefined"
      :aria-pressed="role === 'group' ? modelValue === opt.value : undefined"
      :disabled="opt.disabled"
      :title="opt.title"
      @click="selectOption(opt)"
      @keydown="onKeyDown($event, idx)"
    >
      <i v-if="opt.dot" class="seg-dot" :style="{ background: opt.dot }" aria-hidden="true" />
      <span>{{ opt.label }}</span>
    </button>
  </div>
</template>

<style scoped>
.seg-control {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 3px;
  border-radius: var(--radius-md, 10px);
  background: var(--bg-subtle, #eef2ef);
  border: 1px solid var(--border-hairline, rgba(25, 47, 50, 0.1));
  max-width: 100%;
}

.seg-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 5px 12px;
  min-height: 30px;
  border-radius: 7px;
  font-size: var(--text-sm, 13px);
  font-weight: 500;
  color: var(--ink-muted, #617575);
  white-space: nowrap;
  transition:
    background-color var(--dur-fast, 140ms) var(--ease-out, ease),
    color var(--dur-fast, 140ms) var(--ease-out, ease),
    box-shadow var(--dur-fast, 140ms) var(--ease-out, ease);
}

.seg-sm .seg-btn {
  padding: 3px 10px;
  min-height: 26px;
  font-size: var(--text-xs, 12px);
}

.seg-btn:not(:disabled):hover {
  background: rgba(255, 254, 250, 0.65);
  color: var(--ink, #192f32);
}

.seg-btn.active,
.seg-btn.active:not(:disabled):hover {
  background: var(--bg-card, #fffefa);
  color: var(--accent, #087c78);
  font-weight: 600;
  box-shadow: var(--shadow-sm, 0 1px 2px rgba(25, 47, 50, 0.06));
}

.seg-btn:disabled {
  opacity: 0.45;
}

.seg-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex-shrink: 0;
}
</style>
