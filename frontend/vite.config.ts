import { fileURLToPath, URL } from 'node:url';
import { defineConfig, loadEnv } from 'vite';
import vue from '@vitejs/plugin-vue';

export default defineConfig(({ mode }) => {
  const repoRoot = fileURLToPath(new URL('..', import.meta.url));
  const env = loadEnv(mode, repoRoot, '');
  const apiTarget = env.VITE_API_BASE_URL || 'http://127.0.0.1:8000';

  return {
    envDir: '..',
    // On recent Node versions the built-in localStorage shadows jsdom's
    // per-test storage. Scope the switch to Vitest workers only.
    test: {
      poolOptions: {
        forks: {
          execArgv: process.allowedNodeEnvironmentFlags.has('--no-experimental-webstorage')
            ? ['--no-experimental-webstorage'] : [],
        },
      },
    },
    plugins: [vue()],
    resolve: {
      alias: {
        '@': fileURLToPath(new URL('./src', import.meta.url)),
      },
    },
    server: {
      host: '127.0.0.1',
      port: 5173,
      proxy: {
        '/api': {
          target: apiTarget,
          changeOrigin: true,
        },
      },
    },
    build: {
      outDir: 'dist',
      sourcemap: false,
      cssCodeSplit: true,
      rollupOptions: {
        output: {
          manualChunks(id) {
            const normalized = id.replace(/\\/g, '/');
            if (
              normalized.includes('/node_modules/vue/') ||
              normalized.includes('/node_modules/@vue/') ||
              normalized.includes('/node_modules/vue-router/') ||
              normalized.includes('/node_modules/pinia/')
            ) {
              return 'framework';
            }
            if (normalized.includes('/node_modules/zrender/')) return 'renderer';
            if (
              normalized.includes('/node_modules/echarts/core') ||
              normalized.includes('/node_modules/echarts/lib/core') ||
              normalized.includes('/node_modules/echarts/lib/util') ||
              normalized.includes('/node_modules/echarts/lib/model') ||
              normalized.includes('/node_modules/echarts/lib/view') ||
              normalized.includes('/node_modules/echarts/lib/coord') ||
              normalized.includes('/node_modules/echarts/renderers') ||
              normalized.includes('/node_modules/echarts/lib/renderer')
            ) {
              return 'echarts-core';
            }
          },
        },
      },
    },
  };
});
