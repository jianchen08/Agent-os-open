/** @feature FP-INTERACT 交互能力 | @vision V2 全能闭环 | @ci frontend-test */
/**
 * artifactOpener.test.ts — 产物直点通道行为测试（FP-INTERACT AC-4/AC-7）
 *
 * 三个防回归锚（对应审查 MF-1/MF-2/SF-3）：
 * - MF-1：file/code 必须委托统一文件打开链 openFile（tabId/查看器路由/分页/
 *   认签单源）——实现若退回手搓打开链（自造 tabId 双轨，同一文件经交互附件
 *   与经判断卡打开产生两个页签）本文件即红；
 * - MF-2：未知 kind 点击必须 toast 明示，禁止静默吞；
 * - SF-3：外部目标打不开（弹窗拦截/自定义协议不可用）必须 toast 明示。
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { openArtifact } from '@/utils/artifactOpener'
import type { JudgmentArtifact } from '@/stores/interactionStore'

const openFileMock = vi.fn()
const navigateMock = vi.fn()
const toastErrorMock = vi.fn()

vi.mock('@/services/fileOpener', () => ({
  openFile: (...args: unknown[]) => openFileMock(...args),
}))
vi.mock('@/services/pipelineNavigator', () => ({
  navigateToPipeline: (...args: unknown[]) => navigateMock(...args),
}))
vi.mock('@/components/ui/sonner', () => ({
  toast: { error: (...args: unknown[]) => toastErrorMock(...args) },
}))

describe('openArtifact — 产物直点通道（AC-4/AC-7）', () => {
  beforeEach(() => {
    openFileMock.mockReset()
    navigateMock.mockReset()
    toastErrorMock.mockReset()
    vi.restoreAllMocks()
  })

  it('file/code 委托统一文件打开链 openFile（MF-1 单源锚：双轨回归即红）', async () => {
    openFileMock.mockResolvedValue({ success: true, editor: 'builtin' })
    await openArtifact({ kind: 'file', target: 'docs/a.md' })
    await openArtifact({ kind: 'code', target: 'src/b.py' })
    expect(openFileMock).toHaveBeenCalledTimes(2)
    expect(openFileMock).toHaveBeenNthCalledWith(1, 'docs/a.md')
    expect(openFileMock).toHaveBeenNthCalledWith(2, 'src/b.py')
    expect(toastErrorMock).not.toHaveBeenCalled()
  })

  it('MF-R2-1：openFile 失败（success:false）→ toast.error 明示，不静默', async () => {
    openFileMock.mockResolvedValueOnce({
      success: false,
      editor: 'builtin',
      message: '读取文件失败',
    })
    await openArtifact({ kind: 'file', target: 'docs/gone.md' })
    expect(openFileMock).toHaveBeenCalledWith('docs/gone.md')
    expect(toastErrorMock).toHaveBeenCalledWith('读取文件失败')
  })

  it('MF-R2-1 泛化：无 message 的失败形态兜底文案含目标路径', async () => {
    openFileMock.mockResolvedValueOnce({ success: false, editor: 'builtin' })
    await openArtifact({ kind: 'code', target: 'src/gone.py' })
    expect(toastErrorMock).toHaveBeenCalledWith(expect.stringContaining('src/gone.py'))
  })

  it('link/app 经 window.open 打开（noopener）；成功时不弹错误 toast', async () => {
    const spy = vi.spyOn(window, 'open').mockReturnValue({} as Window)
    await openArtifact({ kind: 'link', target: 'http://localhost:6390' })
    await openArtifact({ kind: 'app', target: 'app:preview' })
    expect(spy).toHaveBeenCalledTimes(2)
    expect(spy).toHaveBeenNthCalledWith(1, 'http://localhost:6390', '_blank', 'noopener')
    expect(spy).toHaveBeenNthCalledWith(2, 'app:preview', '_blank', 'noopener')
    expect(toastErrorMock).not.toHaveBeenCalled()
  })

  it('SF-3：外部目标打不开（弹窗拦截/协议不可用，返回 null）→ toast 明示', async () => {
    vi.spyOn(window, 'open').mockReturnValue(null)
    await openArtifact({ kind: 'app', target: 'app:preview' })
    expect(toastErrorMock).toHaveBeenCalledWith(expect.stringContaining('app:preview'))
  })

  it('page 产物：pipeline: 前缀路由跳转；未知目标 toast 明示（≥2 组区分度输入）', async () => {
    await openArtifact({ kind: 'page', target: 'pipeline:abc123', label: '任务页' })
    expect(navigateMock).toHaveBeenCalledWith(
      'abc123',
      expect.objectContaining({ agentName: '任务页' }),
    )

    await openArtifact({ kind: 'page', target: 'mystery:xyz' })
    expect(toastErrorMock).toHaveBeenCalledWith(expect.stringContaining('mystery:xyz'))
    expect(navigateMock).toHaveBeenCalledTimes(1)
  })

  it('screenshot 降级档：不做任何打开动作（reason 展示归判断卡，AC-7）', async () => {
    const spy = vi.spyOn(window, 'open').mockReturnValue({} as Window)
    await openArtifact({ kind: 'screenshot', target: 'shots/app.png', reason: '构建失败' })
    expect(spy).not.toHaveBeenCalled()
    expect(openFileMock).not.toHaveBeenCalled()
    expect(toastErrorMock).not.toHaveBeenCalled()
  })

  it('MF-2：未知 kind 点击 toast 明示（禁止静默吞，泛化 kind 输入）', async () => {
    const unknown = 'hologram' as unknown as JudgmentArtifact['kind']
    await openArtifact({ kind: unknown, target: 'x' })
    expect(toastErrorMock).toHaveBeenCalledWith(expect.stringContaining('hologram'))
    expect(openFileMock).not.toHaveBeenCalled()
  })
})
