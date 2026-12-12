// @feature FP-T12 前端组件补测 | @ci: frontend-test
/**
 * 任务行「⋮」菜单根懒挂载（隐藏面板常驻瘦身）：
 * - 未打开过的入口只渲染触发按钮，不挂 Radix DropdownMenu 根——面板常驻的
 *   全部入口都不贡献 Radix 根，fiber/DOM 不随入口数线性增长；
 * - 首次打开由触发按钮自举，菜单项与常驻根的原生打开路径逐项一致；
 * - 键盘可达：聚焦后 Enter 打开，Escape 关闭后焦点回到触发器、ArrowDown 再开；
 * - 已打开过的入口：面板隐藏/再显示后菜单根与行内状态不丢。
 */
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { useEffect, useState, type ComponentProps, type Dispatch, type SetStateAction } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { pmMod, pmSeed, renderPmAllStatuses, resetPmContainers } from './pmTestUtils'
// eslint-disable-next-line import-x/order -- mock 装配时序约束（见 failureAttribution 同款）
import { PipelineManagerWidget } from '@/components/schema/widgets/PipelineManagerWidget'
import type * as DropdownMenuModule from '@/components/ui/dropdown-menu'

vi.mock('@/services/api/tasks', () => pmMod.tasksApi())
vi.mock('@/services/api/client', () => pmMod.apiClient())
vi.mock('@/services/pipelineNavigator', () => pmMod.pipelineNavigator())
vi.mock('@/hooks/queries/usePipelineRunsQuery', () => pmMod.pipelineRunsQuery())
vi.mock('@/hooks/queries/useAllTasksQuery', () => pmMod.allTasksQuery())
vi.mock('@/hooks/queries/useLongTermTasksQuery', () => pmMod.longTermTasksQuery())
vi.mock('@/hooks/queries/useSessionsQuery', () => pmMod.sessionsQuery())
vi.mock('@/hooks/queries/useAgentsQuery', () => pmMod.agentsQuery())
vi.mock('@/stores/contextUsageStore', () => pmMod.contextUsageStore())
vi.mock('@/stores/sessionListStore', () => pmMod.sessionListStore())
vi.mock('@/services/api/modes', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useModesRegistry: () => pmSeed.modesRegistry,
}))

/** Radix DropdownMenu 根的渲染/挂载计数面（透传真实根，不改行为） */
const menuRootStats = vi.hoisted(() => ({ renders: 0, mounts: 0, mounted: 0 }))
vi.mock('@/components/ui/dropdown-menu', async (importOriginal) => {
  const [{ useEffect: useRootEffect }, actual] = await Promise.all([
    import('react'),
    importOriginal<typeof DropdownMenuModule>(),
  ])
  const RadixRoot = actual.DropdownMenu
  return {
    ...actual,
    DropdownMenu: (props: ComponentProps<typeof RadixRoot>) => {
      menuRootStats.renders += 1
      useRootEffect(() => {
        menuRootStats.mounts += 1
        menuRootStats.mounted += 1
        return () => {
          menuRootStats.mounted -= 1
        }
      }, [])
      return <RadixRoot {...props} />
    },
  }
})

/** 播种一条管道任务（run + state + 长期任务面各一行） */
function seedPipeline(
  pipelineId: string,
  title: string,
  runStatus: string,
  workspacePath?: string,
): void {
  pmSeed.runs[pipelineId] = {
    pipeline_id: pipelineId,
    run_id: `run-${pipelineId}`,
    thread_id: `th-${pipelineId}`,
    title,
    status: runStatus,
    started_at: '2026-11-19T18:00:00.771+00:00',
  }
  pmSeed.states[pipelineId] = {
    pipeline_id: pipelineId,
    thread_id: `th-${pipelineId}`,
    source: 'memory',
    state: {
      run_status: runStatus,
      ...(workspacePath ? { workspace: workspacePath } : {}),
    },
  }
  pmSeed.tasks.push({ id: `t-${pipelineId}`, title, status: runStatus, pipeline_run_id: pipelineId })
}

/** 全部「⋮」触发按钮（未打开过的入口只有按钮本体在场） */
function allMoreTriggers(): HTMLElement[] {
  return Array.from(document.querySelectorAll<HTMLElement>('button[data-testid^="pipeline-entry-more-"]'))
}

