/**
 * 元素当前是否有渲染盒（离屏保活的渲染开关）。
 *
 * 可见 = 元素与视口相交。工作区非激活 tab 以 display:none 保活（无盒），
 * 由此驱动"卸载/冻结重内容"类优化。fail-open：无 IntersectionObserver
 * 的环境（jsdom/老内核）按「有盒」处理——优化不得因环境缺失丢内容。
 * 只采信元素相交：document 隐藏（窗口最小化/切走）期间的回调不代表面板
 * 显隐，不采信（该窗口下预览内选区等状态不因切窗丢失）。
 */
import { useCallback, useRef, useState, type RefCallback, type RefObject } from 'react'

export interface ElementRenderedResult<T extends HTMLElement> {
  /** 绑定到被测元素 */
  ref: RefCallback<T>
  /** 当前挂上的元素（未挂/已卸载为 null） */
  node: RefObject<T | null>
  /** 元素是否有渲染盒（首次回调前按 true） */
  rendered: boolean
}

export function useElementRendered<T extends HTMLElement>(): ElementRenderedResult<T> {
  const [rendered, setRendered] = useState(true)
  const node = useRef<T | null>(null)
  const ref = useCallback<RefCallback<T>>((element) => {
    node.current = element
    if (!element || typeof IntersectionObserver === 'undefined') return undefined
    const observer = new IntersectionObserver((entries) => {
      if (document.visibilityState === 'hidden' || entries.length === 0) return
      setRendered(entries.some((entry) => entry.isIntersecting))
    })
    observer.observe(element)
    return () => observer.disconnect()
  }, [])
  return { ref, node, rendered }
}
