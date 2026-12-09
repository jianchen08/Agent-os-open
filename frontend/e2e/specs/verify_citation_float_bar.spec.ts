/** @feature FP-0.2.评审引用交互 @ci frontend-e2e */
/**
 * 引用浮条评语输入框 复验（真实浏览器 / Chromium）
 *
 * 载体：frontend/verify-citation-float-bar/index.html（自建夹具，挂真实
 * useBubbleCitationBar + CitationFloatBar + chat-input-box 契约容器；零后端依赖）。
 *
 * 为什么必须真实浏览器：jsdom 不跑浏览器事件管线——「pointerdown 取消 → 兼容
 * 鼠标事件不再派发」与「文档级 selection 单例」两条规则在 jsdom 不存在。
 * 「jsdom 用例全绿、真机输入框坏死」的回归（afd309aac）只有这里拦得住。
 *
 * 覆盖场景：
 * - A1 拖选弹浮条 → 真实点击评语框 → 焦点落入、键盘可输入、浮条保持
 * - A2 输入后点「评审」→ onReview 收到评语原文，快照文本 = 弹出时的选中文本
 * - B  浮条活跃期点击主输入框 → 聚焦可输入、浮条保持（关闭守卫豁免）
 * - C  浮条按钮在 pointerdown preventDefault 下 click 照常触发（评审空评语 / 关闭）
 */
import { expect, test, type Page } from '@playwright/test'

const HARNESS = 'http://127.0.0.1:6390/verify-citation-float-bar/index.html'

interface ActionRecord {
  comment: string
  snapshotText: string
}

/** 真实鼠标拖选气泡正文 → 浮条弹出；返回弹出时的活选区文本 */
async function openBarByDrag(page: Page): Promise<string> {
  await page.goto(HARNESS)
  // Range 取第 2–10 字的精确矩形，拖选端点落在字上（不依赖字体度量）
  const rect = await page.getByTestId('bubble-text').evaluate((el) => {
    const range = document.createRange()
    range.setStart(el.firstChild as Text, 2)
    range.setEnd(el.firstChild as Text, 10)
    const r = range.getBoundingClientRect()
    range.detach()
    return { x: r.left, y: r.top, width: r.width, height: r.height }
  })
  const midY = rect.y + rect.height / 2
  await page.mouse.move(rect.x + 1, midY)
  await page.mouse.down()
  await page.mouse.move(rect.x + rect.width - 1, midY, { steps: 6 })
  await page.mouse.up()
  await expect(page.getByTestId('citation-float-bar')).toBeVisible()
  return page.evaluate(() => window.getSelection()?.toString() ?? '')
}

async function readActions(page: Page, key: 'quotes' | 'reviews'): Promise<ActionRecord[]> {
  return page.evaluate(
    (k) => (window as unknown as { __verify: Record<string, ActionRecord[]> }).__verify[k],
    key,
  )
}

test.describe('引用浮条评语输入框（真实 Chromium）', () => {
  test('A1+A2 真实点击评语框 → 聚焦可输入 → 评审消费弹出时的选区快照', async ({ page }) => {
    const liveSelection = await openBarByDrag(page)
    expect(liveSelection.length).toBeGreaterThan(0)

    const comment = page.getByTestId('floating-quote-comment')
    // 真实鼠标点击：pointerdown → mousedown → 原生聚焦 → mouseup
    await comment.click()
    await expect(comment).toBeFocused()
    await page.keyboard.type('ab')
    await expect(comment).toHaveValue('ab')
    // 浮条保持（关闭守卫豁免浮条内部）
    await expect(page.getByTestId('citation-float-bar')).toBeVisible()

    await page.getByTestId('floating-quote-review').click()
    expect(await readActions(page, 'reviews')).toEqual([
      { comment: 'ab', snapshotText: liveSelection },
    ])
    await expect(page.getByTestId('citation-float-bar')).toHaveCount(0)
  })

  test('B 浮条活跃期点击主输入框 → 聚焦可输入、浮条保持', async ({ page }) => {
    await openBarByDrag(page)
    const main = page.getByTestId('chat-input-box-textarea')
    await main.click()
    await expect(main).toBeFocused()
    await page.keyboard.type('ok')
    await expect(main).toHaveValue('ok')
    await expect(page.getByTestId('citation-float-bar')).toBeVisible()
  })

  test('C 浮条按钮 click 在 pointerdown preventDefault 下照常触发', async ({ page }) => {
    const liveSelection = await openBarByDrag(page)
    await page.getByTestId('floating-quote-review').click()
    expect(await readActions(page, 'reviews')).toEqual([
      { comment: '', snapshotText: liveSelection },
    ])

    await openBarByDrag(page)
    await page.getByRole('button', { name: '关闭' }).click()
    await expect(page.getByTestId('citation-float-bar')).toHaveCount(0)
  })
})
