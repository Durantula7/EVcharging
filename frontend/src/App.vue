<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue';
import { useRoute } from 'vue-router';
import { useDashboardStore } from '@/stores/dashboard';
import NavBar from '@/components/layout/NavBar.vue';
import type { Screen } from '@/api/models';
import './theme.css';
const route = useRoute();
const store = useDashboardStore();
store.restoreOnce();
const scale = ref(1);
function resize() {
  scale.value = Math.min(innerWidth / 1920, innerHeight / 1080);
}
resize();
window.addEventListener('resize', resize);
onUnmounted(() => window.removeEventListener('resize', resize));
watch(
  () => route.fullPath,
  () => {
    // An explicit startup link takes precedence over a previously saved demo session.
    store.inForecast = route.name === 'forecast';
    if (store.inForecast) {
      store.forecastMockEnabled = import.meta.env.DEV && route.query.source === 'mock';
    } else if (route.query.source === 'backend') store.mockEnabled = false;
    if (route.name === 'history') store.applyQueryParams(route.query);
    if (['history', 'forecast', 'realtime'].includes(String(route.name)))
      store.lastPage = route.name as Screen;
    store.persist();
  },
  { immediate: true },
);
store.$subscribe(() => store.persist());
const chat = computed(() => route.name === 'chat');
</script>
<template>
  <div :class="chat ? 'conversation' : 'screen'">
    <div
      :class="chat ? 'chat-frame' : 'stage'"
      :style="chat ? {} : { transform: 'translate(-50%,-50%) scale(' + scale + ')' }"
    >
      <NavBar />
      <RouterView :key="String(store.usingMock)" />
    </div>
  </div>
</template>
