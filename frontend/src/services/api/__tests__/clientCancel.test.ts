// @feature: FP-T12 前端连接层/渲染链路 | @ci: frontend-test
/**
 * 主动取消不是错误（query 层取消在途请求的传输面契约）：在途请求经 AbortSignal
 * 取消——不自动重试（取消后再出网=放弃语义失效）、不上报错误面（取消是调用方
 * 决策非故障）、原样以取消原因上抛；对照组：真实网络错误（无响应）照常走重试
 * 与上报，不因取消通道而吞掉。
 *
 * mock 边界：仅 axios 传输层（defaults.adapter，按 signal 行为模拟）与错误上报；
 * 拦截器、isRetryableError、退避定时器全走真实链路。
 */
import axios, {
  AxiosError,
  CanceledError,
  type InternalAxiosRequestConfig,
} from 'axios'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import apiClient from '../client'

const mockReportError = vi.hoisted(() => vi.fn())
vi.mock('@/services/errorReporting', () => ({
  reportError: mockReportError,
  ErrorType: {
    AUTHENTICATION: 'authentication',
    NETWORK: 'network',
    SERVER: 'server',
    VALIDATION: 'validation',
    CLIENT: 'client',
  },
  ErrorSeverity: { INFO: 'info', WARNING: 'warning', ERROR: 'error' },
}))

const GET_URL = '/api/v1/cancel-probe'

let wireCalls: string[] = []

/**
 * 在途挂起的传输层：出网即登记，挂起直到 signal 中止再以 CanceledError 拒绝。
 * 拒绝值与真实 XHR 适配器同构（axios 源码 xhr.js：reject(new CanceledError(
 * null, config, request))——config 必须随行，否则拦截器拿不到 originalRequest，
 * 取消面契约测不到真实路径。
 */
function installInFlightAdapter(): void {
  apiClient.defaults.adapter = async (config: InternalAxiosRequestConfig) => {
    wireCalls.push(String(config.url))
    return new Promise((_, reject) => {
      const abort = (): void => reject(new CanceledError(null, config))
      if (config.signal?.aborted) {
        abort()
        return
      }
      config.signal?.addEventListener('abort', abort, { once: true })
    })
  }
}

/** 发起请求并推完全部异步续延/退避窗口，返回拒绝原因 */
async function settleRejection(request: Promise<unknown>): Promise<unknown> {
  const outcome = request.then(
    () => 'resolved',
    (error: unknown) => error,
  )
  await vi.advanceTimersByTimeAsync(10_000)
  return outcome
}

beforeEach(() => {
  vi.useFakeTimers()
  wireCalls = []
  mockReportError.mockReset()
})

afterEach(() => {
  apiClient.defaults.adapter = undefined
  vi.useRealTimers()
})

describe('apiClient 取消面', () => {
  it('在途请求被 AbortSignal 取消：只出网 1 次，取消原因原样上抛，不上报错误', async () => {
    installInFlightAdapter()
    const controller = new AbortController()
    const request = apiClient.get(GET_URL, { signal: controller.signal })
    const rejection = request.then(
      () => 'resolved',
      (error: unknown) => error,
    )

    // 冲洗微任务：请求已在途（出网 1 次、尚未返回）
    await vi.advanceTimersByTimeAsync(1)
    expect(wireCalls).toEqual([GET_URL])

    controller.abort()
    await vi.advanceTimersByTimeAsync(10_000)
    const error = await rejection

    expect(wireCalls).toEqual([GET_URL])
    expect(axios.isCancel(error)).toBe(true)
    expect(mockReportError).not.toHaveBeenCalled()
  })

  it('对照：真实网络错误（无响应）照常重试并上报', async () => {
    apiClient.defaults.adapter = async (config: InternalAxiosRequestConfig) => {
      wireCalls.push(String(config.url))
      throw new AxiosError('Network Error', AxiosError.ERR_NETWORK, config)
    }

    const error = await settleRejection(apiClient.get(GET_URL))

    // 网络级失败自动重试 2 次（共 3 次出网）；上报 = 2 条重试通知（INFO）+ 1 条最终失败（ERROR）
    expect(wireCalls).toHaveLength(3)
    expect(axios.isCancel(error)).toBe(false)
    const severities = mockReportError.mock.calls.map(([, meta]) => meta?.severity)
    expect(severities.filter((s) => s === 'info')).toHaveLength(2)
    expect(severities.filter((s) => s === 'error')).toHaveLength(1)
  })
})
