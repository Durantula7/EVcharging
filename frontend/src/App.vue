<template>
  <RouterView />
</template>

<script setup lang="ts">
import { RouterView } from 'vue-router';
</script>

<style>
*,
*::before,
*::after {
  box-sizing: border-box;
  margin: 0;
  padding: 0;
}

html,
body,
#app {
  width: 100%;
  height: 100%;
  background-color: #0b1220;
  color: #e2e8f0;
  font-family: 'Microsoft YaHei', 'PingFang SC', system-ui, sans-serif;
  font-variant-numeric: tabular-nums;
}
</style>
