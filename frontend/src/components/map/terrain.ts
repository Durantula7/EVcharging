import type { Heat, Point } from '../../api/models';
export type Pair = [number, number];
export type Area = { name: string; center: Pair; rings: Pair[][] };
export type GeoJSON = {
  features: { properties: { name: string; centroid: Pair }; geometry: { coordinates: Pair[][][] } }[];
};
export type Camera = { angle: number; tilt: number; zoom: number; x: number; y: number };
export type Hit = { footprint?: Pair[]; point: Point; x: number; y: number; top: number; radius: number };
type Region = { name: string; rings: Pair[][]; point?: Point };
export type Scene = {
  pillars?: number;
  hits: Hit[];
  regions: Region[];
  highlight?: Hit;
  index?: Map<number, Hit[]>;
};
export type Options = {
  width: number;
  height: number;
  camera: Camera;
  areas: Area[];
  heat: Heat | null;
  max: number;
  district: string;
  street: string;
  grid?: string;
  flat?: boolean;
  streets?: Pair[][];
  moving?: boolean;
  density?: 'peaks' | 'all';
  opacity?: number;
  makeCanvas?: (width: number, height: number) => HTMLCanvasElement;
};
type C = CanvasRenderingContext2D;
export const startView = (): Camera => ({ angle: -0.49, tilt: 0.614, zoom: 1, x: 0, y: 0 });
export const colors = ['#354e76', '#439ca3', '#69c5af', '#f7be69', '#db4e3b'];
const shades = ['#193554', '#0c6673', '#13846a', '#bb641b', '#a42327'];
const districtFill = ['#c5d6de', '#8ebec3', '#68bea9', '#f1b869', '#dd6951'];
const tops = ['#afe4ff', '#c4fbff', '#c1fff4', '#fff4bd', '#ffdad3'];
const centers: Record<string, Pair> = {
  崇明区: [121.57, 31.705],
  嘉定区: [121.19, 31.397],
  宝山区: [121.486, 31.422],
  浦东新区: [121.79, 31.099],
  闵行区: [121.46, 31.055],
  金山区: [121.26, 30.819],
  奉贤区: [121.57, 30.91],
  松江区: [121.2, 31.012],
  青浦区: [121.048, 31.143],
};
export const areasFrom = (geo: GeoJSON): Area[] =>
  geo.features.map((f) => ({
    name: f.properties.name,
    center: f.properties.centroid,
    rings: f.geometry.coordinates.flat(),
  }));
export function grade(value: number | null, max: number) {
  const t = value != null && max > 0 ? Math.sqrt(Math.min(1, Math.max(0, value / max))) : 0;
  return { t, index: Math.min(4, Math.floor(t * 5)) };
}
// Shared projection for geographic boundaries, 500 m cell centers, selection and labels.
// Do not infer the coordinates from grid_id: it is an opaque key.
const cosLatitude = Math.cos((31.27 * Math.PI) / 180);
export function cameraProjection({
  width: w,
  height: h,
  camera,
  flat,
}: Pick<Options, 'width' | 'height' | 'camera' | 'flat'>) {
  const { tilt, zoom, x, y } = camera;
  const angle = flat ? 0 : camera.angle;
  const ca = Math.cos(angle),
    sa = Math.sin(angle);
  const pitch = flat ? Math.PI / 2 : tilt;
  const sin = Math.sin(pitch);
  const scale = Math.min(w * (flat ? 0.83 : 0.681), h * (flat ? 0.761 : Math.min(1.055, 0.74 / sin))) * zoom;
  const middle = h * (flat ? 0.49 : 0.475);
  const cx = w * 0.5 + x,
    cy = middle + y;
  const elevation = flat ? 0 : Math.cos(pitch) * scale;
  const xLon = scale * cosLatitude * ca,
    xLat = scale * sa,
    yLon = scale * cosLatitude * sa * sin,
    yLat = -scale * ca * sin;
  function project(lng: number, lat: number, alt = 0): Pair {
    return [
      cx + (lng - 121.47) * xLon + (lat - 31.27) * xLat,
      cy + (lng - 121.47) * yLon + (lat - 31.27) * yLat - alt * elevation,
    ];
  }
  return { project, scale, elevation, middle };
}

