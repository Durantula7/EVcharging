<template>
  <div class="chat-page">
    <NavBar />

    <main class="chat-layout">
      <section class="chat-pane">
        <h2>多轮规划智能问数（POST /api/v1/chat/turn）</h2>
        <p class="hint">
          主 Agent + 四类子 Agent（hive_query · hbase_lookup · realtime_stats · forecast_lookup）
        </p>
        <input
          v-model="message"
          class="question-input"
          type="text"
          placeholder="例如：网格 125_120 在 18 点的充电负荷是多少？"
        />
      </section>

      <section class="result-pane">
        <h2>回答、执行步骤（plan / trace）与结果图表</h2>
        <p class="hint">
          消费 data.answer · data.chart · data.sources · data.plan · data.trace · data.sql · data.link（link.grid_id → URL grid）
        </p>
        <RouterLink class="locate-btn" :to="{ path: '/history', query: store.toQueryParams() }">
          返回历史大屏（保留当前筛选状态）
        </RouterLink>
      </section>
    </main>
  </div>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue';
import { RouterLink, useRoute } from 'vue-router';
import NavBar from '@/components/layout/NavBar.vue';
import { useDashboardStore } from '@/stores/dashboard';

const route = useRoute();
const store = useDashboardStore();
const message = ref('');

onMounted(() => {
  store.restoreOnce();
  if (typeof route.query.q === 'string') {
    message.value = route.query.q;
  }
});
</script>

<style scoped>
.chat-page {
  min-height: 100vh;
  padding: 12px 20px 24px;
  display: flex;
  flex-direction: column;
  gap: 14px;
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

.locate-btn {
  align-self: flex-start;
  background: #2563eb;
  color: #ffffff;
  text-decoration: none;
  padding: 6px 14px;
  border-radius: 4px;
  font-size: 13px;
}

.hint {
  color: #94a3b8;
  font-size: 13px;
}
</style>
