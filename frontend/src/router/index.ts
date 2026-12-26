import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router';
import DashboardView from '@/views/DashboardView.vue';
import ChatView from '@/views/ChatView.vue';

const routes: RouteRecordRaw[] = [
  {
    path: '/',
    name: 'dashboard',
    component: DashboardView,
  },
  {
    path: '/chat',
    name: 'chat',
    component: ChatView,
  },
];

export const router = createRouter({
  history: createWebHistory(),
  routes,
});