/** Fit a camera to the geographic bounds of a point set (used for street-level focus). */
export function fitCameraToPoints(
  points: Pick<Point, 'lng' | 'lat'>[],
  {
    width,
    height,
    camera,
    flat = false,
    maxZoom = 9,
    padding = 0.14,
  }: {
    width: number;
    height: number;
    camera: Camera;
    flat?: boolean;
    maxZoom?: number;
    padding?: number;
  },
): Camera | null {
  if (!points.length || width <= 0 || height <= 0) return null;
  let minLng = Infinity;
  let maxLng = -Infinity;
  let minLat = Infinity;
  let maxLat = -Infinity;
  for (const point of points) {
    if (!Number.isFinite(point.lng) || !Number.isFinite(point.lat)) continue;
    if (point.lng < minLng) minLng = point.lng;
    if (point.lng > maxLng) maxLng = point.lng;
    if (point.lat < minLat) minLat = point.lat;
    if (point.lat > maxLat) maxLat = point.lat;
  }
  if (!Number.isFinite(minLng) || !Number.isFinite(minLat)) return null;

  const probe = cameraProjection({
    width,
    height,
    camera: { ...camera, zoom: 1, x: 0, y: 0 },
    flat,
  });
  const corners = [
    probe.project(minLng, minLat),
    probe.project(minLng, maxLat),
    probe.project(maxLng, minLat),
    probe.project(maxLng, maxLat),
  ];
  const xs = corners.map(([x]) => x);
  const ys = corners.map(([, y]) => y);
  const minX = Math.min(...xs),
    maxX = Math.max(...xs);
  const minY = Math.min(...ys),
    maxY = Math.max(...ys);
  const spanX = maxX - minX;
  const spanY = maxY - minY;
  const fill = Math.max(0.1, 1 - 2 * padding);
  const rawZoom = Math.min(
    spanX > 1e-6 ? (width * fill) / spanX : maxZoom,
    spanY > 1e-6 ? (height * fill) / spanY : maxZoom,
  );
  const zoom = Math.max(0.68, Math.min(maxZoom, rawZoom));
  const cx = (minX + maxX) / 2;
  const cy = (minY + maxY) / 2;
  const targetX = width * 0.5;
  const targetY = height * 0.5;
  return {
    ...camera,
    zoom,
    x: targetX - (width * 0.5 + zoom * (cx - width * 0.5)),
    y: targetY - (probe.middle + zoom * (cy - probe.middle)),
  };
}
function polygons(c: C, regions: Region[], offset = 0) {
  c.beginPath();
  for (const area of regions)
    for (const ring of area.rings) {
      c.moveTo(ring[0][0], ring[0][1] + offset);
      for (let i = 1; i < ring.length; i++) c.lineTo(ring[i][0], ring[i][1] + offset);
      c.closePath();
    }
}
// A continuous, north-up ink map. District fills share an edge; never stroke
// neighboring paths separately with broad luminous outlines.
function land(c: C, o: Options, regions: Region[], depth: number) {
  c.save();
  c.lineJoin = 'round';
  c.lineCap = 'round';
  if (depth > 0) {
    for (let i = 4; i >= 1; i--) {
      polygons(c, regions, (depth * i) / 4);
      c.fillStyle = ['#ccd9d7', '#bdd0cd', '#afc6c3', '#9eb6b4'][i - 1];
      c.fill();
      if (i === 4) {
        c.strokeStyle = '#9fb7b5';
        c.lineWidth = 0.9;
        c.stroke();
      }
    }
  }
  for (const region of regions) {
    const value = region.point?.value;
    polygons(c, [region]);
    c.fillStyle = region.point
      ? value == null
        ? '#e7e8e5'
        : value === 0
          ? '#e7edeb'
          : districtFill[grade(value, o.max).index]
      : region.name === o.district
        ? '#daece5'
        : '#eeefea';
    c.fill();
  }
  c.restore();
}

