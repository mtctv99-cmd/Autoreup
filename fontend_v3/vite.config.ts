import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

const backend = process.env.VITE_BACKEND_PROXY_TARGET || 'http://localhost:18001'
const hunterBackend = process.env.VITE_HUNTER_PROXY_TARGET || 'http://127.0.0.1:18091'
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
      '/api/v2/hunter': { target: hunterBackend, changeOrigin: true },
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
