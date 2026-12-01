/**
 * 消息气泡下方行（最新 AI 消息：任务现场入口 + 现场预览）
 *
 * 2026-11-26 契约修订（回归修复）：本行只承载任务现场入口与预览，与上方
 * 复制/重试操作组同一行（用户需求 2026-11-22）。「执行中 · N.Ns」指示不再
 * 在此行——2ce2ccc5494d 把执行中指示连带迁到本行属需求误读，用户裁定执行中
 * 指示只在气泡内（空内容占位或气泡内 ToolTailActivity），本行不再渲染任何
 * 状态指示。
 *
 * 与 2026-11-20 用户裁定「任务现场入口放气泡下状态里」的关系：入口仍在气泡
 * 下方（本行），变化的只是「执行中」部分回到气泡内。入口行去掉独立行时代的
 * 纵向位移（mt-2），与操作组按钮垂直居中同线。
 *
 * 预览数据面与现场面板同源（`pipelineMessageStore` → `extractSceneActivities`），
 * 复用 `buildSceneInstances` / `buildFileChanges` 纯函数——不在消息层另造一套统计。
 *
 * 参照形态：DSH 在每个 turn 尾部给「产物 chips」+ 任务会话入口（
 * `ui-deliverables/src/client/ProducedFiles.tsx`、`ui-jobs/src/client/JobListAction.tsx`）。
 */

import { useMemo } from 'react'
import { Zap } from '@/assets/icons'
import { openTaskScene } from '@/components/chat/TaskSceneEntryButton'
import { extractSceneActivities } from '@/components/workspace/taskScene/sceneActivities'
import { buildFileChanges } from '@/components/workspace/taskScene/sceneDiff'
import { isScreenshotActivity } from '@/components/workspace/taskScene/sceneImageSource'
import { buildSceneInstances, liveInstances } from '@/components/workspace/taskScene/sceneInstances'
import { useIsMobileViewport } from '@/hooks/useIsMobileViewport'
import { cn } from '@/lib/utils'
import { usePipelineMessageStore } from '@/stores/pipelineMessageStore'
import { buildScenePreviewText } from './sceneStatusPreview'
import type { Message } from '@/types/models'
import type { FC } from 'react'

/** 空数组常量（zustand 选择器稳定引用） */
const EMPTY_MESSAGES: readonly Message[] = []

export interface TaskSceneStatusRowProps {
  /** 任务坐标（任务 = 管道，同源同值；空 = 不提供入口） */
  taskId?: string
  /** 任务名（现场页签标题同源） */
  title?: string
  /** 归属会话 */
  sessionId?: string
}

/**
 * 消息底部行：任务现场入口 + 一条现场预览（与消息操作组同行）。
 *
 * 无 taskId 时整行不渲染（不给空行占位，不做死入口）。
 */
export const TaskSceneStatusRow: FC<TaskSceneStatusRowProps> = ({
  taskId,
  title,
  sessionId,
}) => {
  const isMobile = useIsMobileViewport()
  // 任务坐标兜底：会话主标签往往没有单一 taskId（只有会话级 pipelineIds），
  // 此时用消息流的真实数据面 activePipelineId（任务=管道，同源同值）。
  // 不兜底会导致入口整块不渲染（2026-11-20 真实数据实测：data-task-id=""）。
  const activePipelineId = usePipelineMessageStore((s) => s.activePipelineId)
  const effectiveTaskId = (typeof taskId === 'string' ? taskId.trim() : '') || (activePipelineId ?? '')
  const messages = usePipelineMessageStore((s) =>
    effectiveTaskId ? (s.messagesByPipeline[effectiveTaskId] ?? EMPTY_MESSAGES) : EMPTY_MESSAGES,
  )

  const preview = useMemo(() => {
    if (!effectiveTaskId) return undefined
    const activities = extractSceneActivities(messages)
    if (activities.length === 0) return undefined
    const instances = buildSceneInstances(activities, {
      pipelineRunning: true,
      isScreenshot: isScreenshotActivity,
    })
    const live = liveInstances(instances)
    const changes = buildFileChanges(activities)
    return buildScenePreviewText(
      live.length,
      live[live.length - 1]?.current,
      changes.length,
      changes[changes.length - 1]?.path,
    )
  }, [effectiveTaskId, messages])

  const hasTask = effectiveTaskId !== ''

  if (!hasTask) return null

  return (
    <div
      className="flex flex-wrap items-center gap-x-2 gap-y-1"
      data-testid="task-scene-status-row"
      data-task-id={taskId ?? ''}
    >
      <button
        type="button"
        onClick={() => void openTaskScene(effectiveTaskId, title, sessionId)}
        className="border-border bg-background/90 text-muted-foreground hover:bg-muted hover:text-foreground flex h-6 flex-shrink-0 items-center gap-1 rounded-full border px-2 text-[11px] shadow-sm transition-colors"
        title="打开任务现场（实例、产物文件、活动历史）"
        aria-label="打开任务现场"
        data-testid="scene-status-entry"
      >
        <Zap className="h-icon-xs w-icon-xs shrink-0" />
        {!isMobile && '任务现场'}
      </button>

      {preview && !isMobile && (
        <button
          type="button"
          onClick={() => void openTaskScene(effectiveTaskId, title, sessionId)}
          className={cn(
            'text-muted-foreground/70 hover:text-foreground min-w-0 max-w-[60%] truncate text-[11px] transition-colors',
          )}
          title={`${preview}（点击进入任务现场）`}
          data-testid="scene-status-preview"
        >
          {preview}
        </button>
      )}
    </div>
  )
}
