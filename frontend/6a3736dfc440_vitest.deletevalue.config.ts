/**
 * 6a3736dfc440 M2a 修复轮功能验证 · 删值实验（delete-value）专用 vitest 配置。
 *
 * 目的：把**旧实现**（git HEAD 版 approvalGroups.ts / useApprovalQueue.ts）接到仓内
 * **新测试**上，验证新测试对旧实现必红（判别力证明）。旧实现由 alias 注入——
 * 不改动共享源码文件（仓内有并发 agent，避免污染生产路径）。
 */
import path from 'path'
import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'
import type { Plugin } from 'vite'

const FRONTEND = __dirname

/**
 * ★ 旧实现注入插件：SchemaFullscreenHost.tsx 以相对路径 './useApprovalQueue'
 * 引入队列 hook（alias 只匹配 '@/...' 形式，命中不到相对引入）——故用
 * resolveId 钩子按解析后的绝对路径改指旧版 hook，保证组件层用例也跑在旧实现上。
 */
function oldHookPlugin(): Plugin {
  const target = path.resolve(FRONTEND, './src/components/schema/useApprovalQueue.ts')
  const replacement = path.resolve(FRONTEND, './6a3736dfc440_fv_old/useApprovalQueue.ts')
  return {
    name: 'fv-old-approval-queue',
    enforce: 'pre',
    resolveId(source, importer) {
      if (!importer) return null
      if (!source.endsWith('useApprovalQueue')) return null
      if (!importer.endsWith(path.join('schema', 'SchemaFullscreenHost.tsx'))) return null
      return replacement
    },
  }
}

export default defineConfig({
  root: FRONTEND,
  plugins: [oldHookPlugin(), react()],
  resolve: {
    alias: {
      '@rjsf/validator-ajv8': path.resolve(FRONTEND, './node_modules/@rjsf/validator-ajv8'),
      // ★ 旧实现注入点：git HEAD 版（修前）模块替代当前实现
      '@/utils/approvalGroups': path.resolve(FRONTEND, './6a3736dfc440_fv_old/approvalGroups.ts'),
      '@/components/schema/useApprovalQueue': path.resolve(
        FRONTEND,
        './6a3736dfc440_fv_old/useApprovalQueue.ts',
      ),
      '@': path.resolve(FRONTEND, './src'),
      '@/components': path.resolve(FRONTEND, './src/components'),
      '@/pages': path.resolve(FRONTEND, './src/pages'),
      '@/stores': path.resolve(FRONTEND, './src/stores'),
      '@/services': path.resolve(FRONTEND, './src/services'),
      '@/types': path.resolve(FRONTEND, './src/types'),
      '@/utils': path.resolve(FRONTEND, './src/utils'),
      '@/hooks': path.resolve(FRONTEND, './src/hooks'),
      '@/constants': path.resolve(FRONTEND, './src/constants'),
      '@/assets': path.resolve(FRONTEND, './src/assets'),
    },
  },
  test: {
    environment: 'jsdom',
    setupFiles: [path.resolve(FRONTEND, './src/test/setup.ts')],
    include: [
      path.resolve(FRONTEND, './src/utils/__tests__/approvalGroups.test.ts'),
      path.resolve(FRONTEND, './src/components/schema/__tests__/SchemaFullscreenHost.test.tsx'),
    ],
    globals: true,
    testTimeout: 10000,
    hookTimeout: 10000,
    watch: false,
    maxWorkers: 1,
    server: { deps: { inline: [/\/@rjsf\//] } },
    css: false,
  },
})
