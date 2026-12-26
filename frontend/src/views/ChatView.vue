<template>
  <div class="chat-page">
    <header class="chat-header">
      <h1>P2 智能问数页（Agent / NL2SQL）</h1>
      <RouterLink class="back-btn" :to="{ path: '/', query: store.toQueryParams() }">
        返回监测大屏 (P1)
      </RouterLink>
    </header>

    <main class="chat-layout">
      <section class="chat-pane">
        <h2>对话区（快捷问题芯片 + 历史消息流）</h2>
        <p class="hint">Role A 对接 POST /api/chat（由 Role C Agent 编排引擎提供）</p>
        <input
          v-model="question"
          class="question-input"
          type="text"
          placeholder="例如：17:45 负荷最高的网格是哪个？"
        />
      </section>

      <section class="result-pane">
        <h2>结果区（自动选图 + 一句结论 + 可展开 SQL + 定位到大屏）</h2>
        <p class="hint">点击「定位到大屏」将携带 ?focus=&amp;street=&amp;slot=&amp;grid= 跳回 P1。</p>
      </section>
    </main>
  </div>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue';
import { RouterLink, useRoute } from 'vue-router';
import { useDashboardStore } from '@/stores/dashboard';

const route = useRoute();
const store = useDashboardStore();
const question = ref('');

onMounted(() => {
  store.restore();
  if (typeof route.query.q === 'string') {
    question.value = route.query.q;
  }
});
</script>

<style scoped>
.chat-page {
  min-height: 100vh;
  padding: 20px 28px;
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.chat-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding-bottom: 12px;
  border-bottom: 1px solid #243656;
}

.back-btn {
  background: #1e293b;
  color: #e2e8f0;
  border: 1px solid #334155;
  text-decoration: none;
  padding: 6px 14px;
  border-radius: 4px;
}

.chat-layout {
  display: grid;
  grid-template-columns: 1fr 1.2fr;
  gap: 16px;
  flex: 1;
}

.chat-pane,
.result-pane {
  background: #131f35;
  border: 1px solid #243656;
  border-radius: 8px;
  padding: 16px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.question-input {
  width: 100%;
  padding: 10px 12px;
  border-radius: 6px;
  border: 1px solid #334155;
  background: #0b1220;
  color: #e2e8f0;
}

.hint {
  color: #94a3b8;
  font-size: 13px;
}
</style>