function ink(c: C, o: Options, regions: Region[], project: (lng: number, lat: number) => Pair) {
  c.save();
  c.lineJoin = 'round';
  c.lineCap = 'round';
  if (o.streets?.length && !o.moving && o.heat?.mode !== 'district') {
    polygons(c, regions);
    c.save();
    c.clip();
    c.beginPath();
    for (const line of o.streets) {
      let prev = project(...line[0]);
      c.moveTo(...prev);
      for (let i = 1; i < line.length; i++) {
        const next = project(...line[i]);
        c.quadraticCurveTo(...prev, (prev[0] + next[0]) / 2, (prev[1] + next[1]) / 2);
        prev = next;
      }
      c.lineTo(...prev);
    }
    c.strokeStyle = '#61777260';
    c.lineWidth = Math.min(0.94, 0.56 * o.camera.zoom);
    c.stroke();
    c.restore();
  }
  polygons(c, regions);
  c.strokeStyle = o.heat?.mode === 'district' ? '#fffcf5cc' : '#6e86876e';
  c.lineWidth = o.heat?.mode === 'district' ? 1.1 : 0.88;
  c.stroke();
  const chosen = regions.find((r) => r.name === o.district);
  if (chosen) {
    polygons(c, [chosen]);
    c.strokeStyle = o.street ? '#116c6566' : '#116c65';
    c.lineWidth = o.street ? 1.1 : 1.6;
    c.stroke();
  }
  c.restore();
}

// Render only a soft color layer at reduced resolution. Grid coordinates,
// exact values, nulls and hit testing remain independent of this visual kernel.
const palette = Array.from({ length: 256 }, (_, i) => {
  const t = (i / 255) * 4,
    idx = Math.min(3, Math.floor(t));
  const channel = (color: string, k: number) => parseInt(color.slice(1 + k * 2, 3 + k * 2), 16);
  return [0, 1, 2].map(
    (k) => channel(colors[idx], k) * (idx + 1 - t) + channel(colors[idx + 1], k) * (t - idx),
  );
});
let sharedWashCanvas: HTMLCanvasElement | null = null;
let sharedWashMag: Float32Array | null = null;
let sharedWashMass: Float32Array | null = null;

