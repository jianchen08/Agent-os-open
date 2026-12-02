/**
 * Electron 主窗口环境判定（仅 Electron 主窗口返回 true；Web 与子浮窗返回 false）。
 */
export function isDesktopMainWindow(): boolean {
  return (
    typeof window !== 'undefined' &&
    !!window.electronAPI &&
    window.electronAPI.isChildWindow !== true &&
    !!window.electronAPI.windowControls
  )
}
