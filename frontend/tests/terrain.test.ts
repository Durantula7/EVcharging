import { describe, it, expect } from 'vitest';
import { createCanvas } from '@napi-rs/canvas';
import { readFileSync, existsSync } from 'node:fs';
import {
  areasFrom,
  cameraProjection,
  drawTerrain,
  fitCameraToPoints,
  footprint,
  grade,
  pickHit,
  pickRegion,
  startView,
  type Options,
} from '../src/components/map/terrain';
const areas = areasFrom(JSON.parse(readFileSync('public/assets/shanghai.json', 'utf8')));
function options(): Options {
  const points = [0, 1, 7, 20, 45, 75, 142, null].map((value, index) => ({
    lng: 121.18 + index * 0.09,
    lat: 31.2,
    grid_id: 'g' + index,
    street: '',
    district: '',
    value,
    quality: value === null ? ('missing' as const) : ('ok' as const),
    unit: 'kW',
  }));
  return {
    areas,
    camera: startView(),
    width: 1180,
    height: 894,
    max: 100,

    street: '',
    district: '',
    heat: {
      mode: 'grid',
      points,
      slot: 69,
      unit: 'kW',
      metric: 'charge_load_kw',
      color_domain: { max: 100 },
    },
  };
}
function render(o: Options) {
  const c = createCanvas(o.width, o.height).getContext('2d');
  return drawTerrain(c as unknown as CanvasRenderingContext2D, o);
}
describe('projected city', () => {
  it('uses the same five intensity intervals as the legend and clips only projected heights', () => {
    expect([1, 7, 20, 45, 75].map((v) => grade(v, 100).index)).toEqual([0, 1, 2, 3, 4]);
    expect(grade(900, 100).t).toBe(1);
    expect(grade(null, 0).t).toBe(0);
    const scene = render(options());
    expect(scene.highlight?.point.value).toBe(142);
    const height = scene.hits.map((p) => p.y - p.top);
    expect(height[0]).toBe(0);
    expect(height.at(-1)).toBe(0);
    expect(height.slice(0, 7)).toEqual(height.slice(0, 7).sort((a, b) => a - b));
    expect(scene.regions).toHaveLength(16);
  });
  it('picks the projected column and actual Shanghai district after rotating and panning', () => {
    const o = options();
    o.camera.angle = -0.48;
    o.camera.tilt = 0.88;
    o.camera.x = 40;
    o.camera.y = 15;
    const scene = render(o);
    const item = scene.hits.find((i) => i.point.grid_id === 'g4')!;
    expect(pickHit(scene, item.x, (item.y + item.top) / 2)?.point.grid_id).toBe('g4');
    const xy = cameraProjection(o).project(121.516325, 31.324477);
    expect(pickRegion(scene, ...xy)?.name).toBe('杨浦区');
    expect(render({ ...o, moving: false }).hits.map((p) => [p.point.grid_id, p.y - p.top])).toEqual(
      scene.hits.map((p) => [p.point.grid_id, p.y - p.top]),
    );
  });
  it('renders district totals at their geographic centers', () => {
    const o = options();
    o.heat!.mode = 'district';
    o.heat!.points = areas.map((a) => ({ ...o.heat!.points[1], district: a.name }));
    const scene = render(o);
    expect(scene.hits).toHaveLength(16);
    expect(scene.hits.every((p) => Number.isFinite(p.x) && Number.isFinite(p.top))).toBe(true);
  });
});

it.skipIf(!existsSync('tmp/demo/2026-09-07/day.data'))(
  'round-trips every 500 m grid center and keeps the original CSV identity',
  () => {
    const text = readFileSync('../01-数据/dim/sh_grid_500m.csv', 'utf8').trim().split(/\r?\n/).slice(1);
    const day = JSON.parse(readFileSync('tmp/demo/2026-09-07/day.data', 'utf8'));
    const raw = new Map(
      text.map((line) => {
        const [street, district, lng, lat, , , id] = line.split(',');
        return [id, { lng: Number(lng), lat: Number(lat), district, street }];
      }),
    );
    const o = options();
    o.flat = true;
    o.width = 1066;
    o.height = 550;
    o.camera.angle = 0;
    o.heat!.points = day.grids.map((g) => ({ ...g, value: g.energy_kwh }));
    const scene = render(o);
    expect(scene.hits.length).toBe(28110);
    const wrong = scene.hits.filter(({ point, x, y }) => {
      const ref = raw.get(point.grid_id);
      return (
        !ref ||
        ref.lat !== point.lat ||
        ref.lng !== point.lng ||
        ref.district !== point.district ||
        ref.street !== point.street ||
        pickHit(scene, x, y)?.point.grid_id !== point.grid_id
      );
    });
    expect(wrong).toHaveLength(0);
    expect(
      scene.hits
        .filter((p) => !pickRegion(scene, p.x, p.y))
        .map((p) => p.point.grid_id)
        .sort(),
    ).toEqual(['144_93', '41_151', '49_114']);
  },
);

