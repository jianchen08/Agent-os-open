/**
 * 纵向布局重叠判定（纯函数，CI 几何门禁核心）
 *
 * 职责：给定一组条目的边界框（getBoundingClientRect 结果），判定是否存在
 * 「同列条目垂直重叠」——动态渲染变化（展开/折叠/条件渲染）导致条目顶进上方
 * 条目像素带的布局缺陷。
 *
 * 判定规则（两个条目 a、b 构成违规当且仅当同时满足）：
 * 1. 水平投影相交（横向范围交集 > 容差）——左右分栏不算重叠；
 * 2. 垂直区间重叠量 > 容差（贴合边界 top==bottom 是正常文档流，不报）；
 * 3. 互不包含——一方完整包住另一方是父子嵌套（容器/内容），不报；
 *    部分重叠（真重叠）必报。
 *
 * 两两全对比（非仅相邻对）：任何两条同列条目的垂直重叠都是布局缺陷，
 * 不依赖"相邻"这一易碎假设。消费方：
 * - `frontend/src/components/workspace/taskScene/__tests__/sceneLayoutChecker.test.ts`
 *   （vitest 单测，判定逻辑回归）
 * - `frontend/e2e/specs/scene_layout.spec.ts`
 *   （真实浏览器几何门禁，frontend-e2e 车道）
 */

/** 条目边界框（label 用于失败信息定位到具体条目） */
export interface BoxRect {
  label: string
  top: number
  bottom: number
  left: number
  right: number
}

/** 单条重叠违规 */
export interface OverlapViolation {
  /** 上方条目（垂直区间更靠上者） */
  above: string
  /** 下方条目 */
  below: string
  /** 重叠像素量（下条 top 高出上条 bottom 的距离） */
  overlapPx: number
  /** 两条目的垂直区间快照（失败信息直读） */
  detail: string
}

/** 容差：亚像素舍入与 1px 边框贴合不计重叠 */
export const OVERLAP_TOLERANCE_PX = 1

function round1(n: number): number {
  return Math.round(n * 10) / 10
}

/** a 是否完整包含 b（含容差）——父子嵌套关系，不算重叠 */
function contains(a: BoxRect, b: BoxRect, tolerancePx: number): boolean {
  return (
    a.top <= b.top + tolerancePx &&
    a.bottom >= b.bottom - tolerancePx &&
    a.left <= b.left + tolerancePx &&
    a.right >= b.right - tolerancePx
  )
}

/** 水平投影相交（交集宽 > 容差）——左右分栏互不重叠 */
function horizontallyIntersects(a: BoxRect, b: BoxRect, tolerancePx: number): boolean {
  return Math.min(a.right, b.right) - Math.max(a.left, b.left) > tolerancePx
}

/**
 * 找出全部纵向重叠违规（两两全对比，按重叠量降序）
 *
 * @param rects 条目边界框集合（同层级叶子条目；误入嵌套容器也被包含规则豁免）
 * @param tolerancePx 重叠量小于等于该值不报（默认 1px）
 */
export function findVerticalOverlaps(
  rects: readonly BoxRect[],
  tolerancePx: number = OVERLAP_TOLERANCE_PX,
): OverlapViolation[] {
  const violations: OverlapViolation[] = []
  for (let i = 0; i < rects.length; i++) {
    for (let j = i + 1; j < rects.length; j++) {
      const a = rects[i]
      const b = rects[j]
      if (contains(a, b, tolerancePx) || contains(b, a, tolerancePx)) continue
      if (!horizontallyIntersects(a, b, tolerancePx)) continue
      const upper = a.top <= b.top ? a : b
      const lower = upper === a ? b : a
      const overlap = upper.bottom - lower.top
      if (overlap > tolerancePx) {
        violations.push({
          above: upper.label,
          below: lower.label,
          overlapPx: round1(overlap),
          detail: `[${upper.label}] top=${round1(upper.top)} bottom=${round1(upper.bottom)} 与 [${lower.label}] top=${round1(lower.top)} bottom=${round1(lower.bottom)} 垂直重叠`,
        })
      }
    }
  }
  return violations.sort((x, y) => y.overlapPx - x.overlapPx)
}

