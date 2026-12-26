<template>
  <div class="viewport-shell">
    <div class="stage-1920" :style="stageStyle">
      <header class="zone-topbar">
        <h1>上海市车桩网充电服务运行监测大屏 (P1~P4)</h1>
        <div class="topbar-actions">
          <span class="badge">模式：{{ store.sourceMode }}</span>
          <span class="badge">时段：slot {{ store.slot }}</span>
          <RouterLink class="chat-btn" to="/chat">智能问数 (P2)</RouterLink>
        </div>
      </header>

      <section class="zone-kpi">KPI 条占位（7 张带 ? 口径浮层指标卡）</section>

      <main class="zone-body">
        <aside class="panel">左栏：16 区排名 / 桩型结构 / 问数入口卡</aside>
        <section class="panel map-main">
          中央主视觉地图：28,110 网格散点 ↔ 16 区划 / 三源同框
          <div v-if="store.focusDistrict || store.selectedGridId" class="focus-hint">
            当前聚焦：{{ store.focusDistrict || '全市' }} {{ store.focusStreet }} {{ store.selectedGridId }}
          </div>
        </section>
        <aside class="panel">右栏：街道 Top10 / 供需匹配 / 数据质量口径</aside>
      </main>

      <footer class="zone-bottom">
        底部 252px：时间轴 0~96 + 日内双轴曲线 / P3 实时流面板 / P4 预测预警面板
      </footer>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue';
import { RouterLink, useRoute } from 'vue-router';
import { useDashboardStore, type DashboardLinkQuery } from '@/stores/dashboard';

const route = useRoute();
const store = useDashboardStore();
const scale = ref(1);

function updateScale(): void {
  scale.value = Math.min(window.innerWidth / 1920, window.innerHeight / 1080);
}

const stageStyle = computed(() => ({
  transform: `scale(${scale.value})`,
}));

onMounted(() => {
  store.restore();
  store.applyQueryParams(route.query as DashboardLinkQuery);
  updateScale();
  window.addEventListener('resize', updateScale);
});

onUnmounted(() => {
  window.removeEventListener('resize', updateScale);
});
</script>

<style scoped>
.viewport-shell {
  width: 100vw;
  height: 100vh;
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
  background: #0b1220;
}

.stage-1920 {
  width: 1920px;
  height: 1080px;
  flex-shrink: 0;
  transform-origin: center center;
  display: grid;
  grid-template-rows: 56px 88px 1fr 252px;
  gap: 10px;
  padding: 10px;
}

.zone-topbar,
.zone-kpi,
.zone-bottom,
.panel {
  background: #131f35;
  border: 1px solid #243656;
  border-radius: 6px;
  padding: 10px 14px;
}

.zone-topbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.topbar-actions {
  display: flex;
  gap: 12px;
  align-items: center;
}

.badge {
  font-size: 13px;
  color: #93c5fd;
}

.chat-btn {
  background: #2563eb;
  color: #ffffff;
  text-decoration: none;
  padding: 6px 14px;
  border-radius: 4px;
  font-size: 14px;
}

.zone-body {
  display: grid;
  grid-template-columns: 400px 1fr 400px;
  gap: 10px;
}

.focus-hint {
  margin-top: 12px;
  color: #fbbf24;
}
</style>
