<script setup lang="ts">
import { computed, onMounted, watch } from 'vue';
import { useRoute } from 'vue-router';
import { preloadAllRoutesIdle } from '@/router';
import { useDashboardStore } from '@/stores/dashboard';
import NavBar from '@/components/layout/NavBar.vue';
import StateView from '@/components/ui/StateView.vue';
import type { Screen } from '@/api/models';
import './theme.css';

const route = useRoute();
const store = useDashboardStore();
store.restoreOnce();

watch(
  () => route.fullPath,
  () => {
    // An explicit startup link takes precedence over a previously saved demo session.
    store.inForecast = route.name === 'forecast';
    if (store.inForecast) {
      store.forecastMockEnabled = import.meta.env.DEV && route.query.source === 'mock';
    } else if (route.query.source === 'backend') {
      store.mockEnabled = false;
    }
    if (route.name === 'history') store.applyQueryParams(route.query);
    if (['history', 'forecast', 'realtime'].includes(String(route.name))) {
      store.lastPage = route.name as Screen;
    }
    store.schedulePersist();
  },
  { immediate: true },
);

store.$subscribe(() => store.schedulePersist());

onMounted(() => {
  preloadAllRoutesIdle();
});

const chat = computed(() => route.name === 'chat');
const routeKey = computed(() => `${String(route.name ?? '')}:${String(store.usingMock)}`);

function focusMain(e: Event) {
  const target = (document.getElementById('main-content') ?? document.querySelector('main')) as HTMLElement | null;
  if (!target) return;
  if (!target.hasAttribute('tabindex')) {
    target.setAttribute('tabindex', '-1');
  }
  target.focus({ preventScroll: false });
  if (target.id !== 'main-content') {
    e.preventDefault();
  }
}
</script>

<template>
  <div :class="chat ? 'conversation' : 'app-shell'">
    <a class="skip-link" href="#main-content" @click="focusMain">跳转到主要内容</a>
    <div :class="chat ? 'chat-frame' : 'app-frame'">
      <NavBar />
      <RouterView v-slot="{ Component }">
        <KeepAlive :max="4">
          <component :is="Component" v-if="Component" :key="routeKey" class="route-enter" />
        </KeepAlive>
        <main v-if="!Component" id="main-content" class="route-loading" tabindex="-1">
          <StateView state="loading" message="正在加载视图…" />
        </main>
      </RouterView>
    </div>
  </div>
</template>