/**
 * 从 DOM 收集面板内条目的**可见带**边界框（浏览器侧执行，非纯函数——spec 调用）
 *
 * 裁剪感知：条目若位于 overflow 非 visible 的滚动容器（时间轴 overflow-auto、
 * 页签宿主 overflow-hidden）内，其视口矩形会被容器裁剪——滚出容器的内容虽然
 * getBoundingClientRect 仍返回视口坐标（可与其它区块的矩形相交），但**画不出来**，
 * 不构成视觉重叠。可见带 = 元素矩形 ∩ 全部裁剪祖先的矩形；完全裁剪（不可见）
 * 的条目直接排除。
 *
 * 反例实证：Playwright 点击组头会自动滚动时间轴，滚上去的组头视口矩形与实例卡
 * 矩形相交（104.5px），但内容被 timeline 裁剪不可见——不裁剪感知则误报。
 *
 * 条目选择器覆盖任务现场全部行级元素：历史区头/筛选条/组头/历史行/产物变更行/
 * 实例卡/汇总条。区头与筛选条**位置固定不随滚动**（折叠态也在），是产物区溢出
 * 压进历史区这一真实重叠的scroll无关锚点。选择器集合变化（新增行级条目）时同步维护。
 */
export const SCENE_ROW_SELECTOR = [
  '[data-testid="scene-row"]',
  '[data-testid="scene-history-group-toggle"]',
  '[data-testid="scene-history-load-more"]',
  '[data-testid="task-scene-history-toggle"]',
  '[data-testid="task-scene-filters"]',
  '[data-testid="scene-change-row"]',
  '[data-testid="scene-instance-card"]',
  '[data-testid="task-scene-changes-summary"]',
  '[data-testid="task-scene-empty"]',
].join(', ')

/** 计算元素经全部裁剪祖先裁剪后的可见矩形（完全不可见 → null） */
function visibleBand(el: HTMLElement): BoxRect | null {
  const raw = el.getBoundingClientRect()
  let top = raw.top
  let bottom = raw.bottom
  let left = raw.left
  let right = raw.right
  let ancestor = el.parentElement
  while (ancestor && ancestor !== document.body) {
    const style = getComputedStyle(ancestor)
    const clipsY = style.overflowY !== 'visible'
    const clipsX = style.overflowX !== 'visible'
    if (clipsY || clipsX) {
      const box = ancestor.getBoundingClientRect()
      if (clipsY) {
        top = Math.max(top, box.top)
        bottom = Math.min(bottom, box.bottom)
      }
      if (clipsX) {
        left = Math.max(left, box.left)
        right = Math.min(right, box.right)
      }
    }
    ancestor = ancestor.parentElement
  }
  if (bottom - top <= 0 || right - left <= 0) return null
  return { label: el.dataset.testid ?? el.tagName.toLowerCase(), top, bottom, left, right }
}

/** 匹配到的条目总数（含被裁剪不可见的——门禁条目数下限用它，滚动不影响计数） */
export function countSceneRows(root: ParentNode): number {
  return root.querySelectorAll<HTMLElement>(SCENE_ROW_SELECTOR).length
}

/** 收集可见条目的可见带矩形（完全被裁剪的条目排除） */
export function collectSceneRows(root: ParentNode): BoxRect[] {
  const elements = Array.from(root.querySelectorAll<HTMLElement>(SCENE_ROW_SELECTOR))
  return elements
    .filter((el) => el.offsetParent !== null || el.getClientRects().length > 0)
    .map((el) => visibleBand(el))
    .filter((rect): rect is BoxRect => rect !== null)
}
