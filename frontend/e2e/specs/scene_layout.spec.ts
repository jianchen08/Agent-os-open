/** @feature FP-0.2.四 前端Schema（任务现场） @vision V6 可即用 @ci frontend-e2e */
/**
 * 任务现场布局重叠几何门禁（真实 Chromium；jsdom 无布局引擎，几何层测不了）
 *
 * 判定逻辑 = devtools/preview/sceneLayoutChecker.ts（纯函数，规则面由 vitest
 * 单测 sceneLayoutChecker.test.ts 锁定）；本 spec 负责「真实浏览器里取
 * getBoundingClientRect + 调判定」，载体页 = /preview-harness.html
 * （真实组件 + 生产纯函数 + fixture 数据 + 高度受限容器，复现 workspace
 * 页签 `min-h-0 flex-1 overflow-hidden` 的真实高度约束）。
 *
 * 载体双挂载（高度维度）：
 * - 主挂载 scene-tab-mount 480×560（页签同构几何，全量断言含内容可见性）；
 * - 紧凑挂载 scene-tab-mount-compact 480×400（回归守卫：预算竞争另一档高度，
 *   只断言无重叠/不越界/入口可点——R2 审查残留 B 实证的高度维度盲区）。
 * 两个挂载的全部断言 root 限定（R2 问题 5：锚点不限定 root 会隐式依赖 DOM 顺序）。
 *
 * 防永远绿（四道）：
 * 1. 条目数量下限断言——选择器失配/夹具空渲染时直接红；
 * 2. 注入重叠交叉验证——故意造一个绝对定位重叠条目，判定必须报出来；
 * 3. 可达性断言——产物区不越面板底、历史展开入口可点（R1 残留）；
 * 4. 内容可见性断言——展开态历史时间线可视高度 ≥120px 且可见历史行 ≥3
 *    （R2 残留 A 实证：时间线视口 2px / 27 行仅 1 可见时，重叠+可达性断言仍全绿）。
 *
 * 车道：frontend-e2e（ci.yml frontend-e2e job / run_gates frontend-e2e-smoke），
 * 与 ci-smoke + design_tokens 同一 preview 服务，零后端依赖。
 */
import { expect, test, type Page } from '@playwright/test'

/** 判定结果（浏览器侧序列化回传） */
interface GateResult {
  count: number
  violations: Array<{ above: string; below: string; overlapPx: number; detail: string }>
}

/** 可达性 + 内容可见性结果（浏览器侧序列化回传） */
interface ReachResult {
  /** 产物区底边越过面板底边的像素量（>0 = 越界被裁切） */
  artifactsPastPanel: number
  /** 历史展开入口在中心点可命中（elementFromPoint 命中自身或后代） */
  toggleClickable: boolean
  /** 历史展开入口完整位于面板可视区内 */
  toggleInsidePanel: boolean
  /** 展开态历史时间线可视高度（折叠态未挂载 = 0） */
  timelineViewportPx: number
  /** 可见带 ≥8px 的历史行数（裁剪感知 collect 只回可见条目） */
  visibleHistoryRows: number
}

/** 主挂载（页签同构 560px，全量断言） */
const MAIN_MOUNT = '[data-testid="scene-tab-mount"]'
/** 紧凑挂载（400px 回归守卫） */
const COMPACT_MOUNT = '[data-testid="scene-tab-mount-compact"]'

/** 在指定挂载的面板里收集条目并跑重叠判定（root 限定，双挂载互不串扰） */
async function gatePanel(page: Page, mountSel: string): Promise<GateResult> {
  return page.evaluate((sel) => {
    const mount = document.querySelector(sel)
    if (!mount) throw new Error(`挂载容器不存在：${sel}`)
    const root = mount.querySelector('[data-testid="task-scene-panel"]')
    if (!root) throw new Error('task-scene-panel 未挂载（夹具页缺面板段）')
    const w = window as unknown as {
      __sceneLayoutGate: {
        collect: (root: Element) => unknown[]
        count: (root: Element) => number
        find: (rects: unknown[]) => GateResult['violations']
      }
    }
    // count 用滚动无关总数（含被时间轴裁剪的条目，防滚动位置影响下限断言）；
    // violations 只对可见带判定（裁剪感知，滚出容器的内容画不出来不算重叠）
    const count = w.__sceneLayoutGate.count(root)
    const rects = w.__sceneLayoutGate.collect(root)
    return { count, violations: w.__sceneLayoutGate.find(rects) }
  }, mountSel)
}

