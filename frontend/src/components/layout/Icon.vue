<script setup lang="ts">
defineProps<{ name: string; size?: number }>();
const paths: Record<string, string> = {
  columns: 'M3 20h18M5 16V9h3v7M11 16V4h3v12M17 16v-5h3v5',
  sidebar: 'M4 4h16a1 1 0 0 1 1 1v14a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1Zm5 0v16',
  scatter: 'M3 3v18h18M6 15h.5M10 11h.5M12 16h.5M13 7h.5M17 11h.5M20 5h.5',
  bias: 'M2 12h20M5 12V5h3v7M11 12v7h3v-7M17 12V8h3v4',
  distribution:'M3 20h18M5 16v-3M9 16V8m4 8V4m4 12V9m4 7v-2',
  help: 'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0ZM9 9a3 3 0 1 1 4.5 2.6C12 12.5 12 13 12 14m0 3v.2',
  calendar: 'M5 5h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V7q0-2 2-2ZM8 3v4m8-4v4M3 10h18',
  swap: 'M3 8h17l-4-4M21 16H4l4 4',
  new: 'M5 12h14M12 5v14',
  back: 'M20 12H4l6-6m-6 6 6 6',
  send: 'M12 20V4m-7 7 7-7 7 7',
  save: 'M6 3h12v18l-6-4-6 4z',
  star: 'm12 2 2.9 6.2L22 9l-5 5 1.3 7-6.3-3.4L5.7 21 7 14 2 9l7.1-.8Z',
  bars: 'M4 5h16M4 12h11M4 19h6',
  database: 'M3 6a9 3.5 0 1 0 18 0 9 3.5 0 1 0-18 0M3 6v12a9 3.5 0 0 0 18 0V6M3 12a9 3.5 0 0 0 18 0',
  forward: 'M6 18 18 6M7 6h11v11',
  cube: 'M12 2 2 7.5v9L12 22l10-5.5v-9L12 2ZM2 7.5 12 13l10-5.5M12 13v9M7 5l10 5.5',
  city: 'M2 21h20M4 21V8h5m0 13V3h8v18m0-10h4v10M12 7h2m-2 4h2m-2 4h2',
  pan: 'M12 2v20M2 12h20M9 5l3-3 3 3M5 9l-3 3 3 3m14-6 3 3-3 3m-10 4 3 3 3-3',
  rotate: 'M4 13c-5-7 12-10 16-4s-6 10-13 7m3-4-4 4 4 4M12 2v7',
  search: 'M18 10a8 8 0 1 1-16 0 8 8 0 1 1 16 0M16 16l6 6',
  reset: 'M4 10V4m0 6h6M4 10a8.4 8.4 0 1 1 1.5 7',
  realtime: 'M2 12h4l4-9 4 18 4-9h4',
  history: 'M3 11a9 9 0 1 1 2 7M3 4v7h6M12 7v5l4 2',
  forecast: 'M3 20h18M4 16l5-6 4 3 7-9M14 4h6v6',
  chat: 'M20 13v3a3 3 0 0 1-3 3H9l-5 3v-5a3 3 0 0 1-1-2V7a3 3 0 0 1 3-3h5M17 1l1.5 4.5L23 7l-4.5 1.5L17 13l-1.5-4.5L11 7l4.5-1.5ZM7 13h5',
  expand: 'M3 9V3h6M15 3h6v6M21 15v6h-6M9 21H3v-6',
  shrink: 'M9 3v6H3M21 9h-6V3M15 21v-6h6M3 15h6v6',
  car: 'M3 18v-6l2-2 2-6h10l2 6 2 2v6H3Zm2-8h14M6 14h2m8 0h2M5 18v2m14-2v2',
  bolt: 'M14 2 4 14h7l-1 8 10-13h-7z',
  plug: 'M4 21V5a2 2 0 0 1 2-2h7a2 2 0 0 1 2 2v16M2 21h15M7 7h5v4H7zM15 13h1a2 2 0 0 1 2 2v1a2 2 0 0 0 4 0V8l-3-3',
  pin: 'M19 10c0 5-7 12-7 12S5 15 5 10a7 7 0 1 1 14 0ZM15 10a3 3 0 1 1-6 0 3 3 0 1 1 6 0Z',
  clock: 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 6v6l4 2',
  tune: 'M3 7h5m5 0h8M3 17h9m5 0h4M8 5h5v4H8zM12 15h5v4h-5z',
  alert: 'M10.3 4.3a2 2 0 0 1 3.4 0L22 19a1.4 1.4 0 0 1-1.2 2H3.2A1.4 1.4 0 0 1 2 19ZM12 10v4m0 3v.2',
  grid: 'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z',
  layers: 'M2 8l10-5 10 5-10 5zM2 12l10 5 10-5M2 16l10 5 10-5',
  arrow: 'M4 12h16m-6-6 6 6-6 6',
  check: 'm4 12 5 5L20 6',
  close: 'M5 5l14 14M19 5 5 19',
  bell: 'M5 10a7 7 0 1 1 14 0v5l2 3H3l2-3zM10 21h4',
  compare: 'M3 7h17l-4-4M21 17H4l4 4',
};
</script>
<template>
  <svg
    :width="size || 22"
    :height="size || 22"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    stroke-width="1.8"
    stroke-linecap="round"
    stroke-linejoin="round"
    aria-hidden="true"
  >
    <path :d="paths[name]" />
  </svg>
</template>
