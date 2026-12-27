import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router';

const routeLoaders = {
  history: () => import('@/pages/history/HistoryPage.vue'),
  realtime: () => import('@/pages/realtime/RealtimePage.vue'),
  forecast: () => import('@/pages/forecast/ForecastPage.vue'),
  chat: () => import('@/pages/chat/ChatPage.vue'),
} as const;

export type PreloadableRoute = keyof typeof routeLoaders;

const preloaded = new Set<string>();
let idleScheduled = false;

export function preloadRoute(name: string): void {
  if (!(name in routeLoaders) || preloaded.has(name)) return;
  preloaded.add(name);
  void routeLoaders[name as PreloadableRoute]().catch(() => {
    preloaded.delete(name);
  });
}

export function preloadAllRoutesIdle(): void {
  if (idleScheduled || typeof window === 'undefined') return;
  idleScheduled = true;
  const run = () => {
    for (const key of Object.keys(routeLoaders)) {
      preloadRoute(key);
    }
  };
  const win = window as Window & {
    requestIdleCallback?: (cb: () => void, opts?: { timeout: number }) => number;
  };
  if (typeof win.requestIdleCallback === 'function') {
    win.requestIdleCallback(run, { timeout: 1500 });
  } else {
    window.setTimeout(run, 1200);
  }
}

const routes: RouteRecordRaw[] = [
  {
    path: '/',
    redirect: (to) => ({ path: '/realtime', query: to.query }),
  },
  {
    path: '/history',
    name: 'history',
    component: routeLoaders.history,
  },
  {
    path: '/realtime',
    name: 'realtime',
    component: routeLoaders.realtime,
  },
  {
    path: '/forecast',
    name: 'forecast',
    component: routeLoaders.forecast,
  },
  {
    path: '/chat',
    name: 'chat',
    component: routeLoaders.chat,
  },
];

export const router = createRouter({
  history: createWebHistory(),
  routes,
});
