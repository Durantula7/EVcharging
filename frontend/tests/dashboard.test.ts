// @vitest-environment jsdom
import { expect, it, vi, afterEach } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { createApp, nextTick } from 'vue';
import { readFileSync, existsSync } from 'node:fs';
import { useDashboardStore, destination } from '../src/stores/dashboard';
import { useChatThreadStore } from '../src/stores/chatThread';
import { format, timeLabel } from '../src/api/models';
import { request } from '../src/api/request';
import samples from '../src/mocks/v12.json';
import App from '../src/App.vue';
import { router } from '../src/router';

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  localStorage.clear();
});
it('keeps slot zero and clears stale street/grid filters when changing district', () => {
  setActivePinia(createPinia());
  const store = useDashboardStore();
  store.applyQueryParams(destination({ ...samples['POST /chat/turn'].link, page: 'history' }).query);
  expect(store.selectedGridId).toBe('125_120');
  expect(timeLabel(store.slot)).toBe('18:00');
  store.applyQueryParams({ focus: '黄浦区', slot: '0' });
  expect([store.focusStreet, store.selectedGridId, store.slot, store.metric]).toEqual([
    '',
    '',
    0,
    'energy_kwh',
  ]);
  expect(destination({ page: 'history', slot: 0 }).query.slot).toBe('0');
  expect(format(0)).toBe('0');
  expect(format(null)).toBe('—');
  expect(format(1.392, 'ratio')).toBe('139.20%');
});
it('uses the real endpoint exactly once with no silent mock fallback', async () => {
  setActivePinia(createPinia());
  useDashboardStore().mockEnabled = false;
  const fetcher = vi.fn(
    async () =>
      new Response(JSON.stringify({ error: { code: 'UNAVAILABLE', message: '未接通' } }), { status: 503 }),
  );
  vi.stubGlobal('fetch', fetcher);
  await expect(request('/history/heatmap', { slot: 0, date: '2026-09-07' })).rejects.toThrow('未接通');
  expect(fetcher).toHaveBeenCalledOnce();
  expect(fetcher.mock.calls[0][0]).toContain('/api/v1/history/heatmap?slot=0&date=2026-09-07');
});
it('has 27 operation examples and 16 Shanghai districts', () => {
  expect(Object.keys(samples)).toHaveLength(27);
  const geo = JSON.parse(readFileSync('public/assets/shanghai.json', 'utf8'));
  expect(new Set(geo.features.map((f) => f.properties.name)).size).toBe(16);
});
const ready = existsSync('tmp/demo/2026-09-07/day.data');
function mockFiles() {
  vi.stubGlobal(
    'fetch',
    async (path: string) =>
      new Response(readFileSync(path.startsWith('/assets/') ? 'public' + path : '.' + path)),
  );
}
it.skipIf(!ready)('matches actual CSV snapshot, missing rates and target slot', async () => {
  setActivePinia(createPinia());
  mockFiles();
  const date = '2026-09-07';
  const overview = await request<any>('/history/overview', { date });
  expect(overview.meta.mode).toBe('mock');
  expect(overview.data.kpis.find((k) => k.key === 'outage_missing_rate_piled').value).toBeCloseTo(
    10519 / 60000,
    7,
  );
  const daily = await request<any>('/history/heatmap', { date, slot: 0, metric: 'energy_kwh' });
  expect(daily.data.points).toHaveLength(28110);
  const slot = await request<any>('/history/heatmap', { date, slot: 73, metric: 'charge_load_kw' });
  expect(slot.data.points).toHaveLength(5000);
  expect(slot.data.points.find((p) => p.grid_id === '125_120').value).toBe(138.8);
});
it.skipIf(!ready)(
  'mounts four routes and navigates from sample answer to the corresponding grid',
  async () => {
    mockFiles();
    // jsdom provides layout-free DOM. Exercise ECharts initialization with a no-op canvas context.
    vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(1020);
    vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(500);
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockImplementation(function () {
      const gradient = { addColorStop: () => {} };
      return new Proxy(
        {
          canvas: this,
          createLinearGradient: () => gradient,
          createRadialGradient: () => gradient,
          measureText: (v) => ({ width: String(v).length * 9 }),
        },
        { get: (target, key) => target[key] ?? (() => {}) },
      );
    });
    const pinia = createPinia();
    const app = createApp(App).use(pinia).use(router);
    const root = document.createElement('div');
    document.body.appendChild(root);
    const errors: unknown[] = [];
    app.config.errorHandler = (e) => errors.push(e);
    await router.push('/chat?q=' + encodeURIComponent('网格 125_120 在 18 点的充电负荷是多少？'));
    app.mount(root);
    try {
      await vi.waitFor(() => {
        expect(root.textContent).toContain('138.8');
        expect(root.querySelector('article.timeline-turn .result-card')).not.toBeNull();
        expect(root.querySelector('.progress.live')).toBeNull();
      });
      expect(root.querySelector('.timeline-pane')).not.toBeNull();
      expect(root.querySelector('.workbench-pane')).not.toBeNull();
      // NavBar skyline & 4 route tabs remain completely intact on /chat
      expect(root.querySelectorAll('header.mast .skyline')).toHaveLength(2);
      expect(root.querySelectorAll('header.mast .sidebar a')).toHaveLength(4);
      expect(root.querySelector('header.mast .chat-link.router-link-active')?.textContent).toBe('智能问数');
      // Completed turn defaults to collapsed 1-line Apple capsule & config popover closed
      expect(root.querySelector('article.timeline-turn .steps-collapsed-pill')?.getAttribute('aria-expanded')).toBe('false');
      expect(root.querySelector('[data-testid="chart-config-popover"]')).toBeNull();
      expect(root.querySelector('.map-slot')).toBeNull();
      // Bottom evidence tab order: 地理分布 FIRST & active by default when visual turn loads
      const evidenceBtns = Array.from(root.querySelectorAll<HTMLButtonElement>('.evidence-tabs-panel .tab-btn'));
      expect(evidenceBtns[0]?.textContent).toContain('地理分布');
      expect(evidenceBtns[0]?.getAttribute('aria-selected')).toBe('true');
      expect(evidenceBtns[1]?.textContent).toContain('数据明细');
      expect(evidenceBtns[2]?.textContent).toContain('SQL 与口径');
      await vi.waitFor(() =>
        expect(root.querySelector('.lazy-map-shell .map-note')?.textContent).toContain('125_120'),
      );
      expect(root.querySelector('.lazy-map-shell .map-caption')?.textContent).toContain('18:00');
      expect(root.querySelector('.lazy-map-shell .map-note')?.textContent).toContain('138.8');
      // Switching to 数据明细 and back to 地理分布 works cleanly
      evidenceBtns[1].click();
      await nextTick();
      expect(root.querySelector('.evidence-tabs-panel .data-table')).not.toBeNull();
      evidenceBtns[0].click();
      await nextTick();
      await vi.waitFor(() =>
        expect(root.querySelector('.lazy-map-shell .map-note')?.textContent).toContain('125_120'),
      );
      root.querySelector<HTMLButtonElement>('.evidence-actions button.jump-btn')!.click();
      // The historical view lazily imports the map and reads the full CSV snapshot.
      await vi.waitFor(() => expect(root.querySelector('.detail')?.textContent).toContain('138.8'), {
        timeout: 5000,
      });
      expect(root.querySelectorAll('.left .rank')).toHaveLength(16);
      expect(root.querySelectorAll('header')).toHaveLength(1);
      expect(root.querySelector('.map-area .terrain')).not.toBeNull();
      root.querySelector<HTMLButtonElement>('.left .rank')!.click();
      await nextTick();
      expect(root.querySelector('.detail')).toBeNull();
      await router.push('/');
      expect(router.currentRoute.value.name).toBe('realtime');
      await vi.waitFor(() => expect(root.textContent).toContain('174,246'));
      expect(root.querySelectorAll('.ticks rect')).toHaveLength(12);
      expect(root.querySelectorAll('.kpis article')).toHaveLength(7);
      expect(root.querySelectorAll('.left .rank')).toHaveLength(16);
      expect(root.querySelectorAll('.right .rank')).toHaveLength(10);
      expect(root.querySelectorAll('.supply-row button, .candidates button')).toHaveLength(50);
      const click = async (sel: string) => {
        const el = root.querySelector<HTMLElement>(sel)!;
        el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
        await nextTick();
      };
      // Right rail: compact headers with circular help icons, no inline 口径 text or 缺测不补零 note.
      expect(root.querySelector('.why')).toBeNull();
      expect(root.querySelector('.right')?.textContent).not.toContain('缺测不补零 · 容量含全部状态的桩');
      expect(root.querySelectorAll('.structure .stack')).toHaveLength(2);
      expect(root.querySelector('.match .area-help')?.textContent?.trim()).toBe('?');
      expect(root.querySelector('.quality .area-help')?.textContent?.trim()).toBe('?');
      await click('.match .area-help');
      expect(root.querySelector('.match .tip')).not.toBeNull();
      await click('.quality .area-help');
      expect(root.querySelector('.quality .tip')?.textContent).toContain('缺测不补零 · 容量含全部状态的桩');
      await click('.quality .area-help');
      expect(root.querySelector('.quality .area-help')?.getAttribute('aria-expanded')).toBe('false');
      expect(root.querySelectorAll('header .skyline')).toHaveLength(2);
      expect(root.querySelector('.switches button:nth-child(2)')?.getAttribute('aria-pressed')).toBe('true');
      expect(root.querySelector('.view-options')).toBeNull();
      await click('.switches>div button:first-child');
      expect(root.querySelectorAll('.view-options button')).toHaveLength(4);
      await click('button[aria-label="东南视角"]');
      expect(root.querySelector('[aria-label="东南视角"]')?.getAttribute('aria-pressed')).toBe('true');
      const opacity = root.querySelector<HTMLInputElement>('[aria-label="柱体透明度"]')!;
      opacity.value = '70';
      opacity.dispatchEvent(new Event('input', { bubbles: true }));
      await nextTick();
      expect(root.querySelector('.depth-panel label')?.textContent).toContain('70%');
      await click('button[aria-label="全部柱"]');
      expect(root.querySelector('[aria-label="全部柱"]')?.getAttribute('aria-pressed')).toBe('true');
      await click('button[aria-label="局部峰值柱"]');
      await click('[aria-label="展开地图"]');
      expect(root.querySelector('.geo.expanded')).not.toBeNull();
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
      await nextTick();
      expect(root.querySelector('.geo.expanded')).toBeNull();
      if (existsSync('tmp/demo/2026-09-07/preview.data'))
        await vi.waitFor(() => expect(root.querySelector('.future .spark canvas')).not.toBeNull());
      const query = root.querySelector<HTMLInputElement>('.grid-search input')!;
      query.value = '125_120';
      query.dispatchEvent(new Event('input', { bubbles: true }));
      await nextTick();
      root
        .querySelector('.grid-search')!
        .dispatchEvent(new Event('submit', { cancelable: true, bubbles: true }));
      await vi.waitFor(() => expect(root.querySelector('.detail')?.textContent).toContain('250.7'));
      expect(root.querySelectorAll('.detail .row').length).toBeGreaterThanOrEqual(10);
      await click('button[aria-label="清除定位"]');
      await click('.scope');
      await click('.switches>div button:nth-child(2)');
      await vi.waitFor(() =>
        expect(root.querySelector('.switches button:nth-child(2)')?.getAttribute('aria-pressed')).toBe(
          'true',
        ),
      );
      expect(root.querySelector('.terrain')).not.toBeNull();
      await click('.switches>div button:first-child');
      await vi.waitFor(() => expect(root.querySelector('[aria-label="旋转视角"]')).not.toBeNull());
      await click('[aria-label="聚焦中心城区"]');
      await click('[aria-label="复位地图"]');
      await click('.quick>article:nth-child(3) button');
      await vi.waitFor(() =>
        expect(root.querySelector<HTMLSelectElement>('[aria-label="实时地图指标"]')?.value).toBe(
          'charging_veh_count',
        ),
      );
      await click('.quick>article:first-child button');
      await vi.waitFor(() => expect(root.querySelector('.hotspot')?.textContent).toContain('北站街道'));

      expect(root.querySelector('.hotspot')?.textContent).toContain('北站街道');
      root.querySelector<HTMLButtonElement>('.hotspot')!.click();
      await nextTick();
      await vi.waitFor(() => expect(root.querySelector('.location')?.textContent).toContain('115_137'));
      root.querySelector<HTMLButtonElement>('button[aria-label="清除定位"]')!.click();
      // A scoped trend no longer represents the whole city after focusing a hotspot.
      await click('.scope');
      await vi.waitFor(() => expect(root.querySelector('.ticks svg g:nth-last-child(2) rect')).not.toBeNull());
      await click('.ticks svg g:nth-last-child(2) rect');
      await vi.waitFor(() => expect(root.textContent).toContain('196,554.6'));
      expect(router.currentRoute.value.query.slot).toBe('68');
      root.querySelector<HTMLButtonElement>('.latest')!.click();
      await vi.waitFor(() => expect(root.textContent).toContain('174,246'));
      root.querySelector<HTMLButtonElement>('.segment button:last-child')!.click();
      await vi.waitFor(() => expect(root.querySelector('.map-title')?.textContent).toContain('16 个行政区'));
      await click('.window-links button:nth-child(2)');
      await vi.waitFor(() => expect(root.querySelectorAll('.dialog form').length).toBe(3));
      await click('.dialog button[aria-label="关闭"]');
      await click('.events .event + button');
      await vi.waitFor(() =>
        expect(root.querySelector('.window-links button:last-child')?.textContent).toContain('994'),
      );
      await router.push('/forecast?source=mock');
      if (existsSync('tmp/demo/2026-09-07/preview.data')) {
        await vi.waitFor(() => expect(root.textContent).toContain('排队风险'));
        expect(root.querySelectorAll('.windows button')).toHaveLength(4);
        root.querySelector<HTMLButtonElement>('.windows button:nth-child(2)')!.click();
        await vi.waitFor(() => expect(root.querySelector('.forecast .map')?.textContent).toContain('18:15'));
      }
      await router.push('/chat');
      await vi.waitFor(() => expect(root.querySelector('.single')?.textContent).toContain('138.8'));
      expect(root.querySelectorAll('.sidebar a')).toHaveLength(4);
      expect(root.querySelectorAll('header.mast .skyline')).toHaveLength(2);
      expect(root.querySelector('.timeline-pane .composer')).not.toBeNull();
      expect(root.querySelector('.workbench-pane .evidence-tabs-panel')).not.toBeNull();
      expect(root.querySelector('.evidence-actions button.jump-btn')).not.toBeNull();
      expect(root.querySelector('.map-slot')).toBeNull();
      expect(root.querySelector('.mode-toggle')).toBeNull();
      expect(root.querySelector('.boundary-inline')).toBeNull();
      expect(root.querySelector('.mast .chat-link.router-link-active')?.textContent).toBe('智能问数');
      root.querySelector<HTMLButtonElement>('.evidence-actions button.fav-btn')!.click();
      await nextTick();
      expect(root.querySelector('.evidence-actions button.fav-btn.saved')?.textContent).toContain('已收藏');
      const chatStore = useChatThreadStore(pinia);
      const favoritedId = chatStore.activeId;
      expect(favoritedId).toBeTruthy();
      root.querySelector<HTMLButtonElement>('.new-tab-btn')!.click();
      await nextTick();
      expect(root.querySelectorAll('[aria-label="精选分析示例"] .starter-card')).toHaveLength(4);
      root.querySelector<HTMLButtonElement>('[aria-label="精选分析示例"] .starter-card:nth-child(2)')!.click();
      await vi.waitFor(() => {
        expect(root.querySelectorAll('.studio-card .sr-table tbody tr')).toHaveLength(5);
        expect(root.querySelector('article.timeline-turn .result-card')).not.toBeNull();
        expect(root.querySelector('.progress.live')).toBeNull();
      });
      expect(root.querySelector('[aria-label="收藏夹"], .fav-drawer-btn')).toBeNull();
      expect(root.querySelector('.favorites-drawer')).toBeNull();
      expect(chatStore.nodes[favoritedId]?.favorite).toBe(true);
      chatStore.focusTurn(favoritedId);
      await vi.waitFor(() => expect(root.querySelector('.single')?.textContent).toContain('138.8'));
      root.querySelector<HTMLButtonElement>('.follow-strip .follow-chip')!.click();
      await vi.waitFor(() => {
        expect(root.querySelector('.conclusion-text')?.textContent).toContain('18:15');
        expect(root.querySelectorAll('article.timeline-turn')).toHaveLength(2);
        expect(root.querySelector('.progress.live')).toBeNull();
      });
      // Follow-up turn resets default bottom tab to 地理分布 automatically (no legacy .mini-load)
      await vi.waitFor(() =>
        expect(root.querySelector('.lazy-map-shell .map-caption')?.textContent).toContain('18:15'),
      );
      expect(root.querySelector('.lazy-map-shell .mini-load')).toBeNull();
      root.querySelector<HTMLElement>('article.timeline-turn:first-child .result-card')!.click();
      await nextTick();
      expect(root.querySelector('.single')?.textContent).toContain('138.8');
      expect(errors).toEqual([]);
    } finally {
      app.unmount();
      root.remove();
    }
  },
  15000,
);

it.skipIf(!ready)(
  'recomputes alerts when changing the missing-rate threshold and protects the fixed overload rule',
  async () => {
    setActivePinia(createPinia());
    mockFiles();
    const p = { date: '2026-09-07', slot: 69 };
    const alerts = async () => (await request<{ total: number }>('/realtime/alerts', p)).data.total;
    const baseline = await alerts();
    expect(baseline).toEqual(995);
    try {
      await request('/realtime/rules/R-MISSING', p, 'PUT', { threshold: 0.25 });
      expect(await alerts()).toEqual(baseline - 1);
      await expect(request('/realtime/rules/R-OVERLOAD', p, 'PUT', { threshold: 0.1 })).rejects.toThrow();
    } finally {
      await request('/realtime/rules/R-MISSING', p, 'PUT', { threshold: 0.05 });
    }
    expect(await alerts()).toEqual(baseline);
  },
);
