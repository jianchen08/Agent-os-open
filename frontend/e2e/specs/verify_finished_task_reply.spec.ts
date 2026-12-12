/** @feature FP-T12 前端适配 @ci frontend-e2e */
/**
 * 收尾态任务不接收直发消息 复验（真实浏览器 / Chromium）
 *
 * 载体：frontend/verify-finished-task-reply/index.html（自建夹具，挂真实 ChatContainer +
 * ChatInput + GlobalInteractionOverlay + useInteractionHandler + NotificationCenter；
 * 零后端依赖，REST 由本 spec 的 Playwright route 兜底）。
 *
 * 为什么必须真实浏览器：jsdom 不实现原生 disabled 语义与真实布局——「输入框真的
 * 不可输入」「引导真的显示在输入框上方」「通知真的进了面板」只有真实浏览器能证
 * （装机 2026-12-09 a52b9218c846：闸读陈旧开签快照没拦住，用户在已完成任务的
 * 对话页发出了评审意见）。
 *
 * 覆盖场景（FP-TASK AC-21）：
 * - A 已完成任务的子标签：输入框禁用且键盘输入不落字、引导常显、直发零记录
 * - B 在跑的子标签（对照）：输入框可用可输入、无引导
 * - C 审批卡回复：目标任务已收尾 → 点选项不出站、卡保持 pending、通知入面板
 * - D 审批卡回复（对照）：目标在跑 → 照常出站、卡结算
 */
import { expect, test, type Page, type Route } from '@playwright/test'

const HARNESS = 'http://127.0.0.1:6390/verify-finished-task-reply/index.html'

/** 与夹具 harness.tsx 同一份权威 run 态（REST 兜底返回，供 runs 轮询对账） */
const RUNS = [
  { run_id: 'run-main', pipeline_id: 'p-main', status: 'running', started_at: '2026-12-09T10:36:19Z', title: '主会话' },
  {
    run_id: 'run-done',
    pipeline_id: 'p-done',
    status: 'completed',
    started_at: '2026-12-09T11:24:32Z',
    ended_at: '2026-12-09T11:30:05Z',
    title: 'P2 三个样板功能点文档',
  },
  { run_id: 'run-live', pipeline_id: 'p-live', status: 'running', started_at: '2026-12-09T11:40:00Z', title: '在跑的子任务' },
]

/** 服务端待决列表（/interaction/pending 恢复链的记录形态：message_data 拍平前） */
const PENDING_RECORDS = [
  { id: 'req-done', pipeline: 'p-done', title: 'P2 样板文档收尾确认' },
  { id: 'req-live', pipeline: 'p-live', title: '在跑任务的决策' },
].map((card) => ({
  id: card.id,
  session_id: 'sess-verify-finished',
  status: 'pending',
  created_at: '2026-12-09T11:24:40Z',
  message_data: {
    interaction_mode: 'choice',
    thread_id: 'th-verify',
    tab_id: 'tab-verify',
    title: card.title,
    description: '请选择',
    options: [
      { id: 'yes', label: '批准' },
      { id: 'no', label: '拒绝' },
    ],
    pipeline_id: card.pipeline,
    agent_id: 'agent-verify',
  },
}))

function json(route: Route, body: unknown, status = 200) {
  return route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
}

/**
 * REST 兜底：runs 与待决列表给真实形态，其余 404（组件按查询失败降级）。
 * 按路径前缀匹配、不用通配 glob——通配会连开发服务器上的源码模块
 * （`/src/services/api/` 下的 .ts）一起拦掉，页面空白。兜底先注册、具体路由
 * 后注册（Playwright 后注册的先命中）。
 */
async function stubBackend(page: Page): Promise<void> {
  const notStubbed = (route: Route) => json(route, { detail: 'harness: not stubbed' }, 404)
  await page.route((url) => url.pathname.startsWith('/api/'), notStubbed)
  await page.route((url) => url.pathname.startsWith('/ext/'), notStubbed)
  await page.route(
    (url) => url.pathname === '/api/v1/pipelines/runs',
    (route) => json(route, { items: RUNS }),
  )
  await page.route(
    (url) => url.pathname === '/ext/approval_service/interaction/pending',
    (route) => json(route, { items: PENDING_RECORDS, total: PENDING_RECORDS.length }),
  )
}

interface Verify {
  sentReplies: Array<{ threadId: string; requestId: string; response: unknown }>
  sentMessages: string[]
  notificationTitles: () => string[]
  pendingCards: () => string[]
}

