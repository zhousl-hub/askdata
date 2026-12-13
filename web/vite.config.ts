import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// 开发时把接口代理到本机的 Agent 服务，前端与服务同源，不需要 CORS
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: { '/v1': { target: 'http://127.0.0.1:8000', changeOrigin: true } },
  },
})
