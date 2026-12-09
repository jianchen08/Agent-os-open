/** 收尾态（已完成/已失败）子标签的输入禁用引导：常显在输入框上方，言明为何
 *  不能在这里发、该走哪条路。role=status（状态说明，非错误告警）。 */
import { Info } from 'lucide-react'

export function FinishedSubTabNotice({ message }: { message: string }) {
  return (
    <p
      role="status"
      data-testid="finished-subtab-notice"
      className="text-muted-foreground mb-2 flex items-start gap-2 px-1 text-sm"
    >
      <Info className="text-primary h-icon-md w-icon-md flex-shrink-0" aria-hidden="true" />
      <span>{message}</span>
    </p>
  )
}