// 夹具观测面：函数在浏览器内调用后再取值（函数不可序列化，不能把整个对象取出来）
function readSentReplies(page: Page): Promise<Array<{ requestId: string; response: unknown }>> {
  return page.evaluate(() =>
    (window as unknown as { __verify: Verify }).__verify.sentReplies.map((r) => ({
      requestId: r.requestId,
      response: r.response,
    })),
  )
}

function readSentMessages(page: Page): Promise<string[]> {
  return page.evaluate(() => (window as unknown as { __verify: Verify }).__verify.sentMessages)
}

function readPendingCards(page: Page): Promise<string[]> {
  return page.evaluate(() =>
    (window as unknown as { __verify: Verify }).__verify.pendingCards(),
  )
}

function readNotificationTitles(page: Page): Promise<string[]> {
  return page.evaluate(() =>
    (window as unknown as { __verify: Verify }).__verify.notificationTitles(),
  )
}

test.beforeEach(async ({ page }) => {
  await stubBackend(page)
  await page.goto(HARNESS)
  await expect(page.getByTestId('chat-input-textarea')).toBeAttached()
})

test.describe('收尾态任务不接收直发消息（真实 Chromium）', () => {
  test('A 已完成任务的子标签：输入框禁用、键盘输入不落字、引导常显、直发零记录', async ({ page }) => {
    const textarea = page.getByTestId('chat-input-textarea')
    await expect(textarea).toBeDisabled()

    const notice = page.getByTestId('finished-subtab-notice')
    await expect(notice).toBeVisible()
    await expect(notice).toContainText('任务已完成，不能在这里发送')
    await expect(notice).toContainText('会话主标签')
    await expect(notice).toContainText('continue')
    // 占位文案与引导同源（禁用引导在场即最高优先）
    await expect(textarea).toHaveAttribute('placeholder', expect.stringContaining('任务已完成'))

    // 真实键盘：禁用元素不可聚焦，按键不落字
    await page.keyboard.type('评审意见：第二节需要补取舍')
    await expect(textarea).toHaveValue('')

    expect(await readSentMessages(page)).toEqual([])
    expect(await readSentReplies(page)).toEqual([])
  })

  test('B 在跑的子标签（对照）：输入框可用可输入、无引导', async ({ page }) => {
    // 审批卡按产品设计停靠在输入区上方（展开卡允许覆盖输入区，ESC 可关）：
    // 先关掉两张卡，输入区才可点——与真实用户操作一致
    await expect(page.getByTestId('options-list')).toBeVisible()
    await page.keyboard.press('Escape')
    await page.keyboard.press('Escape')
    await expect(page.getByTestId('options-list')).toHaveCount(0)

    await page.getByRole('tab', { name: /在跑的子任务/ }).click()

    const textarea = page.getByTestId('chat-input-textarea')
    await expect(textarea).toBeEnabled()
    await expect(page.getByTestId('finished-subtab-notice')).toHaveCount(0)
    await textarea.click()
    await page.keyboard.type('继续')
    await expect(textarea).toHaveValue('继续')
  })

  test('C 审批卡回复：目标任务已收尾 → 点选项不出站、卡保持、通知入面板', async ({ page }) => {
    const approve = page.getByRole('button', { name: '批准' })
    await expect(approve).toBeVisible()
    await approve.click()

    // 出站边界零记录；卡仍是 pending（fail-closed：交互保持可见可重试）
    await page.waitForTimeout(600)
    expect(await readSentReplies(page)).toEqual([])
    expect(await readPendingCards(page)).toEqual(['req-done:pending', 'req-live:pending'])
    await expect(page.getByText('P2 样板文档收尾确认')).toBeVisible()
    await expect(page.getByTestId('options-list')).toBeVisible()

    // 引导通知真实落进通知中心面板
    await page.getByTestId('notification-center-trigger').click()
    const panel = page.getByTestId('notification-center-panel')
    await expect(panel).toBeVisible()
    await expect(panel).toContainText('审批回复未发送')
    await expect(panel).toContainText('任务已完成，不能在这里发送')
    await expect(panel).toContainText('会话主标签')
  })

  test('D 审批卡回复（对照）：目标在跑 → 照常出站、卡结算', async ({ page }) => {
    // 切到第二张卡（目标在跑）
    await page.getByTitle('下一个').click()
    await expect(page.getByText('在跑任务的决策')).toBeVisible()

    await page.getByRole('button', { name: '批准' }).click()

    await expect.poll(() => readPendingCards(page)).toContain('req-live:responded')
    expect(await readSentReplies(page)).toEqual([
      { requestId: 'req-live', response: { response_type: 'answered', selected_option: 'yes' } },
    ])
    expect(await readNotificationTitles(page)).not.toContain('审批回复未发送')
  })
})
