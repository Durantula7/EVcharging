<template>
  <header class="shared-nav">
    <div class="nav-brand">
      <h1>上海市车桩网充电服务运行监测平台</h1>
      <span class="sub">28,110 网格 · 5,000 有桩 · 56,708 桩</span>
    </div>

    <nav class="nav-links">
      <RouterLink to="/history" active-class="active">历史大屏</RouterLink>
      <RouterLink to="/realtime" active-class="active">实时大屏</RouterLink>
      <RouterLink to="/forecast" active-class="active">预测大屏</RouterLink>
      <RouterLink to="/chat" active-class="active">智能问数</RouterLink>
    </nav>

    <div class="nav-meta">
      <span class="pill">日期 {{ store.date }}</span>
      <span class="pill">slot {{ store.slot }}</span>
      <button
        type="button"
        class="mock-toggle"
        :class="{ on: store.mockEnabled }"
        @click="store.toggleMock()"
      >
        {{ store.mockEnabled ? '开发 Mock: 开' : '真实接口模式' }}
      </button>
    </div>
  </header>
</template>

<script setup lang="ts">
import { RouterLink } from 'vue-router';
import { useDashboardStore } from '@/stores/dashboard';

const store = useDashboardStore();
</script>

<style scoped>
.shared-nav {
  height: 56px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 16px;
  background: #131f35;
  border: 1px solid #243656;
  border-radius: 6px;
}

.nav-brand {
  display: flex;
  align-items: baseline;
  gap: 12px;
}

.nav-brand h1 {
  font-size: 18px;
  font-weight: 600;
}

.sub {
  font-size: 12px;
  color: #94a3b8;
}

.nav-links {
  display: flex;
  gap: 8px;
}

.nav-links a {
  color: #cbd5e1;
  text-decoration: none;
  padding: 6px 14px;
  border-radius: 4px;
  font-size: 14px;
  background: #1e293b;
}

.nav-links a.active {
  background: #2563eb;
  color: #ffffff;
}

.nav-meta {
  display: flex;
  align-items: center;
  gap: 10px;
}

.pill {
  font-size: 12px;
  color: #93c5fd;
}

.mock-toggle {
  cursor: pointer;
  border: 1px solid #334155;
  background: #0f172a;
  color: #cbd5e1;
  padding: 4px 10px;
  border-radius: 4px;
  font-size: 12px;
}

.mock-toggle.on {
  border-color: #f59e0b;
  color: #fbbf24;
}
</style>