/** 打开某入口菜单并等内容挂载，返回菜单项文案（按 DOM 顺序） */
async function openMenuItems(entryKey: string): Promise<string[]> {
  fireEvent.pointerDown(screen.getByTestId(`pipeline-entry-more-${entryKey}`))
  const menu = await screen.findByRole('menu')
  return within(menu).getAllByRole('menuitem').map((item) => item.textContent ?? '')
}

// ── 面板隐藏/再显示通道：宿主容器 display:none + IntersectionObserver 回调 ──
interface IOInstance {
  cb: IntersectionObserverCallback
  target?: Element
}
let ioInstances: IOInstance[] = []
const OriginalIntersectionObserver = globalThis.IntersectionObserver
class IntersectionObserverStub {
  readonly root = null
  readonly rootMargin = ''
  readonly thresholds: readonly number[] = []
  private readonly inst: IOInstance
  constructor(cb: IntersectionObserverCallback) {
    this.inst = { cb }
    ioInstances.push(this.inst)
  }
  observe(target: Element): void {
    this.inst.target = target
  }
  unobserve(): void {}
  disconnect(): void {
    ioInstances = ioInstances.filter((i) => i !== this.inst)
  }
  takeRecords(): IntersectionObserverEntry[] {
    return []
  }
}
function emitPanelVisibility(isIntersecting: boolean): void {
  for (const io of [...ioInstances]) {
    io.cb(
      [{ isIntersecting, intersectionRatio: isIntersecting ? 1 : 0 } as IntersectionObserverEntry],
      null as unknown as IntersectionObserver,
    )
  }
}
let setHostHidden: Dispatch<SetStateAction<boolean>> | null = null
/** 面板宿主：隐藏 = 容器无盒（生产 = 非激活 tab display:none 保活），组件不卸载 */
function PanelHost() {
  const [hidden, setHidden] = useState(false)
  useEffect(() => {
    setHostHidden = setHidden
  }, [])
  return (
    <div hidden={hidden}>
      <PipelineManagerWidget />
    </div>
  )
}

beforeEach(() => {
  resetPmContainers()
  menuRootStats.renders = 0
  menuRootStats.mounts = 0
  menuRootStats.mounted = 0
  ioInstances = []
  globalThis.IntersectionObserver = IntersectionObserverStub as unknown as typeof IntersectionObserver
})

afterEach(() => {
  globalThis.IntersectionObserver = OriginalIntersectionObserver
  setHostHidden = null
})

