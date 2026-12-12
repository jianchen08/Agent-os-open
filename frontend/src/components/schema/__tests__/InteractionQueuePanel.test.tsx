/** @feature FP-INTERACT 交互能力 | @ci: frontend-test */
/* @ac: AC-15 审批浮窗默认展开与进入对话 */
/**
 * InteractionQueuePanel 回归：浮窗顶栏只有「缩小」，且顶栏拖动不吞按钮点击。
 *
 * 缺陷锚：顶栏 pointerdown 对整条顶栏 setPointerCapture，按钮按下后 pointerup
 * 被重定向到顶栏，click 不再落到按钮——真实鼠标点「退出全屏」无反应。
 * 修法：按钮不参与拖动；按钮语义收敛为「缩小」（浮窗无全屏语义）。
 */

import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { InteractionQueuePanel } from '../InteractionQueuePanel'

function renderPanel() {
  const onMinimize = vi.fn()
  const view = render(
    <InteractionQueuePanel title="审批列表" onMinimize={onMinimize}>
      <div>内容</div>
    </InteractionQueuePanel>,
  )
  const panel = screen.getByTestId('queue-floating-panel')
  const toolbar = screen.getByTestId('fullscreen-toolbar')
  return { onMinimize, panel, toolbar, ...view }
}

describe('InteractionQueuePanel 顶栏', () => {
  it('只渲染一个「缩小」按钮，不再有退出全屏文案', () => {
    renderPanel()
    const minimize = screen.getByRole('button', { name: '缩小' })
    expect(minimize.getAttribute('title')).toBe('缩小')
    expect(screen.queryByText(/退出全屏/)).toBeNull()
    expect(screen.getAllByRole('button')).toHaveLength(1)
  })

  it('点击缩小触发 onMinimize', () => {
    const { onMinimize } = renderPanel()
    fireEvent.click(screen.getByRole('button', { name: '缩小' }))
    expect(onMinimize).toHaveBeenCalledTimes(1)
  })

  it('按钮上按下指针不启动拖动（不会吞掉后续 click）', () => {
    const { onMinimize, panel, toolbar } = renderPanel()
    const before = panel.style.left
    const button = screen.getByRole('button', { name: '缩小' })
    fireEvent.pointerDown(button, { clientX: 10, clientY: 10, pointerId: 1 })
    fireEvent.pointerMove(toolbar, { clientX: 120, clientY: 90, pointerId: 1 })
    fireEvent.pointerUp(toolbar, { clientX: 120, clientY: 90, pointerId: 1 })
    expect(panel.style.left).toBe(before)

    fireEvent.click(button)
    expect(onMinimize).toHaveBeenCalledTimes(1)
  })

  it('标题区按下并移动才拖动浮窗', () => {
    const { panel, toolbar } = renderPanel()
    const before = parseInt(panel.style.left, 10)
    fireEvent.pointerDown(screen.getByText('审批列表'), {
      clientX: 100,
      clientY: 100,
      pointerId: 2,
    })
    fireEvent.pointerMove(toolbar, { clientX: 60, clientY: 70, pointerId: 2 })
    fireEvent.pointerUp(toolbar, { clientX: 60, clientY: 70, pointerId: 2 })
    expect(parseInt(panel.style.left, 10)).toBe(before - 40)
  })
})
