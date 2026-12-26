import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router';
import HistoryPage from '@/pages/history/HistoryPage.vue';
import RealtimePage from '@/pages/realtime/RealtimePage.vue';
import ForecastPage from '@/pages/forecast/ForecastPage.vue';
import ChatPage from '@/pages/chat/ChatPage.vue';

const routes: RouteRecordRaw[] = [
  {
    path: '/',
    redirect: (to) => ({ path: '/realtime', query: to.query }),
  },
  {
    path: '/history',
    name: 'history',
    component: HistoryPage,
  },
  {
    path: '/realtime',
    name: 'realtime',
    component: RealtimePage,
  },
  {
    path: '/forecast',
    name: 'forecast',
    component: ForecastPage,
  },
  {
    path: '/chat',
    name: 'chat',
    component: ChatPage,
  },
];

export const router = createRouter({
  history: createWebHistory(),
  routes,
});
