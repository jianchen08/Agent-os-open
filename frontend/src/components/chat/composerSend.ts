/** 输入器发送面纯函数（ChatInput 破千行冻结拆件，2026-11-04）：
 *  输入框占位文案与发送参数装配。ChatInput 只保留状态编排与渲染。
 *  设计真值 = 发送受理协议 + 落定清空快照比对（ADR/台账口径见 ChatInput 内注释）。
 *  现象4 单源数据模型（2026-12-04）：引用块单元已内嵌在草稿文本中
 *  （utils/citationBlocks 形态），发送 = 正文文本直传，装配期不再二次拼接。 */

import { buildReferenceBlock, getReferenceProviders, type ReferenceSelection } from '@/services/references'
import type { Attachment, ChatInputMode, PendingFile, SendMessageParams } from './types'
import type { ThinkingStrength } from '@/types/thinkingMode'

/** 占位文案判定入参（逐项对应渲染期的状态/能力开关） */
export interface ComposerPlaceholderState {
  /** 发送态（已受理未落定，输入锁定） */
  sendInFlight: boolean
  /** 禁用引导（收尾态子标签：为何不能在这里发、该走哪条路）——在场即最高优先 */
  disabledNotice?: string
  /** 执行中（智能模式看管道运行态，其余模式看生成态） */
  mode?: ChatInputMode
  /** 输入器形态（smart 档执行中文案不同） */
  isExecuting: boolean
  /** 拖拽悬停中 */
  isDragging: boolean
  /** 拖拽上传可用（外部开关 ∧ 模型能力） */
  canDragDrop: boolean
  /** 移动端视口 */
  isMobile: boolean
  /** 附件按钮可用（外部开关 ∧ 非紧凑态 ∧ 模型能力） */
  canAttach: boolean
}

/** 输入框占位文案：禁用引导 > 发送态 > 执行态 > 拖拽态 > 移动端 > 桌面端输入提示 */
export function composerPlaceholder(state: ComposerPlaceholderState): string {
  if (state.disabledNotice) return state.disabledNotice
  // 发送态文案在文本框有内容时不可见，附件-only 发送等空文本场景可见
  if (state.sendInFlight) return '发送中…'
  if (state.isExecuting) return state.mode === 'smart' ? '执行中...' : '正在生成回复...'
  if (state.isDragging && state.canDragDrop) return '松开鼠标上传文件'
  if (state.isMobile) return '输入消息，可按住麦克风说话'
  if (state.canAttach) return 'Enter 发送 · Shift+Enter 换行 · 支持拖拽上传'
  return 'Enter 发送 · Shift+Enter 换行'
}

/** 收尾态子标签的禁用引导：对话页不是返工/重试通道——已完成任务的返工归上级
 *  （task_manage continue 带指令）或新建任务接续，失败任务的重试/重派同理。 */
export function finishedSubTabNotice(status: 'completed' | 'failed'): string {
  if (status === 'completed') {
    return '任务已完成，不能在这里发送。请切回会话主标签，让上级对该任务执行 continue 返工，或新建任务接续。'
  }
  return '任务已失败，不能在这里发送。请切回会话主标签，让上级重试（continue）或重派该任务。'
}

/** 发送参数装配入参 */
export interface ComposeSendParamsInput {
  /** 已 trim 的正文（含内嵌块引用单元——现象4 单源：引用随文本直发） */
  trimmedText: string
  /** 已就绪附件（正文引用的既有附件） */
  attachments: Attachment[]
  /** 在途/待发附件（只并入上传完成的） */
  pendingFiles: PendingFile[]
  /** 思考强度（参数组 JSON 串，'' = 本轮未选择——不覆盖，继承管道上次选择） */
  thinkingStrength: ThinkingStrength
  /** 显式模型选择（'' = 不带字段，跟随配置） */
  modelId: string
  /** 受理快照正文（落定清空比对用） */
  composerText: string
  /** 草稿键（受理快照的稳定锚） */
  draftKey?: string
}

/** 装配 SendMessageParams：正文直传（引用块已内嵌），附件并入上传完成件 */
export function composeSendParams(input: ComposeSendParamsInput): SendMessageParams {
  const pendingRefs = getReferenceProviders()
    .map((p) => p.getSelection())
    .filter((sel): sel is ReferenceSelection => !!sel && sel.items.length > 0)
  let content = input.trimmedText
  for (const ref of pendingRefs) {
    const block = buildReferenceBlock(ref)
    if (block) content = content + '\n\n' + block
  }

  const allAttachments: Attachment[] = [...input.attachments]
  for (const pf of input.pendingFiles) {
    if (pf.status !== 'success' || !pf.uploadResult) continue
    allAttachments.push({
      id: pf.id,
      name: pf.uploadResult.filename,
      type: pf.uploadResult.mime_type,
      size: pf.file.size,
      url: pf.uploadResult.url,
      status: 'completed',
    })
  }

  return {
    content,
    attachments: allAttachments.length > 0 ? allAttachments : undefined,
    // thinkingStrength = 选中的参数组 JSON 串（'' = 未选择，后端不覆盖）
    thinkingStrength: input.thinkingStrength,
    // modelId = 显式模型选择（'' = 未选择，帧不带 model_id 字段，跟随配置）
    modelId: input.modelId || undefined,
    // composerText/draftKey = 落定清空契约（受理时经 beginSend 登记）：清空
    // 只发生在落定订阅回调，按「当前文本 == 受理时快照」比对执行
    composerText: input.composerText,
    draftKey: input.draftKey,
  }
}
