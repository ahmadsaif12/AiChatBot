import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'

const backendUrl = process.env.VITE_BACKEND_URL ?? 'http://127.0.0.1:8000'

export default defineConfig({
  plugins: [react()],
  server: {
    // Dev mode only (make dev-frontend + make dev-backend): the browser calls
    // relative /health and /api paths, Vite proxies them to the local backend.
    // In Docker, nginx on :8080 performs the same proxying, so VITE_API_URL
    // stays empty in both modes.
    proxy: {
      '/health': backendUrl,
      '/api': backendUrl,
    },
  },
  test: {
    environment: 'jsdom',
    setupFiles: './src/test/setup.ts',
    globals: true,
  },
})
