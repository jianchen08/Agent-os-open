/**
 * 任务行操作编排（暂停/恢复）：行级 pending 走 store 级 actingTaskIds
 * （#11 统一暴露，行按钮同源消费），失败 toast 落在操作点（不静默不装成功）。
 *
 * 独立成 services 件：widgets 目录禁 import '@/stores'（ADR 2026-10-10 widget
 * Action Bus，eslint local-rules/no-widget-store-imports）——面板行内编排经本件
 * 转介；同时为 PipelineManagerWidget（巨型冻结件）行数收缩的搬移位，纯行为
 * 搬移零变化，widget 测试经组件路径全量回归。
 */
import { toast } from '@/components/ui/sonner'
import { invalidateLongTermTasks } from '@/hooks/queries/useLongTermTasksQuery'
import { pausePipeline, resumePipeline } from '@/services/api/pipelines'
import { pauseTask, resumeTask } from '@/services/api/tasks'
import { useLongTermTaskStore } from '@/stores/longTermTaskStore'

/** 暂停/恢复任务行：await 窗口置 actingTaskIds（行按钮转圈禁用），成功刷新任务
 *  列表（query 化：invalidate 由活跃 useLongTermTasksQuery 订阅自动重拉），失败
 *  toast 带后端描述。 */
export async function runTaskRowAction(taskId: string, action: 'pause' | 'resume'): Promise<void> {
  const { setTaskActing } = useLongTermTaskStore.getState()
  setTaskActing(taskId, true)
  try {
    await (action === 'pause' ? pauseTask(taskId) : resumeTask(taskId))
    invalidateLongTermTasks()
  } catch (e) {
    toast.error(action === 'pause' ? '暂停任务失败' : '恢复任务失败', {
      description: (e as { message?: string })?.message ?? '请稍后重试',
    })
  } finally {
    setTaskActing(taskId, false)
  }
}

/** 管道行操作编排（无任务面行走管道域端点）：会话管道等行的暂停/恢复——
 * 行级 pending 复用 store 级 actingTaskIds（key=pipelineId），失败 toast
 * 落在操作点；invalidate 刷新任务列表（面板 30s 轮询兜底管道三源）。
 * acting 键 = pipelineId（session 行无 taskId）；读侧 useTaskActing 以
 * taskId ?? pipelineId 同键回退（TreeParts），pending/禁用对 session 行生效。 */
export async function runPipelineRowAction(
  pipelineId: string,
  action: 'pause' | 'resume',
): Promise<void> {
  const { setTaskActing } = useLongTermTaskStore.getState()
  setTaskActing(pipelineId, true)
  try {
    await (action === 'pause' ? pausePipeline(pipelineId) : resumePipeline(pipelineId))
    invalidateLongTermTasks()
  } catch (e) {
    toast.error(action === 'pause' ? '暂停管道失败' : '恢复管道失败', {
      description: (e as { message?: string })?.message ?? '请稍后重试',
    })
  } finally {
    setTaskActing(pipelineId, false)
  }
}
