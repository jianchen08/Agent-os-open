/** @feature FP-0.2.四 前端Schema（任务现场） @vision V6 可即用 @ci frontend-e2e */
/**
 * 独立功能验证（真实浏览器 / Chromium）：commit 3df4d1543d 两个修复
 *
 * 载体：frontend/verify-3df4d1543d/index.html（自建夹具，走生产链路产块，
 * 与既有 preview-harness.html 的手搓 ActivityData 不同——后者证不了
 * 「统一入口收到任务坐标」）。
 *
 * 覆盖场景：
 * - A1 卡片点击文件入口 → 统一入口收到 containerTaskId（非 _local）+ png→image_preview
 * - A2 打开失败 → success=false + message 非空 + 通知中心出现可见通知 + 面板不展开
 * - A2 打开成功 → 折叠的工作区面板被展开（页签可见）
 * - B1 截断的 file_write → 产物区仍有修改记录行（path 从 args 兜底）+ 展开如实标「无法展示 diff」
 * - B2 历史不完整 → 汇总条提示 + 空态不谎称「没有写入」
 *
 * 防假绿：面板折叠态在每个 A2 用例开头**显式置为折叠**（生产默认是展开，
 * 不置则「成功后展开」断言恒真）；失败用例断言其保持折叠。
 */
import { expect, test } from '@playwright/test'

const HARNESS = '/verify-3df4d1543d/index.html'
const TASK_COORD = 'task-verify-browser'
const PNG_PATH = 'assets/screenshot.png'

interface OpenCall {
  filePath: string
  containerTaskId?: string
}
interface OpenResult {
  filePath: string
  containerTaskId?: string
  success: boolean
  message: string | null
}
interface UiState {
  workspaceCollapsed: boolean
}

async function readCalls(page: import('@playwright/test').Page): Promise<OpenCall[]> {
  return page.evaluate(
    () => (window as unknown as { __verify: { openCalls: OpenCall[] } }).__verify.openCalls,
  )
}

async function readResults(page: import('@playwright/test').Page): Promise<OpenResult[]> {
  return page.evaluate(
    () =>
      (window as unknown as { __verify: { openResults: OpenResult[] } }).__verify.openResults,
  )
}

async function readUiState(page: import('@playwright/test').Page): Promise<UiState> {
  return page.evaluate(
    () =>
      (
        window as unknown as {
          __verify: { uiState: () => { workspaceCollapsed: boolean } }
        }
      ).__verify.uiState(),
  )
}

async function collapsePanel(page: import('@playwright/test').Page): Promise<void> {
  await page.evaluate(() => {
    ;(
      window as unknown as {
        __verify: { setCollapsed: (collapsed: boolean) => void }
      }
    ).__verify.setCollapsed(true)
  })
}

