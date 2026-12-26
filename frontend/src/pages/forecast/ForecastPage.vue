<template>
  <div class="viewport-shell">
    <div class="stage-1920" :style="stageStyle">
      <NavBar />

      <section class="zone-metrics">
        未来四格风险卡与模型评估（`/api/v1/forecast/overview` · horizon_slots=1 / lookahead_slots=4 · placeholder 标注）
      </section>

      <main class="zone-body">
        <aside class="panel">左栏：预测 vs 实际双线 + 置信误差带（`/series`）与基线说明</aside>
        <section class="panel">中部：目标时段预测热力（`/heatmap`）与单格风险依据（`/grid/{grid_id}`）</section>
        <aside class="panel">右栏：预测风险告警（`/alerts`）与 F-OVERLOAD / F-QUEUE 阈值调节（`PUT /rules/{rule_id}`）</aside>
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

.zone-metrics,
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
