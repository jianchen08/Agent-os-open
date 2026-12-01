// @feature: FP-0.2.四 前端Schema | @vision: V2 全能闭环 | @ci: frontend-test
/**
 * ApprovalGroupList — 审批三层分组列表面板（审批非阻塞 M2a）
 *
 * 设计真值 docs/working/3a9cc256c6d7_审批非阻塞方案设计.md：
 * - §5.1 会话 → 管道 → 条目三层；组头「待决策 N」徽标；条目行 = 选中即详情
 * - §5.3 顶部汇总条（待决策 N · 决策 X · 权限 Y）+「只看待决策」拍平开关（默认关，
 *   计数为 0 置灰）+「全部折叠/全部展开」一键降噪
 * - §5.8.3 类型徽标（决策=蓝/权限=橙+锁/交互=灰）与「须当场处理」提示
 * - §5.9 折叠最简形态：collapsedKeys = openKeys 的补集（§5.9.3 openKeys 初始=
 *   全部 key 的等价实现——空 collapsedKeys 即全部展开），新组到达天然展开
 *   （无任何初始化/条件逻辑），仅用户点组头或一键按钮才写入；不持久化
 *
 * 纯展示组件：数据（items）与标题解析（resolver）由宿主注入，点击经 onSelect 上抛；
 * 不持有队列、不发起请求（数据来源契约归 SchemaFullscreenHost）。
 */

import { useEffect, useMemo, useState, type KeyboardEvent } from 'react'
import { ChevronDown, ChevronRight, ShieldCheck } from '@/assets/icons'
import {
  categoryBadge,
  compareItems,
  countByCategory,
  flattenPendingGroups,
  groupApprovalTickets,
  statusLabel,
  type ApprovalItemInput,
  type GroupTitleResolver,
} from '@/utils/approvalGroups'
import { formatOriginTime } from '@/utils/interactionOrigin'

interface ApprovalGroupListProps {
  /** 分组输入（宿主队列的派生视图；排序/分组在派生函数内完成） */
  items: ApprovalItemInput[]
  /** 标题解析器（会话标题 / 管道标题，宿主注入缓存感知实现） */
  resolver: GroupTitleResolver
  /** 当前选中条目（右侧详情区联动） */
  selectedRequestId?: string | null
  onSelect: (item: ApprovalItemInput) => void
}

/** 徽标色调（随主题 token：§4.6 颜色一律随主题，禁硬编码色值） */
const BADGE_TONE_CLASS: Record<'info' | 'warning' | 'neutral', string> = {
  info: 'bg-info/15 text-info',
  warning: 'bg-warning/15 text-warning',
  neutral: 'bg-muted text-muted-foreground',
}

/** 条目行（L3）：徽标 + 标题 + 状态/阻塞/截止辅助行；点行 = 选中 */
function ItemRow({
  item,
  selected,
  onSelect,
}: {
  item: ApprovalItemInput
  selected: boolean
  onSelect: (item: ApprovalItemInput) => void
}) {
  const badge = categoryBadge(item.category)
  const decidedLabel = statusLabel(item.status)
  return (
    <button
      type="button"
      data-testid={`approval-item-${item.requestId}`}
      onClick={() => onSelect(item)}
      className={`flex w-full flex-col gap-0.5 rounded-md px-2 py-1.5 text-left ${
        selected ? 'bg-primary/10' : 'hover:bg-muted'
      }`}
    >
      <span className="flex min-w-0 items-center gap-1.5">
        {badge.tone === 'warning' && (
          <ShieldCheck className="text-warning h-3 w-3 shrink-0" aria-hidden />
        )}
        <span className={`shrink-0 rounded px-1 py-px text-[10px] ${BADGE_TONE_CLASS[badge.tone]}`}>
          {badge.label}
        </span>
        <span className={`truncate text-sm ${decidedLabel ? 'text-muted-foreground' : ''}`} title={item.title}>
          {item.title}
        </span>
      </span>
      <span className="text-muted-foreground flex items-center gap-2 pl-1 text-[11px]">
        {item.blocking && !decidedLabel && <span className="text-warning">须当场处理</span>}
        {decidedLabel && <span>{decidedLabel}</span>}
        {item.deadlineAt && <span>截止 {formatOriginTime(item.deadlineAt)}</span>}
      </span>
    </button>
  )
}

