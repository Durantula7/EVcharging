<script setup lang="ts">
import { ref, shallowRef, computed, onMounted, onUnmounted, onActivated, onDeactivated, watch } from 'vue';
import { format, type Grid, type Heat, type Point } from '@/api/models';
import Icon from '@/components/layout/Icon.vue';
import StateView from '@/components/ui/StateView.vue';
import { loadMapAssets } from './mapAssets';
import {
  cameraProjection,
  colors,
  drawTerrain,
  fitCameraToPoints,
  pickHit,
  pickRegion,
  startView,
  type Area,
  type Hit,
  type Options,
  type Pair,
  type Scene,
} from './terrain';
const props = defineProps<{
  heat: Heat | null;
  district: string;
  street: string;
  selected?: Grid;
  scaleMax: number;

  flat: boolean;
  compact?: boolean;
}>();
const emit = defineEmits<{ district: [name: string]; grid: [point: Point] }>();
const cam = ref({ ...startView(), angle: props.flat ? 0 : startView().angle });
const canvas = ref<HTMLCanvasElement>();
const focus = shallowRef<Hit>();
const hover = shallowRef<{ x: number; y: number; point?: Point; name: string }>();
const viewport = ref({ width: 0, height: 0 });
const dragging = ref(false);
const wheeling = ref(false);
const rotateTool = ref(false);
const density = ref<'peaks' | 'all'>('peaks');
const opacity = ref(65);
const pillars = ref(0);
const counts = ref(0);
const compass = computed(
  () =>
    (Math.atan2(Math.sin(cam.value.angle), Math.cos(cam.value.angle) * Math.sin(cam.value.tilt)) * 180) /
    Math.PI,
);
const views = [
  { title: '西南视角', angle: -0.49, tilt: 0.614 },
  { title: '正南视角', angle: 0, tilt: 0.713 },
  { title: '东南视角', angle: 0.55, tilt: 0.595 },
  { title: '西北视角', angle: Math.PI + 0.46, tilt: 0.59 },
];
function preset(v: (typeof views)[number]) {
  cam.value = turn(cam.value, v.angle, v.tilt);
  rotateTool.value = false;
  schedule();
}
function turn(old: ReturnType<typeof startView>, angle: number, tilt: number) {
  const { width, height } = viewport.value;
  if (!width || !height) return old;
  const base = cameraProjection({ width, height, camera: old, flat: false });
  const eastOffset = -old.x / base.scale;
  const southOffset = -old.y / (base.scale * Math.sin(old.tilt));
  const change = angle - old.angle;
  const next = { ...old, angle, tilt };
  const scale = cameraProjection({ width, height, camera: next, flat: false }).scale;
  next.x = -scale * (eastOffset * Math.cos(change) - southOffset * Math.sin(change));
  next.y = -scale * Math.sin(tilt) * (eastOffset * Math.sin(change) + southOffset * Math.cos(change));
  return next;
}
const loading = ref(true);
const fault = ref('');
const clamp = (v: number, lo: number, hi: number) => Math.max(lo, Math.min(v, hi));
const unit = computed(() => (props.heat?.unit === 'ratio' ? '' : props.heat?.unit));
const legend = computed(() =>
  [0, 0.2, 0.4, 0.6, 0.8, 1].map((t) => format(t * t * props.scaleMax, props.heat?.unit, 1)),
);
const tag = computed(() => {
  const f = focus.value;
  if (wheeling.value) return null;
  if (
    !f ||
    props.compact ||
    f.top < 70 ||
    f.top > viewport.value.height - 110 ||
    props.selected ||
    props.district ||
    dragging.value ||
    cam.value.zoom > 1.45
  )
    return null;
  const { width: w, height: h } = viewport.value;
  const y = clamp(f.top - 102, 54, Math.max(54, h - 180));
  const right = f.x < w * 0.6;
  const left = clamp(right ? w - 204 : 84, 10, Math.max(10, w - 192));
  return { point: f.point, x: f.x, y: f.top, top: y, left, end: right ? left : left + 182 };
});
let areas: Area[] = [];
let streets: Pair[][] = [];
let scene: Scene = { hits: [], regions: [] };
let frame = 0,
  disposed = false,
  settle = 0;
