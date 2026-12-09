/** @feature FP-0.2.四 前端Schema 触发器卡片化 @vision V6 可即用 @ci frontend-test */
/**
 * TriggersCardList — 触发器列表卡片承载件（触发器卡片化改造）
 *
 * 用户裁定（2026-12-04 两处纠正）：
 * - 列表形态 = 卡片（非表格行）：名称/状态/类型/管道/下次触发/次数分层可辨，
 *   触发消息换行折叠为单行截断（卡片不因长消息撑高——「压到一两行」是列表式
 *   旧口径，卡片按卡片方式分层呈现）；
 * - 创建/编辑收进独立子页面：列表页只有卡片列表 + 创建按钮，列表下方零内嵌
 *   表单。点「创建」→ 全屏子页（复用 triggers_create 声明的字段与 endpoint
 *   POST 契约）；点卡片 → 编辑子页（字段 = 创建声明去掉 trigger_type，
 *   回填经 triggersCardModel.triggerToFormValues，保存 PUT /triggers/{id}）。
 *
 * 声明即用：组件消费 space 内既有声明——`triggers_table`（列表数据源/行操作/
 * watch）与 `triggers_create`（创建表单字段真源）；页面 props 可覆盖列表配置
 * （声明优先、props 覆盖）。`triggers_table`/`triggers_create` 声明本体保留在
 * plugin.json（契约测试锁步），仅不再由 widget_stage 平铺渲染。
 *
 * 排序在后端（用户要求明示）：`next_fire_time` 是后端按 register_time + 间隔
 * /定时刻推导的派生值，前端不重复推导（双口径漂移禁）——列表 GET 携带
 * sort/order 查询参数（白名单校验在后端，非法 400 fail-visible）；缺省
 * next_fire_time asc（马上要触发的排前面）。
 *
 * 后端契约（plugins/shared/triggers_ext/http_api.py）：列表条目平铺
 * last_fire_time / next_fire_time；行操作 URL 模板 {trigger_id}；启停按
 * status 分支（enable←pending / disable←active）；删除带确认层。
 */
import { useCallback, useEffect, useMemo, useState, useSyncExternalStore } from 'react'
import { FullscreenOverlay } from '@/components/layout/FullscreenOverlay'
import { ConfirmDialog } from '@/components/shared/ConfirmDialog'
import { toast } from '@/components/ui/sonner'
import apiClient from '@/services/api/client'
import { contributionRegistry } from '@/services/schema/ContributionRegistry'
import { DataWidgetStatus, useDataWidget } from '@/services/schema/dataWidget'
import { subscribeFormEvent, type FormEventWatch } from '@/services/schema/formEventBus'
import { useConfirmDialog } from '@/utils/confirm'
import { FormWidget } from './FormWidget'
import {
  extractRowActions,
  renderActionUrl,
  rowActionVisible,
  type RowActionDecl,
} from './tableRowActions'
import {
  SORT_OPTIONS,
  STATUS_META,
  TRIGGER_TYPE_LABELS,
  buildListUri,
  collapseWhitespace,
  formatDateTime,
  triggerToFormValues,
} from './triggersCardModel'
import { WidgetEmptyState } from './WidgetEmptyState'

/** 注册表订阅包装（DeclaredWidgetLayer 同款：非响应式单例，订阅版本号） */
const subscribeRegistry = (listener: () => void): (() => void) =>
  contributionRegistry.subscribe(listener)
const getRegistryVersion = (): number => contributionRegistry.getVersion()

/** 状态徽标 tone → 语义色类（随主题 status-* 色族） */
const TONE_CLASS: Record<string, string> = {
  success: 'text-status-success bg-status-success/10',
  pending: 'text-status-pending bg-status-pending/10',
  warning: 'text-status-warning bg-status-warning/10',
  error: 'text-status-error bg-status-error/10',
  muted: 'text-muted-foreground bg-muted',
}

/** 状态徽标（词表缺失时原样透出，不静默吞未知状态） */
function StatusBadge({ status }: { status: string }) {
  const meta = STATUS_META[status] ?? { label: status, tone: 'muted' as const }
  return (
    <span className={`shrink-0 rounded px-1.5 py-0.5 text-xs ${TONE_CLASS[meta.tone]}`}>
      {meta.label}
    </span>
  )
}

