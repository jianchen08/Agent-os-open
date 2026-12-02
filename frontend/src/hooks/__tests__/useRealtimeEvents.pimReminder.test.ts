/**
 * @feature: FP-T12 前端适配（个人助理 direct 日程到点提醒） | @ci frontend-test
 */
import { renderHook } from '@testing-library/react'
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { WS_SERVER_EVENTS } from '@/constants/websocket'
import { useRealtimeEvents } from '@/hooks/useRealtimeEvents'
import { resetSystemNotifierForTest } from '@/lib/systemNotifier'
import { globalWS } from '@/services/websocket/GlobalWebSocket'
import { useNotificationStore } from '@/stores/notificationStore'

const emit = (event: string, frame: unknown) =>
  (globalWS as unknown as { _emit: (e: string, d: unknown) => void })._emit(event, frame)

function setBridge(show: ReturnType<typeof vi.fn> | undefined): void {
  if (show === undefined) {
    delete (window as { electronAPI?: unknown }).electronAPI
    return
  }
  ;(window as { electronAPI?: unknown }).electronAPI = { notification: { show } }
}

describe('useRealtimeEvents: 个人助理 direct 日程提醒（pim_reminder）', () => {
  beforeEach(() => {
    useNotificationStore.getState().clearAll()
    resetSystemNotifierForTest()
    localStorage.removeItem('notification_sound_muted')
  })

  afterEach(() => {
    setBridge(undefined)
  })

  it('词汇契约：PIM_REMINDER 键在且值为 pim_reminder', () => {
    expect(WS_SERVER_EVENTS.PIM_REMINDER).toBe('pim_reminder')
  })

  it.each([
    {
      label: 'todo 带 occurrence + thread_id',
      frame: {
        type: 'pim_reminder',
        data: {
          entity: 'todo',
          item_id: 'todo-42',
          title: '喝水休息',
          occurrence: '2026-12-02 15:00',
          thread_id: 'thread-abc',
        },
      },
      emitCount: 2,
      expectedId: 'pim-reminder-todo-todo-42-2026-12-02 15:00',
      expectedMessageContains: ['喝水休息', '2026-12-02 15:00'],
      expectedThreadId: 'thread-abc',
    },
    {
      label: 'event 无 occurrence + _threadId（实体空白兜底 todo，缺时刻不占永久幂等键）',
      frame: {
        type: 'pim_reminder',
        data: {
          entity: '   ',
          item_id: 'event-7',
          title: '周会',
          _threadId: 'thread-xyz',
        },
      },
      emitCount: 1,
      expectedId: null,
      expectedMessageContains: ['周会'],
      expectedThreadId: 'thread-xyz',
    },
  ])('$label → 入通知中心并触发系统通知', (c) => {
    const show = vi.fn(async () => true)
    setBridge(show)

    const { unmount } = renderHook(() => useRealtimeEvents())
    try {
      for (let i = 0; i < c.emitCount; i += 1) {
        emit('pim_reminder', c.frame)
      }

      const list = useNotificationStore.getState().notifications
      expect(list).toHaveLength(1)
      if (c.expectedId === null) {
        expect(list[0].id.startsWith('pim-reminder-')).toBe(false)
      } else {
        expect(list[0].id).toBe(c.expectedId)
      }
      expect(list[0].title).toBe('日程提醒')
      for (const fragment of c.expectedMessageContains) {
        expect(list[0].message).toContain(fragment)
      }
      expect(list[0].autoDismissMs).toBe(0)
      expect(list[0].sourceLabel).toBe('日程提醒')

      expect(show).toHaveBeenCalledTimes(1)
      expect(show).toHaveBeenCalledWith({
        title: '日程提醒',
        body: list[0].message,
        threadId: c.expectedThreadId,
      })
    } finally {
      unmount()
    }
  })

  it('缺 item_id 或 title → 静默忽略，不入通知中心且不弹系统通知', () => {
    const show = vi.fn(async () => true)
    setBridge(show)

    const { unmount } = renderHook(() => useRealtimeEvents())
    try {
      emit('pim_reminder', { type: 'pim_reminder', data: { title: '无id' } })
      emit('pim_reminder', { type: 'pim_reminder', data: { item_id: 'todo-1', title: '   ' } })
      emit('pim_reminder', { type: 'pim_reminder' })

      expect(useNotificationStore.getState().notifications).toHaveLength(0)
      expect(show).not.toHaveBeenCalled()
    } finally {
      unmount()
    }
  })

  it('性质：同一 item_id 不同 occurrence 是不同到点时刻，不误去重', () => {
    const show = vi.fn(async () => true)
    setBridge(show)

    const { unmount } = renderHook(() => useRealtimeEvents())
    try {
      // item_id 与其他用例错开：clearAll 会把先前用例的通知 id 记入 dismissedIds，
      // 同 id 重投不再回弹（store 既有语义），本用例只考察 occurrence 维度不误去重
      emit('pim_reminder', {
        type: 'pim_reminder',
        data: {
          entity: 'todo',
          item_id: 'todo-prop-1',
          title: '喝水休息',
          occurrence: '2026-12-02 15:00',
        },
      })
      emit('pim_reminder', {
        type: 'pim_reminder',
        data: {
          entity: 'todo',
          item_id: 'todo-prop-1',
          title: '喝水休息',
          occurrence: '2026-12-03 09:30',
        },
      })

      const list = useNotificationStore.getState().notifications
      expect(list).toHaveLength(2)
      expect(new Set(list.map((n) => n.id)).size).toBe(2)
      expect(show).toHaveBeenCalledTimes(2)
    } finally {
      unmount()
    }
  })

  it('性质：无 occurrence 的提醒不携带固定字面量幂等键，后续同类提醒不被永久占死', () => {
    const show = vi.fn(async () => true)
    setBridge(show)

    const { unmount } = renderHook(() => useRealtimeEvents())
    try {
      emit('pim_reminder', {
        type: 'pim_reminder',
        data: { item_id: 'todo-42', title: '第一件事' },
      })
      emit('pim_reminder', {
        type: 'pim_reminder',
        data: { item_id: 'todo-42', title: '第二件事' },
      })

      const list = useNotificationStore.getState().notifications
      expect(list).toHaveLength(2)
      for (const n of list) {
        expect(n.id.startsWith('pim-reminder-')).toBe(false)
      }
      expect(show).toHaveBeenCalledTimes(2)
    } finally {
      unmount()
    }
  })
})
