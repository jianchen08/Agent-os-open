// @feature: FP-0.2.二 前端持久化内存修复 | @ci: frontend-test
/**
 * 管道消息持久化「持久化 → rehydrate」特征测试（裁剪语义基准）。
 *
 * 契约：落盘再 rehydrate 得到的各管道消息序列，只取决于裁剪规则本身
 * （单管道 250 条 / 总量 100MB LRU / 元数据按保留管道集过滤），与落盘布局无关。
 *
 * 期望值出处（两重，互不替代）：
 * 1. 固化期望（inline snapshot）：由改动前实现（单键快照 =
 *    buildPersistedSnapshot + createDeferredIndexedDbStorage）在改码之前跑出并冻结，
 *    此后任何布局改动都必须复现同一份输出。键序递归排序后冻结——逐字段相等，
 *    不绑定对象键的插入顺序。按管道分键的落盘路径与单键路径在同一批夹具上互比。
 * 2. 基准实现 legacySnapshot（helpers/pipelinePersistenceBaseline.ts）：改动前裁剪
 *    逻辑的逐字冻结副本，只读不改；生产实现在随机状态上必须与它逐字段一致。
 */
import fakeIndexedDB from 'fake-indexeddb'
import { describe, it, expect, vi, afterEach } from 'vitest'
import { buildPersistedSnapshot, _PERSIST_LIMITS } from '@/stores/pipelineMessagePersistence'
import {
  json,
  legacySnapshot,
  overCountState,
  overTotalState,
  overTotalTieState,
  underLimitState,
} from './helpers/pipelinePersistenceBaseline'
import type { Json } from './helpers/pipelinePersistenceBaseline'
import type { PipelineMessageState } from '@/stores/pipelineMessageState'
import type { Message } from '@/types/models'
import type * as indexedDbStorageMod from '@/utils/indexedDbStorage'
import type { StorageValue } from 'zustand/middleware'

// 注入 fake IndexedDB，让 idb-keyval 在 jsdom 下走真实 IndexedDB 路径
;(globalThis as unknown as { indexedDB: unknown }).indexedDB = fakeIndexedDB

// ── 工具 ──────────────────────────────────────────────────────────────

/** 递归按键名排序（逐字段比较不绑定对象键的插入顺序） */
function sortKeys(value: Json): Json {
  if (Array.isArray(value)) return value.map(sortKeys)
  if (value !== null && typeof value === 'object') {
    const out: { [key: string]: Json } = {}
    for (const key of Object.keys(value).sort()) out[key] = sortKeys(value[key])
    return out
  }
  return value
}

/** 固化投影：7 个数据域全量（大夹具把消息体压成单行摘要，避免快照膨胀） */
function project(snapshot: unknown, big: boolean): Json {
  const s = json(snapshot) as {
    activePipelineId: string | null
    pipelines: Json
    pipelineSessionMap: Json
    topCursorsByPipeline: Json
    bottomCursorsByPipeline: Json
    hasMoreOlderByPipeline: Json
    messagesByPipeline: Record<string, Array<{ id: string; content: string }>>
  }
  const summary = (msgs: Array<{ id: string; content: string }>) =>
    msgs.length === 0
      ? ''
      : msgs.map((m) => `${m.id}(${m.content.length})`).join(',')
  return sortKeys({
    activePipelineId: s.activePipelineId,
    pipelines: s.pipelines,
    pipelineSessionMap: s.pipelineSessionMap,
    topCursorsByPipeline: s.topCursorsByPipeline,
    bottomCursorsByPipeline: s.bottomCursorsByPipeline,
    hasMoreOlderByPipeline: s.hasMoreOlderByPipeline,
    messagesByPipeline: Object.fromEntries(
      Object.entries(s.messagesByPipeline).map(([pid, msgs]) => [pid, big ? summary(msgs) : msgs]),
    ),
  })
}

type Layout = 'legacy' | 'partitioned'

/**
 * 各自走一遍「持久化 → rehydrate」（真实 IndexedDB + 真实节流窗 1s）：
 * - legacy：改动前落盘形态 = 单键快照（finalize = buildPersistedSnapshot）；
 * - partitioned：按管道分键（createPipelinePartitionStrategy）。
 */
