/**
 * 管道管理面板全量任务列表 query（服务端状态 query 化）
 *
 * PipelineManagerWidget 原先自拉 `GET /ext/task_service/tasks`（skip=0, limit=100，
 * 不过滤 long-term）并用本地 30s setInterval 轮询。端点与 fetchLongTermTasks
 * 相同，但语义不同：后者客户端过滤 long-term 标签（queryKeys.longTermTasks），
 * 而本 query 保留全量任务（任务节点/任务管道判定权威源），故独立 key
 * （queryKeys.pipelineAllTasks），不与长期任务列表合流。
 *
 * 全量语义：面板持有的任务数 = 服务端任务总数（固定 limit=100 且丢弃 total 时，
 * 窗口外任务行整行丢失任务面——任务列表顺序与时间无关，落在窗口内的是任意一批）。
 *
 * 轮询语义：refetchInterval 30s（与管道注册表同频，等价原本地 interval）。
 * refetchOnWindowFocus 全局关闭，新鲜度由轮询 + WS 任务事件承担。
 */

import { useQuery } from '@tanstack/react-query'
import apiClient from '@/services/api/client'
import { TASK_SERVICE_ENDPOINTS } from '@/services/api/endpoints.generated'
import { queryClient } from '@/services/query/queryClient'
import { queryKeys } from '@/services/query/queryKeys'

/** 任务列表响应结构（task_service 插件 list_tasks 返回格式） */
interface TaskListApiResponse {
  items: Record<string, unknown>[]
  total: number
}

/** 全量任务拉取间隔（ms）：与管道注册表轮询同频 */
const PIPELINE_ALL_TASKS_INTERVAL = 30_000

/** 单次拉取窗口 = 服务端 list_tasks 单次上限（plugins/shared/tasks/http_api.py
 *  TASKS_LIST_MAX_LIMIT，契约测试对账）。窗口内一次调用取全量：服务端每次调用
 *  都做一遍全量 state 聚合与读路径治愈，轮询成本 ∝ ceil(total / 窗口)，不随
 *  任务数按页线性放大 */
export const TASKS_LIST_WINDOW = 1000

/** queryFn：拉取全量任务列表（不过滤 long-term）——首拉一窗；服务端总数超出
 *  窗口时按 offset 补拉余页直至取齐（total = 过滤后全量数；余页返回空即止，
 *  total 不可靠时不空转） */
async function fetchAllTasks(): Promise<Record<string, unknown>[]> {
  const all: Record<string, unknown>[] = []
  let page: Record<string, unknown>[] = []
  let total = 0
  do {
    const resp = await apiClient.get<TaskListApiResponse>(TASK_SERVICE_ENDPOINTS.tasks_list, {
      params: { skip: all.length, limit: TASKS_LIST_WINDOW },
    })
    page = resp.data.items ?? []
    total = resp.data.total
    all.push(...page)
  } while (page.length > 0 && all.length < total)
  return all
}

/** 管道管理面板全量任务列表 query：挂载即拉取 + 30s 轮询；
 *  refetchInterval 可传 false 由调用方按面板可见性冻结轮询（离屏暂停） */
export function useAllTasksQuery(
  refetchInterval: number | false = PIPELINE_ALL_TASKS_INTERVAL,
) {
  return useQuery({
    queryKey: queryKeys.pipelineAllTasks,
    queryFn: fetchAllTasks,
    refetchInterval,
  })
}

/** 标记全量任务缓存失效（WS 重连/任务终态事件对账用；活跃订阅自动重拉） */
export function invalidatePipelineAllTasks(): void {
  void queryClient.invalidateQueries({ queryKey: queryKeys.pipelineAllTasks })
}
