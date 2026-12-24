import { defineConfig } from 'vite';
import { svelte } from '@sveltejs/vite-plugin-svelte';
import tailwindcss from '@tailwindcss/vite';

const GATEWAY_TARGET = 'http://127.0.0.1:22085';

export default defineConfig({
  base: '/ui/',
  plugins: [tailwindcss(), svelte()],
  build: {
    outDir: 'dist',
    assetsDir: 'assets',
    emptyOutDir: true,
    sourcemap: false,
  },
  server: {
    host: '127.0.0.1',
    port: 5173,
    proxy: {
      '/ui/session': GATEWAY_TARGET,
      '/ui/sessions': GATEWAY_TARGET,
      '/ui/telemetry': GATEWAY_TARGET,
      '/ui/overview': GATEWAY_TARGET,
      '/ui/attention': GATEWAY_TARGET,
      '/ui/events': GATEWAY_TARGET,
      '/ui/actions': GATEWAY_TARGET,
      '/ui/presence': GATEWAY_TARGET,
      '/ui/pim': GATEWAY_TARGET,
      '/ui/capture': GATEWAY_TARGET,
      '/ui/devices': GATEWAY_TARGET,
      '/ui/board': GATEWAY_TARGET,
      '/ui/attachments': GATEWAY_TARGET,
      '/ui/approvals': GATEWAY_TARGET,
      '/ui/logout': GATEWAY_TARGET,
      '/ui/voice/realtime': {
        target: GATEWAY_TARGET.replace(/^http/, 'ws'),
        ws: true,
      },
    },
  },
});
