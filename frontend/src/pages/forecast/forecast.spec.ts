// @vitest-environment jsdom
import { expect, it, vi } from 'vitest';
import { createApp, nextTick } from 'vue';
import { createMemoryHistory, createRouter } from 'vue-router';
import { deviation, issuance } from './forecast';
import ForecastPage from './ForecastPage.vue';
import { chartData, heatLayer, errorColor } from './visuals';
import type { Heat } from '@/api/models';

async function createForecastApp() {
  const router = createRouter({history:createMemoryHistory(),
    routes:[{name:'forecast', path:'/forecast', component:ForecastPage}]});
  await router.push('/forecast');
  return createApp(ForecastPage).use(router);
}
vi.mock('@/components/map/ShanghaiMap.vue', () => ({
  default: { render: () => null },
}));
vi.mock('./ForecastCurve.vue', () => ({ default: { render: () => null } }));
vi.mock('./ForecastAnalysis.vue', () => ({ default: { render: () => null } }));
const getData = vi.hoisted(() => vi.fn());
vi.mock('@/api/request', () => ({ request: getData }));

it('uses only the paired subtotal, preserving missing and zero readings', () => {
  const sample = {
    slot: 1,
    actual_kw: 20,
    predicted_kw: 18,
    lower_kw: 12,
    upper_kw: 26,
    forecast_total_kw: 34,
    valid_count: 2,
    expected_count: 3,
  };
  expect(deviation(sample)).toEqual({ signed: -2, absolute: 2, relative: 0.1 });
  expect(deviation({ ...sample, actual_kw: 0 })).toEqual({
    signed: 18,
    absolute: 18,
    relative: null,
  });
  expect(deviation({ ...sample, actual_kw: null }).absolute).toBeNull();
  expect(deviation({ ...sample, valid_count: 0 }).absolute).toBeNull();
  expect(issuance('2026-09-07', 1)).toEqual({ date: '2026-09-06', slot: 96 });
});

it('aligns hourly bars and the quarter-hour heatmap, including unobserved windows', () => {
  const points = [
    { slot: 1, actual_kw: 0, predicted_kw: 10 },
    { slot: 2, actual_kw: 40, predicted_kw: 20 },
    { slot: 3, actual_kw: null, predicted_kw: 300 },
    { slot: 5, actual_kw: null, predicted_kw: 35 },
    { slot: 96, actual_kw: 1, predicted_kw: 1 },
  ].map((p) => ({ ...p, lower_kw: null, upper_kw: null }));
  const model = chartData(points);
  expect(model.hours).toHaveLength(24);
  expect(model.hours[0]).toMatchObject({ predicted: 15, actual: 20, count: 2 });
  expect(model.hours[1]).toMatchObject({ predicted: 35, actual: null, count: 0 });
  expect(model.hours[2].predicted).toBeNull();
  expect(model.cells).toHaveLength(96);
  expect(model.cells[2].delta).toBeNull();
  expect(model.cells[95].delta).toBe(0);
  expect(model.worst?.slot).toBe(2);
  expect(errorColor(null, 20)).toBeUndefined();
  expect(errorColor(0, 0)).toBeDefined();
  expect(errorColor(20, 20)).not.toBe(errorColor(-20, 20));
});

it('switches spatial layers using the same forecast and keeps missing observations out of the domain', () => {
  const heat = {
    mode: 'grid',
    unit: 'kW',
    metric: 'predicted_charge_load_kw',
    slot: 73,
    color_domain: { max: 10 },
    points: [
      { grid_id: 'a', value: 8, actual_kw: 0 },
      { grid_id: 'b', value: 12, actual_kw: 16 },
      { grid_id: 'c', value: 200, actual_kw: null, prediction_only: true },
    ],
  } as Heat;
  expect(heatLayer(heat, 'actual').points.map((p) => p.value)).toEqual([0, 16, null]);
  const errors = heatLayer(heat, 'error');
  expect(heatLayer(heat, 'load').color_domain.max).toBe(heatLayer(heat, 'actual').color_domain.max);
  expect(errors.points.map((p) => p.value)).toEqual([8, 4, null]);
  expect(errors.color_domain.max).toBeCloseTo(7.96);
  expect(heatLayer(heat, 'load').points[2].value).toBe(200);
});

