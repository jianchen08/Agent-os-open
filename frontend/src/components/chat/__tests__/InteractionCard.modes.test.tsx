/** @feature FP-0.2.四/五 fallback-audit FE项 交互选项缺id提交留痕 @ci frontend-test */
/**
 * 交互模式声明测试（widget 化 T9）
 *
 * 覆盖：声明装载/覆盖内置默认件/未知模式通用兜底+数据形状增强；
 * InteractionCard 特性驱动渲染（声明新模式零前端改动可渲染）。
 */
import { fireEvent, render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { loadInteractionModes, resolveInteractionLayout } from '@/utils/interactionModes'
import { InteractionCard } from '../InteractionCard'
import { cardProps, makeInteraction } from './interactionCardTestUtils'
import type { PendingInteraction } from '@/stores/interactionStore'

vi.mock('@/components/shared/markdown/MarkdownRenderer', () => ({
  MarkdownRenderer: ({ content }: { content: string }) => (
    <div data-testid="markdown">{content}</div>
  ),
}))

// 详情弹窗薄壳 mock：跳过 radix Dialog 的 jsdom 不兼容面（portal/动画），
// 只保留「open 时渲染内容」的行为断言所需；onOpenChange 透出关闭按钮供
// 复位回调路径断言
vi.mock('@/components/ui/dialog', () => ({
  Dialog: ({
    open,
    children,
    onOpenChange,
  }: {
    open?: boolean
    children?: React.ReactNode
    onOpenChange?: (open: boolean) => void
  }) =>
    open ? (
      <div data-testid="dialog-root">
        {children}
        {onOpenChange ? (
          <button type="button" data-testid="dialog-close" onClick={() => onOpenChange(false)}>
            close
          </button>
        ) : null}
      </div>
    ) : null,
  DialogContent: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  DialogHeader: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  DialogTitle: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  DialogFooter: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
}))

// 注册表清理（clearInteractionModes 已随死代码删除，loadInteractionModes 幂等清空重装）
beforeEach(() => loadInteractionModes([]))

describe('声明注册表', () => {
  it('tools[].ui.interaction_modes 装载（未知条目/词汇外 features 过滤），声明覆盖内置默认件', () => {
    loadInteractionModes([
      {
        ui: {
          interaction_modes: [
            { mode: 'approval_v2', features: ['options', 'bogus_feature', 'text_input'] },
            { features: ['options'] }, // 无 mode → 丢弃
            'garbage',
          ],
        },
      },
      { ui: {} },
      {},
    ])
    const decl = resolveInteractionLayout(makeInteraction({ mode: 'approval_v2' })).features
    expect([...decl].sort()).toEqual(['options', 'text_input'].sort())
    // 未声明的未知模式 → 通用兜底（message + text_input）
    expect([...resolveInteractionLayout(makeInteraction({ mode: 'unknown' })).features].sort()).toEqual(
      ['message', 'text_input'].sort(),
    )
  })

  it('内置默认件兜底（声明缺席时三模式布局不变）', () => {
    expect([...resolveInteractionLayout(makeInteraction({ mode: 'choice' })).features].sort()).toEqual(
      ['options', 'options_detail', 'text_input'].sort(),
    )
    expect([...resolveInteractionLayout(makeInteraction({ mode: 'conversation' })).features].sort()).toEqual(
      ['artifacts', 'navigate', 'options', 'options_detail', 'suggestions', 'text_input'].sort(),
    )
    expect([...resolveInteractionLayout(makeInteraction({ mode: 'notification' })).features].sort()).toEqual(
      ['message', 'progress'].sort(),
    )
  })

  it('未知未声明模式：通用兜底 + 数据形状增强（带 options/progress 载荷自动补）', () => {
    const features = resolveInteractionLayout(
      makeInteraction({
        mode: 'brand_new_mode',
        options: [{ id: 'a', label: 'A' }],
        progress: 40,
      }),
    ).features
    expect(features.has('options')).toBe(true)
    expect(features.has('progress')).toBe(true)
    expect(features.has('text_input')).toBe(true)
  })

  it('声明覆盖内置默认件（choice 去掉 text_input）', () => {
    loadInteractionModes([
      { ui: { interaction_modes: [{ mode: 'choice', features: ['options'] }] } },
    ])
    const features = resolveInteractionLayout(makeInteraction({ mode: 'choice' })).features
    expect(features.has('options')).toBe(true)
    expect(features.has('text_input')).toBe(false)
  })
})

describe('InteractionCard 特性驱动渲染', () => {
  it('声明的新模式零前端改动可渲染（options + text_input）', () => {
    loadInteractionModes([
      { ui: { interaction_modes: [{ mode: 'approval_v2', features: ['options', 'text_input'] }] } },
    ])
    render(
      <InteractionCard
        {...cardProps(
          makeInteraction({
            mode: 'approval_v2',
            options: [
              { id: 'ok', label: '批准' },
              { id: 'no', label: '驳回' },
            ],
          }),
        )}
      />,
    )
    expect(screen.getByText('批准')).toBeInTheDocument()
    expect(screen.getByPlaceholderText('输入回复...')).toBeInTheDocument()
  })

  it('声明覆盖：choice 无 text_input 特性 → 输入框不渲染', () => {
    loadInteractionModes([
      { ui: { interaction_modes: [{ mode: 'choice', features: ['options'] }] } },
    ])
    render(
      <InteractionCard
        {...cardProps(
          makeInteraction({ options: [{ id: 'a', label: '选项A' }] }),
        )}
      />,
    )
    expect(screen.getByText('选项A')).toBeInTheDocument()
    expect(screen.queryByPlaceholderText('输入回复...')).not.toBeInTheDocument()
  })

  it('notification 默认：message 特性渲染 markdown 一次、无输入框/选项', async () => {
    render(
      <InteractionCard
        {...cardProps(
          makeInteraction({ mode: 'notification', initialMessage: '## 报告', progress: 66 }),
        )}
      />,
    )
    expect(await screen.findAllByTestId('markdown')).toHaveLength(1) // 修复前的双重渲染已除
    expect(screen.queryByPlaceholderText('输入回复...')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '进入对话' })).not.toBeInTheDocument()
  })

  it('conversation 默认：suggestions（无 options 时）+ navigate + 输入', () => {
    render(
      <InteractionCard
        {...cardProps(
          makeInteraction({ mode: 'conversation', suggestions: ['继续', '停止'] }),
        )}
      />,
    )
    expect(screen.getByText('继续')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /进入对话/ })).toBeInTheDocument()
    expect(screen.getByPlaceholderText('输入回复...')).toBeInTheDocument()
  })

  it('choice 默认：长描述选项（≥20字符）点击弹详情而非直接回调', () => {
    const props = cardProps(
      makeInteraction({
        options: [
          {
            id: 'a',
            label: '方案A',
            description: '这是一个非常长的描述文案用于触发详情弹窗逻辑分支的行为验证',
          },
        ],
      }),
    )
    render(<InteractionCard {...props} />)
    fireEvent.click(screen.getByText('方案A'))
    // 长描述 → 弹窗（不直接回调）
    expect(props.onRespondChoice).not.toHaveBeenCalled()
    expect(screen.getByText('确认选择')).toBeInTheDocument()
  })

  it('详情弹窗关闭回调复位弹窗（onOpenChange(false) → 弹窗消失、选项可重点）', () => {
    const props = cardProps(
      makeInteraction({
        options: [
          {
            id: 'a',
            label: '方案A',
            description: '这是一个非常长的描述文案用于触发详情弹窗逻辑分支的行为验证',
          },
        ],
      }),
    )
    render(<InteractionCard {...props} />)
    fireEvent.click(screen.getByText('方案A'))
    expect(screen.getByTestId('dialog-root')).toBeInTheDocument()

    fireEvent.click(screen.getByTestId('dialog-close'))
    expect(screen.queryByTestId('dialog-root')).not.toBeInTheDocument()
    // 复位后可重新打开：状态清干净而非一次性
    fireEvent.click(screen.getByText('方案A'))
    expect(screen.getByTestId('dialog-root')).toBeInTheDocument()
    expect(props.onRespondChoice).not.toHaveBeenCalled()
  })
})