/** 可达性 + 内容可见性检查：重叠为零 ≠ 功能可用（root 限定） */
async function reachability(page: Page, mountSel: string): Promise<ReachResult> {
  return page.evaluate((sel) => {
    const mount = document.querySelector(sel)
    if (!mount) throw new Error(`挂载容器不存在：${sel}`)
    const panel = mount.querySelector('[data-testid="task-scene-panel"]')
    const artifacts = mount.querySelector('[data-testid="task-scene-files"]')
    const toggle = mount.querySelector('[data-testid="task-scene-history-toggle"]')
    if (!panel || !artifacts || !toggle) throw new Error('可达性锚点缺失（面板未挂载或结构变更）')
    const panelBox = panel.getBoundingClientRect()
    const artifactsBox = artifacts.getBoundingClientRect()
    const toggleBox = toggle.getBoundingClientRect()
    const hit = document.elementFromPoint(
      toggleBox.left + toggleBox.width / 2,
      toggleBox.top + toggleBox.height / 2,
    )
    const timeline = mount.querySelector('[data-testid="task-scene-timeline"]')
    const w = window as unknown as {
      __sceneLayoutGate: {
        collect: (
          root: Element,
        ) => Array<{ label: string; top: number; bottom: number; left: number; right: number }>
      }
    }
    // 可见历史行：collect 已做裁剪感知（完全被裁剪的条目排除），取 scene-row
    // 标签且可见带 ≥8px 的条目——「断言到的东西看不见」的假绿在这里现形
    const visibleHistoryRows = timeline
      ? w.__sceneLayoutGate
          .collect(panel)
          .filter((r) => r.label === 'scene-row' && r.bottom - r.top >= 8).length
      : 0
    return {
      artifactsPastPanel: Math.round((artifactsBox.bottom - panelBox.bottom) * 10) / 10,
      toggleClickable: hit !== null && (hit === toggle || toggle.contains(hit)),
      toggleInsidePanel:
        toggleBox.top >= panelBox.top - 1 && toggleBox.bottom <= panelBox.bottom + 1,
      timelineViewportPx: timeline instanceof HTMLElement ? timeline.clientHeight : 0,
      visibleHistoryRows,
    }
  }, mountSel)
}

/** 展开活动历史区与其下全部分组（真实用户交互路径，root 限定） */
async function expandHistoryAll(page: Page, mountSel: string): Promise<void> {
  const mount = page.locator(mountSel)
  const toggle = mount.getByTestId('task-scene-history-toggle')
  if ((await toggle.getAttribute('aria-expanded')) !== 'true') await toggle.click()
  const groups = mount.getByTestId('scene-history-group-toggle')
  const total = await groups.count()
  for (let i = 0; i < total; i++) {
    const group = groups.nth(i)
    if ((await group.getAttribute('aria-expanded')) !== 'true') await group.click()
  }
}