function wash(c: C, o: Options, hits: Hit[], step: number) {
  const make =
    o.makeCanvas ?? (typeof document !== 'undefined' ? () => document.createElement('canvas') : null);
  if (!make || !o.max || !hits.length || step > 15) return;
  const ratio = 2;
  const w = Math.ceil(o.width / ratio),
    h = Math.ceil(o.height / ratio);
  let layer: HTMLCanvasElement;
  if (o.makeCanvas) {
    layer = make(w, h);
    layer.width = w;
    layer.height = h;
  } else {
    if (!sharedWashCanvas) sharedWashCanvas = make(w, h);
    layer = sharedWashCanvas;
    if (layer.width !== w || layer.height !== h) {
      layer.width = w;
      layer.height = h;
    }
  }
  const pen = layer.getContext('2d');
  if (!pen) return;
  const bitmap = pen.createImageData(w, h);
  // Skip the auxiliary raster on test devices without pixel buffers.
  if (!bitmap?.data) return;
  const pixels = bitmap.data;
  const total = w * h;
  let magnitude: Float32Array;
  let mass: Float32Array;
  if (o.makeCanvas) {
    magnitude = new Float32Array(total);
    mass = new Float32Array(total);
  } else {
    if (!sharedWashMag || sharedWashMag.length !== total) {
      sharedWashMag = new Float32Array(total);
      sharedWashMass = new Float32Array(total);
    } else {
      sharedWashMag.fill(0);
      sharedWashMass!.fill(0);
    }
    magnitude = sharedWashMag;
    mass = sharedWashMass!;
  }
  const r = Math.max(2, Math.min(7, step * 1.72));
  const range = Math.ceil(r * 2.5),
    edge = 1 / (2 * r * r);
  const kernel = new Float32Array(range * range * 2 + 1);
  for (let i = 0; i < kernel.length; i++) kernel[i] = Math.exp(-i * edge);
  for (const hit of hits) {
    const { value, district, street } = hit.point;
    if (value == null || value <= 0) continue;
    if (
      o.street
        ? o.street !== street || (o.district && o.district !== district)
        : o.district && o.district !== district
    )
      continue;
    const px = Math.round(hit.x / ratio),
      py = Math.round(hit.y / ratio);
    const v = Math.min(value / o.max, 1);
    for (let y = Math.max(0, py - range); y <= Math.min(h - 1, py + range); y++) {
      const row = y * w,
        dy2 = (y - py) * (y - py);
      for (let x = Math.max(0, px - range); x <= Math.min(w - 1, px + range); x++) {
        const i = row + x,
          k = kernel[dy2 + (x - px) * (x - px)];
        mass[i] += k;
        magnitude[i] += k * v * v;
      }
    }
  }
  for (let i = 0; i < mass.length; i++) {
    if (mass[i] < 0.006) continue;
    const value = Math.min(1, Math.pow(magnitude[i] / mass[i], 0.25));
    const [r, g, b] = palette[Math.round(value * 255)];
    const k = i * 4;
    pixels[k] = r;
    pixels[k + 1] = g;
    pixels[k + 2] = b;
    pixels[k + 3] =
      Math.min(229, 118 + value * 125) * (1 - Math.exp(-mass[i] * 0.14)) * Math.min(1, (15 - step) / 6);
  }
  pen.putImageData(bitmap, 0, 0);
  c.drawImage(layer, 0, 0, w * ratio, h * ratio);
}
const bucketSize = 12;
const key = (x: number, y: number) => Math.floor(x / bucketSize) + Math.floor(y / bucketSize) * 8192;
function addHit(index: Map<number, Hit[]>, item: Hit) {
  // Index only the cells touched by the visible face, including a small pointer tolerance.
  const pad = item.radius + 2;
  for (let i = Math.floor((item.x - pad) / bucketSize); i <= Math.floor((item.x + pad) / bucketSize); i++) {
    for (
      let j = Math.floor((item.top - pad) / bucketSize);
      j <= Math.floor((item.y + pad) / bucketSize);
      j++
    ) {
      const k = i + j * 8192;
      const cell = index.get(k);
      if (cell) cell.push(item);
      else index.set(k, [item]);
    }
  }
}
function labels(c: C, o: Options, project: (lng: number, lat: number) => Pair) {
  c.textAlign = 'center';
  c.textBaseline = 'middle';
  c.lineWidth = 3.1;
  c.strokeStyle = '#fbfaf5dc';
  c.font = o.width < 700 ? '500 12px Microsoft YaHei, sans-serif' : '500 14px Microsoft YaHei, sans-serif';
  const placed: Pair[] = [];
  for (const area of o.areas) {
    const active = area.name === o.district;
    const pos = o.camera.zoom >= 2.6 ? area.center : centers[area.name];
    if (!pos && !active) continue;
    const [x, y] = project(...(pos || area.center));
    if (
      x < 30 ||
      x > o.width - 30 ||
      y < 16 ||
      y > o.height - 16 ||
      placed.some(([u, v]) => Math.abs(u - x) < 62 && Math.abs(v - y) < 23)
    )
      continue;
    placed.push([x, y]);
    c.fillStyle = active ? '#005751' : '#445854';
    c.strokeText(area.name, x, y);
    c.fillText(area.name, x, y);
  }
  if (o.street) {
    const points = (o.heat?.points ?? []).filter(
      (point) => point.street === o.street && (!o.district || point.district === o.district),
    );
    if (points.length) {
      const lng = points.reduce((sum, point) => sum + point.lng, 0) / points.length;
      const lat = points.reduce((sum, point) => sum + point.lat, 0) / points.length;
      const [x, y] = project(lng, lat);
      if (x >= 30 && x <= o.width - 30 && y >= 16 && y <= o.height - 16) {
        c.font =
          o.width < 700 ? '600 13px Microsoft YaHei, sans-serif' : '600 15px Microsoft YaHei, sans-serif';
        c.fillStyle = '#005751';
        c.strokeText(o.street, x, y);
        c.fillText(o.street, x, y);
      }
    }
  }
}
// A world-aligned square projected through the same axes as the point layer.
// The four offsets are shared across all columns at a given orientation.
export function footprint(angle: number, tilt: number, radius: number): Pair[] {
  const ca = Math.cos(angle) * radius,
    sa = Math.sin(angle) * radius,
    k = Math.sin(tilt);
  const face: Pair[] = [
    [-ca + sa, (-sa - ca) * k],
    [ca + sa, (sa - ca) * k],
    [ca - sa, (sa + ca) * k],
    [-ca - sa, (-sa + ca) * k],
  ];
  const near = face.reduce((j, p, i) => (p[1] > face[j][1] ? i : j), 0);
  return [face[(near + 1) % 4], face[near], face[(near + 3) % 4], face[(near + 2) % 4]];
}
function glass(
  c: C,
  hit: Pick<Hit, 'x' | 'y' | 'top' | 'radius'>,
  face: Pair[],
  idx: number,
  opacity: number,
) {
  const { x, y, top, radius: r } = hit;
  const tint = colors[idx],
    bright = tops[idx];
  const [left, near, right, back] = face;
  c.save();
  c.translate(x, y);
  // A light pool and a fine bottom rim keep the foot readable through the walls.
  c.globalAlpha = opacity;
  const halo = c.createRadialGradient(0, 0, 0, 0, 0, r * 2.35);
  halo.addColorStop(0, tint + '72');
  halo.addColorStop(1, tint + '00');
  c.save();
  c.scale(1, 0.55);
  c.fillStyle = halo;
  c.fillRect(-r * 2.4, -r * 2.4, r * 4.8, r * 4.8);
  c.restore();
  const altitude = top - y;
  const rim = (offset: number, fill: string, stroke: string, line: number) => {
    c.beginPath();
    for (const [u, v] of face) c.lineTo(u, v + offset);
    c.closePath();
    c.fillStyle = fill;
    c.fill();
    c.strokeStyle = stroke;
    c.lineWidth = line;
    c.stroke();
  };
  c.lineJoin = 'round';
  rim(0, tint + '2e', tint + 'd8', 1.0);
  const wall = (a: Pair, b: Pair, lit: boolean) => {
    const paint = c.createLinearGradient(0, altitude, 0, 0);
    paint.addColorStop(0, tint + (lit ? 'b9' : '82'));
    paint.addColorStop(0.38, (lit ? tint : shades[idx]) + (lit ? '5a' : '45'));
    paint.addColorStop(0.84, tint + (lit ? '1f' : '14'));
    paint.addColorStop(1, tint + '60');
    c.fillStyle = paint;
    c.beginPath();
    c.moveTo(a[0], a[1]);
    c.lineTo(b[0], b[1]);
    c.lineTo(b[0], b[1] + altitude);
    c.lineTo(a[0], a[1] + altitude);
    c.closePath();
    c.fill();
  };
  wall(left, near, true);
  wall(near, right, false);
  for (const edge of [left, right, near, back]) {
    c.strokeStyle = edge === near ? bright + 'bc' : edge === back ? tint + '2c' : tint + 'd8';
    c.lineWidth = edge === near ? 1.05 : 0.75;
    c.beginPath();
    c.moveTo(edge[0], edge[1]);
    c.lineTo(edge[0], edge[1] + altitude);
    c.stroke();
  }
  c.globalAlpha = 0.25 + 0.75 * opacity;
  rim(altitude, tint + 'b0', bright, 0.92);
  c.restore();
}
let cachedAtlasKey = '';
let cachedAtlasDrawer: ((ctx: C, hit: Hit, idx: number) => void) | undefined;

