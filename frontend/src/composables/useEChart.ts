import {
  getCurrentInstance,
  onActivated,
  onMounted,
  onUnmounted,
  shallowRef,
  watch,
  type Ref,
  type ShallowRef,
} from 'vue';
import { init, type ECharts, type EChartsCoreOption } from 'echarts/core';

export interface UseEChartReturn {
  chart: ShallowRef<ECharts | undefined>;
  setOption: (
    option: EChartsCoreOption,
    opts?: boolean | { notMerge?: boolean; lazyUpdate?: boolean },
  ) => void;
  getInstance: () => ECharts | null;
  resize: () => void;
}

export function useEChart(
  el: Ref<HTMLElement | undefined>,
  onInit?: (chart: ECharts) => void,
): UseEChartReturn {
  const chart = shallowRef<ECharts | undefined>(undefined);
  let observer: ResizeObserver | undefined;
  let rafId: number | null = null;
  let mountedEl: HTMLElement | undefined;
  let lastWidth = 0;
  let lastHeight = 0;

  function scheduleResize() {
    if (!chart.value) return;
    if (typeof requestAnimationFrame === 'function') {
      if (rafId !== null) cancelAnimationFrame(rafId);
      rafId = requestAnimationFrame(() => {
        rafId = null;
        if (!chart.value || !mountedEl) return;
        const w = Math.round(mountedEl.clientWidth);
        const h = Math.round(mountedEl.clientHeight);
        if (w <= 0 || h <= 0) return;
        lastWidth = w;
        lastHeight = h;
        chart.value.resize();
      });
      return;
    }
    chart.value.resize();
  }

  function handleResizeObservation() {
    if (!mountedEl || !chart.value) return;
    const w = Math.round(mountedEl.clientWidth);
    const h = Math.round(mountedEl.clientHeight);
    if (w <= 0 || h <= 0) return;
    if (w === lastWidth && h === lastHeight) return;
    lastWidth = w;
    lastHeight = h;
    scheduleResize();
  }

  function teardown() {
    if (rafId !== null && typeof cancelAnimationFrame === 'function') {
      cancelAnimationFrame(rafId);
      rafId = null;
    }
    observer?.disconnect();
    observer = undefined;
    if (chart.value) {
      chart.value.dispose();
      chart.value = undefined;
    }
    mountedEl = undefined;
    lastWidth = 0;
    lastHeight = 0;
  }

  function setup(target: HTMLElement | undefined) {
    if (target === mountedEl) return;
    teardown();
    if (!target) return;
    mountedEl = target;
    lastWidth = Math.round(target.clientWidth);
    lastHeight = Math.round(target.clientHeight);
    const instance = init(target);
    chart.value = instance;
    if (typeof ResizeObserver !== 'undefined') {
      observer = new ResizeObserver(() => handleResizeObservation());
      observer.observe(target);
    }
    onInit?.(instance);
  }

  onMounted(() => {
    setup(el.value);
  });

  if (getCurrentInstance()) {
    onActivated(() => {
      handleResizeObservation();
    });
  }

  watch(
    el,
    (nextEl) => {
      setup(nextEl);
    },
    { flush: 'post' },
  );

  onUnmounted(teardown);

  function setOption(
    option: EChartsCoreOption,
    opts?: boolean | { notMerge?: boolean; lazyUpdate?: boolean },
  ) {
    if (!chart.value) return;
    if (typeof opts === 'boolean') {
      chart.value.setOption(option, { notMerge: opts });
    } else {
      chart.value.setOption(option, opts);
    }
  }

  return {
    chart,
    setOption,
    getInstance: () => chart.value ?? null,
    resize: scheduleResize,
  };
}
