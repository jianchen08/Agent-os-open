/** @feature: FP-T12 前端适配（发送态生命周期：占位文案 + 发送参数装配） | @ci: frontend-test */
/**
 * composerSend 纯函数测试（ChatInput 拆件）：
 * - composerPlaceholder：发送态 > 执行态（smart/非 smart 双文案）> 拖拽态 >
 *   移动端 > 附件可用 > 纯键盘提示，逐档断言；
 * - composeSendParams：引用块并入正文（空 items 不产出）、上传完成附件并入
 *   附件面（未完成/无结果不并入）、空附件面落 undefined、modelId '' 不带字段、
 *   composerText/draftKey 快照原样透传。
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  composeSendParams,
  composerPlaceholder,
  finishedSubTabNotice,
  type ComposerPlaceholderState,
} from '@/components/chat/composerSend'
import { registerReferenceProvider, type ReferenceSelection } from '@/services/references'
import type { Attachment, PendingFile } from '@/components/chat/types'

const baseState: ComposerPlaceholderState = {
  sendInFlight: false,
  isExecuting: false,
  mode: 'full',
  isDragging: false,
  canDragDrop: true,
  isMobile: false,
  canAttach: true,
}

describe('composerPlaceholder（占位文案分档）', () => {
  it('发送态优先于一切（执行中/拖拽都让位）', () => {
    expect(composerPlaceholder({ ...baseState, sendInFlight: true })).toBe('发送中…')
    expect(
      composerPlaceholder({ ...baseState, sendInFlight: true, isExecuting: true, mode: 'smart' }),
    ).toBe('发送中…')
  })

  it('执行态按模式分流：smart=执行中，其余=正在生成回复', () => {
    expect(composerPlaceholder({ ...baseState, isExecuting: true, mode: 'smart' })).toBe('执行中...')
    expect(composerPlaceholder({ ...baseState, isExecuting: true, mode: 'full' })).toBe(
      '正在生成回复...',
    )
    expect(composerPlaceholder({ ...baseState, isExecuting: true, mode: undefined })).toBe(
      '正在生成回复...',
    )
  })

  it('拖拽态只在拖拽上传可用时生效（能力关闭回落下一档）', () => {
    expect(composerPlaceholder({ ...baseState, isDragging: true })).toBe('松开鼠标上传文件')
    expect(composerPlaceholder({ ...baseState, isDragging: true, canDragDrop: false })).toBe(
      'Enter 发送 · Shift+Enter 换行 · 支持拖拽上传',
    )
    expect(
      composerPlaceholder({ ...baseState, isDragging: true, canDragDrop: false, canAttach: false }),
    ).toBe('Enter 发送 · Shift+Enter 换行')
  })

  it('移动端提示优先于附件提示，且带按住说话引导（语音输入可发现性）', () => {
    expect(composerPlaceholder({ ...baseState, isMobile: true })).toBe('输入消息，可按住麦克风说话')
    expect(composerPlaceholder({ ...baseState, isMobile: true, canAttach: false })).toBe(
      '输入消息，可按住麦克风说话',
    )
  })

  it('桌面端按附件能力给提示', () => {
    expect(composerPlaceholder({ ...baseState, canAttach: true })).toBe(
      'Enter 发送 · Shift+Enter 换行 · 支持拖拽上传',
    )
    expect(composerPlaceholder({ ...baseState, canAttach: false })).toBe(
      'Enter 发送 · Shift+Enter 换行',
    )
  })

  it('禁用引导在场即最高优先（压过发送态/执行态）；缺席不影响既有分档', () => {
    const notice = '任务已完成，不能在这里发送。'
    expect(composerPlaceholder({ ...baseState, disabledNotice: notice, sendInFlight: true })).toBe(notice)
    expect(
      composerPlaceholder({ ...baseState, disabledNotice: undefined, sendInFlight: true }),
    ).toBe('发送中…')
  })
})

describe('finishedSubTabNotice（收尾态子标签禁用引导）', () => {
  it('已完成：言明不能在这里发、返工走上级 continue 或新建任务接续', () => {
    const notice = finishedSubTabNotice('completed')
    expect(notice).toContain('任务已完成')
    expect(notice).toContain('continue')
    expect(notice).toContain('新建任务')
    expect(notice).not.toContain('重试')
  })

  it('已失败：言明不能在这里发、重试或重派走上级', () => {
    const notice = finishedSubTabNotice('failed')
    expect(notice).toContain('任务已失败')
    expect(notice).toContain('重试')
    expect(notice).not.toContain('已完成')
  })
})

const makeAttachment = (id: string): Attachment => ({
  id,
  name: `${id}.png`,
  type: 'image/png',
  size: 10,
  url: `/uploads/${id}.png`,
  status: 'completed',
})

const makePendingFile = (id: string, over: Partial<PendingFile> = {}): PendingFile => ({
  id,
  file: new File(['x'], `${id}.txt`, { type: 'text/plain' }),
  status: 'pending',
  ...over,
})

describe('composeSendParams（发送参数装配）', () => {
  const selection = vi.fn<() => ReferenceSelection | null>(() => null)

  afterEach(() => {
    selection.mockReset()
    selection.mockReturnValue(null)
  })

  it('无引用无附件：正文原样、attachments/modelId 落 undefined、快照透传', () => {
    const params = composeSendParams({
      trimmedText: '你好',
      attachments: [],
      pendingFiles: [],
      thinkingStrength: '{"level":"high"}',
      modelId: '',
      composerText: '你好 ',
      draftKey: 'draft-1',
    })
    expect(params.content).toBe('你好')
    expect(params.attachments).toBeUndefined()
    expect(params.modelId).toBeUndefined()
    expect(params.thinkingStrength).toBe('{"level":"high"}')
    expect(params.composerText).toBe('你好 ')
    expect(params.draftKey).toBe('draft-1')
  })

  it('待发引用并入正文（provider 有选中项才拼块，空 items 不产出）', () => {
    registerReferenceProvider({ source: 'test-src', getSelection: () => selection() })
    selection.mockReturnValue({
      source: 'test-src',
      items: [{ name: '笔记', type: 'file', path: '/tmp/a.md' }],
    })
    const params = composeSendParams({
      trimmedText: '看这个',
      attachments: [],
      pendingFiles: [],
      thinkingStrength: '',
      modelId: 'deepseek-v3',
      composerText: '看这个',
    })
    expect(params.content).toContain('看这个')
    expect(params.content).toContain('<reference source="test-src">')
    expect(params.content).toContain('- 笔记 (file) @ /tmp/a.md')

    selection.mockReturnValue({ source: 'test-src', items: [] })
    const empty = composeSendParams({
      trimmedText: '看这个',
      attachments: [],
      pendingFiles: [],
      thinkingStrength: '',
      modelId: '',
      composerText: '看这个',
    })
    expect(empty.content).toBe('看这个')
  })

  it('附件面：既有附件保留 + 只并入上传完成的在途附件', () => {
    const params = composeSendParams({
      trimmedText: '带附件',
      attachments: [makeAttachment('a1')],
      pendingFiles: [
        makePendingFile('p-ok', {
          status: 'success',
          uploadResult: {
            file_id: 'p-ok',
            filename: 'ok.txt',
            mime_type: 'text/plain',
            media_type: 'document',
            size: 3,
            url: '/uploads/ok.txt',
          },
        }),
        makePendingFile('p-uploading', { status: 'uploading' }),
        makePendingFile('p-noresult', { status: 'success' }),
        makePendingFile('p-error', { status: 'error', error: '上传失败' }),
      ],
      thinkingStrength: '',
      modelId: 'gpt-x',
      composerText: '带附件',
    })
    expect(params.attachments).toHaveLength(2)
    expect(params.attachments?.map((a) => a.id)).toEqual(['a1', 'p-ok'])
    expect(params.attachments?.[1]).toMatchObject({
      name: 'ok.txt',
      type: 'text/plain',
      // size 取本地文件字节数（uploadResult 的 size 不参与附件面装配）
      size: 1,
      url: '/uploads/ok.txt',
      status: 'completed',
    })
    expect(params.modelId).toBe('gpt-x')
  })
})

describe('composeSendParams 单源直传（现象4：引用块内嵌正文，装配零拼接）', () => {
  const baseInput = {
    attachments: [],
    pendingFiles: [],
    thinkingStrength: '',
    modelId: '',
    composerText: '看这个',
    draftKey: 'k',
  }

  it('正文原样直传：内嵌块引用单元逐字保留（发送产物=草稿全文，防拟合字面锚）', () => {
    const withBlock = '看这个\n\n> 【用户 · 2026-12-04T00:00:00.000Z】\n> 评审这一段\n\n复核'
    const params = composeSendParams({ ...baseInput, trimmedText: withBlock, composerText: withBlock })
    expect(params.content).toBe(withBlock)
    expect(params.content).toContain('> 【用户 · ')
    expect(params.content).toContain('> 评审这一段')
    expect(params.composerText).toBe(withBlock)
    expect(params.draftKey).toBe('k')
  })

  it('无引用正文原样；modelId 空串不带字段（既有回归面）', () => {
    const params = composeSendParams({ ...baseInput, trimmedText: '原样' })
    expect(params.content).toBe('原样')
    expect(params.modelId).toBeUndefined()
    expect(params.thinkingStrength).toBe('')
  })
})
