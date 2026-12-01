/** @feature FP-0.2.四 前端Schema（任务现场图片产物） @vision V6 可即用 @ci frontend-e2e */
/**
 * 图片产物点开看内容 复验（真实浏览器 / Chromium，任务 0adb2ee37f97）
 *
 * 载体：frontend/verify-scene-image/index.html（自建夹具，挂真实 TaskSceneArtifacts，
 * 数据经生产 extractSceneActivities 产出；全局打开回调接线照抄生产 main.tsx）。
 *
 * 覆盖场景（对应验收 AC2/AC3）：
 * - A1 PNG 行点文件名 → 鉴权取流 → 灯箱大图（真实 JPEG 渲染 naturalWidth>0）→ 点遮罩关闭
 * - A2 JPG 行同样可点开（第二组输入：路由判定不拟合单扩展名）
 * - B  非图片行文件名保持纯展示：点击无取流、无灯箱
 * - C  取流失败 → 自动回落图片查看器回调（带任务坐标）+ 展开区失败文案可见 + 通知可见（不静默）
 * - D  非图片响应（JSON 信封）按失败处理，不渲染破图
 * - E  删除行不绑点击不取流
 *
 * 网络桩：file-content 端点按用例供给（真 JPEG / 404 / JSON 信封）。
 */
import { expect, test, type Page } from '@playwright/test'
import * as path from 'path'
import { fileURLToPath } from 'node:url'

const SPEC_DIR = path.dirname(fileURLToPath(import.meta.url))
const HARNESS = 'http://127.0.0.1:6390/verify-scene-image/index.html'
const JPEG_FILE = path.join(SPEC_DIR, '..', '..', 'public', 'dsh-art.jpg')
const SHOT_DIR = path.join(SPEC_DIR, '..', '..', '..', 'docs', 'working')
const TASK_COORD = 'task-scene-image-verify'

interface OpenCall {
  filePath: string
  containerTaskId?: string
}

async function readCalls(page: Page): Promise<OpenCall[]> {
  return page.evaluate(
    () => (window as unknown as { __verify: { openCalls: OpenCall[] } }).__verify.openCalls,
  )
}

async function readNotifications(page: Page): Promise<unknown[]> {
  return page.evaluate(
    () =>
      (
        window as unknown as {
          __verify: { notifications: () => unknown[] }
        }
      ).__verify.notifications(),
  )
}

