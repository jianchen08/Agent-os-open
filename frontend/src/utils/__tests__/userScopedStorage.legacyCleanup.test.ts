/**
 * @feature: FP-0.2.用户隔离 | @ci: frontend-test
 * 账户命名空间单点 · 遗留键启动回收
 *
 * 契约：无命名空间时代的裸键 / 匿名期键，仅当其后继（同 base 键的账户命名空间
 * 形态）在场时回收；后继缺席即保留（数据仍无替代，不丢）；每次启动执行一次，幂等。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

/** 无命名空间时代的 fileEditorRegistry 裸键 */
const LEGACY_REGISTRY = 'file-editor-registry'
/** 匿名期通知持久化键 */
const LEGACY_ANON_NOTIFICATIONS = 'ag-anon:notification-storage'

/** 登录账户命名空间键（契约形态 ag-u:<userId>:<base>） */
const scoped = (userId: string, base: string) => `ag-u:${userId}:${base}`

const LEGACY_REGISTRY_RAW = '{"old-tab":{"filePath":"legacy.py","content":"legacy"}}'
const LEGACY_NOTIFY_RAW = '{"state":{"notifications":[{"id":"n1"}],"readIds":["n1"]}}'
const REGISTRY_ALPHA = '{"tab-alpha":{"filePath":"alpha.py","content":"alpha"}}'
const NOTIFY_ALPHA = '{"state":{"notifications":[{"id":"a1"}]}}'
const REGISTRY_BETA = '{"tab-beta":{"filePath":"beta.py","content":"beta"}}'
const NOTIFY_BETA = '{"state":{"notifications":[{"id":"b1"}]}}'

/** 启动期身份源：localStorage AUTH_USER（页面刷新恢复路径） */
function signIn(userId: string): void {
  localStorage.setItem('auth_user', JSON.stringify({ id: userId }))
}

/** 模拟一次应用启动：命名空间模块初载 */
async function startup(): Promise<void> {
  vi.resetModules()
  await import('@/utils/userScopedStorage')
}

/** 全量存储快照（键 → 值），用于「除回收外零改动」的整体比对 */
function snapshot(): Map<string, string | null> {
  const out = new Map<string, string | null>()
  for (let i = 0; i < localStorage.length; i++) {
    const key = localStorage.key(i)
    if (key !== null) out.set(key, localStorage.getItem(key))
  }
  return out
}

/** 遗留现场：两个旧键 + alpha 账户的后继键 + beta 账户自己的键 */
function seedLegacyScene(): void {
  localStorage.setItem(LEGACY_REGISTRY, LEGACY_REGISTRY_RAW)
  localStorage.setItem(LEGACY_ANON_NOTIFICATIONS, LEGACY_NOTIFY_RAW)
  localStorage.setItem(scoped('u-alpha', 'file-editor-registry'), REGISTRY_ALPHA)
  localStorage.setItem(scoped('u-alpha', 'notification-storage'), NOTIFY_ALPHA)
  localStorage.setItem(scoped('u-beta', 'file-editor-registry'), REGISTRY_BETA)
  localStorage.setItem(scoped('u-beta', 'notification-storage'), NOTIFY_BETA)
}

beforeEach(() => {
  localStorage.clear()
})

afterEach(() => {
  localStorage.clear()
})

