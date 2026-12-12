// @feature: FP-0.2.四 前端Schema | @vision: V2 全能闭环 | @ci: frontend-test
/**
 * 审批操作面选项派生（FP-APV AC-14）。
 *
 * 发起方只声明业务选项；「输入」是系统为每条待决票据追加的默认选项——
 * 用户要的是同一条操作面里既能点选项也能自己写，而不是另开模式/页面。
 *
 * 输入选项只在渲染层存在，提交时不作为 selected_option 发送：走既有自由
 * 文本应答（response_type=answered + answers=[原文]），由 backend 落为
 * 「已回复」而不是批准。id 仅用于 React key / 去重，不进入 wire 契约。
 */

import type { ApprovalOption } from './approvalGroups'

/** 输入选项的渲染标记（扩展字段，不参与提交） */
export interface ApprovalActionOption extends ApprovalOption {
  type?: 'input'
  placeholder?: string
  rows?: number
}

/** 默认输入选项的稳定 id：同 id 的声明选项会被过滤，避免出现两个「输入」 */
export const APPROVAL_INPUT_OPTION_ID = '__input__'

export const DEFAULT_INPUT_OPTION: ApprovalActionOption = {
  id: APPROVAL_INPUT_OPTION_ID,
  label: '输入',
  type: 'input',
  placeholder: '输入你的处理说明…',
  rows: 3,
}

/** 声明选项 + 默认输入选项（输入恒排最后；声明侧同 id 选项去重） */
export function withDefaultInputOption(
  options?: ApprovalOption[] | null,
): ApprovalActionOption[] {
  const declared = (options ?? []).filter((o) => o.id !== APPROVAL_INPUT_OPTION_ID)
  return [...declared, DEFAULT_INPUT_OPTION]
}
