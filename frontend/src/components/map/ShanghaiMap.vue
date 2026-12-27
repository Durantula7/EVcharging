<script setup lang="ts">
import { ref } from 'vue';
import type { Grid, Heat, Point } from '@/api/models';
import CityMap from './CityMap.vue';
defineProps<{
  heat: Heat | null;
  district: string;
  street: string;
  selected?: Grid;
  scaleMax: number;
  immersive?: boolean;
  compact?: boolean;
}>();
const emit = defineEmits<{ district: [name: string]; grid: [point: Point] }>();
const flat = ref(true);
</script>
<template>
  <div class="map-switch" :class="{ compact }">
    <CityMap
      :heat="heat"
      :scale-max="scaleMax"
      :district="district"
      :selected="selected"
      :street="street"
      :flat="flat"
      :compact="compact"
      @grid="emit('grid', $event)"
      @district="emit('district', $event)"
    />
    <div class="switches" role="group" aria-label="地图视图">
      <div>
        <button type="button" :aria-pressed="!flat" aria-label="切换至 3D 视图" @click="flat = false">
          3D
        </button>
        <button type="button" :aria-pressed="flat" aria-label="切换至 2D 视图" @click="flat = true">
          2D
        </button>
      </div>
    </div>
  </div>
</template>
<style scoped>
.map-switch {
  min-height: 0;
  min-width: 0;
  isolation: isolate;
  position: relative;
  overflow: hidden;
  background: var(--bg-surface, #faf9f5);
  container-type: inline-size;
}
.switches {
  position: absolute;
  left: 16px;
  top: 15px;
  z-index: 2;
}
.switches > div {
  display: flex;
  padding: 3px;
  gap: 2px;
  border-radius: var(--radius-sm, 6px);
  border: 1px solid var(--line, #d9e0db);
  background: rgba(255, 254, 250, 0.94);
  box-shadow: var(--shadow-sm, 0 1px 2px rgba(25, 47, 50, 0.04));
}
.switches button {
  font-family: var(--font-sans, inherit);
  font-weight: 600;
  font-size: 14px;
  line-height: 1.2;
  font-variant-numeric: tabular-nums;
  color: var(--ink-sub, #3d5250);
  padding: 6px 12px;
  border-radius: 4px;
  transition:
    background-color var(--dur-fast, 140ms) var(--ease-out),
    color var(--dur-fast, 140ms) var(--ease-out);
}
.switches button:not([aria-pressed='true']):hover {
  background: var(--accent-soft, rgba(8, 124, 120, 0.1));
  color: var(--accent, #087c78);
}
.switches button[aria-pressed='true'] {
  color: #ffffff;
  background: var(--accent, #087c78);
}
.compact .switches {
  left: 10px;
  top: 10px;
}
.compact .switches button {
  font-size: 12.5px;
  padding: 5px 9px;
}
@container (max-width: 480px) {
  .switches {
    left: 10px;
    top: 10px;
  }
  .switches button {
    font-size: 12.5px;
    padding: 5px 9px;
  }
}
</style>
