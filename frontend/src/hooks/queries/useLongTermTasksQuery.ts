/**
 * 长期任务列表 query（服务端状态 query 化）
 *
 * longTermTasks 数据唯一真值源 = TanStack Query 缓存（queryKeys.longTermTasks）：
 * - 组件消费走 useLongTermTasksQuery（缓存秒开 + 兜底轮询 + staleTime 到期
 *   后台静默刷新）
 * - 非组件代码（WS 事件 handler / store 编排 action）读写走
 *   readLongTermTasks / updateLongTermTasksCache / invalidateLongTermTasks——
 *   用全局 queryClient 单例，不 new QueryClient
 *
 * 轮询语义（2026-12-04 装机事故整改，替代原固定 5s setInterval）：
 * - WS 在线：纯事件驱动（task_status_update 等缓存增量写），refetchInterval
 *   返回 false 停用兜底轮询——劣化后端前不再发固定节奏请求
 * - WS 断连：恢复兜底轮询补偿；连续失败按 pollBackoffInterval 指数退避
 *   （5s → 15s → 45s → 封顶 120s），成功即回基础间隔 5s
 * - 页面不可见自动暂停（refetchIntervalInBackground 默认 false）
 * - 重连恢复在线的全量补拉由既有机制承担（useRealtimeEvents 的 reconnected
 *   订阅 → invalidateLongTermTasks），此处不重复
 */

import { useQuery } from '@tanstack/react-query'
import { useEffect, useState } from 'react'
import { WS_LOCAL_EVENTS } from '@/constants/websocket'
import { fetchLongTermTasks } from '@/services/api/longTermTasks'
import { queryClient } from '@/services/query/queryClient'
import { queryKeys } from '@/services/query/queryKeys'
import { globalWS, type ConnectionStatus } from '@/services/websocket/GlobalWebSocket'
import { pollBackoffInterval } from '@/utils/pollBackoff'
import type { Task } from '@/types/task'

/** 长期任务列表兜底轮询基础间隔（ms）：与旧 useTaskPolling 默认一致 */
const LONG_TERM_TASKS_REFRESH_INTERVAL = 5_000
/** 连续失败退避封顶（ms）：5s → 15s → 45s → 封顶 120s */
const LONG_TERM_TASKS_BACKOFF_MAX_INTERVAL = 120_000

/**
 * WS 在线态（响应式只读）：订阅 GlobalWebSocket 既有 _status 本地事件 +
 * 初始直读 status 单例，零新状态源。
 * 在线 = 'connected'；connecting/reconnecting/disconnected 均视为离线
 * （事件通道不可送达期间兜底轮询必须继续补偿）。
 */
function useWSOnline(): boolean {
  const [online, setOnline] = useState(() => globalWS.status === 'connected')
  useEffect(() => {
    const handleStatus = (data: { status?: ConnectionStatus }) => {
      setOnline(data.status === 'connected')
    }
    // 订阅生效前状态可能已变化：订阅后按单例现状校准一次
    setOnline(globalWS.status === 'connected')
    globalWS.subscribe(WS_LOCAL_EVENTS.STATUS, handleStatus)
    return () => globalWS.unsubscribe(WS_LOCAL_EVENTS.STATUS, handleStatus)
  }, [])
  return online
}

/** 获取长期任务列表（queryFn：箭头包裹隔离 fetchLongTermTasks 的可选参；
 *  成败两路维护连续失败账本） */
async function fetchTasksForQuery(): Promise<Task[]> {
  try {
    const response = await fetchLongTermTasks()
    longTermTasksConsecutiveFailures = 0
    return response.items
  } catch (err) {
    longTermTasksConsecutiveFailures += 1
    throw err
  }
}

/**
 * 连续失败账本（模块级，随本 query 单例自持）：不能读
 * query.state.fetchFailureCount——TanStack 每次 fetch 开始经 fetchState 把它
 * 重置为 0，error 分发只在重置后的 0 上 +1，跨轮询轮次恒停在 1（实测证伪
 * 「state.failureCount 连续失败递增」假设）。退避账本在此自持：成功归零、
 * 失败递增，refetchInterval 据此取退避档位。
 */
let longTermTasksConsecutiveFailures = 0

/** 兜底轮询间隔解析（导出仅供测试断言退避曲线）：WS 在线停轮询（false）；
 *  离线按连续失败指数退避（5s → 15s → 45s → 封顶 120s），成功（0 次连续失败）
 *  回基础间隔。 */
export function longTermTasksRefetchInterval(
  consecutiveFailures: number,
  wsOnline: boolean,
): number | false {
  if (wsOnline) return false
  return pollBackoffInterval(
    consecutiveFailures,
    LONG_TERM_TASKS_REFRESH_INTERVAL,
    LONG_TERM_TASKS_BACKOFF_MAX_INTERVAL,
  )
}

/** 长期任务列表 query hook：WS 在线纯事件驱动（零轮询）；断连才兜底轮询，
 *  连续失败指数退避封顶 120s，成功回基础间隔 5s。
 *  HomePage 挂载即启用；消费组件（PipelineManagerWidget 等）挂载即订阅。 */
export function useLongTermTasksQuery() {
  const wsOnline = useWSOnline()
  return useQuery({
    queryKey: queryKeys.longTermTasks,
    queryFn: fetchTasksForQuery,
    // 闭包按当前账本值实时解析（计时器每次重挂时重算），页面隐藏时暂停轮询
    // （refetchIntervalInBackground 默认 false）
    refetchInterval: () =>
      longTermTasksRefetchInterval(longTermTasksConsecutiveFailures, wsOnline),
  })
}

/** 非组件环境读当前缓存的长期任务列表（无缓存返回空数组，调用方无需空值分支） */
export function readLongTermTasks(): Task[] {
  return queryClient.getQueryData<Task[]>(queryKeys.longTermTasks) ?? []
}

/** 更新缓存的长期任务列表（WS 事件增量/写操作回填共用；无缓存视同 []） */
export function updateLongTermTasksCache(updater: (prev: Task[]) => Task[]): void {
  queryClient.setQueryData<Task[]>(queryKeys.longTermTasks, (prev) => updater(prev ?? []))
}

/** 标记长期任务列表缓存失效（活跃订阅自动重拉；事件路径「先 invalidate 再取」强制新鲜） */
export function invalidateLongTermTasks(): void {
  void queryClient.invalidateQueries({ queryKey: queryKeys.longTermTasks })
}