/** 行操作按钮样式（TableWidget 同款分支：destructive 红 / 默认主色） */
function actionClass(action: RowActionDecl): string {
  return `rounded px-2 py-1 text-xs transition-colors ${
    action.variant === 'destructive'
      ? 'text-status-error hover:bg-status-error/10'
      : action.variant === 'outline'
        ? 'border-border text-muted-foreground border hover:bg-muted/60'
        : 'text-primary hover:bg-primary/10'
  }`
}

interface TriggerCardProps {
  trigger: Record<string, unknown>
  actions: RowActionDecl[]
  onAction: (action: RowActionDecl, row: Record<string, unknown>) => void
  onOpen: () => void
}

/** 单张触发器卡片：标题行（名称+状态+类型）+ 消息单行 + 元信息行 + 行操作 */
function TriggerCard({ trigger: t, actions, onAction, onOpen }: TriggerCardProps) {
  const typeKey = String(t.trigger_type ?? '')
  const typeLabel = TRIGGER_TYPE_LABELS[typeKey] ?? typeKey
  const msg = collapseWhitespace(typeof t.message === 'string' ? t.message : '')
  const fireCount = typeof t.fire_count === 'number' ? t.fire_count : 0
  const maxFires = typeof t.max_fires === 'number' ? t.max_fires : 0
  return (
    <div
      data-testid="trigger-card"
      role="button"
      tabIndex={0}
      onClick={onOpen}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') onOpen()
      }}
      className="border-border bg-card hover:bg-muted/30 cursor-pointer rounded-lg border p-3 transition-colors"
    >
      <div className="flex items-start justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2">
          <span className="text-foreground truncate text-sm font-medium">
            {String(t.name ?? '') || '(未命名)'}
          </span>
          <StatusBadge status={String(t.status ?? '')} />
          <span className="text-muted-foreground shrink-0 text-xs">{typeLabel}</span>
        </div>
        {/* 行操作区阻断冒泡：点按钮不进编辑子页 */}
        <div
          className="flex shrink-0 items-center gap-1.5"
          onClick={(e) => e.stopPropagation()}
          onKeyDown={(e) => e.stopPropagation()}
        >
          {actions
            .filter((a) => rowActionVisible(a, t))
            .map((a) => (
              <button
                key={a.key}
                type="button"
                data-testid={`row-action-${a.key}`}
                onClick={() => onAction(a, t)}
                className={actionClass(a)}
              >
                {a.label}
              </button>
            ))}
        </div>
      </div>
      {msg && (
        <p className="text-muted-foreground mt-1.5 truncate whitespace-nowrap text-xs" title={msg}>
          {msg}
        </p>
      )}
      <div className="text-muted-foreground mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
        <span>
          管道 <span className="text-foreground">{String(t.pipeline_id ?? '') || '—'}</span>
        </span>
        <span>
          下次触发{' '}
          <span className="text-foreground">{formatDateTime(t.next_fire_time as string) || '—'}</span>
        </span>
        <span>
          最近 <span className="text-foreground">{formatDateTime(t.last_fire_time as string) || '—'}</span>
        </span>
        <span>
          已触发 <span className="text-foreground">{fireCount}</span>
          {maxFires > 0 ? ` / ${maxFires}` : ''} 次
        </span>
      </div>
    </div>
  )
}

/** watch 声明归一（单条或数组；只处理 reload 动作） */
function normalizeWatch(raw: unknown): FormEventWatch[] {
  if (!raw) return []
  const arr = Array.isArray(raw) ? raw : [raw]
  return arr.filter(
    (r): r is FormEventWatch =>
      !!r && typeof r === 'object' && typeof (r as FormEventWatch).event === 'string',
  )
}

/** 单件表单字段列表提取（声明 props.fields；未加载/非数组 → 空数组） */
function extractDeclFields(props: Record<string, unknown> | undefined): Record<string, unknown>[] {
  const fields = props?.fields
  if (!Array.isArray(fields)) return []
  return fields.filter(
    (f): f is Record<string, unknown> => !!f && typeof f === 'object' && typeof (f as { name?: unknown }).name === 'string',
  )
}

/**
 * 触发器卡片列表
 *
 * @param props - 页面声明 props（space 必带；其余列表配置可覆盖声明）
 */
