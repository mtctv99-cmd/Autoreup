import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

const backend = process.env.VITE_BACKEND_PROXY_TARGET || 'http://localhost:18001'
// The running API process can predate the OAuth routes (they live in the repo
// but not in memory), so the consent flow is served by the small OAuth app on
// 18101 until the stack is restarted. Point VITE_YOUTUBE_OAUTH_TARGET at the
// backend once `/api/youtube-oauth/*` answers there.
const youtubeOauth = process.env.VITE_YOUTUBE_OAUTH_TARGET || 'http://127.0.0.1:18101'

export default defineConfig({
  plugins: [react()],
  server: {
    host: '0.0.0.0',
    port: 15173,
    watch: {
      usePolling: true,
      interval: 1000,
    },
    proxy: {
      // Must stay before '/api': Vite matches the first proxy prefix.
      '/api/youtube-oauth': { target: youtubeOauth, changeOrigin: true },
      '/api': { target: backend, changeOrigin: true },
      '/metrics': { target: backend, changeOrigin: true },
      '/ws': { target: backend.replace(/^http/, 'ws'), ws: true },
    },
  },
  build: {
    rollupOptions: {
      output: {
        manualChunks: {
          'vendor-react': ['react', 'react-dom', 'react-router-dom'],
          'vendor-motion': ['framer-motion'],
          'vendor-icons': ['@phosphor-icons/react'],
        },
      },
    },
  },
})
