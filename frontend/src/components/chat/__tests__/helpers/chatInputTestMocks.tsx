/**
 * ChatInput 发送/布局类测试共用替身。
 *
 * 模型注册表与管道 states 保持挂起（本族用例只走 staticModel 展示路径，
 * 避免测试结束后异步 resolve 触发 act 告警）；能力/语音/子组件桩按发送链
 * 最小面固定。兄弟测试文件曾逐字复制这些块，统一在此供给。
 */
import { vi } from 'vitest'

/** 模型注册表（永久挂起） */
export const getModelsMock = vi.fn(() => new Promise(() => {}))

/** 管道 states（永久挂起） */
export const fetchPipelineStatesMock = vi.fn(() => new Promise(() => {}))

export function configApiMock() {
  return {
    getModels: (...args: unknown[]) => getModelsMock(...args),
  }
}

export function pipelinesApiMock(
  original: Record<string, unknown>,
  extra: Record<string, unknown> = {},
) {
  return {
    ...original,
    fetchPipelineStates: (...args: unknown[]) => fetchPipelineStatesMock(...args),
    ...extra,
  }
}

export function modelCapabilitiesMock(
  overrides: { canPasteImage?: boolean; showAttachmentButton?: boolean } = {},
) {
  return {
    useModelCapabilities: () => ({
      inputCapabilities: {
        canDragDrop: true,
        canPasteImage: overrides.canPasteImage ?? true,
        showAttachmentButton: overrides.showAttachmentButton ?? true,
      },
      capabilities: { supportsAudio: false },
    }),
  }
}

export function voiceInputMock() {
  return {
    useVoiceInput: () => ({
      isSupported: false,
      isRecording: false,
      state: 'idle',
      error: null,
      recordingDuration: 0,
      startRecording: vi.fn(),
      stopRecording: vi.fn(),
    }),
  }
}

export function voiceInputButtonMock() {
  return {
    VoiceInputButton: () => <div data-testid="mock-voice-button" />,
  }
}

export function chatInputActionsMock() {
  return {
    ChatInputActions: () => <div data-testid="mock-chat-input-actions" />,
  }
}
