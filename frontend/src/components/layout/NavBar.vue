<script setup lang="ts">
import { ref, onUnmounted, computed, watch } from 'vue';
import { useRoute } from 'vue-router';
import { useDashboardStore } from '@/stores/dashboard';
import { canMock } from '@/api/request';
import Icon from './Icon.vue';
import Skyline from './Skyline.vue';
const route = useRoute(),
  store = useDashboardStore();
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
      <h1>上海市车桩网充电服务运行监测平台</h1>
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
      >
        <Icon :name="key" :size="18" />{{ label }}
      </RouterLink>
    </nav>
    <div class="utilities">
      <label v-if="route.name === 'history'" class="date"
        ><Icon name="calendar" :size="17" />
        <select v-model="store.date" aria-label="历史日期">
          <option v-for="i in 7" :key="i">{{ '2026-09-0' + (8 - i) }}</option>
        </select>
      </label>
      <button
        class="source"
        :class="{ demo: store.mockEnabled }"
        :disabled="!canMock"
        @click="store.toggleMock"
        :title="canMock ? '切换数据源' : '后端接口'"
      >
        <i />{{ store.mockEnabled ? '本地演示 · Mock' : '后端接口'
        }}<Icon v-if="canMock" name="swap" :size="15" />
      </button>
      <button v-if="supported" class="full" :aria-label="full ? '退出全屏' : '全屏'" @click="toggleFull">
        <Icon :name="full ? 'shrink' : 'expand'" :size="20" />
      </button>
    </div>
  </header>
</template>
<style scoped>
.mast {
  display: grid;
  grid-template-columns: minmax(0, 1fr) max-content minmax(0, 1fr);
  column-gap: 22px;
  align-items: center;
  background: #faf9f5;
  color: #192f32;
  color-scheme: light;
  border-bottom: 1px solid #d9e0db;
  padding: 0 24px;
  white-space: nowrap;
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
  width: fit-content;
  max-width: 100%;
}
.identity > svg {
  flex-shrink: 0;
}
h1 {
  font:
    650 22px/1.3 'Songti SC',
    'STSong',
    'SimSun',
    serif;
  letter-spacing: 1.15px;
}
.banks {
  flex: 0 1 240px;
  min-width: 0;
  margin-left: 4px;
}
.sidebar {
  height: 100%;
  gap: 32px;
}
.sidebar a {
  position: relative;
  height: 100%;
  gap: 8px;
  color: #526561;
  font-size: 17px;
  font-weight: 500;
  letter-spacing: 0.3px;
  transition: color 0.14s;
}
.sidebar a.router-link-active,
.sidebar a:hover {
  color: #087c78;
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
}
.mast button,
.date,
.date select {
  color: #435d5a;
  gap: 8px;
  height: 34px;
  font-size: 15px;
}
.date,
.mast button {
  padding: 0 10px;
}
.mast button:not(:disabled):hover,
.date:hover {
  background: #e8efeb;
  color: #087c78;
}
.mast .full,
.date {
  border-radius: 6px;
  border: 1px solid #d9e0db;
  padding: 0 8px;
}
.date select,
.date select:hover,
.date option {
  background: transparent;
  color: inherit;
  padding: 0 3px;
}
.source i {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #087c78;
}
.source.demo i {
  background: #bb8544;
}
@media (max-width: 1740px) {
  .chat-frame h1 {
    font-size: 19px;
    letter-spacing: 0.6px;
  }
  .chat-frame .sidebar {
    gap: 23px;
  }
  .chat-frame .sidebar a {
    font-size: 15px;
  }
}
@media (max-width: 1540px) {
  .chat-frame .banks {
    display: none;
  }
}
@media (max-width: 1240px) {
  .chat-frame .mast {
    padding: 0 16px;
    column-gap: 12px;
    grid-template-columns: auto auto auto;
    justify-content: space-between;
  }
  .chat-frame h1 {
    font-size: 16px;
  }
  .chat-frame .sidebar {
    gap: 16px;
  }
  .chat-frame .source {
    font-size: 13px;
  }
}
@media (max-width: 960px) {
  .chat-frame h1 {
    display: none;
  }
}
@media (max-width: 740px) {
  .chat-frame .mast {
    grid-template-columns: auto auto;
    padding: 0 9px;
  }
  .chat-frame .mast :is(.identity, .full),
  .chat-frame .mast svg {
    display: none;
  }
  .chat-frame .sidebar {
    gap: 12px;
  }
  .chat-frame .sidebar a {
    font-size: 14px;
  }
  .chat-frame .source {
    padding: 0;
    font-size: 12px;
  }
}
@media (max-width: 420px) {
  .chat-frame .mast {
    grid-template-columns: 1fr;
    grid-template-rows: 39px 27px;
  }
  .chat-frame .sidebar {
    justify-content: space-between;
  }
  .chat-frame .source {
    height: 26px;
    font-size: 11px;
  }
}
</style>
