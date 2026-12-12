/**
 * 产物直点通道（FP-INTERACT AC-4/AC-7）：按产物 kind 打开对应位置或应用。
 *
 * 呈现降级链的前端执行面（AC-7：能弹应用则弹应用，否则内嵌/查看器，否则截图）：
 * - file/code → 统一文件打开链（复用 openFile：路径归一/声明式插件查看器
 *   路由/分页取流/同文件认签——同一文件经交互附件与经判断卡打开落同一页签，
 *   tabId 单源 fileOpener，不双轨）
 * - link/app → 新窗口打开（app 为自定义 scheme 时浏览器可能静默忽略——
 *   宿主无协议处理器时点击 toast 明示，见 openExternal）
 * - page → 路由跳转（pipeline: 前缀跳管道）
 * - screenshot → 不做打开动作（降级档，reason 展示由判断卡承担）
 *
 * 失败处理：每类失败以 toast 明示（非核心 best-effort 但必须用户有感知），
 * 不静默降级。
 */

import { toast } from '@/components/ui/sonner'
import { openFile } from '@/services/fileOpener'
import { navigateToPipeline } from '@/services/pipelineNavigator'
import type { JudgmentArtifact } from '@/stores/interactionStore'

/**
 * 外部目标打开（link/app 共用）：window.open 对自定义 scheme（app:/自定义
 * 协议）在无宿主协议处理器时静默忽略——弹窗被拦截或目标未知的场景 toast
 * 明示「若未打开」，不静默吞点击。
 */
function openExternal(target: string): void {
  const win = window.open(target, '_blank', 'noopener')
  if (!win) {
    toast.error(`无法打开 ${target}（弹窗被拦截或目标协议不可用）`)
  }
}

/** 按产物 kind 打开（AC-4 直点直达；失败明示不静默） */
export async function openArtifact(art: JudgmentArtifact): Promise<void> {
  switch (art.kind) {
    case 'file':
    case 'code': {
      // 复用统一文件打开链（散点收口：路径归一/声明式查看器路由/分页/同文件
      // 认签全在 openFile 单源）。openFile 契约：失败不自带通知、返回
      // {success:false, message} 供调用方上报——success=false 形态走 200 应答
      // 旁路 apiClient 拦截器，此处必须消费返回值弹错，否则完全静默
      const result = await openFile(art.target)
      if (!result.success) {
        toast.error(result.message || `产物文件打开失败：${art.target}`)
      }
      return
    }
    case 'link':
      openExternal(art.target)
      return
    case 'page': {
      // pipeline:<id> 跳任务页；其余目标交宿主路由（未知形态明示）
      if (art.target.startsWith('pipeline:')) {
        await navigateToPipeline(art.target.slice('pipeline:'.length), {
          agentName: art.label ?? '任务',
        })
        return
      }
      toast.error(`未知页面产物目标：${art.target}`)
      return
    }
    case 'app': {
      // 运行实例直启：Web/Electron 宿主以新窗口承载（能弹则弹）；自定义
      // scheme 无宿主处理器时 openExternal 内 toast 明示（AC-7 降级链
      // 末端不静默）
      openExternal(art.target)
      return
    }
    case 'screenshot':
      // 降级档：不做打开动作（reason 展示由判断卡承担）
      return
    default: {
      // 后端/前端归一均只校验非空字符串（kind 枚举约束在 schema 引导层），
      // LLM 现实会送达未知 kind——照常渲染但点击必须明示，不静默吞
      toast.error(`不支持的产物类型：${art.kind}`)
      return
    }
  }
}
