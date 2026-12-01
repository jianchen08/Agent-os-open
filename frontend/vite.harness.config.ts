/**
 * Harness 构建配置（dev-only 取证/门禁页，不进默认 build 的生产路径）
 *
 * 目的：`vite build` 默认只打 index.html 单入口，preview-harness.html 进不了
 * dist → `vite preview` 服务不到 → frontend-e2e 车道的布局几何门禁
 * （e2e/specs/scene_layout.spec.ts）没有载体页。
 *
 * 本配置 = 生产配置 + 多入口（index.html + preview-harness.html），仅此一个差异：
 * - vendor 分包规则与生产完全同源（继承 manualChunks），bundle-size 闸的
 *   vendor-*.js 基线不受影响（harness 自身 chunk 不含 vendor 名）；
 * - 生产 dist 仍由默认 `vite build` 产出，单入口不含 harness（sceneHarness
 *   头注「不进生产路径」的承诺不破）。
 *
 * 用法：
 *   npm run build:harness     # 打双入口 dist（CI frontend-e2e 车道用）
 *   npm run preview:harness   # 服务双入口 dist
 */
import { mergeConfig } from 'vite'
import baseFactory from './vite.config'

// vite.config.ts 导出的是 defineConfig(工厂)（按 mode 动态出配置），此处以
// build 语境实例化出基础配置再合并（与 npm run build 同语境；字段须为 Vite
// ConfigEnv 合法面：command/mode/isSsrBuild/isPreview）
const base = baseFactory({
  command: 'build',
  mode: 'production',
  isSsrBuild: false,
  isPreview: false,
})

export default mergeConfig(base, {
  build: {
    rollupOptions: {
      input: {
        main: 'index.html',
        harness: 'preview-harness.html',
      },
    },
  },
})