test.describe('3df4d1543d 独立复验（真实 Chromium）', () => {
  test('A1 卡片点击文件入口 → 统一入口收到任务坐标（非 _local）且判定 image_preview', async ({
    page,
  }) => {
    const pageErrors: string[] = []
    page.on('pageerror', (e) => pageErrors.push(String(e)))

    await page.goto(HARNESS)
    await page.waitForSelector('[data-testid="section-a1"]')

    // 打开目标判定（生产 describeOpenTarget）
    const target = await page.textContent('[data-testid="open-target"]')
    expect(target).toContain('image_preview')
    expect(target).toContain('image_viewer')

    // 用户动作：点卡片里的文件打开入口（图片块降级出的文件行）
    await page.click(`[title="点击打开文件: ${PNG_PATH}"]`)

    await expect
      .poll(async () => (await readCalls(page)).length, { timeout: 15_000 })
      .toBeGreaterThan(0)

    const calls = await readCalls(page)
    expect(calls[0].filePath).toBe(PNG_PATH)
    expect(calls[0].containerTaskId).toBe(TASK_COORD)
    expect(calls[0].containerTaskId).not.toBe('_local')
    expect(pageErrors).toEqual([])
  })

  test('A2 打开失败 → success=false + message 非空 + 通知可见 + 面板不展开', async ({
    page,
  }) => {
    const pageErrors: string[] = []
    page.on('pageerror', (e) => pageErrors.push(String(e)))

    // 后端取流一律失败（任务工作空间与项目根均无此文件）
    await page.route('**/ext/workspace_service/workspaces/*/file-content*', (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ success: false, message: '文件不存在: missing.png' }),
      }),
    )

    await page.goto(HARNESS)
    await page.waitForSelector('[data-testid="open-missing"]')

    // 面板折叠起步（成功才会被展开；失败应保持折叠）
    await collapsePanel(page)
    expect((await readUiState(page)).workspaceCollapsed).toBe(true)

    await page.click('[data-testid="open-missing"]')
    await expect
      .poll(async () => (await readResults(page)).length, { timeout: 20_000 })
      .toBeGreaterThan(0)

    const results = await readResults(page)
    const last = results[results.length - 1]
    expect(last.success).toBe(false)
    expect(last.message).toBeTruthy()
    expect(last.message).toContain('missing.png')

    // 用户可见通知（生产 reportError → 通知中心条目 → 真实组件渲染）
    const notifications = await page.evaluate(
      () =>
        (
          window as unknown as {
            __verify: { notifications: () => Array<{ message: string; category?: string }> }
          }
        ).__verify.notifications(),
    )
    expect(notifications.length).toBeGreaterThan(0)
    expect(notifications.some((n) => n.message.includes('missing.png'))).toBe(true)

    // 通知中心的**界面可见性**（真实 NotificationCenter 组件渲染文本）
    await page.evaluate(() => {
      ;(
        window as unknown as {
          __verify: { openPanel: () => void }
        }
      ).__verify.openPanel()
    })
    await expect(page.getByText(/missing\.png/).first()).toBeVisible()

    // 失败路径不展开面板
    expect((await readUiState(page)).workspaceCollapsed).toBe(true)
    expect(pageErrors).toEqual([])
  })

  test('A2 打开成功 → 折叠的工作区面板被展开（页签可见）', async ({ page }) => {
    await page.route('**/ext/workspace_service/workspaces/*/file-content*', (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ success: true, content: 'PNG-BYTES', size: 9 }),
      }),
    )

    await page.goto(HARNESS)
    await page.waitForSelector('[data-testid="open-missing"]')

    // 防假绿：先折叠，断言成功后变展开（默认展开会让断言恒真）
    await collapsePanel(page)
    expect((await readUiState(page)).workspaceCollapsed).toBe(true)

    await page.click('[data-testid="open-missing"]')
    await expect
      .poll(async () => (await readResults(page)).length, { timeout: 20_000 })
      .toBeGreaterThan(0)

    const results = await readResults(page)
    expect(results[results.length - 1].success).toBe(true)

    await expect
      .poll(async () => (await readUiState(page)).workspaceCollapsed, { timeout: 10_000 })
      .toBe(false)
  })

  test('B1 截断的 file_write → 产物区仍显示修改记录行且不造假 diff', async ({ page }) => {
    const pageErrors: string[] = []
    page.on('pageerror', (e) => pageErrors.push(String(e)))

    await page.goto(HARNESS)
    await page.waitForSelector('[data-testid="section-b1"]')

    const row = page.locator('[data-testid="section-b1"] [data-testid="scene-change-row"]')
    await expect(row).toHaveCount(1)
    await expect(row.locator('[data-testid="scene-change-name"]')).toHaveText('demo.txt')
    await expect(row.locator('[data-testid="scene-change-dir"]')).toHaveText('workspace')
    await expect(row.locator('[data-testid="scene-change-status"]')).toHaveText('修改')

    // 展开 → 如实说明无法展示 diff（不渲染假 diff 块）
    await row.locator('[data-testid="scene-change-toggle"]').click()
    const detail = row.locator('[data-testid="scene-change-detail"]')
    await expect(detail).toContainText('无法展示 diff')
    await expect(detail.locator('[data-testid="scene-change-diff"]')).toHaveCount(0)
    expect(pageErrors).toEqual([])
  })

  test('B2 历史不完整 → 提示历史未完整，空态不谎称「没有写入」', async ({ page }) => {
    await page.goto(HARNESS)
    await page.waitForSelector('[data-testid="section-b2"]')

    const section = page.locator('[data-testid="section-b2"]')
    await expect(section.locator('[data-testid="scene-history-incomplete"]')).toBeVisible()
    await expect(section).toContainText('更早的历史消息未加载')
    await expect(section).not.toContainText('这个任务还没有写入或删除任何文件')
  })
})
