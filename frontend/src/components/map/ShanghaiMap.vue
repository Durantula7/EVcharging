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
        <button :aria-pressed="!flat" @click="flat = false">3D</button>
        <button :aria-pressed="flat" @click="flat = true">2D</button>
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
  background: #faf9f5;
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
  border-radius: 6px;
  border: 1px solid #d7dfdb;
  background: #fffefaea;
}
.switches button {
  font: 600 16px Arial;
  color: #566f6d;
  padding: 7px 12px;
}
.switches button[aria-pressed='true'] {
  color: white;
  background: var(--accent);
  border-radius: 4px;
}
.compact .switches {
  left: 10px;
  top: 10px;
}
.compact .switches button {
  font-size: 13px;
  padding: 5px 9px;
}
</style>
