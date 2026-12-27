import type { EChartsCoreOption } from 'echarts/core';
import { format, timeLabel, type Heat, type Value } from '@/api/models';
import { deviation, risks, type Sample, type Summary } from './forecast';
import { signed } from './visuals';
import type { AnalysisView } from './views';

export type Indicator = 'wape' | 'mae_kw' | 'rmse_kw';
export const indicators = { wape: 'WAPE', mae_kw: 'MAE', rmse_kw: 'RMSE' };
export type Inputs = {
  view: AnalysisView;
  points: Sample[];
  slot: number;
  heat?: Heat;
  metrics?: Summary['metrics'];
  indicator: Indicator;
};
const green = '#087c78',
  blue = '#4973a8',
  orange = '#c15b36',
  grey = '#b4c1be';
const axis = {
  axisLine: { show: false },
  axisTick: { show: false },
  axisLabel: { color: '#536d6b', fontSize: 17, margin: 15 },
  nameTextStyle: { fontSize: 16, color: '#607470' },
  splitLine: { show: false },
};
const valueAxis = {
  ...axis,
  type: 'value',
  splitLine: { show: true, lineStyle: { color: '#dce5e1', type: 'dashed' } },
  axisLabel: { ...axis.axisLabel, formatter: (v: number) => format(v, '', 2) },
};
const common = {
  animation: false,
  textStyle: { fontFamily: 'Microsoft YaHei, sans-serif', color: '#304849', fontSize: 16 },
  grid: { top: 65, left: 34, right: 46, bottom: 40, containLabel: true },
  tooltip: {
    confine: true,
    renderMode: 'richText',
    textStyle: { fontSize: 17, color: '#203d40' },
    backgroundColor: '#fffefa',
    borderColor: '#cbd9d5',
    padding: 14,
  },
  legend: {
    top: 6,
    right: 42,
    itemGap: 26,
    textStyle: { fontSize: 17, color: '#395350' },
    selectedMode: false,
  },
};
const label = { show: true, position: 'right', color: '#274746', fontSize: 18, distance: 12 };
const power = (n: Value) => format(n, '', 2) + ' kW';

export function districts(heat?: Heat) {
  const grouped = new Map<string, { sum: number; count: number }>();
  for (const p of heat?.points ?? []) {
    if (p.value == null || p.actual_kw == null || p.prediction_only) continue;
    const row = grouped.get(p.district) ?? { sum: 0, count: 0 };
    row.sum += Math.abs(p.value - p.actual_kw);
    row.count++;
    grouped.set(p.district, row);
  }
  return [...grouped]
    .map(([name, v]) => ({ name, value: v.sum / v.count, count: v.count }))
    .sort((a, b) => b.value - a.value);
}

export function samplesByError(points: Sample[]) {
  // Fixed bands within each scope, shared by the blind and rolling experiments.
  const cuts = points.some((p) => (p.expected_count ?? 0) > 1)
    ? [0, 0.005, 0.01, 0.02, 0.03, 0.05, 0.1, 0.2]
    : [0, 0.05, 0.1, 0.2, 0.3, 0.5, 1];
  const bins = cuts.map((cut, i) => ({
    name: i === cuts.length - 1 ? '≥ ' + cut * 100 + '%' : cut * 100 + '–' + cuts[i + 1] * 100 + '%',
    value: 0,
  }));
  for (const p of points) {
    const error = deviation(p).relative;
    if (error == null) continue;
    let i = 0;
    while (i + 1 < cuts.length && error >= cuts[i + 1]) i++;
    bins[i].value++;
  }
  return bins;
}

export function cumulativeError(points: Sample[]) {
  let energy = 0;
  return points.map((p) => {
    const delta = deviation(p).signed;
    if (delta == null) return null;
    energy += delta * 0.25;
    return energy;
  });
}

