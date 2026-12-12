/**
 * LlmSettingsPage 兄弟测试共用替身：API 服务 + 基础 UI 原语 + toast 桩。
 *
 * 这些块曾在 LlmSettingsPage.{test,gaps,pending}.test.tsx 逐字复制（jscpd
 * 克隆门禁重复源），统一为异步工厂引用；每个测试文件内 mock 工厂与用例体
 * 共享同一份 `llmSettingsApiMock` 实例。
 */
import { createContext, useContext } from 'react'
import { vi } from 'vitest'

/** 外部 API 服务替身（用例体直接驱动返回值/断言调用次数） */
export const llmSettingsApiMock = {
  getLLMConfig: vi.fn(),
  getLLMPresets: vi.fn(),
  getProviderTypes: vi.fn(),
  getRemoteModels: vi.fn(),
  addModel: vi.fn(),
  updateModel: vi.fn(),
  deleteModel: vi.fn(),
  addProvider: vi.fn(),
  deleteProvider: vi.fn(),
  updateProviderConfig: vi.fn(),
  saveDefaults: vi.fn(),
}

/** '@/services/api/config' 模块替身 */
export function configApiMock() {
  return {
    getLLMConfig: (...a: unknown[]) => llmSettingsApiMock.getLLMConfig(...a),
    getLLMPresets: (...a: unknown[]) => llmSettingsApiMock.getLLMPresets(...a),
    getProviderTypes: (...a: unknown[]) => llmSettingsApiMock.getProviderTypes(...a),
    getRemoteModels: (...a: unknown[]) => llmSettingsApiMock.getRemoteModels(...a),
    addModel: (...a: unknown[]) => llmSettingsApiMock.addModel(...a),
    updateModel: (...a: unknown[]) => llmSettingsApiMock.updateModel(...a),
    deleteModel: (...a: unknown[]) => llmSettingsApiMock.deleteModel(...a),
    addProvider: (...a: unknown[]) => llmSettingsApiMock.addProvider(...a),
    deleteProvider: (...a: unknown[]) => llmSettingsApiMock.deleteProvider(...a),
    updateProviderConfig: (...a: unknown[]) => llmSettingsApiMock.updateProviderConfig(...a),
    saveDefaults: (...a: unknown[]) => llmSettingsApiMock.saveDefaults(...a),
  }
}

export function buttonMock() {
  return {
    Button: ({ children, onClick, disabled, ...props }: any) => (
      <button onClick={onClick} disabled={disabled} {...props}>
        {children}
      </button>
    ),
  }
}

export function inputMock() {
  return {
    Input: ({ value, onChange, type, ...props }: any) => (
      <input value={value ?? ''} onChange={onChange} type={type} {...props} />
    ),
  }
}

export function sonnerMock() {
  return {
    toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() },
  }
}

/** 最小 Select 上下文：SelectItem 点击回传 onValueChange，驱动真实选择逻辑 */
export function selectMock() {
  const SelectCtx = createContext<{ onValueChange?: (v: string) => void }>({})
  return {
    Select: ({ children, onValueChange }: any) => (
      <SelectCtx.Provider value={{ onValueChange }}>{children}</SelectCtx.Provider>
    ),
    SelectTrigger: ({ children }: any) => <div>{children}</div>,
    SelectValue: ({ placeholder }: any) => <span>{placeholder}</span>,
    SelectContent: ({ children }: any) => <div>{children}</div>,
    SelectGroup: ({ children }: any) => <div>{children}</div>,
    SelectLabel: ({ children }: any) => <div>{children}</div>,
    SelectItem: ({ value, children }: any) => {
      const { onValueChange } = useContext(SelectCtx)
      return (
        <button type="button" onClick={() => onValueChange?.(value)}>
          {children}
        </button>
      )
    },
  }
}

/**
 * 按夹具预置全部 API 返回值（gaps/pending 两文件 renderLoaded 的共同序列）。
 *
 * 返回形状对齐组件消费契约：provider/model 变更端点直接返回映射本身
 * （仅 addModel 包 {models, added_ids} 信封）；双层包裹会把 config 写坏。
 */
export function primeLlmSettingsApiMock(input: {
  config: { models: unknown; providers: unknown; defaults: unknown }
  presets: unknown
  providerTypes: unknown
  remoteModels: unknown
}) {
  const m = llmSettingsApiMock
  const { config } = input
  m.getLLMConfig.mockResolvedValue(config)
  m.getLLMPresets.mockResolvedValue(input.presets)
  m.getProviderTypes.mockResolvedValue(input.providerTypes)
  m.getRemoteModels.mockResolvedValue(input.remoteModels)
  m.updateProviderConfig.mockResolvedValue(config.providers)
  m.deleteProvider.mockResolvedValue(config.providers)
  m.addProvider.mockResolvedValue(config.providers)
  m.saveDefaults.mockResolvedValue(config.defaults)
  m.deleteModel.mockResolvedValue(config.models)
  m.updateModel.mockResolvedValue(config.models)
  m.addModel.mockResolvedValue({ models: config.models, added_ids: ['x'] })
}