it('links risk, grid, rolling comparison, thresholds and acknowledgements across the eight API operations', async () => {
  const date = '2026-09-07';
  const grid = { grid_id: '125_120', district: '杨浦区', street: '长海路街道' };
  const rule = {
    rule_id: 'F-OVERLOAD',
    threshold: 0.9,
    enabled: true,
    adjustable: true,
  };
  let confirmed = false;
  getData.mockImplementation(
    async (path: string, params: Record<string, string | number>, method?: string, body?: unknown) => {
      const meta = { mode: 'real', status: 'ok' };
      switch (path) {
        case '/forecast/overview':
          return {
            meta,
            data: {
              model_name: 'lightgbm_rolling',
              metrics: {
                wape: 0.3,
                baseline_wape: 0.4,
                relative_improvement: 0.25,
                city_wape: 0.02,
              },
              warnings: Array.from({ length: 4 }, (_, i) => ({
                target_date: date,
                target_slot: ((Number(params.slot) + i) % 96) + 1,
                horizon: i + 1,
                risk: 'overload',
                overload_count: 1,
                queue_count: 0,
                missing_count: 0,
              })),
            },
          };
        case '/forecast/series':
          return {
            meta,
            data: {
              points: Array.from({ length: 96 }, (_, i) => ({
                slot: i + 1,
                actual_kw: params.scope === 'grid' ? (i === 0 ? null : 50) : 500,
                predicted_kw: params.scope === 'grid' ? 55 : 450,
              })),
            },
          };
        case '/forecast/heatmap':
          return { meta, data: { color_domain: { max: 55 }, points: [grid] } };
        case '/forecast/grid/125_120':
          return {
            meta,
            data: {
              ...grid,
              risk: 'overload',
              capacity_kw: 60,
              predicted_charge_load_kw: 55,
            },
          };
        case '/forecast/alerts':
          return {
            meta,
            data: confirmed
              ? { total: 0, items: [] }
              : {
                  total: 1,
                  items: [
                    {
                      ...grid,
                      rule_id: rule.rule_id,
                      alert_id: 'test',
                      target_date: date,
                      target_slot: 74,
                      state: 'open',
                    },
                  ],
                },
          };
        case '/forecast/alerts/test/ack':
          confirmed = true;
          return { meta, data: { state: 'acknowledged' } };
        case '/forecast/rules':
          return { meta, data: { rules: [rule] } };
        case '/forecast/rules/F-OVERLOAD':
          Object.assign(rule, body);
          return { meta, data: rule };
        default:
          throw Error('Unexpected path ' + path + ' ' + method);
      }
    },
  );
  const app = await createForecastApp();
  const root = document.createElement('div');
  const read = (selector: string) => root.querySelector(selector)?.textContent;
  const click = (selector: string) => root.querySelector<HTMLButtonElement>(selector)!.click();
  document.body.append(root);
  app.mount(root);
  try {
    await vi.waitFor(() => expect(read('.scores')).toContain('25.00%'));
    expect(read('.scores')).toContain('2.00%');
    expect(read('.scores')).toContain('网格 WAPE');
    expect(getData).toHaveBeenCalledWith(
      '/forecast/series',
      expect.objectContaining({ experiment: 'blind' }),
    );
    expect(root.querySelectorAll('.breakdown tbody tr')).toHaveLength(96);
    expect(root.querySelectorAll('.chart-menu button')).toHaveLength(14);
    expect(root.querySelector('.overview')).not.toBeNull();
    expect(root.querySelector('.map, .result-chart, .visuals')).toBeNull();
    expect(getData.mock.calls.some(([name]) => name === '/forecast/heatmap')).toBe(false);
    const open = async (id: string) => {
      click('[data-view="' + id + '"]');
      await nextTick();
      expect(root.querySelector('[aria-current="page"]')?.getAttribute('data-view')).toBe(id);
    };
    await open('bars');
    expect(root.querySelectorAll('.visuals .pair')).toHaveLength(24);
    expect(root.querySelector('.visuals .cell')).toBeNull();
    await open('heat');
    expect(root.querySelector('.visuals .pair')).toBeNull();
    expect(root.querySelectorAll('.visuals .cell')).toHaveLength(96);
    click('.visuals .quarter:nth-child(4) button:last-child');
    await vi.waitFor(() => expect(read('.controls .time')).toContain('23:45'));
    await open('map');
    await vi.waitFor(() =>
      expect(getData).toHaveBeenCalledWith('/forecast/heatmap', expect.objectContaining({ target_slot: 96 })),
    );
    await vi.waitFor(() => expect(root.querySelector('.layers')).not.toBeNull());
    click('.layers button:nth-child(3)');
    await nextTick();
    expect(read('.map h2')).toContain('绝对误差热力图');
    await open('bars');
    click('.visuals .pair[aria-label^="18 时"]');
    await vi.waitFor(() => expect(read('.time')).toContain('18:00'));
    for (const id of [
      'line',
      'scatter',
      'bias',
      'distribution',
      'energy',
      'coverage',
      'districts',
      'risk',
      'models',
      'periods',
    ]) {
      await open(id);
      expect(root.querySelectorAll('.result-chart')).toHaveLength(1);
      expect(root.querySelector('.overview, .map, .visuals')).toBeNull();
      expect(read('.time')).toContain('18:00');
    }
    await open('overview');
    click('.mode button:nth-child(2)');
    await nextTick();
    await vi.waitFor(() => expect(read('.scores')).toContain('25.00%'));
    await vi.waitFor(() => expect(read('.readings')).toContain('-50'));
    click('.event .locate');
    await vi.waitFor(() => expect(read('.scope')).toContain('125_120'));
    expect(read('.map')).toContain('18:15');
    expect(getData).toHaveBeenCalledWith('/forecast/grid/125_120', {
      date,
      target_slot: 74,
      horizon: 2,
      experiment: 'rolling',
    });
    expect(getData).toHaveBeenCalledWith('/forecast/series', {
      date,
      scope: 'grid',
      id: grid.grid_id,
      experiment: 'rolling',
    });
    await open('overview');
    await vi.waitFor(() => expect(read('.readings')).toContain('+5'));
    await vi.waitFor(() => expect(root.querySelector('.event')).not.toBeNull());
    click('.event > button:last-child');
    await vi.waitFor(() => expect(read('.alerts')).toContain('没有待确认告警'));
    expect(getData).toHaveBeenCalledWith('/forecast/alerts/test/ack', {}, 'POST', {
      acknowledged_by: 'operator',
    });
    click('.rules button');
    await nextTick();
    const percent = root.querySelector<HTMLInputElement>('.rules input[type=number]')!;
    percent.value = '85';
    percent.dispatchEvent(new Event('input'));
    root.querySelector('form.rules, .rules form')!.dispatchEvent(new Event('submit', { cancelable: true }));
    await vi.waitFor(() => expect(read('.rules')).toContain('85%'));
    expect(getData).toHaveBeenCalledWith('/forecast/rules/F-OVERLOAD', { date, slot: 72, experiment: 'rolling' }, 'PUT', {
      threshold: 0.85,
      enabled: true,
    });
    const slider = root.querySelector<HTMLInputElement>('.scrub input')!;
    slider.value = '1';
    slider.dispatchEvent(new Event('change'));
    await vi.waitFor(() =>
      expect(getData).toHaveBeenCalledWith('/forecast/overview', {
        date: '2026-09-06',
        slot: 96,
        scope: 'grid', id: grid.grid_id, experiment: 'rolling',
      }),
    );
    expect(getData).toHaveBeenCalledWith('/forecast/alerts', {
      date,
      from_slot: 1,
      scope: 'grid', id: grid.grid_id, experiment: 'rolling',
      target_slot: 1,
      horizon: 4,
      state: 'open',
      limit: 200,
    });
    expect(read('.time')).toContain('00:00');
    expect(read('.readings')).toContain('仅预测');
    expect(read('.readings')).toContain('55');
    expect(read('.readings')).not.toContain('绝对误差');
    expect(root.querySelectorAll('.breakdown tbody .unmatched')).toHaveLength(1);
    await open('heat');
    expect(root.querySelectorAll('.visuals .unavailable.cell')).toHaveLength(1);
    await open('map');
    click('.missing-filter');
    await nextTick();
    expect(root.querySelector('.missing-filter')?.getAttribute('aria-pressed')).toBe('true');
    expect(read('.map h2')).toContain('预测负荷热力图');
  } finally {
    app.unmount();
    root.remove();
  }
});

