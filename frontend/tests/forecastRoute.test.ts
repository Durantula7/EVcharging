// @vitest-environment jsdom
import { expect, it, vi } from 'vitest';
import { createApp, nextTick } from 'vue';
import { createMemoryHistory, createRouter } from 'vue-router';
import { createPinia } from 'pinia';
import { destination } from '@/stores/dashboard';
import ForecastPage from '@/pages/forecast/ForecastPage.vue';

const requests = vi.hoisted(() => [] as {path: string; params: Record<string, unknown>}[]);
vi.mock('@/composables/useAsyncResource', async () => {
  const { ref, watchEffect } = await import('vue');
  return { useAsyncResource(query: () => (typeof requests)[number] | undefined) {
    watchEffect(() => {
      const request = query();
      if (request?.path === '/forecast/overview') requests.push(request);
    });
    return {data:ref(null), meta:ref(null), pending:ref(true), error:ref(null), retry:vi.fn()};
  }};
});

it('restores explicit, inferred and absent forecast URL parameters on the same page and browser back', async () => {
  const router = createRouter({history:createMemoryHistory(),
    routes:[{name:'forecast', path:'/forecast', component:ForecastPage}]});
  await router.push('/forecast');
  const app = createApp(ForecastPage).use(createPinia()).use(router);
  const root = document.createElement('div');
  app.mount(root);
  const check = (mode:'blind'|'rolling', implicit:boolean) => {
    expect(requests.at(-1)?.params.experiment).toBe(mode);
    expect(root.querySelector('.mode-default') != null).toBe(implicit);
    expect(root.querySelector('.mode [aria-pressed=true]')?.textContent).toContain(mode === 'blind' ? '盲测' : '滚动');
  };
  try {
    check('blind', true);
    for (const query of ['slot=0', 'slot=73', 'source=mock']) {
      await router.push('/forecast?' + query);
      await nextTick();
      check('rolling', true);
    }
    await router.push(destination({page:'forecast', experiment:'blind', slot:73, date:'2026-09-07', focus:'杨浦区'}));
    await nextTick();
    check('blind', false);
    root.querySelector<HTMLButtonElement>('.mode button:last-child')!.click();
    await vi.waitFor(() => expect(router.currentRoute.value.query.experiment).toBe('rolling'));
    check('rolling', false);
    expect(router.currentRoute.value.query.focus).toBe('杨浦区');
    await router.push('/forecast');
    await nextTick();
    check('blind', true);
    expect(requests.at(-1)?.params.district).toBeFalsy();
    router.back();
    await vi.waitFor(() => expect(router.currentRoute.value.query.experiment).toBe('rolling'));
    check('rolling', false);
    await router.push('/forecast?experiment=rolling');
    await nextTick();
    check('rolling', false);
  } finally { app.unmount(); }
});
