<script setup lang="ts">
import { computed, nextTick, onUnmounted, ref, useId, watch } from 'vue';
import Icon from '@/components/layout/Icon.vue';

const props = withDefaults(
  defineProps<{
    open: boolean;
    title: string;
    width?: string;
    labelledBy?: string;
  }>(),
  {
    width: undefined,
    labelledBy: undefined,
  },
);

const emit = defineEmits<{
  close: [];
}>();

const fallbackId = useId();
const headingId = computed(() => props.labelledBy || fallbackId);
const dialogRef = ref<HTMLElement>();
const bodyRef = ref<HTMLElement>();
let previousFocus: HTMLElement | null = null;

function handleEscape(e: KeyboardEvent) {
  if (props.open && e.key === 'Escape') {
    e.stopPropagation();
    emit('close');
  }
}

watch(
  () => props.open,
  async (isOpen, wasOpen) => {
    if (isOpen && !wasOpen) {
      previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      window.addEventListener('keydown', handleEscape);
      await nextTick();
      const bodyFocus = bodyRef.value?.querySelector<HTMLElement>(
        'input:not(:disabled), select:not(:disabled), textarea:not(:disabled), button:not(:disabled), [tabindex]:not([tabindex="-1"])',
      );
      (bodyFocus ?? dialogRef.value)?.focus();
      return;
    }
    if (!isOpen && wasOpen) {
      window.removeEventListener('keydown', handleEscape);
      if (previousFocus && previousFocus.isConnected) {
        previousFocus.focus();
      }
      previousFocus = null;
    }
  },
  { immediate: true },
);

onUnmounted(() => {
  window.removeEventListener('keydown', handleEscape);
});
</script>

<template>
  <Transition name="dialog-pop">
    <div
      v-if="open"
      class="shade"
      @click.self="emit('close')"
      @keydown.esc.stop="emit('close')"
    >
      <div
        ref="dialogRef"
        class="dialog"
        role="dialog"
        aria-modal="true"
        :aria-labelledby="headingId"
        tabindex="-1"
        :style="width ? { maxWidth: width, width: '100%' } : undefined"
      >
        <div class="row dialog-head">
          <h2 :id="headingId">{{ title }}</h2>
          <button
            type="button"
            class="dialog-close"
            aria-label="关闭"
            @click="emit('close')"
          >
            <Icon name="close" :size="18" />
          </button>
        </div>
        <slot name="subtitle" />
        <div ref="bodyRef" class="dialog-body">
          <slot />
        </div>
      </div>
    </div>
  </Transition>
</template>

<style scoped>
.shade {
  position: fixed;
  inset: 0;
  z-index: 40;
  padding: 16px;
  background: rgba(22, 45, 47, 0.34);
  backdrop-filter: blur(2px);
  display: grid;
  place-items: center;
}

.dialog {
  width: min(685px, 100%);
  max-height: min(88dvh, 780px);
  overflow-y: auto;
  padding: 24px 26px;
  display: grid;
  gap: 16px;
  color: var(--ink, #192f32);
  border-radius: var(--radius-lg, 14px);
  background: var(--bg-card, #fffefa);
  border: 1px solid var(--line, #d9e0db);
  box-shadow: var(--shadow-popover, 0 12px 36px rgba(25, 47, 50, 0.14));
}

.dialog:focus {
  outline: none;
}

.dialog-head h2 {
  font-size: 19px;
}

.dialog-head h2::before {
  display: none;
}

.dialog-close {
  color: var(--accent, #087c78);
  padding: 6px;
  min-width: 34px;
  min-height: 34px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.dialog-body {
  display: grid;
  gap: 14px;
  min-width: 0;
}

.dialog-pop-enter-active,
.dialog-pop-leave-active {
  transition: opacity var(--dur-fast, 140ms) var(--ease-out, ease);
}

.dialog-pop-enter-active .dialog,
.dialog-pop-leave-active .dialog {
  transition: transform var(--dur-fast, 140ms) var(--ease-out, ease);
}

.dialog-pop-enter-from,
.dialog-pop-leave-to {
  opacity: 0;
}

.dialog-pop-enter-from .dialog,
.dialog-pop-leave-to .dialog {
  transform: translateY(6px) scale(0.985);
}

@media (max-width: 767px) {
  .shade {
    padding: 10px;
  }
  .dialog {
    padding: 18px;
    gap: 12px;
  }
}
</style>
