// @feature: FP-0.2.三 宿主接入 | @ci: frontend-test
/**
 * 主进程侧采样读取器（electron/renderer-probe-readers.ts）单测。
 *
 * 行为契约：
 *  - findRendererPrivateKb：按 OS pid 匹配 AppMetrics 取 privateBytes（KB）；
 *    进程不在表/字段缺失/非法数值 → null（不虚构 0）；
 *  - createDomNodeCountReader：惰性 attach（首读才建会话）、会话常驻复用、
 *    他占调试通道不抢占、attach/sendCommand 失败该拍返回 null 且下次重试、
 *    'detach' 事件后下次读取重建会话；
 *  - wireRendererProbeReaders：executeJavaScript/isDestroyed 原样转发；
 *    getProcessMemoryInfo 按 osPid 供数（OB-1 死键修复：WebContents 无自带
 *    实现，正确源 = getAppMetrics 的 memory.privateBytes）；getDOMCounters
 *    交给 debugger 读取器。
 *
 * 本测试零 electron mock：宿主能力全部经结构性接口注入。
 */

import { describe, expect, it, vi } from "vitest";

import {
  createDomNodeCountReader,
  findRendererPrivateKb,
  wireRendererProbeReaders,
  type AppMetricsLike,
  type DebuggerLike,
} from "../renderer-probe-readers";

describe("findRendererPrivateKb", () => {
  const metrics: AppMetricsLike[] = [
    { pid: 1, memory: { privateBytes: 512 * 1024 } },
    { pid: 4321, memory: { privateBytes: 1500 * 1024 } },
    { pid: 9999, memory: {} },
  ];

  it("matches the renderer os pid and returns privateBytes KB", () => {
    expect(findRendererPrivateKb(metrics, 4321)).toBe(1500 * 1024);
    expect(findRendererPrivateKb(metrics, 1)).toBe(512 * 1024);
  });

  it("returns null when the pid is absent or privateBytes is missing/invalid", () => {
    expect(findRendererPrivateKb(metrics, 2)).toBeNull();
    expect(findRendererPrivateKb(metrics, 9999)).toBeNull();
    expect(findRendererPrivateKb([], 4321)).toBeNull();
    expect(
      findRendererPrivateKb([{ pid: 4321, memory: { privateBytes: -1 } }], 4321),
    ).toBeNull();
    expect(
      findRendererPrivateKb(
        [{ pid: 4321, memory: { privateBytes: Number.NaN } }],
        4321,
      ),
    ).toBeNull();
    expect(
      findRendererPrivateKb([{ pid: 4321, memory: { privateBytes: "5" } }], 4321),
    ).toBeNull();
  });

  it("accepts 0 KB as a valid value (only fabrication is forbidden, not zero)", () => {
    expect(findRendererPrivateKb([{ pid: 4321, memory: { privateBytes: 0 } }], 4321)).toBe(0);
  });
});

/** webContents.debugger 桩：可编程 attach 失败/他占/命令失败/外部 detach */
function makeDebugger() {
  const state = {
    failAttach: false,
    attachedByOther: false,
    failSend: false,
    payload: { counters: [{ name: "node", count: 20104 }] } as unknown,
  };
  const listeners: Array<() => void> = [];
  let selfAttached = false;
  const dbg: DebuggerLike = {
    attach: vi.fn(() => {
      if (state.failAttach) throw new Error("Another debugger is already attached");
      selfAttached = true;
    }),
    sendCommand: vi.fn(async () => {
      if (state.failSend) throw new Error("Debugger is not attached");
      return state.payload;
    }),
    on: vi.fn((_event: string, listener: () => void) => {
      listeners.push(listener);
      return undefined;
    }),
    isAttached: vi.fn(() => selfAttached || state.attachedByOther),
    detach: vi.fn(() => {
      selfAttached = false;
    }),
  };
  return {
    dbg,
    state,
    listeners,
    simulateExternalDetach() {
      selfAttached = false;
      for (const listener of listeners) listener();
    },
  };
}

