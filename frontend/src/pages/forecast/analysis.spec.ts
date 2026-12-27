import { expect, it } from 'vitest';
import { init, use } from 'echarts/core';
import { BarChart, LineChart, PieChart, ScatterChart } from 'echarts/charts';
import {
  GridComponent,
  LegendComponent,
  TooltipComponent,
  MarkLineComponent,
  TitleComponent,
} from 'echarts/components';
import { SVGRenderer } from 'echarts/renderers';
import type { Heat } from '@/api/models';
import { chartOption, cumulativeError, districts, samplesByError, type Inputs } from './analysis';
import type { AnalysisView } from './views';
use([
  SVGRenderer,
  BarChart,
  LineChart,
  PieChart,
  ScatterChart,
  GridComponent,
  LegendComponent,
  TooltipComponent,
  MarkLineComponent,
  TitleComponent,
]);
const data = [
  [20, 21],
  [20, 19],
  [0, 2],
  [null, 700],
  [100, 80],
  [100, 200],
].map(([actual_kw, predicted_kw], i) => ({
  slot: i + 1,
  actual_kw,
  predicted_kw,
  valid_count: actual_kw == null ? 0 : 1,
  expected_count: 1,
  prediction_only_count: actual_kw == null ? 1 : 0,
  lower_kw: null,
  upper_kw: null,
}));
const heat: Heat = {
  mode: 'grid',
  metric: 'predicted_charge_load_kw',
  unit: 'kW',
  slot: 1,
  color_domain: { max: 40 },
  points: data.map((p, i) => ({
    grid_id: String(i),
    district: i < 4 ? '甲区' : '乙区',
    street: '街道',
    unit: 'kW',
    lng: 121,
    lat: 31,
    quality: 'ok',
    risk: i === 0 ? 'overload' : 'normal',
    value: p.predicted_kw,
    actual_kw: p.actual_kw,
    prediction_only: p.actual_kw == null,
  })),
};
const rows = [{ label: '模型', wape: 0.4, mae_kw: 5, rmse_kw: 8, city_wape: 0.08, valid_count: 6 }];
const metrics = { wape: 0.4, mae_kw: 5, rmse_kw: 8, baseline_wape: 0.5, periods: rows, benchmarks: rows };

it('retains zeros, omits missing quarters and multiplies power by a quarter hour', () => {
  expect(cumulativeError(data)).toEqual([0.25, 0, 0.5, null, -4.5, 20.5]);
  expect(samplesByError(data).map((b) => b.value)).toEqual([0, 2, 0, 1, 0, 0, 1]);
  const city = samplesByError(data.map((p) => ({ ...p, expected_count: 5000 })));
  expect(city[0].name).toBe('0–0.5%');
  expect(city.map((b) => b.value)).toEqual([0, 0, 0, 0, 0, 2, 0, 2]);
  expect(districts(heat)).toEqual([
    { name: '乙区', value: 60, count: 2 },
    { name: '甲区', value: 4 / 3, count: 3 },
  ]);
  const options: Inputs = { view: 'distribution', points: data.slice(2, 4), slot: 3, indicator: 'wape' };
  expect(chartOption(options)).toBeNull();
  expect(chartOption({ ...options, view: 'risk' })).toBeNull();
});
const analyses: AnalysisView[] = [
  'scatter',
  'bias',
  'energy',
  'distribution',
  'coverage',
  'districts',
  'risk',
  'models',
  'periods',
];
it.each(analyses)('renders %s without invalid SVG coordinates', (view) => {
  const chart = init(null, undefined, { renderer: 'svg', ssr: true, width: 1550, height: 560 });
  try {
    const option = chartOption({ view, points: data, slot: 1, heat, metrics, indicator: 'wape' });
    expect(option).toBeTruthy();
    chart.setOption(option!);
    const svg = chart.renderToSVGString();
    expect(svg).toContain('<path');
    expect(svg).not.toMatch(/NaN|Infinity/);
  } finally {
    chart.dispose();
  }
});
