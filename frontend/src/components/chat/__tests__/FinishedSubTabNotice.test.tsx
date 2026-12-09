/** @feature: FP-T12 前端适配（收尾态子标签禁用引导） | @ci: frontend-test */
/**
 * FinishedSubTabNotice 组件测试：收尾态（已完成/已失败）子标签的输入禁用引导
 * 常显在输入框上方——言明为何不能在这里发、该走哪条路（装机 2026-12-09
 * a52b9218c846：输入框被禁用却零解释，用户不知道意见该发到哪）。
 */
import { render } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { FinishedSubTabNotice } from '../FinishedSubTabNotice'

describe('FinishedSubTabNotice', () => {
  it('原样展示引导文案，角色为 status（屏幕阅读器可感知，不作错误告警）', () => {
    const { getByRole, getByTestId, queryByRole } = render(
      <FinishedSubTabNotice message="任务已完成，不能在这里发送。" />,
    )
    expect(getByTestId('finished-subtab-notice')).toHaveTextContent('任务已完成，不能在这里发送。')
    expect(getByRole('status')).toBe(getByTestId('finished-subtab-notice'))
    expect(queryByRole('alert')).not.toBeInTheDocument()
  })
})