/**
 * 三层分组列表（含汇总条）。折叠语义见文件头注释：collapsedKeys 为空 = 全部展开。
 */
export function ApprovalGroupList({
  items,
  resolver,
  selectedRequestId,
  onSelect,
}: ApprovalGroupListProps) {
  const [collapsedKeys, setCollapsedKeys] = useState<ReadonlySet<string>>(new Set())
  const [pendingOnly, setPendingOnly] = useState(false)
  // SF-6 键盘导航（§5.5）：↑/↓ 按展示序（compareItems 全局序）移动选中、Enter 确认。
  // navId 记录键盘会话内最新选中：父级 selectedRequestId 更新是异步受控的
  // （React 批处理/测试桩父级不回写），连续按键须本地累积才能逐行走通；
  // prop 变化（外部点击）→ 重置 navId，键盘基点跟手不陈旧。
  const navOrder = useMemo(() => [...items].sort(compareItems), [items])
  const [navId, setNavId] = useState<string | null>(null)
  useEffect(() => {
    setNavId(null)
  }, [selectedRequestId])
  const activeId = navId ?? selectedRequestId ?? null
  const activeIndex = navOrder.findIndex((i) => i.requestId === activeId)
  const handleKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (navOrder.length === 0) return
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp' && e.key !== 'Enter') return
    e.preventDefault()
    const base = activeIndex === -1 ? 0 : activeIndex
    const next =
      e.key === 'ArrowDown'
        ? Math.min(base + 1, navOrder.length - 1)
        : e.key === 'ArrowUp'
          ? Math.max(base - 1, 0)
          : base
    const target = navOrder[next]
    if (target) {
      onSelect(target)
      setNavId(target.requestId)
    }
  }

  const groups = useMemo(() => groupApprovalTickets(items, resolver), [items, resolver])
  const counts = useMemo(() => countByCategory(items), [items])
  const flat = useMemo(
    () => (pendingOnly ? flattenPendingGroups(items, resolver) : []),
    [items, pendingOnly, resolver],
  )

  const allCollapsed = groups.length > 0 && groups.every((g) => collapsedKeys.has(g.key))
  const toggleGroup = (key: string) => {
    setCollapsedKeys((prev) => {
      const next = new Set(prev)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })
  }
  const toggleAll = () => {
    setCollapsedKeys(allCollapsed ? new Set() : new Set(groups.map((g) => g.key)))
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      {/* 汇总条（§5.3）：常驻顶部，计数不受折叠影响 */}
      <div
        data-testid="approval-summary"
        className="flex items-center justify-between gap-2 border-b px-3 py-2"
      >
        <span className={`text-sm ${counts.pendingTotal === 0 ? 'text-muted-foreground' : ''}`}>
          {counts.pendingTotal === 0
            ? '暂无待决策'
            : `待决策 ${counts.pendingTotal}${counts.decision > 0 ? ` · 决策 ${counts.decision}` : ''}${
                counts.permission > 0 ? ` · 权限 ${counts.permission}` : ''
              }`}
        </span>
        <label className="text-muted-foreground flex shrink-0 items-center gap-1 text-xs">
          <input
            type="checkbox"
            data-testid="approval-pending-only-toggle"
            checked={pendingOnly}
            disabled={counts.pendingTotal === 0}
            onChange={(e) => setPendingOnly(e.target.checked)}
          />
          只看待决策
        </label>
        <button
          type="button"
          data-testid="approval-collapse-all"
          onClick={toggleAll}
          disabled={groups.length === 0}
          className="text-muted-foreground hover:text-foreground shrink-0 text-xs disabled:opacity-40"
        >
          {allCollapsed ? '全部展开' : '全部折叠'}
        </button>
      </div>

      {/* 列表体：pendingOnly 拍平单层 / 三层分组 */}
      <div
        data-testid="approval-group-list"
        tabIndex={0}
        onKeyDown={handleKeyDown}
        className="min-h-0 flex-1 overflow-y-auto p-2"
      >
        {pendingOnly ? (
          flat.length === 0 ? (
            <div className="text-muted-foreground p-4 text-center text-xs">暂无待决策</div>
          ) : (
            <div className="flex flex-col gap-1">
              {flat.map(({ item, sourceLabel }) => (
                <div key={item.requestId}>
                  <ItemRow
                    item={item}
                    selected={item.requestId === selectedRequestId}
                    onSelect={onSelect}
                  />
                  {sourceLabel && (
                    <span className="text-muted-foreground block truncate pl-2 text-[11px]" title={sourceLabel}>
                      {sourceLabel}
                    </span>
                  )}
                </div>
              ))}
            </div>
          )
        ) : (
          groups.map((group) => {
            const open = !collapsedKeys.has(group.key)
            return (
              <div key={group.key} className="mb-1">
                {/* L1 会话组头 */}
                <button
                  type="button"
                  data-testid={`approval-session-${group.key}`}
                  onClick={() => toggleGroup(group.key)}
                  aria-expanded={open}
                  className="hover:bg-muted flex w-full items-center gap-1.5 rounded-md px-1.5 py-1 text-left"
                >
                  {open ? (
                    <ChevronDown className="text-muted-foreground h-3.5 w-3.5 shrink-0" aria-hidden />
                  ) : (
                    <ChevronRight className="text-muted-foreground h-3.5 w-3.5 shrink-0" aria-hidden />
                  )}
                  <span className="truncate text-sm font-medium" title={group.title}>
                    {group.title}
                  </span>
                  {group.pendingCount > 0 && (
                    <span
                      data-testid="approval-session-pending-badge"
                      className="bg-primary/10 text-primary ml-auto shrink-0 rounded px-1.5 py-px text-[10px]"
                    >
                      待决策 {group.pendingCount}
                    </span>
                  )}
                </button>
                {open && (
                  <div className="ml-3 border-border/40 flex flex-col gap-0.5 border-l pl-2">
                    {group.pipelines.map((pipe) => {
                      const pipeOpen = !collapsedKeys.has(`${group.key}/${pipe.pipelineId}`)
                      const pipeKey = `${group.key}/${pipe.pipelineId}`
                      return (
                        <div key={pipe.pipelineId || '(none)'}>
                          {/* L2 管道子组头：管道标题主位（用户裁定 2026-11-22）→ agent 名 → 截短 id（§1.2 不暴露裸 hex） */}
                          <button
                            type="button"
                            data-testid={`approval-pipeline-${pipe.pipelineId || 'none'}`}
                            onClick={() => toggleGroup(pipeKey)}
                            aria-expanded={pipeOpen}
                            className="hover:bg-muted flex w-full items-center gap-1.5 rounded-md px-1.5 py-1 text-left"
                          >
                            {pipeOpen ? (
                              <ChevronDown className="text-muted-foreground h-3 w-3 shrink-0" aria-hidden />
                            ) : (
                              <ChevronRight className="text-muted-foreground h-3 w-3 shrink-0" aria-hidden />
                            )}
                            <span className="text-muted-foreground truncate text-xs" title={pipe.label}>
                              {pipe.label}
                            </span>
                            {pipe.pipelineId && (
                              <span
                                className="text-muted-foreground/70 ml-auto shrink-0 text-[10px]"
                                title={pipe.pipelineId}
                              >
                                {pipe.pipelineId.slice(0, 8)}
                              </span>
                            )}
                          </button>
                          {pipeOpen && (
                            <div className="ml-3 flex flex-col gap-0.5">
                              {pipe.items.map((item) => (
                                <ItemRow
                                  key={item.requestId}
                                  item={item}
                                  selected={item.requestId === selectedRequestId}
                                  onSelect={onSelect}
                                />
                              ))}
                            </div>
                          )}
                        </div>
                      )
                    })}
                  </div>
                )}
              </div>
            )
          })
        )}
      </div>
    </div>
  )
}