async function persistThenRead(
  layout: Layout,
  cases: Array<[name: string, state: PipelineMessageState]>,
): Promise<Map<string, StorageValue<PipelineMessageState>>> {
  vi.resetModules()
  const mod: typeof indexedDbStorageMod = await import('@/utils/indexedDbStorage')
  const persistenceMod = await import('@/stores/pipelineMessagePersistence')
  const storage = mod.createDeferredIndexedDbStorage<PipelineMessageState>(
    layout === 'legacy'
      ? (value) => ({
          state: buildPersistedSnapshot(value.state) as unknown as PipelineMessageState,
          version: value.version,
        })
      : undefined,
    layout === 'partitioned' ? persistenceMod.createPipelinePartitionStrategy : null,
  )
  for (const [name, state] of cases) storage.setItem(`${layout}-${name}`, { state, version: 1 })
  await vi.waitFor(
    async () => {
      for (const [name] of cases) expect(await storage.getItem(`${layout}-${name}`)).not.toBeNull()
    },
    { timeout: 15000 },
  )
  const out = new Map<string, StorageValue<PipelineMessageState>>()
  for (const [name] of cases) out.set(name, (await storage.getItem(`${layout}-${name}`))!)
  return out
}

/** 同一批夹具在两条落盘路径上各自「持久化 → rehydrate」的结果 */
async function bothPaths(cases: Array<[name: string, state: PipelineMessageState]>) {
  const legacy = await persistThenRead('legacy', cases)
  const partitioned = await persistThenRead('partitioned', cases)
  return { legacy, partitioned }
}

type SnapshotLike = { messagesByPipeline: Record<string, Message[]> }

const persistedTotalBytes = (snapshot: SnapshotLike) =>
  Object.values(snapshot.messagesByPipeline).reduce((sum, msgs) => sum + JSON.stringify(msgs).length, 0)

const keptPids = (value: StorageValue<PipelineMessageState>) =>
  Object.keys((value.state as unknown as SnapshotLike).messagesByPipeline)

// ── 测试 ──────────────────────────────────────────────────────────────

