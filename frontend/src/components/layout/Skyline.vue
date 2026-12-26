<script setup lang="ts">
defineProps<{ bank: 'bund' | 'lujiazui' }>();
</script>

<template>
  <svg
    class="skyline"
    viewBox="0 0 202 62"
    aria-hidden="true"
    fill="none"
    stroke-linejoin="round"
    stroke-linecap="round"
  >
    <defs>
      <linearGradient :id="'sky-' + bank" x1="0" x2="0" y1="0" y2="1">
        <stop stop-color="#9dbeb5" stop-opacity=".3" />
        <stop offset="1" stop-color="#83aaa1" stop-opacity=".05" />
      </linearGradient>
    </defs>
    <g :fill="'url(#sky-' + bank + ')'" stroke="#93aba3" stroke-width="1.1">
      <path
        v-if="bank === 'bund'"
        d="M32 51V43H42V35H51V41H57V31H65V51M83 51V37H92V42H99V30H108V40H114V51M143 51V36H149V30H156V36H162V51M166 51V43H175V47H181V51"
      />
      <path
        v-else
        d="M17 51V45H24V39H31V43H38V51M59 51V31H66V39H71V51M94 51V33H101V51M122 51V28H131V36H138V43H144V51M151 51V38H160V45H169V51"
      />
    </g>
    <g v-if="bank === 'bund'" stroke="#688f87" stroke-width="1.4">
      <!-- Garden Bridge and the Customs House clock tower. -->
      <path
        d="M5 51 18 42H32L46 51M12 47H40M17 43l6 8 6-8 7 8M58 51V38H67V27H70V22L75 18 80 22V27H83V38H91V51M67 38H83M67 27H83M75 18V14"
      />
      <circle cx="75" cy="32" r="3" />
      <path d="M63 42V48M69 42V48M75 42V48M81 42V48M87 42V48M102 35V48M152 35V48" opacity=".62" />
      <!-- Oriental Pearl Tower. -->
      <path
        d="M127 3V51M125 23 123 31M129 23 131 31M113 51 122 39M141 51 132 39M121 51 125 41M133 51 129 41"
      />
      <g fill="#f1f5ef" stroke="#4b8075">
        <circle cx="127" cy="12" r="1.6" />
        <circle cx="127" cy="20" r="3.6" />
        <circle cx="127" cy="36" r="6.6" />
      </g>
      <path d="M123 20H131M120 35H134M121 38H133" />
      <circle cx="127" cy="3" r="1.45" stroke="none" fill="#357567" />
    </g>
    <g v-else stroke="#658d85" stroke-width="1.4">
      <!-- Jin Mao Tower, Shanghai Tower and the World Financial Center. -->
      <path
        d="M41 51V37H43V31H45V25H47V19H49V15H51V19H53V25H55V31H57V37H59V51M50 15V10M45 31H55M43 37H57M45 41H55M45 45H55"
      />
      <path
        d="M70 51Q81 29 76 8L88 4Q85 22 94 51M76 8 88 4M77 12 88 8M76 51Q85 28 81 7M87 51Q80 25 88 4"
        :fill="'url(#sky-' + bank + ')'"
      />
      <path d="M103 51 106 13H120L123 51M109 16H117L115 22H111ZM107 26 118 51M118 26 108 51" />
      <path
        d="M32 49V45M127 33V49M132 40V49M146 51V33L153 31V51M162 51V41H170V51M175 51V46H183V51"
        stroke="#89a59c"
      />
    </g>
    <path d="M4 51H198" stroke="#79968c" stroke-width="1.3" />
    <path d="M28 55H68M74 55H135M141 55H174M57 58H101M112 58H139" stroke="#8fa8a1" opacity=".58" />
  </svg>
</template>

<style scoped>
.skyline {
  display: block;
  width: 50%;
  height: auto;
  min-width: 0;
  opacity: 0.8;
}
.skyline:first-child {
  mask-image: linear-gradient(90deg, transparent, black 20%);
}
.skyline:last-child {
  mask-image: linear-gradient(270deg, transparent, black 20%);
}
</style>
