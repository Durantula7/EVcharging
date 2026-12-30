import { format, timeLabel } from '@/api/models';
import type { Sample } from './forecast';
import { chartData, errorColor, signed } from './visuals';

type ChartInfo = { points: Sample[]; date: string; grid: string; area?: string; blind: boolean };

// Draw from the same hourly means and quarter-hour errors as the interactive chart.
export function paintChart(ctx: CanvasRenderingContext2D, info: ChartInfo) {
  const chart = chartData(info.points);
  const w = 1600,
    h = 900,
    x0 = 134,
    x1 = 1534,
    dx = (x1 - x0) / 24,
    base = 481,
    height = 244;
  const ink = '#173836',
    dim = '#56716f',
    teal = '#087c78',
    blue = '#6581b4';
  function box(x: number, y: number, width: number, height: number, fill: string, r = 0) {
    if (!width || !height) return;
    ctx.fillStyle = fill;
    ctx.beginPath();
    ctx.roundRect(x, y, width, height, Math.min(r, height / 2, width / 2));
    ctx.fill();
  }
  function label(
    text: string,
    x: number,
    y: number,
    size = 20,
    color = ink,
    bold = false,
    align: CanvasTextAlign = 'left',
  ) {
    ctx.fillStyle = color;
    ctx.font = (bold ? 'bold ' : '') + size + 'px "Microsoft YaHei", "PingFang SC", sans-serif';
    ctx.textBaseline = 'middle';
    ctx.textAlign = align;
    ctx.fillText(text, x, y);
  }
  ctx.save();
  ctx.scale(ctx.canvas.width / w, ctx.canvas.height / h);
  box(0, 0, w, h, '#fffefa');
  box(0, 0, w, 9, teal);
  label((info.grid ? '网格 ' + info.grid : info.area || '上海市') + '充电负荷预测与实测', 64, 67, 40, ink, true);
  label(
    info.date + '　 /　' + (info.blind ? '整日盲测' : '提前 15 分钟滚动预测') + '　 /　LightGBM',
    66,
    123,
    22,
    dim,
  );
  if (chart.worst) {
    const c = chart.worst;
    label('最大绝对偏差所在时段　' + timeLabel(c.slot), x1, 51, 20, dim, false, 'right');
    label(signed(c.delta) + ' kW', x1, 101, 36, (c.delta ?? 0) > 0 ? '#b54c2b' : blue, true, 'right');
  }
  box(64, 159, 1472, 1, '#cbd9d5');
  label('每小时平均负荷  /  kW', 64, 193, 23, ink, true);
  for (const [x, fill, name] of [
    [1018, teal, '预测'],
    [1140, blue, '实测'],
    [1262, '#f3d6cb', '17–20 时故障窗口'],
  ] as const) {
    box(x, 183, 20, 20, fill, 3);
    label(name, x + 31, 194);
  }
  box(x0 + 17 * dx, base - height, 3 * dx, height, '#fcece5');
  for (let i = 0; i <= 4; i++) {
    const y = base - (height * i) / 4,
      v = (chart.max * i) / 4;
    box(x0, y, x1 - x0, 1, i ? '#dce6e2' : '#99b1a9');
    label(v >= 1000 ? format(v / 1000, '', 2) + 'k' : format(v, '', 3), x0 - 15, y, 18, dim, false, 'right');
  }
  chart.hours.forEach((hour, i) => {
    const x = x0 + dx * (i + 0.5);
    for (const [value, offset, fill] of [
      [hour.predicted, -20, teal],
      [hour.actual, 2, blue],
    ] as const) {
      if (value === null) continue;
      const extent = (height * value) / chart.max;
      box(x + offset, base - extent, 18, extent, fill, 2);
    }
    label(hour.hour, x, 504, 18, i >= 17 && i < 20 ? '#ad492b' : dim, false, 'center');
  });
  label('15 分钟偏差  /  预测减实测', 64, 552, 23, ink, true);
  label('低估', 1034, 552, 19, dim);
  for (let i = 0; i < 121; i++) box(1091 + i * 1.55, 545, 2, 15, errorColor(i - 60, 60)!);
  label('高估', 1294, 552, 19, dim);
  box(1381, 542, 24, 20, '#dbe1de', 3);
  label('无对比', 1417, 552, 19, dim);
  for (let i = 0; i < 4; i++)
    label(':' + ['00', '15', '30', '45'][i], x0 - 15, 604 + i * 41, 19, dim, false, 'right');
  chart.cells.forEach((cell, i) => {
    const x = x0 + Math.floor(i / 4) * dx,
      y = 586 + (i % 4) * 41;
    box(x + 2, y, dx - 4, 36, errorColor(cell.delta, chart.scale) ?? '#dbe1de', 4);
    if (cell.delta === null) label('—', x + dx / 2, y + 18, 18, dim, false, 'center');
    if (cell === chart.worst && cell.delta !== 0) {
      ctx.strokeStyle = ink;
      ctx.lineWidth = 3;
      ctx.strokeRect(x + 2, y, dx - 4, 36);
    }
  });
  chart.hours.forEach((hour, i) => label(hour.hour, x0 + dx * (i + 0.5), 768, 18, dim, false, 'center'));
  box(64, 799, 1472, 1, '#cbd9d5');
  const n = info.points.reduce((s, p) => s + (p.valid_count ?? 0), 0);
  const missed = info.points.reduce((s, p) => s + (p.prediction_only_count ?? 0), 0);
  label(
    '有效配对 ' +
      format(n) +
      ' 个网格时段　·　仅预测 ' +
      format(missed) +
      ' 个　·　同一小时取可配对时段的均值，整小时无实测时仅画预测柱。',
    66,
    828,
    18,
    dim,
  );
  label(
    '颜色深浅反映偏差大小，达到 ' + format(chart.scale, '', 2) + ' kW 后使用最深色。灰格不计算偏差。',
    66,
    863,
    18,
    dim,
  );
  ctx.restore();
}

export function downloadChart(info: ChartInfo) {
  const canvas = document.createElement('canvas');
  canvas.width = 3200;
  canvas.height = 1800;
  const ctx = canvas.getContext('2d');
  if (!ctx) throw new Error('无法创建图表画布');
  paintChart(ctx, info);
  canvas.toBlob((blob) => {
    if (!blob) return;
    const link = document.createElement('a');
    link.href = URL.createObjectURL(blob);
    link.download =
      [info.date, info.grid || info.area || '全市', info.blind ? '整日盲测' : '滚动预测', '负荷对比'].join('-') + '.png';
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 2000);
  }, 'image/png');
}
