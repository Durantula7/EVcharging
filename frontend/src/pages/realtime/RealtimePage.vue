<template>
  <div class="viewport-shell">
    <div class="stage-1920" :style="stageStyle">
      <NavBar />

      <section class="zone-status">
        实时窗口状态栏（`/api/v1/realtime/overview` · 3s 轮询 · running / stale(&gt;8s) / waiting · provisional/final）
      </section>

      <main class="zone-body">
        <aside class="panel">左栏：同窗离线对照 + 窗口变化曲线（`/api/v1/realtime/timeseries`）</aside>
        <section class="panel">中部：实时热力地图（`/api/v1/realtime/heatmap` · 5,000 有桩格中心点）</section>
        <aside class="panel">右栏：实时告警（`/alerts`）与阈值规则（`/rules` · R-OVERLOAD p0 固定）</aside>
      </main>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue';
import { useRoute } from 'vue-router';
import NavBar from '@/components/layout/NavBar.vue';
import { useDashboardStore, type ScreenLinkQuery } from '@/stores/dashboard';

const route = useRoute();
const store = useDashboardStore();
const scale = ref(1);

function updateScale(): void {
  scale.value = Math.min(window.innerWidth / 1920, window.innerHeight / 1080);
}

const stageStyle = computed(() => ({
  transform: `scale(${scale.value})`,
}));

watch(
  () => route.query,
  (q) => {
    store.applyQueryParams(q as ScreenLinkQuery);
  },
);

onMounted(() => {
  store.restoreOnce();
  store.applyQueryParams(route.query as ScreenLinkQuery);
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
  grid-template-rows: 56px 92px 1fr;
  gap: 10px;
  padding: 10px;
}

.zone-status,
.panel {
  background: #131f35;
  border: 1px solid #243656;
  border-radius: 6px;
  padding: 12px 14px;
}

.zone-body {
  display: grid;
  grid-template-columns: 420px 1fr 420px;
  gap: 10px;
}
</style>
