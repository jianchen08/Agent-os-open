// @feature: FP-T12 前端连接层/渲染链路 | @ci: frontend-test
/**
 * GET /api/v1/pipelines/state 重试面契约：内核单次聚合耗时长（端点预算耗尽回
 * 504），拦截器对 5xx 的自动重试会把一次调用放大成三次聚合——该端点请求级关闭
 * 自动重试，并把调用方的 AbortSignal 原样接到传输层（取消在途请求的唯一通道）。
 *
 * mock 边界：仅 axios 传输层（defaults.adapter）与错误上报；拦截器、
 * isRetryableError、退避定时器全走真实链路。
 */
import { AxiosError, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { API_ENDPOINTS } from '@/constants/api'
import { apiClient } from '../client'
import { fetchPipelineStates } from '../pipelines'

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

/** 一次出网记录（url + 传输层实际收到的 signal） */
interface WireCall {
  path: string
  signal: AbortSignal | undefined
}

let wireCalls: WireCall[] = []
/** path → 响应状态码（未登记 = 200） */
const statusByPath = new Map<string, number>()

function installAdapter(): void {
  apiClient.defaults.adapter = async (config: InternalAxiosRequestConfig) => {
    const path = (config.url ?? '').split('?')[0]
    wireCalls.push({ path, signal: config.signal })
    const status = statusByPath.get(path) ?? 200
    const response: AxiosResponse = {
      data: { items: [] },
      status,
      statusText: String(status),
      headers: {},
      config,
    }
    if (status >= 400) {
      throw new AxiosError('request failed', String(status), config, null, response)
    }
    return response
  }
}

/** 发起请求并推完拦截器全部退避窗口（1s + 2s），返回拒绝原因 */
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
  statusByPath.clear()
  mockReportError.mockReset()
  installAdapter()
})

afterEach(() => {
  apiClient.defaults.adapter = undefined
  vi.useRealTimers()
})

describe('fetchPipelineStates 重试面', () => {
  it.each([504, 500])('端点回 %s：只出网 1 次，失败原样上抛', async (status) => {
    statusByPath.set(API_ENDPOINTS.PIPELINES.STATE, status)

    const error = await settleRejection(fetchPipelineStates())

    expect(wireCalls.map((c) => c.path)).toEqual([API_ENDPOINTS.PIPELINES.STATE])
    expect(error).toBeInstanceOf(Error)
  })

  it('对照：同一 URL 不经 fetchPipelineStates（未标 noAutoRetry）时拦截器仍自动重试 2 次', async () => {
    statusByPath.set(API_ENDPOINTS.PIPELINES.STATE, 504)

    await settleRejection(apiClient.get(API_ENDPOINTS.PIPELINES.STATE))

    expect(wireCalls).toHaveLength(3)
  })

  it('调用方的 AbortSignal 原样到达传输层', async () => {
    const controller = new AbortController()

    await fetchPipelineStates({ signal: controller.signal })

    expect(wireCalls).toHaveLength(1)
    expect(wireCalls[0].signal).toBe(controller.signal)
  })

  it('不传 signal 时传输层不收到取消句柄', async () => {
    await fetchPipelineStates()

    expect(wireCalls[0]?.signal).toBeUndefined()
  })
})