describe('管道消息持久化特征基准（改动前实现跑出并冻结）', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('夹具 1/2：未超限、单管道超 250 条——持久化再 rehydrate 的 7 个数据域（冻结期望）', async () => {
    const { legacy, partitioned } = await bothPaths([
      ['under-limit', underLimitState()],
      ['over-count', overCountState()],
    ])
    // 分键路径逐字段复现单键路径的输出（未超限夹具比对的是完整消息对象）
    expect(project(partitioned.get('under-limit')!.state, false)).toStrictEqual(
      project(legacy.get('under-limit')!.state, false),
    )
    expect(project(partitioned.get('over-count')!.state, true)).toStrictEqual(
      project(legacy.get('over-count')!.state, true),
    )
    expect(project(legacy.get('under-limit')!.state, false)).toMatchInlineSnapshot(`
      {
        "activePipelineId": "p-main",
        "bottomCursorsByPipeline": {
          "p-main": 3,
          "p-sub": 5,
        },
        "hasMoreOlderByPipeline": {
          "p-main": true,
          "p-sub": false,
        },
        "messagesByPipeline": {
          "p-main": [
            {
              "content": "你好 "引号" \\ 反斜杠 😀 <tag>&amp;</tag> 😀",
              "id": "m1",
              "parentId": null,
              "role": "user",
              "sequence": 1,
              "sessionId": "sess-1",
              "status": "completed",
              "timestamp": "2026-03-01T00:00:01Z",
            },
            {
              "content": "x",
              "id": "m2",
              "metadata": {
                "model": "m",
                "nested": {
                  "a": [
                    null,
                    true,
                    -0.5,
                  ],
                },
              },
              "parentId": null,
              "parts": [
                {
                  "content": "想一想",
                  "sequence": 0,
                  "state": "done",
                  "type": "thinking",
                },
                {
                  "content": "答复",
                  "sequence": 1,
                  "state": "done",
                  "type": "text",
                },
                {
                  "args": {
                    "cmd": "ls",
                  },
                  "callId": "c1",
                  "name": "bash",
                  "result": "ok",
                  "resultData": {
                    "rows": [
                      1,
                      2,
                    ],
                  },
                  "sequence": 2,
                  "state": "done",
                  "type": "tool_call",
                },
              ],
              "role": "assistant",
              "sequence": 2,
              "sessionId": "sess-1",
              "status": "completed",
              "timestamp": "2026-03-01T00:00:02Z",
            },
            {
              "content": "x",
              "id": "m3",
              "parentId": null,
              "role": "assistant",
              "sequence": 3,
              "sessionId": "sess-1",
              "status": "completed",
              "timestamp": "2026-03-01T00:00:03Z",
            },
          ],
          "p-mixed": [
            {
              "content": "x",
              "id": "k2",
              "parentId": null,
              "role": "assistant",
              "sequence": 2,
              "sessionId": "sess-1",
              "status": "completed",
              "timestamp": "2026-03-01T00:00:10Z",
            },
            {
              "content": "x",
              "id": "k10",
              "parentId": null,
              "role": "assistant",
              "sequence": 10,
              "sessionId": "sess-1",
              "status": "completed",
              "timestamp": "2026-03-01T00:00:10Z",
            },
            {
              "content": "部分",
              "id": "k-local",
              "parentId": null,
              "role": "assistant",
              "sessionId": "sess-1",
              "status": "streaming",
              "timestamp": "2026-03-01T00:00:11Z",
            },
          ],
          "p-nometa": [
            {
              "content": "x",
              "id": "x1",
              "parentId": null,
              "role": "assistant",
              "sequence": 1,
              "sessionId": "sess-1",
              "status": "completed",
              "timestamp": "2026-03-01T00:00:01Z",
            },
          ],
          "p-sub": [
            {
              "content": "x",
              "id": "n-c",
              "parentId": null,
              "role": "assistant",
              "sessionId": "sess-1",
              "status": "completed",
              "timestamp": "2026-03-01T00:00:01Z",
            },
            {
              "content": "x",
              "id": "n-a",
              "parentId": null,
              "role": "assistant",
              "sessionId": "sess-1",
              "status": "completed",
              "timestamp": "2026-03-01T00:00:05Z",
            },
            {
              "content": "x",
              "id": "n-b",
              "parentId": null,
              "role": "assistant",
              "sessionId": "sess-1",
              "status": "completed",
              "timestamp": "2026-03-01T00:00:05Z",
            },
          ],
        },
        "pipelineSessionMap": {
          "p-main": "sess-1",
          "p-sub": "sess-2",
        },
        "pipelines": {
          "p-main": {
            "agentName": "小汐",
            "level": 1,
            "parentId": null,
            "pipelineId": "p-main",
            "sessionId": "sess-1",
            "status": "idle",
            "tabId": null,
            "unreadCount": 3,
          },
          "p-sub": {
            "agentName": "小汐",
            "level": 1,
            "parentId": null,
            "pipelineId": "p-sub",
            "sessionId": "sess-1",
            "status": "idle",
            "tabId": null,
            "unreadCount": 0,
          },
        },
        "topCursorsByPipeline": {
          "p-main": 1,
          "p-sub": 0,
        },
      }
    `)
    expect(project(legacy.get('over-count')!.state, true)).toMatchInlineSnapshot(`
      {
        "activePipelineId": "p-big",
        "bottomCursorsByPipeline": {
          "p-big": 300,
          "p-small": 2,
        },
        "hasMoreOlderByPipeline": {
          "p-big": true,
          "p-small": false,
        },
        "messagesByPipeline": {
          "p-big": "b051(1),b052(1),b053(1),b054(1),b055(1),b056(1),b057(1),b058(1),b059(1),b060(1),b061(1),b062(1),b063(1),b064(1),b065(1),b066(1),b067(1),b068(1),b069(1),b070(1),b071(1),b072(1),b073(1),b074(1),b075(1),b076(1),b077(1),b078(1),b079(1),b080(1),b081(1),b082(1),b083(1),b084(1),b085(1),b086(1),b087(1),b088(1),b089(1),b090(1),b091(1),b092(1),b093(1),b094(1),b095(1),b096(1),b097(1),b098(1),b099(1),b100(1),b101(1),b102(1),b103(1),b104(1),b105(1),b106(1),b107(1),b108(1),b109(1),b110(1),b111(1),b112(1),b113(1),b114(1),b115(1),b116(1),b117(1),b118(1),b119(1),b120(1),b121(1),b122(1),b123(1),b124(1),b125(1),b126(1),b127(1),b128(1),b129(1),b130(1),b131(1),b132(1),b133(1),b134(1),b135(1),b136(1),b137(1),b138(1),b139(1),b140(1),b141(1),b142(1),b143(1),b144(1),b145(1),b146(1),b147(1),b148(1),b149(1),b150(1),b151(1),b152(1),b153(1),b154(1),b155(1),b156(1),b157(1),b158(1),b159(1),b160(1),b161(1),b162(1),b163(1),b164(1),b165(1),b166(1),b167(1),b168(1),b169(1),b170(1),b171(1),b172(1),b173(1),b174(1),b175(1),b176(1),b177(1),b178(1),b179(1),b180(1),b181(1),b182(1),b183(1),b184(1),b185(1),b186(1),b187(1),b188(1),b189(1),b190(1),b191(1),b192(1),b193(1),b194(1),b195(1),b196(1),b197(1),b198(1),b199(1),b200(1),b201(1),b202(1),b203(1),b204(1),b205(1),b206(1),b207(1),b208(1),b209(1),b210(1),b211(1),b212(1),b213(1),b214(1),b215(1),b216(1),b217(1),b218(1),b219(1),b220(1),b221(1),b222(1),b223(1),b224(1),b225(1),b226(1),b227(1),b228(1),b229(1),b230(1),b231(1),b232(1),b233(1),b234(1),b235(1),b236(1),b237(1),b238(1),b239(1),b240(1),b241(1),b242(1),b243(1),b244(1),b245(1),b246(1),b247(1),b248(1),b249(1),b250(1),b251(1),b252(1),b253(1),b254(1),b255(1),b256(1),b257(1),b258(1),b259(1),b260(1),b261(1),b262(1),b263(1),b264(1),b265(1),b266(1),b267(1),b268(1),b269(1),b270(1),b271(1),b272(1),b273(1),b274(1),b275(1),b276(1),b277(1),b278(1),b279(1),b280(1),b281(1),b282(1),b283(1),b284(1),b285(1),b286(1),b287(1),b288(1),b289(1),b290(1),b291(1),b292(1),b293(1),b294(1),b295(1),b296(1),b297(1),b298(1),b299(1),b300(1)",
          "p-small": "s1(1),s2(1)",
        },
        "pipelineSessionMap": {
          "p-big": "sess-big",
          "p-small": "sess-small",
        },
        "pipelines": {
          "p-big": {
            "agentName": "小汐",
            "level": 1,
            "parentId": null,
            "pipelineId": "p-big",
            "sessionId": "sess-1",
            "status": "idle",
            "tabId": null,
            "unreadCount": 0,
          },
          "p-small": {
            "agentName": "小汐",
            "level": 1,
            "parentId": null,
            "pipelineId": "p-small",
            "sessionId": "sess-1",
            "status": "idle",
            "tabId": null,
            "unreadCount": 1,
          },
        },
        "topCursorsByPipeline": {
          "p-big": 1,
          "p-small": 1,
        },
      }
    `)
  }, 30000)

  it('夹具 3：总量超 100MB——按 LRU 淘汰到上限内，活跃管道强制保留（冻结期望）', async () => {
    const { legacy, partitioned } = await bothPaths([['over-total', overTotalState()]])
    expect(project(partitioned.get('over-total')!.state, true)).toStrictEqual(
      project(legacy.get('over-total')!.state, true),
    )
    expect(project(legacy.get('over-total')!.state, true)).toMatchInlineSnapshot(`
      {
        "activePipelineId": "pipe-active",
        "bottomCursorsByPipeline": {},
        "hasMoreOlderByPipeline": {},
        "messagesByPipeline": {
          "pipe-active": "a1(41943040)",
          "pipe-new": "n1(41943040)",
        },
        "pipelineSessionMap": {
          "pipe-active": "s",
          "pipe-new": "s",
        },
        "pipelines": {},
        "topCursorsByPipeline": {},
      }
    `)
    // 性质：落盘总量不超上限
    expect(persistedTotalBytes(legacy.get('over-total')!.state as unknown as SnapshotLike)).toBeLessThanOrEqual(
      _PERSIST_LIMITS.maxTotalBytes,
    )
  }, 60000)

  it('夹具 4：活跃时间并列时入选者随状态键序翻转（冻结期望，两组仅键序不同）', async () => {
    const { legacy, partitioned } = await bothPaths([
      ['tie-a-first', overTotalTieState('tie-a-first')],
      ['tie-b-first', overTotalTieState('tie-b-first')],
    ])
    for (const name of ['tie-a-first', 'tie-b-first']) {
      expect(keptPids(partitioned.get(name)!)).toEqual(keptPids(legacy.get(name)!))
    }
    expect(keptPids(legacy.get('tie-a-first')!)).toMatchInlineSnapshot(`
      [
        "fresh",
        "tie-b",
      ]
    `)
    expect(keptPids(legacy.get('tie-b-first')!)).toMatchInlineSnapshot(`
      [
        "fresh",
        "tie-a",
      ]
    `)
    for (const value of [...legacy.values(), ...partitioned.values()]) {
      expect(persistedTotalBytes(value.state as unknown as SnapshotLike)).toBeLessThanOrEqual(
        _PERSIST_LIMITS.maxTotalBytes,
      )
    }
  }, 60000)

  it('全量重算 ≡ 基准实现：夹具 1/2 上逐字段相等', () => {
    for (const state of [underLimitState(), overCountState()]) {
      expect(json(buildPersistedSnapshot(state))).toStrictEqual(json(legacySnapshot(state)))
    }
  })
})
