<script setup lang="ts">
import { ref, watch } from 'vue';
import type { PauseState } from '@/stores/chatThread';
import Icon from '@/components/layout/Icon.vue';

const props = defineProps<{
  pause: PauseState;
  busy?: boolean;
}>();

const emit = defineEmits<{
  (e: 'resume', choice: { choiceId?: string; text?: string }): void;
  (e: 'cancel'): void;
}>();

const freeText = ref('');

watch(
  () => props.pause.turnId,
  () => {
    freeText.value = '';
  },
);

function submitFreeText() {
  const text = freeText.value.trim();
  if (!text || props.busy) return;
  emit('resume', { text });
  freeText.value = '';
}
</script>

<template>
  <section class="pause-panel" role="region" aria-label="澄清确认">
    <div class="pause-head">
      <div class="pause-title">
        <Icon name="help" :size="16" />
        <strong>需要确认您的查询意图</strong>
        <span v-if="pause.mode">{{ pause.mode === 'strict' ? '严格' : '自动' }}</span>
      </div>
      <span v-if="pause.clarify.reason" class="pause-reason">{{ pause.clarify.reason }}</span>
    </div>

    <p v-if="pause.question" class="pause-reason">{{ pause.question }}</p>
    <p class="pause-question">{{ pause.clarify.question }}</p>

    <div v-if="pause.clarify.options?.length" class="pause-options">
      <button
        v-for="opt in pause.clarify.options"
        :key="opt.id"
        type="button"
        class="pause-chip"
        :disabled="busy"
        :title="opt.hint || opt.label"
        @click="emit('resume', { choiceId: opt.id })"
      >
        <span>{{ opt.label }}</span>
        <small v-if="opt.hint">{{ opt.hint }}</small>
      </button>
    </div>

    <form
      v-if="pause.clarify.allow_free_text !== false"
      class="pause-free"
      @submit.prevent="submitFreeText"
    >
      <input
        v-model="freeText"
        type="text"
        maxlength="200"
        :disabled="busy"
        aria-label="补充说明"
        placeholder="或输入补充条件（如：18点 / 浦东新区）…"
      />
      <button type="submit" class="pause-submit" :disabled="busy || !freeText.trim()">
        确认
      </button>
    </form>

    <div class="pause-actions">
      <button
        v-if="pause.clarify.slot !== 'parent_output_id'"
        type="button"
        class="default-continue"
        :disabled="busy"
        @click="emit('resume', {})"
      >
        按默认继续
      </button>
      <button type="button" class="cancel-pause" :disabled="busy" @click="emit('cancel')">
        取消
      </button>
    </div>
  </section>
</template>

<style scoped>
.pause-panel {
  margin-bottom: 10px;
  padding: 12px 14px;
  border-radius: 10px;
  border: 1px solid #b8dcd4;
  background: #f3faf8;
  display: grid;
  gap: 8px;
}
.pause-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.pause-title {
  display: flex;
  align-items: center;
  gap: 6px;
  color: #087c78;
  font-size: 13px;
}
.pause-reason {
  font-size: 12px;
  color: #607270;
}
.pause-question {
  font-size: 14px;
  font-weight: 600;
  color: #192f32;
  overflow-wrap: anywhere;
}
.pause-options {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
}
.pause-chip {
  display: inline-flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 1px;
  padding: 6px 11px;
  border-radius: 8px;
  border: 1px solid #b7d7cf;
  background: #fffefa;
  color: #192f32;
  font-size: 13px;
  text-align: left;
  white-space: normal;
}
.pause-chip:hover:not(:disabled) {
  border-color: #087c78;
  background: #e7f5f1;
  color: #087c78;
}
.pause-chip small {
  font-size: 11px;
  color: #607270;
}
.pause-free {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
}
.pause-free input {
  flex: 1 1 160px;
  min-width: 0;
  padding: 6px 10px;
  border-radius: 7px;
  border: 1px solid #cbd9d4;
  background: #fffefa;
  font-size: 13px;
  color: #192f32;
}
.pause-free input:focus-visible {
  outline: 2px solid #087c78;
  outline-offset: 1px;
  border-color: #087c78;
}
.pause-submit {
  padding: 5px 12px;
  border-radius: 7px;
  background: #087c78;
  color: #ffffff;
  font-size: 12px;
}
.pause-submit:disabled {
  background: #98b7b2;
}
.pause-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}
.default-continue {
  font-size: 12px;
  padding: 4px 10px;
  border-radius: 6px;
  border: 1px solid #c8dfd9;
  background: #fffefa;
  color: #087c78;
}
.cancel-pause {
  font-size: 12px;
  padding: 4px 10px;
  border-radius: 6px;
  color: #607270;
}
.pause-chip,
.pause-submit,
.default-continue,
.cancel-pause {
  transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease;
}
.pause-panel :is(button, input):focus-visible {
  outline: 2px solid #087c78;
  outline-offset: 2px;
}
@media (prefers-reduced-motion: reduce) {
  .pause-chip,
  .pause-submit,
  .default-continue,
  .cancel-pause {
    transition: none;
  }
}
</style>