let drag: { x: number; y: number; pan: boolean; from: ReturnType<typeof startView>; id: number } | undefined;
let lastSelection = '';
let streetCameraKey = '';
let streetCameraActive = false;
let rendered = startView();
let sizeObserver: ResizeObserver | undefined;
function focusStreetCamera(width: number, height: number) {
  if (props.street) {
    const key = `${props.district}|${props.street}`;
    if (key === streetCameraKey) return;
    const points = (props.heat?.points ?? []).filter(
      (point) => point.street === props.street && (!props.district || point.district === props.district),
    );
    if (!points.length) return;
    const fitted = fitCameraToPoints(points, {
      width,
      height,
      camera: cam.value,
      flat: props.flat,
      maxZoom: 16,
    });
    if (!fitted) return;
    cam.value = fitted;
    streetCameraKey = key;
    streetCameraActive = true;
    rotateTool.value = false;
    return;
  }
  if (!streetCameraActive) return;
  const next = startView();
  if (props.flat) next.angle = 0;
  cam.value = next;
  streetCameraKey = '';
  streetCameraActive = false;
  rotateTool.value = false;
}
function draw() {
  const el = canvas.value;
  if (!el || !areas.length) return;
  const ctx = el.getContext('2d');
  if (!ctx) {
    fault.value = '无法绘制地图，请启用浏览器画布';
    return;
  }
  const w = el.clientWidth,
    h = el.clientHeight;
  if (!w || !h) return;
  if (viewport.value.width !== w || viewport.value.height !== h) {
    const old = viewport.value;
    if (old.width && old.height) {
      const size = { camera: cam.value, flat: props.flat };
      const ratio =
        cameraProjection({ ...size, width: w, height: h }).scale /
        cameraProjection({ ...size, ...old }).scale;
      cam.value.x *= ratio;
      cam.value.y *= ratio;
    }
    viewport.value = { width: w, height: h };
  }
  if ((drag?.pan && dragging.value) || wheeling.value) {
    const c = cam.value,
      base = rendered;
    const ratio = c.zoom / base.zoom;
    const cy = cameraProjection({ width: w, height: h, camera: c, flat: props.flat }).middle;
    const tx = w * 0.5 + c.x - ratio * (w * 0.5 + base.x);
    const ty = cy + c.y - ratio * (cy + base.y);
    el.style.transform = 'translate3d(' + tx + 'px,' + ty + 'px,0) scale(' + ratio + ')';
    return;
  }
  focusStreetCamera(w, h);
  el.style.transform = '';
  const dpr = Math.min(1.8, Math.max(1.35, window.devicePixelRatio || 1));
  const pw = Math.round(w * dpr),
    ph = Math.round(h * dpr);
  if (el.width !== pw || el.height !== ph) {
    el.width = pw;
    el.height = ph;
  }
  ctx.setTransform(pw / w, 0, 0, ph / h, 0, 0);
  const options: Options = {
    width: w,
    height: h,
    areas,
    streets,
    camera: cam.value,
    heat: props.heat,
    max: props.scaleMax,
    district: props.district,
    street: props.street,
    grid: props.selected?.grid_id,
    flat: props.flat,
    density: density.value,
    opacity: opacity.value / 100,
    moving: dragging.value || wheeling.value,
  };
  if (props.selected && lastSelection !== options.grid) {
    const { project } = cameraProjection(options);
    const [x, y] = project(props.selected.lng, props.selected.lat);
    if (x < w * 0.2 || x > w * 0.69 || y < h * 0.21 || y > h * 0.83) {
      cam.value.x += w * 0.5 - x;
      cam.value.y += h * 0.57 - y;
    }
  }
  lastSelection = options.grid || '';
  rendered = { ...cam.value };
  scene = drawTerrain(ctx, options);
  focus.value = scene.highlight;
  if (!dragging.value) {
    pillars.value = scene.pillars || 0;
    counts.value = scene.hits.length;
  }
}
function schedule() {
  hover.value = undefined;
  if (!frame)
    frame = requestAnimationFrame(() => {
      frame = 0;
      draw();
    });
}
function reset() {
  clearTimeout(settle);
  wheeling.value = false;
  cam.value = startView();
  if (props.flat) cam.value.angle = 0;
  rotateTool.value = false;
  schedule();
}
function locate(e: PointerEvent | WheelEvent) {
  const box = canvas.value!.parentElement!.getBoundingClientRect();
  return [
    ((e.clientX - box.left) * viewport.value.width) / box.width,
    ((e.clientY - box.top) * viewport.value.height) / box.height,
  ];
}
function zoom(f: number, anchor?: number[]) {
  const v = cam.value,
    old = v.zoom;
  const { width, height } = viewport.value;
  const target = anchor || [width * 0.5, height * 0.5];
  const centerY = cameraProjection({ width, height, camera: v, flat: props.flat }).middle;
  v.zoom = clamp(v.zoom * f, 0.68, 16);
  v.x += (target[0] - width * 0.5 - v.x) * (1 - v.zoom / old);
  v.y += (target[1] - centerY - v.y) * (1 - v.zoom / old);
  schedule();
}
function centerCity() {
  const v = startView();
  if (props.flat) v.angle = 0;
  v.zoom = 2.65;
  const { width, height } = viewport.value;
  const [x, y] = cameraProjection({ width, height, camera: v, flat: props.flat }).project(121.476, 31.23);
  v.x = width * 0.5 - x;
  v.y = height * 0.6 - y;
  cam.value = v;
  rotateTool.value = false;
  schedule();
}
function wheel(e: WheelEvent) {
  if (!canvas.value || drag) return;
  wheeling.value = true;
  zoom(Math.exp(clamp(-e.deltaY * 0.0015, -0.35, 0.35)), locate(e));
  clearTimeout(settle);
  settle = window.setTimeout(() => {
    wheeling.value = false;
    schedule();
  }, 160);
}
function down(e: PointerEvent) {
  if (!e.isPrimary || !viewport.value.width) return;
  if (wheeling.value) {
    clearTimeout(settle);
    wheeling.value = false;
    draw();
  }
  const [x, y] = locate(e);
  drag = {
    x,
    y,
    pan: props.flat || (!rotateTool.value && !e.shiftKey && e.button === 0),
    from: { ...cam.value },
    id: e.pointerId,
  };
  canvas.value?.setPointerCapture(e.pointerId);
}
function move(e: PointerEvent) {
  if (!viewport.value.width) return;
  const [x, y] = locate(e);
  if (drag) {
    if (e.pointerId !== drag.id) return;
    const dx = x - drag.x,
      dy = y - drag.y;
    if (!dragging.value && Math.hypot(dx, dy) < 4) return;
    dragging.value = true;
    if (drag.pan) {
      cam.value.x = drag.from.x + dx;
      cam.value.y = drag.from.y + dy;
    } else {
      cam.value = turn(
        drag.from,
        drag.from.angle + dx * 0.0045,
        clamp(drag.from.tilt + dy * 0.004, 0.34, 1.31),
      );
    }
    schedule();
    return;
  }
  if (wheeling.value) return;
  const hit = pickHit(scene, x, y);
  const region = hit ? undefined : pickRegion(scene, x, y);
  const point = hit?.point || region?.point;
  hover.value =
    point || region
      ? {
          point,
          name: point?.district || region?.name || '',
          x: clamp(x + 18, 8, Math.max(8, viewport.value.width - 240)),
          y: clamp(y - 90, 8, Math.max(8, viewport.value.height - 95)),
        }
      : undefined;
}
function end(e: PointerEvent) {
  if (!drag || drag.id !== e.pointerId) return;
  if (!dragging.value && e.type === 'pointerup') {
    const [x, y] = locate(e);
    const p = pickHit(scene, x, y)?.point;
    const name = p?.district || pickRegion(scene, x, y)?.name;
    if (p?.grid_id && props.heat?.mode === 'grid') emit('grid', p);
    else if (name) emit('district', name);
  }
  drag = undefined;
  dragging.value = false;
  schedule();
}
function keys(e: KeyboardEvent) {
  const v = cam.value;
  if (props.flat && e.key.startsWith('Arrow')) {
    const step = 36;
    switch (e.key) {
      case 'ArrowLeft':
        cam.value.x += step;
        break;
      case 'ArrowRight':
        cam.value.x -= step;
        break;
      case 'ArrowUp':
        cam.value.y += step;
        break;
      case 'ArrowDown':
        cam.value.y -= step;
        break;
    }
    e.preventDefault();
    schedule();
    return;
  }
  switch (e.key) {
    case 'ArrowLeft':
      cam.value = turn(v, v.angle - 0.14, v.tilt);
      break;
    case 'ArrowRight':
      cam.value = turn(v, v.angle + 0.14, v.tilt);
      break;
    case 'ArrowUp':
      cam.value = turn(v, v.angle, Math.min(1.31, v.tilt + 0.1));
      break;
    case 'ArrowDown':
      cam.value = turn(v, v.angle, Math.max(0.34, v.tilt - 0.1));
      break;
    case '+':
    case '=':
      zoom(1.25);
      break;
    case '-':
      zoom(0.8);
      break;
    case '0':
      reset();
      break;
    default:
      return;
  }
  e.preventDefault();
  schedule();
}
watch(
  () => props.flat,
  () => {
    const old = !props.flat;
    const { width, height } = viewport.value;
    const { scale } = cameraProjection({ width, height, camera: cam.value, flat: old });
    const rotation = cam.value.angle;
    const dy = cam.value.y / (old ? 1 : Math.sin(cam.value.tilt));
    const dx = cam.value.x;
    cam.value.angle = props.flat ? 0 : startView().angle;
    cam.value.tilt = startView().tilt;
    if (scale) {
      const delta = cam.value.angle - rotation;
      const ratio = cameraProjection({ width, height, camera: cam.value, flat: props.flat }).scale / scale;
      cam.value.x = ratio * (dx * Math.cos(delta) - dy * Math.sin(delta));
      cam.value.y =
        ratio * (dx * Math.sin(delta) + dy * Math.cos(delta)) * (props.flat ? 1 : Math.sin(cam.value.tilt));
    }
    rotateTool.value = false;
    schedule();
  },
);
async function loadAssets() {
  loading.value = true;
  fault.value = '';
  try {
    const assets = await loadMapAssets();
    if (disposed) return;
    areas = assets.areas;
    streets = assets.streets;
    loading.value = false;
    if (!canvas.value) return;
    if (!sizeObserver && typeof ResizeObserver !== 'undefined') {
      sizeObserver = new ResizeObserver(() => {
        const el = canvas.value;
        if (!el || !el.clientWidth || !el.clientHeight) return;
        if (el.clientWidth === viewport.value.width && el.clientHeight === viewport.value.height) {
          return;
        }
        schedule();
      });
      sizeObserver.observe(canvas.value);
    }
    draw();
  } catch (e) {
    if (!disposed) {
      console.error(e);
      loading.value = false;
      fault.value = '区界文件读取失败，请重试。';
    }
  }
}
onMounted(loadAssets);
onActivated(() => {
  const el = canvas.value;
  if (!el || !areas.length) return;
  if (el.clientWidth > 0 && el.clientHeight > 0 && (el.clientWidth !== viewport.value.width || el.clientHeight !== viewport.value.height)) {
    schedule();
  }
});
onDeactivated(() => {
  hover.value = undefined;
  wheeling.value = false;
  dragging.value = false;
  if (frame) {
    cancelAnimationFrame(frame);
    frame = 0;
  }
  clearTimeout(settle);
});
watch(
  () => [
    props.heat,
    props.district,
    props.street,
    props.selected,
    props.scaleMax,
    props.flat,
    density.value,
    opacity.value,
  ],
  () => {
    if (!props.heat || !focus.value || !props.heat.points.includes(focus.value.point)) {
      focus.value = undefined;
      scene = { hits: [], regions: [] };
    }
    schedule();
  },
);
onUnmounted(() => {
  disposed = true;
  sizeObserver?.disconnect();
  cancelAnimationFrame(frame);
  clearTimeout(settle);
});
</script>
<template>
  <div class="map-area city" :class="{ compact, flat }">
    <div v-if="!flat" class="view-options" role="group" aria-label="三维视角">
      <button
        v-for="v in views"
        :key="v.title"
        type="button"
        :title="v.title"
        :aria-label="v.title"
        :aria-pressed="Math.abs(cam.angle - v.angle) < 0.001"
        @click="preset(v)"
      >
        {{ v.title.slice(0, 2) }}
      </button>
    </div>
    <canvas
      ref="canvas"
      class="terrain"
      :class="{ dragging, pick: hover }"
      tabindex="0"
      aria-label="上海充电地图。拖动平移，3D 下按 Shift 拖动旋转，滚轮缩放，方向键改变角度，按 0 复位。"
      @pointerdown="down"
      @pointermove="move"
      @pointerup="end"
      @pointercancel="end"
      @lostpointercapture="end"
      @pointerleave="hover = undefined"
      @wheel.prevent="wheel"
      @keydown="keys"
      @contextmenu.prevent
    />
    <div v-if="!flat" class="depth-panel">
      <div v-if="heat?.mode === 'grid'" class="depth-options" role="group" aria-label="柱体显示密度">
        <button
          type="button"
          aria-label="局部峰值柱"
          :aria-pressed="density === 'peaks'"
          title="保留全部网格点，突出邻近网格中的峰值"
          @click="density = 'peaks'"
        >
          峰值柱
        </button>
        <button
          type="button"
          aria-label="全部柱"
          :aria-pressed="density === 'all'"
          title="所有正值网格均显示柱体"
          @click="density = 'all'"
        >
          全部柱
        </button>
      </div>
      <label
        >透明度<input
          aria-label="柱体透明度"
          type="range"
          min="10"
          max="80"
          step="5"
          :value="100 - opacity"
          @input="opacity = 100 - Number(($event.target as HTMLInputElement).value)"
        />{{ 100 - opacity }}%</label
      >
      <span v-if="heat?.mode === 'grid'" aria-label="可见网格及柱数"
        >视野内 {{ format(counts) }} 点 · {{ format(pillars) }} 柱</span
      >
    </div>
    <div class="compass" v-if="!flat" aria-hidden="true">
      <svg width="40" height="40" viewBox="0 0 42 42">
        <circle cx="21" cy="21" r="20" stroke="#72968b" stroke-dasharray="2 3" fill="#fffefabb" />
        <g :transform="'rotate(' + compass + ' 21 21)'">
          <path d="M21 4 15 24 21 21 27 24Z" fill="#0b746b" />
          <path d="M21 38 15 24 21 27 27 24Z" fill="#b1c6bd" />
        </g>
      </svg>
    </div>
    <div v-if="fault" class="map-failure">
      <StateView state="error" :message="fault" compact @retry="loadAssets" />
    </div>
    <div v-else-if="loading" class="map-loading">
      <StateView state="loading" message="正在加载地图…" compact />
    </div>
    <div class="tools" role="toolbar" aria-label="地图操作工具">
      <button type="button" @click="zoom(1.32)" title="放大" aria-label="放大">＋</button>
      <button type="button" @click="zoom(1 / 1.32)" title="缩小" aria-label="缩小">−</button>
      <button
        v-if="!flat"
        type="button"
        :aria-pressed="rotateTool"
        @click="rotateTool = !rotateTool"
        title="切换旋转与平移"
        aria-label="旋转视角"
      >
        <Icon name="rotate" />
      </button>
      <button type="button" @click="centerCity" title="聚焦中心城区" aria-label="聚焦中心城区">
        <Icon name="pin" />
      </button>
      <button type="button" @click="reset" title="恢复默认视角" aria-label="复位地图">
        <Icon name="reset" />
      </button>
    </div>
    <div class="guide-key" v-if="heat" tabindex="0" :aria-label="flat ? '强度分级图例' : '柱高分级图例'">
      <div>
        <b>{{ heat.unit === 'ratio' ? '%' : heat.unit }}</b><span>低 → 高 · P99</span>
      </div>
      <div
        class="ramp"
        :style="flat ? { background: 'linear-gradient(to right,' + colors.join(',') + ')' } : {}"
      >
        <i
          v-for="(fill, i) in colors"
          :key="fill"
          :style="{ background: flat ? 'transparent' : fill }"
          :title="legend[i] + ' – ' + legend[i + 1]"
        />
      </div>
      <div>
        <span>0</span><span>{{ legend[5] }}+</span>
      </div>
      <p><i />零值　<i />缺测</p>
      <section class="scale-info">
        <strong>{{ flat ? '强度分级' : '柱高分级' }} · {{ heat.unit === 'ratio' ? '%' : heat.unit }}</strong>
        <div v-for="(fill, i) in colors" :key="fill">
          <i :style="{ background: fill }" />{{ legend[i] }}{{ i === 4 ? ' 及以上' : ' – ' + legend[i + 1] }}
        </div>
        <small>底色表示周边强度，点选查看网格原值。灰点为缺测，P99 以上按最高档显示。</small>
      </section>
    </div>
    <div v-if="tag" class="leader">
      <svg width="100%" height="100%">
        <polyline
          :points="
            [tag.x, tag.y, tag.x + (tag.end - tag.x) * 0.68, tag.top + 45, tag.end, tag.top + 45].join(' ')
          "
          fill="none"
          stroke="#416f70"
          stroke-width="1.5"
        />
        <circle :cx="tag.x" :cy="tag.y" r="5" fill="#d35432" stroke="white" stroke-width="1.5" />
        <circle :cx="tag.x" :cy="tag.y" r="12" stroke="#c64c30" fill="none" class="beacon" />
      </svg>
      <button
        type="button"
        class="hotspot"
        :style="{ top: tag.top + 'px', left: tag.left + 'px' }"
        :aria-label="'定位峰值网格 ' + tag.point.grid_id + ' ' + tag.point.street"
        @click="emit('grid', tag.point)"
      >
        <small>峰值网格 · {{ tag.point.district }}</small>
        <b
          >{{ format(tag.point.value, heat?.unit) }} <em>{{ unit }}</em></b
        >
        {{ tag.point.street }}
      </button>
    </div>
    <div v-if="hover" class="hint" :style="{ left: hover.x + 'px', top: hover.y + 'px' }">
      {{ hover.name }} {{ hover.point?.street }}
      <template v-if="hover.point"
        ><br />{{ hover.point.grid_id }}　<b>{{
          hover.point.value == null
            ? hover.point.quality === 'undefined'
              ? '无定义'
              : '缺测'
            : format(hover.point.value, heat?.unit) + ' ' + unit
        }}</b></template
      >
    </div>
    <div v-if="!compact" class="instructions">
      {{ rotateTool ? '拖动旋转' : '拖动平移' }} · 滚轮缩放{{ flat ? '' : ' · Shift 拖动旋转' }}
    </div>
  </div>
</template>
<style scoped src="./city.css"></style>
