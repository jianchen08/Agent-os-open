/**
 * 6a3736dfc440 M2a 修复轮功能验证 · 复现脚本专用 vitest 配置。
 *
 * 目的：把验证用前端 spec（落在 docs/working/，不入仓内测试树——签发测试只读，
 * 验证方不改测试树）接到 frontend 的真实运行环境（jsdom + alias + setup）上。
 * 放在 frontend/ 内是为复用其 node_modules 解析（vitest/config 等）。
 */
import path from 'path'
import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'

const REPO = path.resolve(__dirname, '..')
const SPEC = path.resolve(__dirname, '6a3736dfc440_M2a_verify_repro_frontend.spec.tsx')

export default defineConfig({
  root: __dirname,
  plugins: [react()],
  resolve: {
    alias: {
      '@rjsf/validator-ajv8': path.resolve(__dirname, './node_modules/@rjsf/validator-ajv8'),
      '@': path.resolve(__dirname, './src'),
      '@/components': path.resolve(__dirname, './src/components'),
      '@/pages': path.resolve(__dirname, './src/pages'),
      '@/stores': path.resolve(__dirname, './src/stores'),
      '@/services': path.resolve(__dirname, './src/services'),
      '@/types': path.resolve(__dirname, './src/types'),
      '@/utils': path.resolve(__dirname, './src/utils'),
      '@/hooks': path.resolve(__dirname, './src/hooks'),
      '@/constants': path.resolve(__dirname, './src/constants'),
      '@/assets': path.resolve(__dirname, './src/assets'),
    },
  },
  test: {
    environment: 'jsdom',
    setupFiles: [path.resolve(__dirname, './src/test/setup.ts')],
    include: [SPEC],
    globals: true,
    testTimeout: 10000,
    hookTimeout: 10000,
    watch: false,
    maxWorkers: 4,
    server: { deps: { inline: [/\/@rjsf\//] } },
    css: false,
  },
})
