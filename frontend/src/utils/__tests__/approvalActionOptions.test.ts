// @feature: FP-0.2.四 前端Schema | @vision: V2 全能闭环 | @ci: frontend-test
/** 审批操作面选项派生（FP-APV AC-14）：输入恒为最后一项，声明侧同名去重。 */

import { describe, expect, it } from 'vitest'
import {
  APPROVAL_INPUT_OPTION_ID,
  withDefaultInputOption,
} from '@/utils/approvalActionOptions'

describe('withDefaultInputOption', () => {
  it('声明选项原样保留，默认输入追加在最后', () => {
    const options = withDefaultInputOption([
      { id: 'once', label: '仅本次', semantics: 'approve_once' },
      { id: 'deny', label: '拒绝', semantics: 'deny' },
    ])
    expect(options.map((o) => o.id)).toEqual(['once', 'deny', APPROVAL_INPUT_OPTION_ID])
    expect(options[2]).toMatchObject({ label: '输入', type: 'input' })
  })

  it('无声明选项时仍有一条默认输入', () => {
    expect(withDefaultInputOption(undefined)).toHaveLength(1)
    expect(withDefaultInputOption([])[0].type).toBe('input')
  })

  it('声明侧同 id 选项被去重，避免出现两个输入入口', () => {
    const options = withDefaultInputOption([
      { id: APPROVAL_INPUT_OPTION_ID, label: '自定义输入' },
    ])
    expect(options).toHaveLength(1)
    expect(options[0].label).toBe('输入')
  })
})