test.describe('任务现场布局重叠门禁（真实几何）', () => {
  test('折叠态：条目无纵向重叠', async ({ page }) => {
    await page.goto('/preview-harness.html')
    await expect(page.locator(`${MAIN_MOUNT} [data-testid="task-scene-panel"]`)).toBeVisible()

    const result = await gatePanel(page, MAIN_MOUNT)
    // 下限防假绿：折叠态至少应有 实例卡×2 + 产物汇总条 + 产物行×13（夹具高压样本）
    expect(result.count, '折叠态条目数异常（选择器失配或夹具空渲染）').toBeGreaterThanOrEqual(15)
    expect(result.violations, JSON.stringify(result.violations, null, 2)).toEqual([])
    // 可达性防假绿：无重叠 ≠ 可用——产物区不得越面板底（溢出裁切）、历史入口可点
    const reach = await reachability(page, MAIN_MOUNT)
    expect(
      reach.artifactsPastPanel,
      `产物区越过面板底部 ${reach.artifactsPastPanel}px（泄压口失效，内容被裁切）`,
    ).toBeLessThanOrEqual(0)
    expect(reach.toggleClickable, '历史展开入口不可点击（被裁切或遮挡）').toBe(true)
    expect(reach.toggleInsidePanel, '历史展开入口越出面板可视区').toBe(true)
  })

  test('展开活动历史：条目无纵向重叠且内容可见（真实 bug 回归样本）', async ({ page }) => {
    await page.goto('/preview-harness.html')
    const panel = page.locator(`${MAIN_MOUNT} [data-testid="task-scene-panel"]`)
    await expect(panel).toBeVisible()

    await expandHistoryAll(page, MAIN_MOUNT)
    // 展开确实发生（防「没展开就绿」的假绿）
    await expect(page.locator(`${MAIN_MOUNT} [data-testid="task-scene-history-body"]`)).toBeVisible()
    await expect(page.locator(`${MAIN_MOUNT} [data-testid="task-scene-history"]`)).toHaveAttribute(
      'data-expanded',
      'true',
    )

    const result = await gatePanel(page, MAIN_MOUNT)
    // 下限防假绿：展开态在折叠态基础上 + 筛选条 + 组头×3 + 历史行×N（夹具高压样本）
    expect(result.count, '展开态条目数异常（展开未生效或选择器失配）').toBeGreaterThanOrEqual(30)
    expect(result.violations, JSON.stringify(result.violations, null, 2)).toEqual([])
    const reach = await reachability(page, MAIN_MOUNT)
    expect(
      reach.artifactsPastPanel,
      `产物区越过面板底部 ${reach.artifactsPastPanel}px（泄压口失效，内容被裁切）`,
    ).toBeLessThanOrEqual(0)
    expect(reach.toggleClickable, '历史展开入口不可点击（被裁切或遮挡）').toBe(true)
    expect(reach.toggleInsidePanel, '历史展开入口越出面板可视区').toBe(true)
    // 内容可见性（R2 残留 A）：时间线可视高度 ≥120px（≈4 行）且可见历史行 ≥3——
    // 「重叠为零 + 入口可点」而历史内容只有 2px 视口的假绿在这里被拦下
    expect(
      reach.timelineViewportPx,
      `历史时间线可视高度仅 ${reach.timelineViewportPx}px（展开态内容不可见）`,
    ).toBeGreaterThanOrEqual(120)
    expect(
      reach.visibleHistoryRows,
      `可见历史行仅 ${reach.visibleHistoryRows} 行（展开态内容不可见）`,
    ).toBeGreaterThanOrEqual(3)
  })

  test('紧凑挂载（400px）：两态无重叠、不越界、入口可点（高度维度守卫）', async ({ page }) => {
    await page.goto('/preview-harness.html')
    await expect(page.locator(`${COMPACT_MOUNT} [data-testid="task-scene-panel"]`)).toBeVisible()

    // 折叠态
    const collapsed = await gatePanel(page, COMPACT_MOUNT)
    expect(collapsed.count, '紧凑折叠态条目数异常').toBeGreaterThanOrEqual(15)
    expect(collapsed.violations, JSON.stringify(collapsed.violations, null, 2)).toEqual([])
    const reachC = await reachability(page, COMPACT_MOUNT)
    expect(
      reachC.artifactsPastPanel,
      `紧凑折叠态产物区越过面板底部 ${reachC.artifactsPastPanel}px`,
    ).toBeLessThanOrEqual(0)
    expect(reachC.toggleClickable, '紧凑折叠态历史入口不可点').toBe(true)

    // 展开态（预算最紧张组合：产物区泄压到极限 + 历史保底；不断言时间线下限——
    // 400px 档预算不足以承诺 4 行可见，只承诺可用性底线）
    await expandHistoryAll(page, COMPACT_MOUNT)
    const expanded = await gatePanel(page, COMPACT_MOUNT)
    expect(expanded.count, '紧凑展开态条目数异常').toBeGreaterThanOrEqual(30)
    expect(expanded.violations, JSON.stringify(expanded.violations, null, 2)).toEqual([])
    const reachE = await reachability(page, COMPACT_MOUNT)
    expect(
      reachE.artifactsPastPanel,
      `紧凑展开态产物区越过面板底部 ${reachE.artifactsPastPanel}px`,
    ).toBeLessThanOrEqual(0)
    expect(reachE.toggleClickable, '紧凑展开态历史入口不可点').toBe(true)
    expect(reachE.toggleInsidePanel, '紧凑展开态历史入口越出面板').toBe(true)
  })

  test('交叉验证：注入重叠必须被检出（防永远绿）', async ({ page }) => {
    await page.goto('/preview-harness.html')
    await expect(page.locator(`${MAIN_MOUNT} [data-testid="task-scene-panel"]`)).toBeVisible()

    const detected = await page.evaluate((sel) => {
      const mount = document.querySelector(sel)
      if (!mount) throw new Error(`挂载容器不存在：${sel}`)
      const root = mount.querySelector('[data-testid="task-scene-panel"]')
      if (!root) throw new Error('task-scene-panel 未挂载')
      const w = window as unknown as {
        __sceneLayoutGate: {
          collect: (root: Element) => unknown[]
          find: (rects: unknown[]) => GateResult['violations']
        }
      }
      const anchor = root.querySelector('[data-testid="task-scene-changes-summary"]') as HTMLElement
      if (!anchor) throw new Error('锚点条目不存在')
      const box = anchor.getBoundingClientRect()
      // 人造重叠样本：绝对定位条目压进汇总条下半 12px（几何上与真实 bug 同型）
      const intruder = document.createElement('div')
      intruder.setAttribute('data-testid', 'scene-row')
      intruder.style.cssText =
        `position:absolute;left:${box.left}px;top:${box.bottom - 12}px;` +
        `width:${box.width}px;height:24px;background:rgba(255,0,0,.35);z-index:9;`
      root.appendChild(intruder)
      const rects = w.__sceneLayoutGate.collect(root)
      const violations = w.__sceneLayoutGate.find(rects)
      intruder.remove()
      return violations
    }, MAIN_MOUNT)
    expect(detected.length, '注入的重叠未被检出——判定链失效').toBeGreaterThanOrEqual(1)
    expect(detected[0].overlapPx).toBeGreaterThan(0)
  })
})
