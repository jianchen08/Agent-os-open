/**
 * 管道行视图模型的生命周期/归因/时间界共享映射。
 *
 * PipelineManagerWidget 三处行构建块（runs 槽位行 / 任务派生行 / state 独有
 * 行）的共享映射单点防漂移；冻结件行数清偿的拆分位（>1000 行文件冻结，
 * 只许缩小）。输入宽松（可空）：三处调用点的 st 形态不一（槽位行可为 undefined）。
 */
import { taskPanelDisplayKey } from '@/types/taskStatus'

/** 行时间界（startedAt 无真值 = 空串：耗时列缺失态，不编造起点） */
export interface PipelineRowTimeFields {
  startedAt: string
  /** 有效结束时刻（不早于起点）；缺席 = 未结束，耗时取「现在 − 起点」 */
  endedAt?: string
  /** 已到任务域终态但无结束时刻真值：耗时不可知——不按进行中累加、不编造
   *  终点（耗时列不渲染）。仅任务行会置位 */
  endedAtUnknown?: boolean
}

/**
 * 行时间界归一：内核新 run 起步已同事务清上一轮终点（record_run_start），
 * 运行中行不携带旧 run_ended_at。本归一保留为存量行兜底——结束时刻早于起点
 * = 陈旧簿记，不是有效终点：按未结束收口（耗时随时钟推进），不落负差值
 * （负差值会被 formatDuration 兜底成假 0ms）。不可解析的结束串同按未结束
 * 收口。
 */
export function pipelineRowTimeFields(
  startedAt: string,
  endedAt?: string | null,
): PipelineRowTimeFields {
  if (!endedAt) return { startedAt }
  const end = new Date(endedAt).getTime()
  return end >= new Date(startedAt).getTime() ? { startedAt, endedAt } : { startedAt }
}

/**
 * 任务行时间界（runs 槽位行 / 任务派生行同口径的单点——任务行耗时不得随数据
 * 源分支变化）：
 * - 起点 = 任务创建时间。不以 run 起跑时刻替代：任务派生行无 run 起点可用，
 *   两分支会分叉。无创建时间真值 = 空串（耗时列缺失态），禁止以渲染时刻兜底
 *   起点——BUG-21 全面板假 0ms 即该兜底所致；
 * - 终点 = 任务结束时刻（任务端点 ended_at）。在场即定格，不随时间增长；
 * - 已到任务域终态（折算键 completed/failed）而无结束时刻：耗时不按进行中
 *   累加（endedAtUnknown）。
 */
export function taskRowTimeFields(task: Record<string, unknown>): PipelineRowTimeFields {
  const text = (value: unknown): string => (typeof value === 'string' ? value : '')
  const fields = pipelineRowTimeFields(
    text(task.created_at) || text(task.createdAt),
    text(task.ended_at) || text(task.endedAt),
  )
  if (fields.endedAt) return fields
  const settled = taskPanelDisplayKey(text(task.status), false)
  return settled === 'completed' || settled === 'failed'
    ? { ...fields, endedAtUnknown: true }
    : fields
}

/**
 * 生命周期/归因五键共享映射（三处行构建块同构，单点防漂移）。
 *
 * 泛型保窄：E/F/G 等由实参推断（如 failureClass 的字面量联合），返回类型
 * 不宽化为 string——行视图模型（PipelineViewEntry）按窄类型收敛，宽化即
 * tsc -b 红（独立 CI 轮 5 实锤）。
 */
export function pipelineRowLifecycleFields<
  E extends boolean | undefined,
  R extends string | null | undefined,
  S extends string | null | undefined,
  F extends string | null | undefined,
  G extends string | null | undefined,
  U extends string | null | undefined,
>(st: {
  ended?: E
  rawError?: R
  stopReason?: S
  failureClass?: F
  failureReason?: G
  suspendedReason?: U
} | undefined | null) {
  return {
    stateEnded: st?.ended,
    rawError: st?.rawError,
    stopReason: st?.stopReason,
    failureClass: st?.failureClass,
    failureReason: st?.failureReason,
    // 挂起归因（run 域 suspended_reason；缺省不渲染挂起原因行——P-23 片2）
    suspendedReason: st?.suspendedReason,
  }
}

/** 管道行管理动作可用性（单一判定点）：行内删除按钮、「⋮」菜单、详情操作条
 *  与 Widget 动作路由四处同源消费——门控与路由的口径只在此处定义，禁止
 *  各分支再写一套（用户裁定 2026-11-22：删除是管道任何状态都显示的选项
 *  按钮，task/session 管道行同权）。
 *
 * 口径：
 * - 删除：task/session 管道行任何状态都在场（项目登记行除外——行内双删除
 *   语义，删除项目仍走「⋮」菜单既有项）。会话行删除走 pipelines 域端点
 *   （内核 delete_pipeline 按 pipeline_id 幂等，不要求任务面）。
 * - 暂停/恢复：仅运行态在场（running→暂停、suspended→恢复）——终态管道无
 *   可暂停对象，内核对终态幂等空转，按钮出而无效反成噪音（语义合理保留）。
 * - hasTaskFace：有任务面（taskId）的动作走任务域既有链路；无任务面走
 *   pipelines 域端点（同一内核能力背书，两条链路一个判定出口）。
 */
export interface PipelineRowActions {
  /** 删除管道动作在场（任意状态；项目行除外） */
  showDelete: boolean
  /** 暂停动作在场（仅 running） */
  showPause: boolean
  /** 恢复动作在场（仅 suspended） */
  showResume: boolean
  /** 有任务面（taskId）：动作路由走任务域链路 */
  hasTaskFace: boolean
}

export function pipelineRowActions(entry: {
  kind: 'task' | 'session' | 'project'
  status?: string
  taskId?: string
}): PipelineRowActions {
  const isPipelineRow = entry.kind === 'task' || entry.kind === 'session'
  return {
    showDelete: isPipelineRow,
    showPause: isPipelineRow && entry.status === 'running',
    showResume: isPipelineRow && entry.status === 'suspended',
    hasTaskFace: entry.kind === 'task' && !!entry.taskId,
  }
}
