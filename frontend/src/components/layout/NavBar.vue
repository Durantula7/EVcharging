<script setup lang="ts">
import { ref, onUnmounted, computed, watch } from 'vue';
import { useRoute } from 'vue-router';
import { useDashboardStore } from '@/stores/dashboard';
import { canMock } from '@/api/request';
import { preloadRoute } from '@/router';
import Icon from './Icon.vue';
import Skyline from './Skyline.vue';

const route = useRoute();
const store = useDashboardStore();
const pages = [
  ['realtime', '实时监测'],
  ['history', '历史总览'],
  ['forecast', '预测预警'],
  ['chat', '智能问数'],
];
const page = computed(() => pages.find(([name]) => name === route.name)?.[1]);
const full = ref(!!document.fullscreenElement);
const sync = () => (full.value = !!document.fullscreenElement);
const supported = document.fullscreenEnabled;
document.addEventListener('fullscreenchange', sync);
onUnmounted(() => document.removeEventListener('fullscreenchange', sync));
watch(page, () => (document.title = (page.value || '上海车桩网') + ' · 沪电'), { immediate: true });

function toggleFull() {
  if (full.value) document.exitFullscreen();
  else document.documentElement.requestFullscreen().catch(sync);
}
</script>

<template>
  <header class="mast">
    <RouterLink class="identity" to="/" aria-label="沪电首页">
      <svg viewBox="0 0 42 46" width="31" height="34" aria-hidden="true">
        <path d="M22 2 3 12v21l8 5V17L25 9z" fill="#087c78" />
        <path d="M19 44 39 33V12l-8-4v21L17 37Z" fill="#54a39b" />
        <path d="M26 10 13 25h7l-4 10 13-16h-7z" fill="#205656" />
      </svg>
      <h1 title="上海市车桩网充电服务运行监测平台">上海市车桩网充电服务运行监测平台</h1>
      <span class="banks" aria-hidden="true">
        <Skyline bank="bund" />
        <Skyline bank="lujiazui" />
      </span>
    </RouterLink>

    <nav class="sidebar" aria-label="主要功能">
      <RouterLink
        v-for="[key, label] in pages"
        :key="key"
        :to="'/' + key"
        :class="{ 'chat-link': key === 'chat' }"
        @pointerenter="preloadRoute(key)"
        @focus="preloadRoute(key)"
      >
        <Icon :name="key" :size="18" />{{ label }}
      </RouterLink>
    </nav>

    <div class="utilities">
      <label v-if="route.name === 'history'" class="date">
        <Icon name="calendar" :size="17" />
        <select v-model="store.date" aria-label="历史日期" @change="store.dateRange = null">
          <option v-for="i in 7" :key="i">{{ '2026-09-0' + (8 - i) }}</option>
        </select>
      </label>
      <button
        type="button"
        class="source"
        :class="{ demo: store.usingMock }"
        :disabled="!canMock"
        :title="canMock ? '切换数据源' : '后端接口'"
        @click="store.toggleMock"
      >
        <i />{{ store.usingMock ? '本地演示 · Mock' : '后端接口' }}<Icon v-if="canMock" name="swap" :size="15" />
      </button>
      <button
        v-if="supported"
        type="button"
        class="full"
        :aria-label="full ? '退出全屏' : '全屏'"
        @click="toggleFull"
      >
        <Icon :name="full ? 'shrink' : 'expand'" :size="20" />
      </button>
    </div>
  </header>
</template>

