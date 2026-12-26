<template>
  <div class="viewport-shell">
    <div class="stage-1920" :style="stageStyle">
      <NavBar />

      <section class="zone-kpi">
        历史 KPI 条（`/api/v1/history/overview` · 六组带公式/换算/来源表浮层指标卡）
      </section>

      <main class="zone-body">
        <aside class="panel">左栏：16 区排名 (`/rankings`) / 桩型双堆叠 (`/pile-structure`) / 问数入口卡</aside>
        <section class="panel map-main">
          中央共享热力地图（`/api/v1/history/heatmap` · 28,110 中心点 + p99_sqrt 色带 + 零值/缺测区分）
          <div v-if="store.focusDistrict || store.selectedGridId" class="focus-hint">
            当前定位：{{ store.focusDistrict || '全市' }} {{ store.focusStreet }} {{ store.selectedGridId }}
          </div>
        </section>
        <aside class="panel">右栏：街道 Top10 / 供需匹配 (`/supply`) / 数据质量 (`/quality`)</aside>
      </main>

      <footer class="zone-bottom">
        底部时间轴（slot 0~96，18:00=slot 73）+ 日内 96 点双轴曲线（`/api/v1/history/timeseries` · 标红 slot 69–80）
      </footer>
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
  grid-template-rows: 56px 88px 1fr 220px;
  gap: 10px;
  padding: 10px;
}

.zone-kpi,
.zone-bottom,
.panel {
  background: #131f35;
  border: 1px solid #243656;
  border-radius: 6px;
  padding: 12px 14px;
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
