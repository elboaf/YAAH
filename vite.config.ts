import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// Vite dev server proxies /api/* to the embedded FastAPI backend
export default defineConfig({
  plugins: [react()],
  clearScreen: false,
  server: {
    port: 1420,
    strictPort: true,
    proxy: {
      '/api': {
        target: 'http://localhost:8765',
        changeOrigin: true,
      },
      // #1182: the run event hub's WebSocket. Without this proxy a
      // browser dev client (Vite origin :1420) cannot reach the backend
      // /ws on :8765 and the live mirror stays dark in development.
      '/ws': {
        target: 'ws://localhost:8765',
        ws: true,
        changeOrigin: true,
      },
    },
  },
  build: {
    outDir: 'dist',
    target: 'es2021',
  },
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./src/test-setup.ts'],
    // Untracked scratch trees (debug worktrees, stray copies) live under
    // .scratch-untracked/ (git-ignored via .git/info/exclude); vitest's
    // default discovery would otherwise pick their test files up and fail
    // on imports that do not exist in this checkout.
    exclude: ['**/node_modules/**', '**/dist/**', '.scratch-untracked/**'],
  },
})
