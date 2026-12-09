/** 发送终局消费（落定语义，2026-11-04；2026-12-04 重放水位线修订）：
 *  store 落 landSendByCmid / endSendByCmid / 5s 超时三类 outcome，本 hook 按 id
 *  增量消费——
 *  - landed：本管道在途全部落定（按计数）且当前文本 == 受理快照（比对守卫）→
 *    清空输入面（onLanded）；
 *  - timeout：判死出口 → 操作点报错（2026-11-18 修订：超时不自动停 run，reason
 *    优先透出——默认文案=未确认送达可重试，acked 文案不诱导重发）；
 *  - failed：判死出口的操作点报错（文本未离开输入框，天然可重试）。
 *  重放水位线（现象4，用户实测：切会话重建后新入列引用卡片被误清）：挂载/切键
 *  时基线 = 现存最大 outcome id，只消费其后新增终局，历史终局不重放。组件不
 *  存活期间到达的落定由 store 落定即清草稿承载收敛（重挂载时文本从已清草稿
 *  初始化）——旧版全量重放会把历史 landed outcome 误套到当前输入面（纯引用
 *  场景空文本守卫恒通过 → 误清切会话后新入列的卡片）。与 FullscreenComposer
 *  的终局观察基线同一口径。 */

import { useEffect, useRef } from 'react'
import { useChatInputStore } from '@/stores/chatInputStore'

/** 终局消费的组件侧接缝 */
export interface SendOutcomeConsumerOptions {
  /** 草稿键（同一输入器的稳定锚；无草稿键的发送按受理快照文本归属） */
  draftKey?: string
  /** 当前正文（与受理快照比对：文本已被改写则不清空） */
  textRef: { current: string }
  /** 本管道在途全部落定且文本未变 → 清空输入面 */
  onLanded: () => void
  /** 判死出口（超时/失败）的操作点报错 */
  onError: (message: string) => void
}

/** 订阅发送终局并按 id 增量消费（水位线基线见文件头，历史终局不重放） */
export function useSendOutcomeConsumer({
  draftKey,
  textRef,
  onLanded,
  onError,
}: SendOutcomeConsumerOptions): void {
  const lastOutcomeIdRef = useRef(0)
  useEffect(() => {
    // 重放水位线（现象4）：基线 = 挂载/切键时现存最大 outcome id
    const existing = useChatInputStore.getState().sendOutcomes
    lastOutcomeIdRef.current = existing.length > 0 ? existing[existing.length - 1].id : 0
    const consumeSendOutcomes = () => {
      const { sendOutcomes, sendInFlightByPipeline } = useChatInputStore.getState()
      for (const outcome of sendOutcomes) {
        if (outcome.id <= lastOutcomeIdRef.current) continue
        lastOutcomeIdRef.current = outcome.id
        // 归属判定：有草稿键按草稿键（同一输入器的稳定锚）；无草稿键的发送按
        // 快照文本匹配（语音/外部插入等不带草稿键的路径）
        const mine = outcome.draftKey
          ? outcome.draftKey === draftKey
          : outcome.content === textRef.current
        if (!mine) continue
        if (outcome.kind === 'landed') {
          const remaining = sendInFlightByPipeline[outcome.pipelineId]?.length ?? 0
          if (remaining === 0 && textRef.current === outcome.content) {
            onLanded()
          }
        } else if (outcome.kind === 'timeout') {
          // 默认文案 = 未确认送达可重试；ack 已受理的超时（宽限耗尽）随 reason
          // 透出——文案不诱导重发（消息在服务端排队/执行中）
          onError(outcome.reason ?? '发送超时，未收到送达确认——请重试')
        } else {
          onError(outcome.reason ? `消息发送失败：${outcome.reason}` : '消息发送失败，请重新发送')
        }
      }
    }
    consumeSendOutcomes()
    return useChatInputStore.subscribe(consumeSendOutcomes)
  }, [draftKey, textRef, onLanded, onError])
}