describe('选项缺 id 的 fail-closed 处置（FE13 改判：人工确认核心流程不猜测提交）', () => {
  it('缺 id 选项渲染为禁用，点击不触发 onRespondChoice（label 回退已废除）', () => {
    const props = cardProps(
      makeInteraction({ options: [{ label: '唯一方案' }] } as unknown as PendingInteraction),
    )
    render(<InteractionCard {...props} />)
    const button = screen.getByText('唯一方案').closest('button')!
    // 缺 id → 禁用（fail-closed），用户可感知而非静默选错
    expect(button).toBeDisabled()
    expect(button.getAttribute('title')).toContain('缺少 id')
    fireEvent.click(screen.getByText('唯一方案'))
    expect(props.onRespondChoice).not.toHaveBeenCalled()
  })

  it('缺 id 与带 id 选项并存：仅缺 id 的被禁用，正常项照常提交', () => {
    const props = cardProps(
      makeInteraction({
        options: [
          { label: '无id项' },
          { id: 'opt-1', label: '方案一' },
        ],
      } as unknown as PendingInteraction),
    )
    render(<InteractionCard {...props} />)
    expect(screen.getByText('无id项').closest('button')).toBeDisabled()
    fireEvent.click(screen.getByText('方案一'))
    expect(props.onRespondChoice).toHaveBeenCalledTimes(1)
    expect(props.onRespondChoice).toHaveBeenCalledWith('opt-1')
  })

  it('长描述缺 id 选项同样被禁用——无法经详情弹窗路径绕过（fail-closed 全路径收口）', () => {
    const props = cardProps(
      // choice 内置 features 含 options_detail：长描述（≥20 字符）本应先弹详情窗
      makeInteraction({
        options: [{ label: '复杂方案', description: '该方案包含多阶段执行细节，需要用户逐条确认后再继续。' }],
      } as unknown as PendingInteraction),
    )
    render(<InteractionCard {...props} />)
    const button = screen.getByText('复杂方案').closest('button')!
    expect(button).toBeDisabled()
    fireEvent.click(button)
    // 既不弹窗也不提交
    expect(screen.queryByTestId('dialog-root')).not.toBeInTheDocument()
    expect(props.onRespondChoice).not.toHaveBeenCalled()
  })
})

describe('来源标签', () => {
  it('originLabel 非空：标题下方渲染「来源：」行', () => {
    render(
      <InteractionCard
        {...cardProps(makeInteraction())}
        originLabel="子代理A（L2） · 管道 pipeline-1 · 帮我看代码 · 12:30"
      />,
    )
    expect(
      screen.getByText(/来源：子代理A（L2） · 管道 pipeline-1 · 帮我看代码 · 12:30/),
    ).toBeInTheDocument()
  })

  it('originLabel 缺省：不渲染「来源：」行', () => {
    render(<InteractionCard {...cardProps(makeInteraction())} />)
    expect(screen.queryByText(/来源：/)).not.toBeInTheDocument()
  })
})