<style scoped>
.mast {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  column-gap: 20px;
  align-items: center;
  background: var(--bg-surface, #faf9f5);
  color: var(--ink, #192f32);
  color-scheme: light;
  border-bottom: 1px solid var(--line, #d9e0db);
  padding: 0 24px;
  white-space: nowrap;
  min-width: 0;
}

.identity,
.banks,
.sidebar,
.sidebar a,
.utilities,
.source,
.date,
.full {
  display: flex;
  align-items: center;
}

.identity {
  color: inherit;
  gap: 11px;
  min-width: 0;
  width: auto;
  max-width: 100%;
}

.identity > svg {
  flex-shrink: 0;
}

h1 {
  font:
    650 22px/1.3 var(--font-serif, 'Songti SC', 'STSong', 'SimSun', Georgia, serif);
  letter-spacing: 1.15px;
  flex: 0 0 auto;
  white-space: nowrap;
}

.banks {
  flex: 0 0 auto;
  width: 190px;
  min-width: 0;
  margin-left: 6px;
}

.sidebar {
  justify-self: center;
  height: 100%;
  gap: 28px;
}

.sidebar a {
  position: relative;
  height: 100%;
  gap: 8px;
  color: #526561;
  font-size: 17px;
  font-weight: 500;
  letter-spacing: 0.3px;
  transition: color var(--dur-fast, 140ms) var(--ease-out, ease);
}

.sidebar a :deep(svg) {
  flex-shrink: 0;
}

.sidebar a.router-link-active,
.sidebar a:hover {
  color: var(--accent, #087c78);
}

.sidebar a.router-link-active {
  font-weight: 650;
}

.sidebar a.router-link-active::after {
  content: '';
  position: absolute;
  inset: auto 0 -1px;
  height: 3px;
  background: currentColor;
  border-radius: 2px 2px 0 0;
}

.utilities {
  justify-self: end;
  gap: 12px;
  min-width: 0;
}

.mast button,
.date,
.date select {
  color: #435d5a;
  gap: 8px;
  height: 36px;
  font-size: 15px;
}

.date,
.mast button {
  padding: 0 10px;
}

.mast button:not(:disabled):hover,
.date:hover {
  background: #e8efeb;
  color: var(--accent, #087c78);
}

.mast .full,
.date {
  border-radius: var(--radius-sm, 6px);
  border: 1px solid var(--line, #d9e0db);
  padding: 0 8px;
}

.date select,
.date select:hover,
.date option {
  background: transparent;
  color: inherit;
  padding: 0 3px;
  height: auto;
}

.source {
  border: 1px solid transparent;
}

.source i {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--accent, #087c78);
  flex-shrink: 0;
}

.source.demo i {
  background: var(--warning, #b26a1e);
}

@media (max-width: 1740px) {
  h1 {
    font-size: 19px;
    letter-spacing: 0.6px;
  }
  .banks {
    width: 150px;
  }
  .sidebar {
    gap: 22px;
  }
  .sidebar a {
    font-size: 15px;
  }
}

@media (max-width: 1540px) {
  .banks {
    display: none;
  }
}

@media (max-width: 1240px) {
  .mast {
    padding: 0 16px;
    column-gap: 12px;
    grid-template-columns: auto minmax(0, 1fr) auto;
  }
  h1 {
    font-size: 16px;
    letter-spacing: 0.2px;
  }
  .sidebar {
    justify-self: center;
    gap: 16px;
  }
  .sidebar a {
    font-size: 14px;
    gap: 6px;
  }
  .source {
    font-size: 13px;
  }
}

@media (max-width: 1120px) {
  h1 {
    display: none;
  }
}

@media (max-width: 767px) {
  .mast {
    grid-template-columns: auto minmax(0, 1fr);
    grid-template-rows: auto auto;
    row-gap: 4px;
    column-gap: 8px;
    padding: 6px 12px 0;
  }
  .identity {
    grid-row: 1;
    grid-column: 1;
    min-height: 36px;
  }
  .utilities {
    grid-row: 1;
    grid-column: 2;
    justify-self: end;
    gap: 6px;
  }
  .mast button,
  .date {
    height: 36px;
    min-height: 36px;
    font-size: 12.5px;
    gap: 5px;
  }
  .date,
  .mast button {
    padding: 0 8px;
  }
  .date select {
    height: auto;
    font-size: 12.5px;
    padding: 0 1px;
  }
  .mast .full {
    min-width: 36px;
    justify-content: center;
    padding: 0 8px;
  }
  .sidebar {
    grid-row: 2;
    grid-column: 1 / -1;
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 4px;
    width: 100%;
    height: auto;
    border-top: 1px solid var(--border-hairline, rgba(25, 47, 50, 0.08));
    padding-top: 2px;
  }
  .sidebar a {
    justify-content: center;
    min-height: 38px;
    padding: 4px 2px;
    font-size: 13px;
    gap: 4px;
  }
  .sidebar a.router-link-active::after {
    inset: auto 12% 0;
    height: 2.5px;
  }
}

@media (max-width: 400px) {
  .mast {
    padding: 6px 8px 0;
  }
  .date,
  .mast button {
    padding: 0 6px;
    font-size: 12px;
  }
  .sidebar a {
    font-size: 12px;
    gap: 3px;
  }
  .sidebar a :deep(svg) {
    width: 15px;
    height: 15px;
  }
}
</style>