function ranks(
  names: string[],
  values: number[],
  unit: string,
  counts: number[],
  model: boolean,
): EChartsCoreOption {
  const text = (v: number) => (unit === '%' ? format(v / 100, 'ratio') : power(v));
  return {
    ...common,
    legend: { show: false },
    grid: { left: 42, right: 183, top: 17, bottom: 34, containLabel: true },
    yAxis: {
      ...axis,
      type: 'category',
      data: names,
      inverse: true,
      axisLabel: { ...axis.axisLabel, fontSize: names.length > 10 ? 16 : 19 },
    },
    xAxis: { ...valueAxis, min: 0, name: unit },
    series: [
      {
        type: 'bar',
        barMaxWidth: names.length > 9 ? 20 : 55,
        showBackground: true,
        backgroundStyle: { color: '#f0f3ef', borderRadius: 4 },
        data: values.map((v, i) => ({
          name: names[i],
          value: v,
          label: { ...label, formatter: text(v), fontSize: names.length > 9 ? 16 : 20 },
          itemStyle: {
            color: model ? (i === 0 ? green : '#8ba5ba') : i === 0 ? orange : green,
            borderRadius: [0, 5, 5, 0],
          },
          tooltip: {
            formatter: () =>
              names[i] + '　' + text(v) + '\n有效' + (model ? '网格时段' : '网格') + '　' + format(counts[i]),
          },
        })),
      },
    ],
  };
}

