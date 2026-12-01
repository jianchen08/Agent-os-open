/** @feature FP-T12 前端适配 | @ci: frontend-test */
/**
 * API 客户端 504 文案翻译测试（问题 C 修复回归）
 *
 * 内核 http_dispatcher 端点预算耗尽 → 504，响应体为英文原文 "endpoint timeout"。
 * 修复前该原文直透用户（实报「文件树加载失败 endpoint timeout」）；修复后拦截器
 * 按 504 状态码翻译成可读中文原因，FileTreeWidget 错误态与通知中心同受益。
 *
 * 测试方式：与 client404.test.ts 同款 harness——mock axios.create 捕获 response
 * 拦截器 error handler，构造 504 错误调用，断言 reportError 收到翻译后文案。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'

const { responseUseMock, reportErrorMock } = vi.hoisted(() => ({
  responseUseMock: vi.fn(),
  reportErrorMock: vi.fn(),
}))

vi.mock('axios', () => ({
  default: {
    create: vi.fn(() => ({
      interceptors: {
        request: { use: vi.fn() },
        response: { use: responseUseMock },
      },
    })),
  },
}))

vi.mock('../../errorReporting', () => ({
  reportError: (...args: unknown[]) => reportErrorMock(...args),
  ErrorType: {
    NETWORK: 'network',
    VALIDATION: 'validation',
    AUTHENTICATION: 'authentication',
    AUTHORIZATION: 'authorization',
    NOT_FOUND: 'not_found',
    SERVER: 'server',
    CLIENT: 'client',
    UNKNOWN: 'unknown',
  },
  ErrorSeverity: {
    LOW: 'low',
    MEDIUM: 'medium',
    HIGH: 'high',
    CRITICAL: 'critical',
    INFO: 'info',
    WARNING: 'warning',
    ERROR: 'error',
  },
}))

vi.mock('../../../utils/retry', () => ({
  isRetryableError: vi.fn(() => false),
}))

vi.mock('../../authCallbacks', () => ({
  triggerAuthExpired: vi.fn(),
}))

vi.mock('../../../constants/storage', () => ({
  STORAGE_KEYS: {
    ACCESS_TOKEN: 'access_token',
    REFRESH_TOKEN: 'refresh_token',
    AUTH_USER: 'auth_user',
    ACCESS_TOKEN_EXPIRY: 'access_token_expiry',
  },
}))

import { isNotFoundError } from '../client'

function getResponseErrorHandler(): (error: unknown) => Promise<unknown> {
  const calls = responseUseMock.mock.calls
  expect(calls.length).toBeGreaterThan(0)
  return calls[0][1] as (error: unknown) => Promise<unknown>
}

function make504Error(url: string, body: unknown): unknown {
  return {
    config: { url, _retryCount: 0 },
    response: { status: 504, data: body },
    message: 'Request failed with status code 504',
  }
}

describe('client.ts 504 网关超时文案翻译（问题 C 修复）', () => {
  beforeEach(() => {
    reportErrorMock.mockClear()
  })

  it('504 + 英文原文响应体 → reportError 收到中文可读原因，不透传 "endpoint timeout"', async () => {
    const handler = getResponseErrorHandler()
    await expect(handler(make504Error('/ext/workspace_service/workspaces/t1/file-tree', 'endpoint timeout'))).rejects.toBeTruthy()

    expect(reportErrorMock).toHaveBeenCalledTimes(1)
    const [message] = reportErrorMock.mock.calls[0]
    expect(String(message)).toBe('服务处理超时（后端繁忙或处理较慢），请稍后重试')
    expect(String(message)).not.toContain('endpoint timeout')
  })

  it('504 + 信封响应体同样翻译（状态码优先于响应体形状）', async () => {
    const handler = getResponseErrorHandler()
    await expect(
      handler(make504Error('/x', { error: { code: 'GATEWAY_TIMEOUT', message: 'endpoint timeout' } })),
    ).rejects.toBeTruthy()

    const [message] = reportErrorMock.mock.calls[0]
    expect(String(message)).toBe('服务处理超时（后端繁忙或处理较慢），请稍后重试')
  })

  it('非 504 的字符串响应体不翻译（404 detail 原样透传，翻译面不越界）', async () => {
    const handler = getResponseErrorHandler()
    await expect(
      handler({
        config: { url: '/x', _retryCount: 0 },
        response: { status: 404, data: 'Not Found' },
        message: 'Request failed with status code 404',
      }),
    ).rejects.toBeTruthy()

    const [message] = reportErrorMock.mock.calls[0]
    expect(String(message)).toBe('Not Found')
  })

  it('504 判定不经 isNotFoundError（错误码仍可被上层区分）', () => {
    expect(isNotFoundError({ response: { status: 504 } })).toBe(false)
  })
})
