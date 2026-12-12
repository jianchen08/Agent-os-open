/**
 * 审批回复出站闸（FP-TASK AC-21 前端半）：收尾态任务不接收来自它的交互卡的回复。
 *
 * 装机 2026-12-09 a52b9218c846：已完成任务的对话页/审批卡被回复后，决定消息经
 * chat.send_message 注入该管道，run 被 task_reminder 当轮掐断、上级零知情。后端
 * 回传前另有权威闸（human 插件点查 task.status，不投递）；本闸负责在出站前拦住
 * 并言明出路——内核对 interaction_response 不回执结果，出站后再拦用户零感知。
 *
 * 消费方：交互卡浮层（useInteractionHandler.respondChoice / respondConversation）、
 * 审批面板（SchemaFullscreenHost.handleSubmit）。「进入对话」形态不投递消息，不过闸。
 */
import { finishedSubTabNotice } from '@/components/chat/composerSend'
import { pipelineStatusToTabStatus } from '@/components/schema/widgets/pipelineStatusVisuals'
import { readPipelineRuns } from '@/hooks/queries/usePipelineRunsQuery'
import { useNotificationStore } from '@/stores/notificationStore'

/** 收尾态词（与对话页发送闸同一判定源：runs 快照的权威 run 态） */
export type FinishedReplyStatus = 'completed' | 'failed'

/** 交互所属管道的任务是否已收尾；无管道坐标 / 无 runs 快照 → 未收尾（不拦） */
export function finishedReplyTarget(
  pipelineId: string | undefined,
): FinishedReplyStatus | undefined {
  const run = pipelineId ? readPipelineRuns()[pipelineId] : undefined
  if (!run) return undefined
  const status = pipelineStatusToTabStatus(run.status)
  return status === 'completed' || status === 'failed' ? status : undefined
}

/**
 * 回复出站前过闸：目标已收尾 → 不出站（返回 true，调用方据此中止）并弹引导
 * 通知。卡保持 pending 可见可重试；引导文案与对话页禁发同源。
 */
export function blockReplyIfTaskFinished(pipelineId: string | undefined): boolean {
  const status = finishedReplyTarget(pipelineId)
  if (!status) return false
  useNotificationStore.getState().addNotification({
    title: '审批回复未发送',
    message: finishedSubTabNotice(status),
    priority: 'normal',
    category: 'info',
    isBlocking: false,
    autoDismissMs: 0,
    sourceLabel: '审批',
  })
  return true
}