it.each(['batch', 'experiment', 'placeholder'])('F8 clears the previous series on %s mismatch', async (mismatch) => {
  getData.mockReset().mockImplementation(async (path, params) => {
    const wrong = path === '/forecast/series' && params.experiment === 'rolling';
    const meta = {
      mode:'real', status:'ok',
      experiment: wrong && mismatch === 'experiment' ? 'blind' : params.experiment,
      batch_id: wrong && mismatch === 'batch' ? 'old-run' : 'current-run',
      placeholder: wrong && mismatch === 'placeholder',
    };
    const data = path.endsWith('/overview') ? {model_name:'forecast',metrics:{wape:0.2},warnings:[]}
      : path.endsWith('/series') ? {points:[{slot:73,actual_kw:10,predicted_kw:11}]}
      : {rules:[],items:[],total:0};
    return {meta,data};
  });
  const app = await createForecastApp();
  const root = document.createElement('div');
  document.body.append(root);
  app.mount(root);
  try {
    await vi.waitFor(() => expect(root.querySelector('.readings')).not.toBeNull());
    root.querySelector<HTMLButtonElement>('.mode button:nth-child(2)')!.click();
    await vi.waitFor(() => expect(root.querySelector('.current-values')?.textContent).toContain('不符'));
    expect(root.querySelector('.readings')).toBeNull();
    expect(root.querySelectorAll('.breakdown tbody tr')).toHaveLength(0);
  } finally {
    app.unmount();
    root.remove();
  }
});