export function TriggersCardList(props: Record<string, unknown>) {
  const space = (props.space as string) ?? 'triggers'
  // 注册表非响应式单例：订阅版本号，schema 装载/刷新后重读声明
  const widgetStoreVersion = useSyncExternalStore(subscribeRegistry, getRegistryVersion)
  const { listDecl, createDecl } = useMemo(() => {
    void widgetStoreVersion
    const decls = contributionRegistry.getAllWidgets().filter((d) => d.space === space)
    return {
      listDecl: decls.find((d) => d.type === 'table'),
      createDecl: decls.find((d) => d.type === 'form'),
    }
  }, [widgetStoreVersion, space])

  // 列表配置：声明优先、页面 props 覆盖（生产页面 props 只带 space）
  const listProps = useMemo(
    () => ({ ...(listDecl?.props ?? {}), ...props }),
    // props 每渲染新引用，此处按值合并无稳定性要求
    [listDecl, props],
  )
  const title = listProps.title as string | undefined
  const listBase = (listProps.datasourceUri as string) ?? ''
  const rowActions = useMemo(() => extractRowActions(listProps.rowActions), [listProps])

  // 排序状态（后端排序：uri 携带参数；缺省 = 下次触发升序）
  const [sortField, setSortField] = useState('next_fire_time')
  const [sortOrder, setSortOrder] = useState<'asc' | 'desc'>('asc')
  // 手动重拉 tick（行操作成功/创建事件联动共用）
  const [manualTick, setManualTick] = useState(0)
  const remote = useDataWidget(
    { ...listProps, datasourceUri: listBase ? buildListUri(listBase, sortField, sortOrder) : '' },
    'rows',
    manualTick,
  )

  // watch 事件联动（声明 reload 规则 → 重拉；EventWatchBox 语义，直订阅实现
  // 以便与 useDataWidget 的 reloadKey 共用同一 tick）
  useEffect(() => {
    const rules = normalizeWatch(listProps.watch)
    const unsubs = rules
      .filter((r) => r.action === 'reload')
      .map((r) => subscribeFormEvent(r.event, () => setManualTick((k) => k + 1)))
    return () => unsubs.forEach((unsub) => unsub())
  }, [listProps])

  const { confirm, dialogState } = useConfirmDialog()

  const handleRowAction = useCallback(
    async (action: RowActionDecl, row: Record<string, unknown>) => {
      if (action.confirm && !(await confirm(action.confirm))) return
      try {
        await apiClient({ method: action.method ?? 'POST', url: renderActionUrl(action.url, row) })
        toast.success(action.successText ?? '操作成功')
        setManualTick((t) => t + 1)
      } catch (err) {
        toast.error('操作失败', {
          description: err instanceof Error ? err.message : String(err),
        })
      }
    },
    [confirm],
  )

  // ── 创建子页面（独立全屏，列表下方零内嵌表单）──
  const [createOpen, setCreateOpen] = useState(false)
  const handleCreateSaved = useCallback(() => {
    setCreateOpen(false)
    setManualTick((t) => t + 1)
  }, [])

  // ── 编辑子页面（点卡片进入；字段 = 创建声明去 trigger_type，类型只读）──
  const [editTarget, setEditTarget] = useState<Record<string, unknown> | null>(null)
  const editFields = useMemo(() => {
    const fields = extractDeclFields(createDecl?.props)
    return fields.filter((f) => f.name !== 'trigger_type')
  }, [createDecl])
  const editTypeId = editTarget ? String(editTarget.trigger_type ?? '') : ''
  const editTypeLabel = editTypeId ? (TRIGGER_TYPE_LABELS[editTypeId] ?? editTypeId) : ''

  const handleEditSubmit = useCallback(
    async (values: Record<string, unknown>) => {
      if (!editTarget) return
      // 空串/空值不入请求体（未改动的类型专属参数不触碰后端校验；
      // max_count=0 是合法值「无限」，不受影响）
      const body = Object.fromEntries(
        Object.entries(values).filter(([, v]) => v !== '' && v !== null && v !== undefined),
      )
      await apiClient.put(`${listBase}/${String(editTarget.trigger_id)}`, body)
    },
    [editTarget, listBase],
  )
  const handleEditSaved = useCallback(() => {
    setEditTarget(null)
    setManualTick((t) => t + 1)
  }, [])

  const rows = useMemo(() => {
    const data = remote.data as { rows?: unknown } | undefined
    const arr = data?.rows
    return Array.isArray(arr) ? arr.filter((r): r is Record<string, unknown> => !!r && typeof r === 'object') : []
  }, [remote.data])

  return (
    <div className="flex h-full min-h-0 flex-col gap-3" data-testid="triggers-card-list">
      {/* 头部：标题 + 排序控件 + 创建入口（列表页唯一操作入口） */}
      <div className="flex items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2">
          {title && <h3 className="text-foreground truncate text-sm font-semibold">{title}</h3>}
          <select
            data-testid="trigger-sort-field"
            value={sortField}
            onChange={(e) => setSortField(e.target.value)}
            className="border-border bg-background text-foreground rounded-md border px-2 py-1 text-xs"
            aria-label="排序字段"
          >
            {SORT_OPTIONS.map((o) => (
              <option key={o.key} value={o.key}>
                {o.label}
              </option>
            ))}
          </select>
          <button
            type="button"
            data-testid="trigger-sort-order"
            onClick={() => setSortOrder((o) => (o === 'asc' ? 'desc' : 'asc'))}
            className="border-border text-muted-foreground hover:bg-muted/60 rounded-md border px-2 py-1 text-xs transition-colors"
          >
            {sortOrder === 'asc' ? '升序' : '降序'}
          </button>
        </div>
        <button
          type="button"
          data-testid="trigger-create-btn"
          onClick={() => setCreateOpen(true)}
          className="bg-primary text-primary-foreground hover:bg-primary/90 shrink-0 rounded-md px-3 py-1.5 text-xs transition-colors"
        >
          创建
        </button>
      </div>

      {/* 卡片列表（唯一主体；列表下方零内嵌表单） */}
      <div className="min-h-0 flex-1 overflow-auto">
        {rows.length === 0 ? (
          remote.error ? (
            <DataWidgetStatus loading={false} error={remote.error} />
          ) : (
            <WidgetEmptyState
              loading={remote.loading}
              dashed
              iconInner={
                <>
                  <path d="M13 2 3 14h7l-1 8 10-12h-7l1-8z" />
                </>
              }
              text="暂无触发器"
            />
          )
        ) : (
          <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
            {rows.map((row, i) => (
              <TriggerCard
                key={String(row.trigger_id ?? i)}
                trigger={row}
                actions={rowActions}
                onAction={(a, r) => void handleRowAction(a, r)}
                onOpen={() => setEditTarget(row)}
              />
            ))}
          </div>
        )}
      </div>

      {/* 创建子页面（全屏浮层；表单字段与 endpoint POST 契约来自 triggers_create 声明） */}
      {createOpen && (
        <FullscreenOverlay isActive title="创建触发器" onExit={() => setCreateOpen(false)}>
          <div data-testid="trigger-create-overlay" className="mx-auto max-w-2xl p-4">
            {createDecl ? (
              <FormWidget
                {...(createDecl.props ?? {})}
                onSaved={handleCreateSaved}
              />
            ) : (
              <p className="text-muted-foreground text-sm">表单声明未加载，请稍后重试</p>
            )}
          </div>
        </FullscreenOverlay>
      )}

      {/* 编辑子页面（全屏浮层；类型只读展示，保存 PUT /triggers/{id}） */}
      {editTarget && (
        <FullscreenOverlay
          isActive
          title={`编辑触发器${String(editTarget.name ?? '') ? `：${String(editTarget.name)}` : ''}`}
          onExit={() => setEditTarget(null)}
        >
          <div data-testid="trigger-edit-overlay" className="mx-auto max-w-2xl p-4">
            {editFields.length === 0 ? (
              <p className="text-muted-foreground text-sm">表单声明未加载，请稍后重试</p>
            ) : (
              <>
                <p className="text-muted-foreground mb-2 text-xs">
                  类型：{editTypeLabel}（不可修改）· ID：{String(editTarget.trigger_id ?? '')}
                </p>
                <FormWidget
                  fields={editFields}
                  initialValues={triggerToFormValues(editTarget)}
                  onSubmit={handleEditSubmit}
                  onSaved={handleEditSaved}
                  submitLabel="保存"
                />
              </>
            )}
          </div>
        </FullscreenOverlay>
      )}

      {/* 行操作确认层（删除等 destructive 操作，DOM 可见） */}
      <ConfirmDialog dialogState={dialogState} />
    </div>
  )
}

export default TriggersCardList