// Dense views reuse a high-resolution prism for each of the five material
// colors. Slice only its body so that every cap retains the projected angle.
function prismAtlas(o: Options, face: Pair[], radius: number, opacity: number) {
  const cacheKey = `${Math.round(o.camera.angle * 1000)}|${Math.round(o.camera.tilt * 1000)}|${radius.toFixed(2)}|${opacity.toFixed(2)}`;
  if (!o.makeCanvas && cachedAtlasKey === cacheKey && cachedAtlasDrawer) {
    return cachedAtlasDrawer;
  }
  const pad = Math.ceil(radius * 2.6 + 2);
  const segment = Math.ceil(radius + 1);
  const stride = 2 * pad;
  const body = 120;
  const make =
    o.makeCanvas ?? (typeof document !== 'undefined' ? () => document.createElement('canvas') : null);
  if (!make) return;
  const sheet = make(stride * colors.length * 2, (body + 2 * pad) * 2);
  sheet.width = stride * colors.length * 2;
  sheet.height = (body + 2 * pad) * 2;
  const ctx = sheet.getContext('2d');
  if (!ctx) return;
  ctx.scale(2, 2);
  for (let i = 0; i < colors.length; i++) {
    glass(ctx, { x: pad + stride * i, y: pad + body, top: pad, radius }, face, i, opacity);
  }
  const drawer = (ctx: C, hit: Hit, idx: number) => {
    const x = hit.x - pad,
      s = idx * stride * 2,
      h = hit.y - hit.top;
    if (h <= 2 * segment) {
      ctx.drawImage(sheet, s, 0, stride * 2, (body + 2 * pad) * 2, x, hit.top - pad, stride, h + pad * 2);
      return;
    }
    ctx.drawImage(sheet, s, 0, stride * 2, (pad + segment) * 2, x, hit.top - pad, stride, pad + segment);
    ctx.drawImage(
      sheet,
      s,
      (pad + segment) * 2,
      stride * 2,
      (body - 2 * segment) * 2,
      x,
      hit.top + segment,
      stride,
      h - 2 * segment,
    );
    ctx.drawImage(
      sheet,
      s,
      (pad + body - segment) * 2,
      stride * 2,
      (pad + segment) * 2,
      x,
      hit.y - segment,
      stride,
      pad + segment,
    );
  };
  if (!o.makeCanvas) {
    cachedAtlasKey = cacheKey;
    cachedAtlasDrawer = drawer;
  }
  return drawer;
}