it('keeps projected square faces oriented and narrow as the camera turns', () => {
  const front = footprint(0.25, 0.68, 5),
    side = footprint(-0.25, 0.68, 5);
  expect(front[1][0]).toBeCloseTo(-side[1][0]);
  expect(front[1][1]).toBeCloseTo(side[1][1]);
  expect(front[0][0]).toBeLessThan(front[2][0]);
  expect(front[1][1]).toBeGreaterThan(front[3][1]);
});
it('draws translucent walls and does not change hit positions when opacity changes', () => {
  const o = options();
  const c = createCanvas(o.width, o.height).getContext('2d');
  const paint = (opacity: number) => {
    const hit = drawTerrain(c as unknown as CanvasRenderingContext2D, { ...o, opacity }).hits[5];
    const x = Math.floor(hit.x),
      y = Math.floor((hit.top + hit.y) / 2);
    return { hit, rgba: Array.from(c.getImageData(x, y, 1, 1).data) };
  };
  const dim = paint(0.2),
    lit = paint(0.9);
  expect(lit.hit).toEqual(dim.hit);
  expect(lit.rgba).not.toEqual(dim.rgba);
});
it.skipIf(!existsSync('tmp/demo/2026-09-07/69.data'))(
  'shows the same local maxima across views, retaining all original grid points',
  () => {
    const o = options();
    const day = JSON.parse(readFileSync('tmp/demo/2026-09-07/day.data', 'utf8'));
    const raw = JSON.parse(readFileSync('tmp/demo/2026-09-07/69.data', 'utf8'));
    o.width = 1066;
    o.height = 548;
    o.max = 305.5;
    o.heat!.points = day.grids.filter((g) => g.pile_count).map((g) => ({ ...g, value: raw[g.grid_id][0] }));
    const ids = (scene: ReturnType<typeof render>) =>
      scene.hits
        .filter((h) => h.footprint)
        .map((h) => h.point.grid_id)
        .sort();
    const normal = render(o),
      other = render({ ...o, camera: { ...o.camera, angle: 0.55, tilt: 0.595 } });
    expect(normal.hits).toHaveLength(5000);
    expect(ids(normal)).toEqual(ids(other));
    expect(ids(normal)).toContain('115_137');
    const all = render({
      ...o,
      density: 'all',
      makeCanvas: (w, h) => createCanvas(w, h) as unknown as HTMLCanvasElement,
    });
    expect(ids(all).length).toBe(o.heat!.points.filter((p) => p.value != null && p.value > 0).length);
    expect(ids(all).length).toBeGreaterThan(ids(normal).length);
    expect(all.hits).toHaveLength(5000);
    expect(all.highlight?.point.value).toBe(normal.highlight?.point.value);
  },
);

describe('street focus camera & district+street isolation', () => {
  it('fits camera tightly to a street point cluster and respects maxZoom', () => {
    const cam = fitCameraToPoints(
      [
        { lng: 121.515, lat: 31.305 },
        { lng: 121.525, lat: 31.315 },
      ],
      { width: 800, height: 600, camera: startView(), flat: true, maxZoom: 16 },
    );
    expect(cam).not.toBeNull();
    expect(cam!.zoom).toBeGreaterThan(1.5);
    expect(cam!.zoom).toBeLessThanOrEqual(16);
    expect(fitCameraToPoints([], { width: 800, height: 600, camera: startView() })).toBeNull();
  });

  it('isolates same-name streets across different districts during wash & render', () => {
    const o = options();
    o.district = '杨浦区';
    o.street = '同名街道';
    o.heat!.points = [
      { lng: 121.52, lat: 31.31, grid_id: 'yp_1', district: '杨浦区', street: '同名街道', value: 80, quality: 'ok', unit: 'kW' },
      { lng: 121.40, lat: 31.15, grid_id: 'mh_1', district: '闵行区', street: '同名街道', value: 90, quality: 'ok', unit: 'kW' },
    ];
    const scene = render({
      ...o,
      makeCanvas: (w, h) => createCanvas(w, h) as unknown as HTMLCanvasElement,
    });
    expect(scene.hits).toHaveLength(2);
    // Highlight / focused street matches 杨浦区 without crashing or mis-merging
    expect(scene.hits.find((h) => h.point.grid_id === 'yp_1')).toBeTruthy();
  });
});
