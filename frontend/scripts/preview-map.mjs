import { createCanvas } from '@napi-rs/canvas';
import { readFileSync, writeFileSync } from 'node:fs';
import { areasFrom, drawTerrain, startView } from '../src/components/map/terrain.ts';
const read = (path) => JSON.parse(readFileSync(path));
const areas = areasFrom(read('public/assets/shanghai.json'));
const rows = read('tmp/demo/2026-09-07/day.data').grids;
const frame = read('tmp/demo/2026-09-07/69.data');
const width = process.argv.includes('--chat') ? 580 : 1066,
  height = process.argv.includes('--chat') ? 616 : 548;
const canvas = createCanvas(width, height);
const c = canvas.getContext('2d');
for (const daily of [false, true]) {
  const points = rows
    .filter((g) => daily || g.pile_count)
    .map((g) => ({ ...g, value: daily ? g.energy_kwh : frame[g.grid_id][0] }));
  const options = {
    makeCanvas: createCanvas,
    width,
    height,
    camera: startView(),
    areas,
    streets: read('public/assets/street-lines.json'),
    heat: { points, mode: 'grid' },
    max: daily ? 1928 : 305.5,
    district: '',
    street: '',
  };
  if (process.argv.includes('--views') && !daily) {
    for (const [name, angle, tilt, zoom] of [
      ['west', -0.49, 0.614, 1],
      ['east', 0.55, 0.595, 1],
      ['north', Math.PI + 0.46, 0.59, 1],
      ['south', 0, 0.713, 1],
      ['all', -0.49, 0.614, 1],
      ['clear', -0.49, 0.614, 1],
      ['zoom', 0.54, 0.59, 2.7],
      ['street', -0.5, 0.59, 6],
      ['district', -0.31, 0.68, 1],
    ]) {
      const comparison = { ...options, camera: { ...startView(), angle, tilt, zoom } };
      if (name === 'all') comparison.density = 'all';
      if (name === 'clear') comparison.opacity = 0.25;
      if (name === 'district') {
        const totals = areas.map((a) => ({
          district: a.name,
          value: points.filter((p) => p.district === a.name).reduce((s, p) => s + (p.value || 0), 0),
        }));
        comparison.heat = { mode: 'district', points: totals };
        comparison.max = Math.max(...totals.map((t) => t.value));
      }
      const scene = drawTerrain(c, comparison);
      c.save();
      c.globalCompositeOperation = 'destination-over';
      c.fillStyle = '#faf9f5';
      c.fillRect(0, 0, width, height);
      c.restore();
      console.log(name, scene.hits.length, scene.hits.filter((p) => p.footprint).length);
      writeFileSync('tmp/' + name + '.png', canvas.toBuffer('image/png'));
    }
  }
  const start = performance.now();
  for (let n = 0; n < 8; n++) {
    drawTerrain(c, { ...options, camera: { ...startView(), angle: 0.2 + n * 0.05 }, moving: true });
    c.getImageData(0, 0, 1, 1);
  }
  console.log(points.length, 'moving ms/frame', ((performance.now() - start) / 8).toFixed(2));
  for (const flat of [false, true]) {
    const scene = drawTerrain(c, { ...options, flat });
    c.save();
    c.globalCompositeOperation = 'destination-over';
    c.fillStyle = '#faf9f5';
    c.fillRect(0, 0, width, height);
    c.restore();
    console.log('visible', scene.hits.length);
    writeFileSync(
      'tmp/' + (daily ? 'daily' : 'slot') + (flat ? '-2d' : '-3d') + '.png',
      canvas.toBuffer('image/png'),
    );
  }
}