describe("createDomNodeCountReader", () => {
  it("attaches lazily on first read and reuses the session afterwards", async () => {
    const { dbg, state } = makeDebugger();
    const read = createDomNodeCountReader({ debugger: dbg });

    await expect(read()).resolves.toBe(state.payload);
    await expect(read()).resolves.toBe(state.payload);
    expect(dbg.attach).toHaveBeenCalledTimes(1);
    expect(dbg.sendCommand).toHaveBeenCalledTimes(2);
  });

  it("does not preempt when the debugger is held by someone else", async () => {
    const { dbg, state } = makeDebugger();
    state.attachedByOther = true;
    const read = createDomNodeCountReader({ debugger: dbg });

    await expect(read()).resolves.toBeNull();
    expect(dbg.attach).not.toHaveBeenCalled();
    expect(dbg.sendCommand).not.toHaveBeenCalled();
  });

  it("returns null on attach failure and retries attaching on the next read", async () => {
    const { dbg, state } = makeDebugger();
    state.failAttach = true;
    const read = createDomNodeCountReader({ debugger: dbg });

    await expect(read()).resolves.toBeNull();
    state.failAttach = false;
    await expect(read()).resolves.toBe(state.payload);
    expect(dbg.attach).toHaveBeenCalledTimes(2);
  });

  it("returns null on sendCommand failure and retries the command without re-attaching", async () => {
    const { dbg, state } = makeDebugger();
    const read = createDomNodeCountReader({ debugger: dbg });
    await expect(read()).resolves.toBe(state.payload);

    state.failSend = true;
    await expect(read()).resolves.toBeNull();
    state.failSend = false;
    await expect(read()).resolves.toBe(state.payload);
    // 命令失败≠会话断开：不重 attach（真断开走 'detach' 事件路径）
    expect(dbg.attach).toHaveBeenCalledTimes(1);
    expect(dbg.sendCommand).toHaveBeenCalledTimes(3);
  });

  it("re-attaches after an external detach event", async () => {
    const harness = makeDebugger();
    const read = createDomNodeCountReader({ debugger: harness.dbg });
    await expect(read()).resolves.toBe(harness.state.payload);

    harness.simulateExternalDetach();
    await expect(read()).resolves.toBe(harness.state.payload);
    expect(harness.dbg.attach).toHaveBeenCalledTimes(2);
  });
});

describe("wireRendererProbeReaders", () => {
  function makeSource(metrics: AppMetricsLike[]) {
    const harness = makeDebugger();
    const win = {
      isDestroyed: vi.fn(() => false),
      webContents: {
        executeJavaScript: vi.fn(async (code: string) => ({ ran: code })),
        getOSProcessId: vi.fn(() => 4321),
        debugger: harness.dbg,
      },
    };
    return { harness, win, wrapped: wireRendererProbeReaders(win, { getAppMetrics: () => metrics }) };
  }

  it("forwards executeJavaScript and isDestroyed unchanged", async () => {
    const { win, wrapped } = makeSource([]);
    await expect(wrapped.webContents.executeJavaScript("probe")).resolves.toEqual({
      ran: "probe",
    });
    expect(win.webContents.executeJavaScript).toHaveBeenCalledWith("probe");
    expect(wrapped.isDestroyed()).toBe(false);
    expect(win.isDestroyed).toHaveBeenCalledTimes(1);
  });

  it("supplies renderer private KB from getAppMetrics by os pid (OB-1 dead-key fix)", async () => {
    const { wrapped } = makeSource([
      { pid: 1, memory: { privateBytes: 512 * 1024 } },
      { pid: 4321, memory: { privateBytes: 1500 * 1024 } },
    ]);
    await expect(wrapped.webContents.getProcessMemoryInfo?.()).resolves.toEqual({
      private: 1500 * 1024,
    });
  });

  it("omits private (empty info) when the renderer pid is not in the metrics", async () => {
    const { wrapped } = makeSource([{ pid: 1, memory: { privateBytes: 8 } }]);
    await expect(wrapped.webContents.getProcessMemoryInfo?.()).resolves.toEqual({});
  });

  it("wires getDOMCounters through the debugger reader", async () => {
    const { harness, wrapped } = makeSource([]);
    await expect(wrapped.webContents.getDOMCounters()).resolves.toBe(harness.state.payload);
  });
});
