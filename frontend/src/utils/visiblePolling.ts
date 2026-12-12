/**
 * 可见性门控的固定间隔轮询（宿主订阅重申 / 待处理输入队列对账 / 审批收件箱
 * 兜底共用）：
 * - 页面隐藏期间到点的节拍不发；
 * - 转回可见立即补发一次，并从补发时刻起重排节拍；
 * - 隐藏不足一个周期（没有到点的节拍）则不补，原定节拍照常。
 */

/** 页面可见时立即执行 task；隐藏中则挂起到转回可见再执行一次。返回撤销 */
function runWhenVisible(task: () => void): () => void {
  if (document.visibilityState !== 'hidden') {
    task()
    return () => {}
  }
  const onVisible = () => {
    document.removeEventListener('visibilitychange', onVisible)
    task()
  }
  document.addEventListener('visibilitychange', onVisible)
  return () => document.removeEventListener('visibilitychange', onVisible)
}

/**
 * 每隔 intervalMs 调用一次 poll（首个节拍在一个周期之后）。
 * 返回停止函数：停止后不再发拍，隐藏期挂起的节拍也不再补。
 */
export function startVisiblePolling(intervalMs: number, poll: () => void): () => void {
  let stopped = false
  let timer: ReturnType<typeof setTimeout> | null = null
  let cancelWait: (() => void) | null = null
  const arm = () => {
    timer = setTimeout(() => {
      timer = null
      cancelWait = runWhenVisible(() => {
        cancelWait = null
        if (stopped) return
        poll()
        if (!stopped) arm()
      })
    }, intervalMs)
  }
  arm()
  return () => {
    stopped = true
    if (timer !== null) clearTimeout(timer)
    cancelWait?.()
  }
}