test.describe('图片产物点开看内容（真实 Chromium）', () => {
  test('A1 PNG 行点文件名 → 灯箱大图（真实 JPEG），点遮罩关闭', async ({ page }) => {
    const pageErrors: string[] = []
    page.on('pageerror', (e) => pageErrors.push(String(e)))
    let fetchCount = 0
    await page.route('**/workspaces/*/file-content*', (route) => {
      fetchCount += 1
      const url = route.request().url()
      if (url.includes(encodeURIComponent('out/plot.png')) || url.includes('out/plot.png')) {
        return route.fulfill({ path: JPEG_FILE, contentType: 'image/jpeg' })
      }
      return route.fulfill({ status: 404, body: 'not found' })
    })

    await page.goto(HARNESS)
    await page.waitForSelector('[data-testid="scene-change-row"]')

    // 取证：初始产物区（图片文件名带点线暗示可点）
    await page.screenshot({
      path: path.join(SHOT_DIR, '0adb2ee37f97_A1_产物区初始.png'),
      fullPage: true,
    })

    const name = page.getByTestId('scene-change-name').first()
    expect(await name.evaluate((el) => el.tagName)).toBe('BUTTON')

    await name.click()
    const lightbox = page.getByTestId('image-lightbox')
    await expect(lightbox).toBeVisible({ timeout: 15_000 })
    expect(fetchCount).toBeGreaterThanOrEqual(1)

    // 灯箱里是真实解码成功的 JPEG（naturalWidth > 0）
    const naturalWidth = await lightbox
      .locator('img')
      .evaluate((img) => (img as HTMLImageElement).naturalWidth)
    expect(naturalWidth).toBeGreaterThan(0)

    // 取证：灯箱大图
    await page.screenshot({
      path: path.join(SHOT_DIR, '0adb2ee37f97_A2_灯箱大图.png'),
      fullPage: true,
    })

    // 点遮罩关闭
    await lightbox.click()
    await expect(lightbox).toBeHidden()
    expect(pageErrors).toEqual([])
  })

  test('A2 JPG 行同样点开灯箱（第二组输入：不拟合单扩展名）', async ({ page }) => {
    await page.route('**/workspaces/*/file-content*', (route) => {
      const url = route.request().url()
      if (url.includes('photo.jpg')) {
        return route.fulfill({ path: JPEG_FILE, contentType: 'image/jpeg' })
      }
      return route.fulfill({ status: 404, body: 'not found' })
    })
    await page.goto(HARNESS)
    await page.waitForSelector('[data-testid="scene-change-row"]')

    await page.getByTestId('scene-change-name').nth(1).click()
    await expect(page.getByTestId('image-lightbox')).toBeVisible({ timeout: 15_000 })
  })

  test('B 非图片行文件名保持纯展示：点击无取流无灯箱', async ({ page }) => {
    let fetchCount = 0
    await page.route('**/workspaces/*/file-content*', (route) => {
      fetchCount += 1
      return route.fulfill({ status: 404, body: 'not found' })
    })
    await page.goto(HARNESS)
    await page.waitForSelector('[data-testid="scene-change-row"]')

    // note.md 是第三行（png/jpg/md 顺序）
    const mdName = page.getByTestId('scene-change-name').nth(2)
    expect(await mdName.evaluate((el) => el.tagName)).toBe('SPAN')
    await mdName.click()
    await page.waitForTimeout(800)
    expect(fetchCount).toBe(0)
    await expect(page.getByTestId('image-lightbox')).toHaveCount(0)
  })

  test('C 取流失败 → 回落图片查看器回调 + 失败文案可见 + 通知可见（不静默）', async ({
    page,
  }) => {
    const pageErrors: string[] = []
    page.on('pageerror', (e) => pageErrors.push(String(e)))
    // 全部 404：点看取流与回落后的 openFile 都失败
    await page.route('**/workspaces/*/file-content*', (route) =>
      route.fulfill({ status: 404, body: 'not found' }),
    )
    await page.goto(HARNESS)
    await page.waitForSelector('[data-testid="scene-change-row"]')

    await page.getByTestId('scene-change-name').first().click()

    // 自动回落：全局回调收到路径 + 任务坐标
    await expect
      .poll(async () => (await readCalls(page)).length, { timeout: 15_000 })
      .toBeGreaterThanOrEqual(1)
    const calls = await readCalls(page)
    expect(calls[0].filePath).toBe('out/plot.png')
    expect(calls[0].containerTaskId).toBe(TASK_COORD)

    // 展开行 → 失败文案 + 「用图片查看器打开」按钮可见
    await page.getByTestId('scene-change-toggle').first().click()
    const failed = page.getByTestId('scene-image-failed')
    await expect(failed).toBeVisible({ timeout: 15_000 })
    await expect(failed).toContainText('图片加载失败')

    // 取证：失败可见反馈
    await page.screenshot({
      path: path.join(SHOT_DIR, '0adb2ee37f97_C_失败可见反馈.png'),
      fullPage: true,
    })

    // 回落按钮走全局回调（第二次）
    await page.getByTestId('scene-image-open-viewer').click()
    await expect
      .poll(async () => (await readCalls(page)).length, { timeout: 15_000 })
      .toBeGreaterThanOrEqual(2)

    // 用户可见反馈：通知中心收到失败通知
    await expect
      .poll(async () => (await readNotifications(page)).length, { timeout: 15_000 })
      .toBeGreaterThanOrEqual(1)
    expect(pageErrors).toEqual([])
  })

  test('D 非图片响应（JSON 信封）按失败处理：回落查看器，不渲染破图', async ({ page }) => {
    await page.route('**/workspaces/*/file-content*', (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ success: false, message: '文件不存在' }),
      }),
    )
    await page.goto(HARNESS)
    await page.waitForSelector('[data-testid="scene-change-row"]')

    await page.getByTestId('scene-change-name').first().click()
    await expect
      .poll(async () => (await readCalls(page)).length, { timeout: 15_000 })
      .toBeGreaterThanOrEqual(1)
    await expect(page.getByTestId('image-lightbox')).toHaveCount(0)
  })

  test('E 删除行不绑点击不取流（删除只有路径，无内容可看）', async ({ page }) => {
    let fetchCount = 0
    await page.route('**/workspaces/*/file-content*', (route) => {
      fetchCount += 1
      return route.fulfill({ status: 404, body: 'not found' })
    })
    await page.goto(HARNESS)
    await page.waitForSelector('[data-testid="scene-change-row"]')

    // 删除行： gone.png（第四行）
    const delRow = page.getByTestId('scene-change-row').nth(3)
    const delName = delRow.getByTestId('scene-change-name')
    expect(await delName.evaluate((el) => el.tagName)).toBe('SPAN')
    expect(delRow.getByTestId('scene-change-open')).toHaveCount(0)
    await delName.click()
    await page.waitForTimeout(800)
    expect(fetchCount).toBe(0)
  })
})