export function chartOption(input: Inputs): EChartsCoreOption | null {
  const { view, points, slot, indicator, metrics, heat } = input;
  if (view === 'models' || view === 'periods') {
    const rows = (view === 'models' ? metrics?.benchmarks : metrics?.periods)?.filter(
      (row) => row[indicator] != null,
    );
    if (!rows?.length) return null;
    const percent = indicator === 'wape';
    return ranks(
      rows.map((r) => r.label),
      rows.map((r) => r[indicator]! * (percent ? 100 : 1)),
      percent ? '%' : 'kW',
      rows.map((r) => r.valid_count),
      true,
    );
  }
  if (view === 'districts') {
    const rows = districts(heat);
    if (!rows.length) return null;
    return ranks(
      rows.map((r) => r.name),
      rows.map((r) => r.value),
      'kW',
      rows.map((r) => r.count),
      false,
    );
  }
  if (view === 'risk') {
    const totals = { overload: 0, queue: 0, normal: 0, missing: 0 };
    for (const p of heat?.points ?? []) if (p.risk) totals[p.risk]++;
    const total = Object.values(totals).reduce((s, n) => s + n, 0);
    if (!total) return null;
    const colors = { overload: '#ba4939', queue: '#db973e', normal: green, missing: grey };
    const data = (Object.keys(totals) as (keyof typeof totals)[]).map((k) => ({
      name: risks[k],
      value: totals[k],
      itemStyle: { color: colors[k] },
    }));
    return {
      ...common,
      legend: {
        ...common.legend,
        orient: 'vertical',
        right: '14%',
        top: 'center',
        itemGap: 32,
        itemWidth: 20,
        itemHeight: 16,
        formatter: (name: string) => {
          const v = data.find((d) => d.name === name)!.value;
          return name.padEnd(7, '　') + '   ' + format(v) + ' 格　' + format(v / total, 'ratio');
        },
        textStyle: { fontSize: 22, color: '#254344' },
      },
      series: [
        {
          type: 'pie',
          radius: ['54%', '83%'],
          center: ['33%', '50%'],
          data,
          label: { show: false },
          padAngle: 0.25,
          tooltip: { formatter: '{b}　{c} 格　{d}%' },
        },
      ],
      title: {
        text: format(total),
        subtext: '有桩网格',
        left: '33%',
        top: 'center',
        textAlign: 'center',
        textStyle: { fontSize: 55, color: '#163837' },
        subtextStyle: { fontSize: 20, color: '#637775' },
      },
    };
  }
  if (view === 'distribution') {
    const bins = samplesByError(points);
    const n = bins.reduce((s, b) => s + b.value, 0);
    if (!n) return null;
    return {
      ...common,
      legend: { show: false },
      xAxis: { ...axis, type: 'category', data: bins.map((b) => b.name) },
      yAxis: { ...valueAxis, name: '时段数', minInterval: 1 },
      series: [
        {
          type: 'bar',
          barMaxWidth: 106,
          data: bins.map((b, i) => ({
            value: b.value,
            itemStyle: { color: i < 2 ? green : i < 4 ? '#75a39f' : orange, borderRadius: [6, 6, 0, 0] },
            label: {
              ...label,
              position: 'top',
              formatter: b.value + ' 个 · ' + format(b.value / n, 'ratio'),
            },
            tooltip: { formatter: () => b.name + '　' + b.value + ' / ' + n + ' 个有效时段' },
          })),
        },
      ],
    };
  }
  const paired = points.filter((p) => deviation(p).signed != null);
  if (view !== 'coverage' && !paired.length) return null;
  if (view === 'scatter') {
    const peak = Math.max(1, ...paired.flatMap((p) => [p.predicted_kw!, p.actual_kw!]));
    const unit = 10 ** Math.floor(Math.log10(peak / 5));
    const bound = Math.ceil((peak * 1.04) / (5 * unit)) * 5 * unit;
    return {
      ...common,
      legend: { show: false },
      grid: { ...common.grid, right: 146 },
      xAxis: { ...valueAxis, min: 0, max: bound, name: '实测 (kW)', nameGap: 26 },
      yAxis: { ...valueAxis, min: 0, max: bound, name: '预测 (kW)' },
      series: [
        {
          type: 'scatter',
          data: paired.map((p) => ({
            name: timeLabel(p.slot),
            value: [p.actual_kw, p.predicted_kw, p.slot],
            symbolSize: p.slot === slot ? 20 : 12,
            itemStyle: {
              opacity: p.slot === slot ? 1 : 0.77,
              borderWidth: p.slot === slot ? 3 : 1,
              borderColor: p.slot === slot ? '#143632' : 'white',
              color: p.predicted_kw! > p.actual_kw! ? orange : blue,
            },
            tooltip: {
              formatter: () =>
                timeLabel(p.slot) +
                '\n预测　' +
                power(p.predicted_kw) +
                '\n实测　' +
                power(p.actual_kw) +
                '\n偏差　' +
                signed(deviation(p).signed) +
                ' kW',
            },
          })),
          markLine: {
            symbol: 'none',
            silent: true,
            lineStyle: { color: '#77928e', type: 'dashed', width: 2 },
            label: { formatter: '预测 = 实测', position: 'insideEndTop', fontSize: 16 },
            data: [[{ coord: [0, 0] }, { coord: [bound, bound] }]],
          },
        },
      ],
    };
  }
  const marker = {
    symbol: 'none',
    silent: true,
    lineStyle: { color: '#365c58', type: 'dashed' },
    label: {
      formatter: timeLabel(slot),
      color: '#fff',
      backgroundColor: '#244944',
      padding: [5, 8],
      fontSize: 15,
      borderRadius: 4,
    },
    data: [{ xAxis: timeLabel(slot) }],
  };
  const clockAxis = {
    ...axis,
    type: 'category',
    data: points.map((p) => timeLabel(p.slot)),
    axisLabel: { ...axis.axisLabel, interval: 7, hideOverlap: true },
  };
  const timeBase = {
    ...common,
    xAxis: clockAxis,
    tooltip: { ...common.tooltip, trigger: 'axis', axisPointer: { type: 'shadow' } },
  };
  if (view === 'coverage') {
    if (!points.some((p) => p.expected_count != null)) return null;
    return {
      ...timeBase,
      yAxis: { ...valueAxis, name: '网格数', minInterval: 1 },
      series: [
        {
          type: 'bar',
          name: '有效配对',
          stack: 'coverage',
          color: green,
          barWidth: '85%',
          markLine: marker,
          data: points.map((p) => p.valid_count ?? null),
        },
        {
          type: 'bar',
          name: '仅预测',
          stack: 'coverage',
          color: grey,
          data: points.map((p) => p.prediction_only_count ?? null),
        },
      ],
    };
  }
  const energy = view === 'energy';
  const unit = energy ? 'kWh' : 'kW';
  const values = energy ? cumulativeError(points) : points.map((p) => deviation(p).signed);
  return {
    ...timeBase,
    legend: { show: false },
    yAxis: { ...valueAxis, name: unit },
    tooltip: {
      ...timeBase.tooltip,
      valueFormatter: (v: Value) => (v == null ? '无有效配对' : signed(v) + ' ' + unit),
    },
    series: [
      {
        ...(energy
          ? {
              type: 'line',
              name: '累计电量偏差',
              connectNulls: false,
              symbolSize: 6,
              color: green,
              lineStyle: { width: 3 },
              areaStyle: { opacity: 0.09, origin: 0 },
            }
          : { type: 'bar', name: '功率偏差', barWidth: '75%' }),
        data: values.map((v) =>
          v == null ? null : { value: v, itemStyle: { color: v >= 0 ? orange : blue } },
        ),
        markLine: {
          ...marker,
          data: [
            ...marker.data,
            { yAxis: 0, label: { show: false }, lineStyle: { type: 'solid', color: '#9bb3ac' } },
          ],
        },
      },
    ],
  };
}
