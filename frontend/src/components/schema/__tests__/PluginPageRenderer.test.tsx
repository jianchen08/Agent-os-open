// @feature FP-T12 前端适配 | @ci: frontend-test
/**
 * PluginPageRenderer 测试（阶段2 遗留 — react-router 路由动态化）
 *
 * 验证：插件 page 可作为独立 URL 路由（可分享/刷新/浏览器前进后退）。
 * 方案：通配路由 `/p/:pageId`，PluginPageRenderer 从 useParams 取 pageId →
 * contributionRegistry.getPage → renderPageContent 渲染（widget/schema 分发）。
 *
 * 覆盖：
 * - URL /p/test-page → 调用 contributionRegistry.getPage("test-page") + 渲染 page 内容（widget 分发）
 * - URL /p/cfg-page → page 带 schema → 渲染 SchemaDriver 表单
 * - URL /p/non-existent → getPage 返回 undefined → 渲染 404 占位（不崩溃）
 * - 独立路由整页渲染（容器 data-testid="plugin-page-root"）
 */

import { configure, render, screen, act } from '@testing-library/react'
import React from 'react'
import { MemoryRouter, Routes, Route } from 'react-router-dom'
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { contributionRegistry } from '@/services/schema/ContributionRegistry'
import { widgetRegistry } from '@/services/schema/WidgetRegistry'
import { PluginPageRenderer } from '../PluginPageRenderer'
import type { PageDeclaration } from '@/services/schema/ContributionRegistry'

// SchemaDriver 表单引擎已改懒加载：首例触发动态 import 时 vitest 要现场转换
// @rjsf/antd 的 antd 模块图（每 worker 一次，约 6–15s），默认 1s 异步窗与
// 10s 测试窗都盖不住——本文件涉及真实表单渲染，两窗同步抬高（断言语义不变）
configure({ asyncUtilTimeout: 30000 })
vi.setConfig({ testTimeout: 60000, hookTimeout: 60000 })
// 懒加载的 RjsfForm 链首载要在测试环境现场转换 antd 模块图（每 worker 一次）：
// beforeAll 预热进模块缓存，测试体内的 findBy/交互不再承担这笔成本
beforeAll(async () => {
  await import('@/services/schema/RjsfForm')
})

function makePage(overrides: Partial<PageDeclaration> = {}): PageDeclaration {
  return { type: 'pages', id: 'p1', space: 'workspace', ...overrides } as PageDeclaration
}

/** 在指定路径下渲染仅有 /p/:pageId 路由的 MemoryRouter */
function renderAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/p/:pageId" element={<PluginPageRenderer />} />
      </Routes>
    </MemoryRouter>,
  )
}

describe('PluginPageRenderer — /p/:pageId 独立路由渲染', () => {
  beforeEach(() => {
    contributionRegistry.clear()
    widgetRegistry.clear()
    vi.restoreAllMocks()
  })
  afterEach(() => {
    contributionRegistry.clear()
    widgetRegistry.clear()
    vi.restoreAllMocks()
  })

  it('URL /p/test-page → 调用 contributionRegistry.getPage("test-page") 并渲染 page widget 内容', () => {
    widgetRegistry.register(
      'test_widget',
      (props: { msg?: string }) => <div data-testid="test-widget">{props.msg}</div>,
      { name: 'test_widget', supportedSpaces: ['workspace'] },
    )
    const page = makePage({
      id: 'test-page',
      title: '测试页',
      widget: 'test_widget',
      props: { msg: 'hello-route' },
    })
    contributionRegistry.register(page)
    const spy = vi.spyOn(contributionRegistry, 'getPage')

    renderAt('/p/test-page')

    expect(spy).toHaveBeenCalledWith('test-page')
    expect(screen.getByTestId('test-widget')).toBeInTheDocument()
    expect(screen.getByText('hello-route')).toBeInTheDocument()
  })

  it('URL /p/cfg-page → page 带 schema → 渲染 SchemaDriver 表单', async () => {
    const page = makePage({
      id: 'cfg-page',
      title: '配置页',
      space: 'settings',
      schema: {
        fields: [
          { name: 'model', type: 'select', label: '模型', options: [{ label: 'gpt', value: 'gpt-4' }] },
          { name: 'name', type: 'string', label: '名称', required: true },
        ],
      },
    })
    contributionRegistry.register(page)

    renderAt('/p/cfg-page')

    // RjsfForm（antd 主题）渲染：label 即字段存在证明
    expect(await screen.findByText('模型')).toBeInTheDocument()
    expect(await screen.findByText('名称')).toBeInTheDocument()
  })

  it('URL /p/non-existent → 先轮询 loading，超时（~5s）后渲染 404 占位（不崩溃）', () => {
    // 现行契约：registry 未初始化（schema 异步未加载完）时先 loading 轮询
    // （每 300ms、最多 16 次），超限后才渲染 404。用 fake timers 推进到超时。
    vi.useFakeTimers()
    try {
      renderAt('/p/non-existent')

      // 未初始化 → 先显示 loading
      expect(screen.getByTestId('plugin-page-loading')).toBeInTheDocument()

      // 逐步推进 16 次 × 300ms（≈5s 上限）→ 轮询超限 → 404
      // （每次 setTick 触发 re-render 后才调度下一个 timer，需逐步 act 推进）
      for (let i = 0; i < 16; i++) {
        act(() => {
          vi.advanceTimersByTime(300)
        })
      }

      expect(screen.getByTestId('plugin-page-not-found')).toBeInTheDocument()
    } finally {
      vi.useRealTimers()
    }
  })

  it('轮询窗口内页面动态注册 → 下一刻渲染页面而非 404（迟到注册面）', () => {
    vi.useFakeTimers()
    try {
      widgetRegistry.register(
        'late_widget',
        () => <div data-testid="late-widget">迟到页</div>,
        { name: 'late_widget', supportedSpaces: ['workspace'] },
      )
      const page = makePage({ id: 'late-page', title: '迟到页', widget: 'late_widget' })
      const spy = vi.spyOn(contributionRegistry, 'getPage')
      let calls = 0
      // 首次渲染 + effect 首查（2 次）时页面尚未注册，首个 300ms tick 后到达
      spy.mockImplementation(() => (calls++ < 2 ? undefined : page))

      renderAt('/p/late-page')
      expect(screen.getByTestId('plugin-page-loading')).toBeInTheDocument()

      act(() => {
        vi.advanceTimersByTime(300)
      })

      expect(screen.getByTestId('late-widget')).toBeInTheDocument()
      expect(screen.queryByTestId('plugin-page-not-found')).not.toBeInTheDocument()
    } finally {
      vi.useRealTimers()
    }
  })

  it('独立路由整页渲染：根容器 data-testid="plugin-page-root"', () => {
    widgetRegistry.register(
      'full_widget',
      () => <div data-testid="full-widget">整页内容</div>,
      { name: 'full_widget', supportedSpaces: ['workspace'] },
    )
    contributionRegistry.register(
      makePage({ id: 'full-page', title: '整页', widget: 'full_widget' }),
    )

    renderAt('/p/full-page')

    expect(screen.getByTestId('plugin-page-root')).toBeInTheDocument()
    expect(screen.getByTestId('full-widget')).toBeInTheDocument()
  })
})