// At city scale keep all centroids on the floor, elevating only actual local
// maxima. Stable world cells keep representatives fixed while the view turns.
function summitKey(point: Point, span: number) {
  const col = Math.round(((point.lng - 120) * cosLatitude) / 0.00452);
  const row = Math.round((32 - point.lat) / 0.00452);
  return Math.floor(col / span) + Math.floor(row / span) * 1024;
}
export function drawTerrain(c: C, o: Options): Scene {
  const { areas, heat, width: w, height: h, camera, moving, flat } = o;
  const { project, elevation, scale } = cameraProjection(o);
  c.clearRect(0, 0, w, h);
  const regions = areas.map((a) => ({
    name: a.name,
    rings: a.rings.map((r) => r.map(([x, y]) => project(x, y))),
    point: heat?.mode === 'district' ? heat.points.find((p) => p.district === a.name) : undefined,
  }));
  land(c, o, regions, flat ? 0 : Math.min(16, elevation * 0.027));
  const scene: Scene = { hits: [], regions, index: new Map() };
  if (!heat) {
    ink(c, o, regions, project);
    return scene;
  }
  const byDistrict = heat.mode === 'district',
    step = scale * 0.00452;
  const small = Math.min(5, Math.max(0.85, step * 0.32));
  const extent = flat ? 0 : Math.min(h * 0.21, elevation * (byDistrict ? 0.226 : 0.182));
  const points = byDistrict
    ? areas.flatMap((a) => {
        const item = heat.points.find((p) => p.district === a.name);
        return item ? [{ ...item, lng: a.center[0], lat: a.center[1] }] : [];
      })
    : heat.points;
  const span =
    byDistrict || o.density === 'all' || points.length < 300 ? 1 : Math.max(1, Math.round(24 / step));
  const pillarSize = byDistrict
    ? Math.min(15, scale * 0.016)
    : Math.max(1.05, Math.min(8.5, step * span * 0.204));
  const face = footprint(camera.angle, camera.tilt, pillarSize);
  const hits = scene.hits;
  const elevated = new Map<number, Hit>();
  const groups: Hit[][] = Array.from({ length: 16 }, () => []);
  let peak: Hit | undefined;
  for (let i = 0; i < points.length; i++) {
    const point = points[i];
    const [x, y] = project(point.lng, point.lat);
    if (x < -pillarSize || x > w + pillarSize || y < 0 || y > h + extent) continue;
    const { t, index } = grade(point.value, o.max);
    const hit: Hit = { point, x, y, top: y, radius: small };
    const dim = !!((o.street && point.street !== o.street) || (o.district && point.district !== o.district));
    const group = t === 0 ? (point.value === null ? 0 : point.value === 0 ? 1 : 2) : 3 + index;
    groups[group + (dim ? 0 : 8)].push(hit);
    if (!moving) hits.push(hit);
    const selected = !!o.grid && o.grid === point.grid_id;
    if (selected) scene.highlight = hit;
    if (
      !o.grid &&
      !byDistrict &&
      !o.district &&
      point.value != null &&
      point.value > (peak?.point.value ?? 0)
    )
      peak = hit;
    if (flat || t === 0 || (dim && !selected)) continue;
    const k = span === 1 ? i : summitKey(point, span);
    const existing = elevated.get(k);
    if (
      !existing ||
      selected ||
      ((!o.grid || existing.point.grid_id !== o.grid) && Number(point.value) > Number(existing.point.value))
    )
      elevated.set(k, hit);
  }
  scene.highlight ??= peak;
  if (flat && !byDistrict && !moving) {
    c.save();
    polygons(c, regions);
    c.clip();
    wash(c, o, hits, step);
    c.restore();
  }
  ink(c, o, regions, project);
  // Separate the colored density surface from the glass geometry.
  for (let k = 0; k < groups.length; k++) {
    const batch = groups[k];
    if (!batch.length || byDistrict) continue;
    const idx = (k % 8) - 3;
    const alpha = k < 8 ? 0.1 : 1;
    const tint = idx < 0 ? ['#818987', '#a8b7b2', '#b0a191'][idx + 3] : colors[idx];
    const r = idx < 0 ? Math.max(0.64, small * 0.61) : small;
    c.fillStyle = tint;
    if (idx >= 0 && !moving && (!flat || step >= 9)) {
      c.globalAlpha = alpha * (flat ? 0.17 : 0.09);
      c.beginPath();
      for (const p of batch) c.rect(p.x - r * 2, p.y - r * 2, 4 * r, 4 * r);
      c.fill();
    }
    c.globalAlpha =
      alpha * (idx < 0 ? (idx === -3 ? 0.5 : 0.22) : flat ? Math.min(1, 0.135 + step * 0.055) : 0.3);
    for (const p of batch)
      c.fillRect(
        Math.round(p.x - r),
        Math.round(p.y - r),
        Math.max(1, Math.round(2 * r)),
        Math.max(1, Math.round(2 * r)),
      );
  }
  c.globalAlpha = 1;
  const visible = [...elevated.values()].sort((a, b) => a.y - b.y);
  scene.pillars = visible.length;
  const opacity = o.opacity ?? 0.65;
  const atlas =
    (!moving && visible.length > 250) || (moving && visible.length <= 800)
      ? prismAtlas(o, face, Math.abs(face[0][0]), opacity)
      : undefined;
  for (const hit of visible) {
    const { point, x, y } = hit;
    const { index, t } = grade(point.value, o.max);
    hit.top = y - extent * t;
    hit.footprint = face;
    hit.radius = Math.max(Math.abs(face[0][0]), Math.abs(face[2][0]));
    if (moving && !atlas) {
      c.globalAlpha = opacity * 0.54;
      c.fillStyle = colors[index];
      c.fillRect(x - pillarSize, y - extent * t, pillarSize * 2, extent * t);
      c.globalAlpha = opacity;
      c.fillStyle = tops[index];
      c.fillRect(x - pillarSize, hit.top, pillarSize * 2, Math.max(1, pillarSize * 0.6));
    } else if (atlas) atlas(c, hit, index);
    else glass(c, hit, face, index, opacity);
  }
  c.globalAlpha = 1;
  if (moving) return scene;
  for (const hit of hits) if (!hit.footprint) addHit(scene.index!, hit);
  for (const hit of visible) addHit(scene.index!, hit);
  if (o.grid && scene.highlight) {
    const { x, y, top } = scene.highlight;
    c.strokeStyle = '#fff';
    c.lineWidth = 1.6;
    c.beginPath();
    c.moveTo(x, y);
    c.lineTo(x, top);
    c.stroke();
    c.beginPath();
    c.arc(x, top, 7, 0, Math.PI * 2);
    c.fillStyle = '#063e42';
    c.fill();
    c.stroke();
  }
  labels(c, o, project);
  return scene;
}
export function pickHit(scene: Scene, x: number, y: number) {
  const group = scene.index ? scene.index.get(key(x, y)) : scene.hits;
  if (!group) return;
  let best: Hit | undefined,
    distance = Infinity;
  for (let i = group.length - 1; i >= 0; i--) {
    const hit = group[i];
    const dx = Math.abs(x - hit.x),
      dy = Math.max(hit.top - y, 0, y - hit.y);
    if (dx <= hit.radius && dy <= hit.radius * 0.52 && hit.top < hit.y) return hit;
    const d = dx * dx + dy * dy;
    if (d <= (hit.radius + 1.6) ** 2 && d < distance) {
      best = hit;
      distance = d;
    }
  }
  return best;
}
export function pickRegion(scene: Scene, x: number, y: number) {
  return scene.regions.find((a) =>
    a.rings.some((ring) => {
      let inside = false;
      for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
        const [a, b] = ring[i],
          [u, v] = ring[j];
        if (b > y !== v > y && x < ((u - a) * (y - b)) / (v - b) + a) inside = !inside;
      }
      return inside;
    }),
  );
}