describe('userScopedStorage 遗留键启动回收', () => {
  it('旧键与后继键同时在场 → 启动后旧键被回收，后继键与其他账户键原样', async () => {
    seedLegacyScene()
    signIn('u-alpha')

    await startup()

    expect(localStorage.getItem(LEGACY_REGISTRY)).toBeNull()
    expect(localStorage.getItem(LEGACY_ANON_NOTIFICATIONS)).toBeNull()
    // 后继键与其他账户（beta）的键：逐字节不变
    expect(localStorage.getItem(scoped('u-alpha', 'file-editor-registry'))).toBe(REGISTRY_ALPHA)
    expect(localStorage.getItem(scoped('u-alpha', 'notification-storage'))).toBe(NOTIFY_ALPHA)
    expect(localStorage.getItem(scoped('u-beta', 'file-editor-registry'))).toBe(REGISTRY_BETA)
    expect(localStorage.getItem(scoped('u-beta', 'notification-storage'))).toBe(NOTIFY_BETA)
  })

  it('后继键缺席 → 旧键保留（数据不丢，逐字节不变）', async () => {
    localStorage.setItem(LEGACY_REGISTRY, LEGACY_REGISTRY_RAW)
    localStorage.setItem(LEGACY_ANON_NOTIFICATIONS, LEGACY_NOTIFY_RAW)
    signIn('u-alpha')
    const before = snapshot()

    await startup()

    expect(snapshot()).toEqual(before)
  })

  it('仅一个旧键有后继 → 只回收该键，无后继的旧键保留', async () => {
    localStorage.setItem(LEGACY_REGISTRY, LEGACY_REGISTRY_RAW)
    localStorage.setItem(LEGACY_ANON_NOTIFICATIONS, LEGACY_NOTIFY_RAW)
    // 只有注册表有后继；通知的账户命名空间键缺席
    localStorage.setItem(scoped('u-alpha', 'file-editor-registry'), REGISTRY_ALPHA)
    signIn('u-alpha')

    await startup()

    expect(localStorage.getItem(LEGACY_REGISTRY)).toBeNull()
    expect(localStorage.getItem(LEGACY_ANON_NOTIFICATIONS)).toBe(LEGACY_NOTIFY_RAW)
  })

  // 两组用户区分输入：同一遗留现场，后继归属哪个账户决定回收与否，互不误删
  it.each([
    { actor: 'u-alpha', registryRemoved: true, notifyRemoved: true },
    { actor: 'u-beta', registryRemoved: false, notifyRemoved: false },
  ])(
    '以 $actor 启动：注册表旧键回收=$registryRemoved / 匿名通知旧键回收=$notifyRemoved，他人键不动',
    async ({ actor, registryRemoved, notifyRemoved }) => {
      // 现场只给 alpha 留后继；beta 名下无任何命名空间键
      localStorage.setItem(LEGACY_REGISTRY, LEGACY_REGISTRY_RAW)
      localStorage.setItem(LEGACY_ANON_NOTIFICATIONS, LEGACY_NOTIFY_RAW)
      localStorage.setItem(scoped('u-alpha', 'file-editor-registry'), REGISTRY_ALPHA)
      localStorage.setItem(scoped('u-alpha', 'notification-storage'), NOTIFY_ALPHA)
      signIn(actor)
      const before = snapshot()

      await startup()

      const after = snapshot()
      expect(after.has(LEGACY_REGISTRY)).toBe(!registryRemoved)
      expect(after.has(LEGACY_ANON_NOTIFICATIONS)).toBe(!notifyRemoved)
      // 除旧键回收外零改动：他人（alpha）的键与身份键原样
      const expected = new Map(before)
      if (registryRemoved) expected.delete(LEGACY_REGISTRY)
      if (notifyRemoved) expected.delete(LEGACY_ANON_NOTIFICATIONS)
      expect(after).toEqual(expected)
    },
  )

  it('匿名启动：匿名通知键即现役键（后继为自身）不回收；裸注册表键仅当匿名后继在场才回收', async () => {
    // 输入 A：匿名态无任何后继 → 两个旧键全保留
    localStorage.setItem(LEGACY_REGISTRY, LEGACY_REGISTRY_RAW)
    localStorage.setItem(LEGACY_ANON_NOTIFICATIONS, LEGACY_NOTIFY_RAW)
    const anonOnly = snapshot()

    await startup()

    expect(snapshot()).toEqual(anonOnly)

    // 输入 B：匿名注册表后继在场 → 只回收裸注册表键，匿名通知键仍保留
    localStorage.setItem('ag-anon:file-editor-registry', '{"tab-anon":{"filePath":"anon.py"}}')
    await startup()

    expect(localStorage.getItem(LEGACY_REGISTRY)).toBeNull()
    expect(localStorage.getItem(LEGACY_ANON_NOTIFICATIONS)).toBe(LEGACY_NOTIFY_RAW)
    expect(localStorage.getItem('ag-anon:file-editor-registry')).toBe(
      '{"tab-anon":{"filePath":"anon.py"}}',
    )
  })

  it('重复启动幂等：二次启动不再改动任何键', async () => {
    seedLegacyScene()
    signIn('u-alpha')
    await startup()
    const afterFirst = snapshot()

    await startup()

    expect(snapshot()).toEqual(afterFirst)
  })

  it('回收后注册表仍从账户命名空间键还原（后继数据可用）', async () => {
    seedLegacyScene()
    signIn('u-alpha')
    await startup()

    vi.resetModules()
    const reg = await import('@/stores/fileEditorRegistry')

    expect(localStorage.getItem(LEGACY_REGISTRY)).toBeNull()
    expect(reg.getFileEditorData('tab-alpha')).toMatchObject({ filePath: 'alpha.py' })
    expect(reg.getFileEditorData('old-tab')).toBeUndefined()
  })

  it('localStorage 不可用：启动清理不抛异常（模块可正常加载）', async () => {
    const realWindowLS = Object.getOwnPropertyDescriptor(window, 'localStorage')
    const realGlobalLS = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
    try {
      delete (globalThis as { localStorage?: unknown }).localStorage
      delete (window as unknown as { localStorage?: unknown }).localStorage

      await expect(startup()).resolves.toBeUndefined()
    } finally {
      if (realWindowLS) Object.defineProperty(window, 'localStorage', realWindowLS)
      if (realGlobalLS) Object.defineProperty(globalThis, 'localStorage', realGlobalLS)
    }
  })
})