describe('「⋮」菜单根懒挂载', () => {
  it('186 条未打开过的入口：Radix DropdownMenu 根渲染/挂载数为 0，触发按钮全量在场', async () => {
    // 两种形态混排（带工作空间的运行中 / 已完成），形态不影响「未打开即零根」
    for (let i = 0; i < 186; i += 1) {
      const running = i % 3 === 0
      seedPipeline(`pipe-lazy-${i}`, `懒挂载任务 ${i}`, running ? 'running' : 'completed', running ? 'D:/ws/lazy' : undefined)
    }
    renderPmAllStatuses(<PipelineManagerWidget />)
    await waitFor(() => expect(allMoreTriggers()).toHaveLength(186))

    expect(menuRootStats.renders).toBe(0)
    expect(menuRootStats.mounted).toBe(0)
    // 触发按钮的无障碍语义与常驻根的 Radix 触发器一致（菜单存在但未展开）
    for (const trigger of allMoreTriggers()) {
      expect(trigger).toHaveAttribute('type', 'button')
      expect(trigger).toHaveAttribute('aria-haspopup', 'menu')
      expect(trigger).toHaveAttribute('aria-expanded', 'false')
      expect(trigger).toHaveAttribute('tabindex', '-1')
    }
  })

  it('只有被打开过的入口挂菜单根，关闭后根常驻本行', async () => {
    seedPipeline('pipe-a', '甲任务', 'completed')
    seedPipeline('pipe-b', '乙任务', 'running')
    renderPmAllStatuses(<PipelineManagerWidget />)
    await screen.findAllByText('甲任务')
    expect(menuRootStats.mounted).toBe(0)

    await openMenuItems('pipe-a')
    expect(menuRootStats.mounted).toBe(1)
    fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('menu')).not.toBeInTheDocument())
    // 关闭后根仍在（该入口后续开合走常驻根），另一入口仍零根
    expect(menuRootStats.mounted).toBe(1)

    await openMenuItems('pipe-b')
    expect(menuRootStats.mounted).toBe(2)
  })

  it.each([
    ['运行中带工作空间', 'running', 'D:/ws/act', ['打开工作空间', '复制管道 ID', '停止（暂停任务）', '删除管道']],
    ['已完成', 'completed', undefined, ['复制管道 ID', '删除管道']],
  ])('%s 入口：首次自举打开与关闭后原生再打开的菜单项逐项一致', async (_shape, runStatus, ws, expected) => {
    seedPipeline('pipe-parity', '对账任务', runStatus, ws)
    renderPmAllStatuses(<PipelineManagerWidget />)
    await screen.findAllByText('对账任务')

    const firstOpen = await openMenuItems('pipe-parity')
    fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('menu')).not.toBeInTheDocument())
    const secondOpen = await openMenuItems('pipe-parity')

    expect(firstOpen).toEqual(expected)
    expect(secondOpen).toEqual(firstOpen)
  })

  it('键盘：聚焦后 Enter 打开，Escape 关闭后焦点回到触发器，ArrowDown 再开', async () => {
    seedPipeline('pipe-kbd', '键盘任务', 'completed')
    renderPmAllStatuses(<PipelineManagerWidget />)
    await screen.findAllByText('键盘任务')

    screen.getByTestId('pipeline-entry-more-pipe-kbd').focus()
    fireEvent.keyDown(screen.getByTestId('pipeline-entry-more-pipe-kbd'), { key: 'Enter' })
    const menu = await screen.findByRole('menu')
    expect(within(menu).getByText('删除管道')).toBeInTheDocument()
    // 自举后触发器已是 Radix 触发器：菜单语义与展开态由其承载
    const openedTrigger = screen.getByTestId('pipeline-entry-more-pipe-kbd')
    expect(openedTrigger).toHaveAttribute('aria-haspopup', 'menu')
    expect(openedTrigger).toHaveAttribute('aria-expanded', 'true')

    fireEvent.keyDown(menu, { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('menu')).not.toBeInTheDocument())
    await waitFor(() => expect(screen.getByTestId('pipeline-entry-more-pipe-kbd')).toHaveFocus())
    expect(screen.getByTestId('pipeline-entry-more-pipe-kbd')).toHaveAttribute('aria-expanded', 'false')

    fireEvent.keyDown(screen.getByTestId('pipeline-entry-more-pipe-kbd'), { key: 'ArrowDown' })
    expect(await screen.findByRole('menu')).toBeInTheDocument()
  })

  it('面板隐藏/再显示：已打开入口的菜单根与详情展开状态不丢，未打开入口仍零根', async () => {
    seedPipeline('pipe-keep', '保留任务', 'completed')
    seedPipeline('pipe-fresh', '未开任务', 'completed')
    renderPmAllStatuses(<PanelHost />)
    await screen.findAllByText('保留任务')

    await openMenuItems('pipe-keep')
    fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('menu')).not.toBeInTheDocument())
    fireEvent.click(withinRow('保留任务').title)
    expect(await screen.findByTestId('pipeline-detail-panel')).toBeInTheDocument()

    act(() => {
      setHostHidden?.(true)
      emitPanelVisibility(false)
    })
    act(() => {
      setHostHidden?.(false)
      emitPanelVisibility(true)
    })

    // 同一个根实例贯穿隐藏/再显示（未重挂），详情面板仍展开，未开入口仍零根
    expect(menuRootStats.mounts).toBe(1)
    expect(menuRootStats.mounted).toBe(1)
    expect(screen.getByTestId('pipeline-detail-panel')).toBeInTheDocument()
    expect(await openMenuItems('pipe-keep')).toEqual(['复制管道 ID', '删除管道'])
    expect(menuRootStats.mounted).toBe(1)
  })
})

/** 按任务名定位行内标题按钮（详情展开入口） */
function withinRow(title: string): { title: HTMLElement } {
  const name = screen.getByText(title)
  const row = name.closest('[data-testid="pipeline-entry-title"]') as HTMLElement | null
  if (!row) throw new Error(`未找到「${title}」的标题按钮`)
  return { title: row }
}
