/** @feature FP-T12 前端适配 | @ci frontend-test */
/**
 * 输入区附件列表渲染契约：已入列附件与在途文件共用预览行容器，
 * 两列表各自按 id 渲染（空列表不渲染行）；移除回调透传条目 id。
 */
import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { ComposerAttachmentList } from '../ComposerAttachmentList'
import type { Attachment, PendingFile } from '../types'

describe('ComposerAttachmentList — 附件/在途文件预览行', () => {
  it('已入列附件与在途文件都渲染预览行，移除回调携带对应 id', () => {
    const onRemove = vi.fn()
    const attachments: Attachment[] = [
      { id: 'a1', name: '报告.pdf', type: 'application/pdf', size: 1024, status: 'completed' },
    ]
    const pendingFiles: PendingFile[] = [
      {
        id: 'p1',
        file: new File(['x'], '图.png', { type: 'image/png' }),
        status: 'uploading',
      } as PendingFile,
    ]

    render(
      <ComposerAttachmentList
        attachments={attachments}
        pendingFiles={pendingFiles}
        onRemove={onRemove}
      />,
    )

    expect(screen.getByText('报告.pdf')).toBeInTheDocument()
    expect(screen.getByText('图.png')).toBeInTheDocument()
    expect(screen.getAllByTestId('attachment-preview')).toHaveLength(2)

    // 移除按钮（已入列附件可删；上传中的在途文件 disabled）：点附件行回传其 id
    fireEvent.click(screen.getByRole('button', { name: '移除附件 报告.pdf' }))
    expect(onRemove).toHaveBeenCalledWith('a1')
  })

  it('两列表为空 → 不渲染任何预览行', () => {
    render(<ComposerAttachmentList attachments={[]} pendingFiles={[]} onRemove={() => {}} />)
    expect(screen.queryAllByTestId('attachment-preview')).toHaveLength(0)
  })
})
