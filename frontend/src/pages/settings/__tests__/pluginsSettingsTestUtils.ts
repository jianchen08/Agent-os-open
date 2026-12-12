/**
 * PluginsSettingsPage 测试族共享数据与桩。
 *
 * 只承载纯数据与 vi.fn 桩实例；vi.mock 声明因提升语义必须留在各测试文件
 * 原地（经 vi.mock 工厂内动态 import 引用本模块的桩）。
 */
import { vi } from 'vitest'

/** apiClient 桩（default 导出形状）：get 由各用例 mockImplementation/mockRejectedValue 驱动 */
export const apiClientStub = {
  get: vi.fn(),
  put: vi.fn(),
}

/** sonner toast 桩 */
export const toastStub = {
  error: vi.fn(),
  success: vi.fn(),
  warning: vi.fn(),
}

/** 插件注册表健康载荷中的 monitoring_service 条目（失败态与主链共用同源数据） */
export const MONITORING_PLUGIN = {
  plugin_id: 'monitoring_service',
  name: 'Monitoring Service',
  description: '系统指标采集与监控告警',
  config_type: 'system',
  host_type: 'sidecar',
  version: '1.0.0',
  enabled: true,
  activation: 'lazy',
  status: 'active',
  config_files: [],
  has_contributes: false,
  has_http_endpoints: true,
  error: null,
}

/**
 * 页面默认渲染夹具：system（monitoring）+ tool（bash）+ pipeline（禁用）三类型
 * 各一。主链与 webview110 兄弟文件曾逐字复制，收敛于此。
 */
export const BASE_VIEW_PLUGINS = [
  MONITORING_PLUGIN,
  {
    plugin_id: 'bash_tool',
    name: 'Bash Execute Tool',
    description: '执行 Shell 命令',
    config_type: 'tool',
    host_type: 'sidecar',
    version: '1.2.0',
    enabled: true,
    activation: 'lazy',
    status: 'active',
    config_files: [],
    has_contributes: false,
    has_http_endpoints: false,
    error: null,
  },
  {
    plugin_id: 'context_build',
    name: 'Context Build',
    description: null,
    config_type: 'pipeline',
    host_type: 'sidecar',
    version: '1.0.0',
    enabled: false,
    activation: 'lazy',
    status: 'disabled',
    config_files: [],
    has_contributes: false,
    has_http_endpoints: false,
    error: null,
  },
]

/** '@/services/modules/GrowthLoop' 模块替身：刷新调用立即兑现，避免真实副作用 */
export function growthLoopMock() {
  return { refreshPluginContributions: vi.fn().mockResolvedValue(undefined) }
}

/**
 * 按 URL 分流预置 apiClientStub.get：plugins 面给 input.plugins、schema 面给
 * input.tools、contract-status 面给 input.contract（缺省空注册表）——
 * 与组件消费契约同构（apiClient.get 按 URL 分流插件面/schema tools 面）。
 */
export function setupPluginsApi(input: { plugins: unknown; tools: unknown[]; contract?: unknown }) {
  apiClientStub.get.mockImplementation(async (url: string) => {
    if (url === '/api/v1/plugins') return { data: input.plugins }
    if (url === '/api/v1/schema') return { data: { tools: input.tools } }
    if (url === '/api/v1/plugins/contract-status') return { data: input.contract ?? { plugins: [] } }
    throw new Error(`unexpected url: ${url}`)
  })
}
