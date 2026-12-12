// @feature: FP-0.2.三 宿主接入 | @ci: frontend-test
/**
 * 渲染器 JS 堆周期采样（electron/renderer-heap.ts）单测。
 *
 * 行为契约：
 *  - 回包解析只认 {used,total,limit} 三个有限非负数，其余一律 null（不虚构）；
 *  - 日志行字段名稳定（used/total/limit/used_limit），MB 取整、使用率一位小数；
 *  - 每个周期落一行；窗口已销毁跳过该拍；
 *  - 采样失败/API 缺失只留一条降级说明，持续失败不刷屏，恢复后重新武装；
 *  - stop() 之后不再产生日志。
 *
 * 定时器用虚拟时钟；executeJavaScript 是唯一外部边界（注入桩）。
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  RENDERER_HEAP_PROBE_SOURCE,
  RENDERER_HEAP_SAMPLE_INTERVAL_MS,
  formatRendererHeapLine,
  parseDomNodeCounters,
  parseRendererHeapProbe,
  sampleRendererHeap,
  startRendererHeapSampling,
  type HeapProbeTarget,
  type HeapProbeWindow,
} from "../renderer-heap";

const MB = 1024 * 1024;

describe("parseRendererHeapProbe", () => {
  it("extracts finite non-negative bytes", () => {
    expect(parseRendererHeapProbe({ used: 1, total: 2, limit: 3 })).toEqual({
      usedBytes: 1,
      totalBytes: 2,
      limitBytes: 3,
    });
  });

  it("rejects missing/null/non-numeric/negative/NaN payloads", () => {
    expect(parseRendererHeapProbe(null)).toBeNull();
    expect(parseRendererHeapProbe(undefined)).toBeNull();
    expect(parseRendererHeapProbe("x")).toBeNull();
    expect(parseRendererHeapProbe({ used: 1, total: 2 })).toBeNull();
    expect(parseRendererHeapProbe({ used: "1", total: 2, limit: 3 })).toBeNull();
    expect(parseRendererHeapProbe({ used: -1, total: 2, limit: 3 })).toBeNull();
    expect(
      parseRendererHeapProbe({ used: Number.NaN, total: 2, limit: 3 }),
    ).toBeNull();
  });

  it("accepts optional dom and hidden probe fields", () => {
    expect(
      parseRendererHeapProbe({ used: 1, total: 2, limit: 3, dom: 42, hidden: true }),
    ).toEqual({
      usedBytes: 1,
      totalBytes: 2,
      limitBytes: 3,
      domCount: 42,
      hidden: true,
    });
    expect(
      parseRendererHeapProbe({ used: 1, total: 2, limit: 3, dom: 0, hidden: false }),
    ).toEqual({
      usedBytes: 1,
      totalBytes: 2,
      limitBytes: 3,
      domCount: 0,
      hidden: false,
    });
  });

  it("parses legacy payloads without new fields identically (two contrast groups)", () => {
    // 对照组 1：最小旧行——解析结果只含三个基础键，无新键
    const small = parseRendererHeapProbe({ used: 1, total: 2, limit: 3 });
    expect(small).toEqual({ usedBytes: 1, totalBytes: 2, limitBytes: 3 });
    expect(small).not.toBeNull();
    expect(Object.keys(small ?? {})).toEqual(["usedBytes", "totalBytes", "limitBytes"]);

    // 对照组 2：MB 量级旧行——与改动前契约逐字段一致
    const large = parseRendererHeapProbe({
      used: 512 * MB,
      total: 1024 * MB,
      limit: 2048 * MB,
    });
    expect(large).toEqual({
      usedBytes: 512 * MB,
      totalBytes: 1024 * MB,
      limitBytes: 2048 * MB,
    });
    expect(Object.keys(large ?? {})).toEqual(["usedBytes", "totalBytes", "limitBytes"]);
  });

  it("omits invalid dom/hidden values but keeps the base sample", () => {
    const allInvalid = [
      { used: 1, total: 2, limit: 3, dom: -1, hidden: "yes" },
      { used: 1, total: 2, limit: 3, dom: Number.NaN, hidden: null },
      { used: 1, total: 2, limit: 3, dom: "5" },
      { used: 1, total: 2, limit: 3, hidden: 1 },
    ];
    for (const payload of allInvalid) {
      const parsed = parseRendererHeapProbe(payload);
      expect(parsed).toEqual({ usedBytes: 1, totalBytes: 2, limitBytes: 3 });
      expect(Object.keys(parsed ?? {})).toEqual(["usedBytes", "totalBytes", "limitBytes"]);
    }
    // 单字段无效只省该字段：dom 无效 → hidden 仍保留
    const mixed = parseRendererHeapProbe({ used: 1, total: 2, limit: 3, dom: -1, hidden: true });
    expect(mixed).toEqual({ usedBytes: 1, totalBytes: 2, limitBytes: 3, hidden: true });
    expect(Object.keys(mixed ?? {})).toEqual(["usedBytes", "totalBytes", "limitBytes", "hidden"]);
  });
});

describe("parseDomNodeCounters（R4：CDP Memory.getDOMCounters 回包）", () => {
  it("reads node count from the counters-array protocol shape", () => {
    expect(
      parseDomNodeCounters({
        counters: [
          { name: "node", count: 20104 },
          { name: "detachedNode", count: 3 },
          { name: "jsObject", count: 9 },
        ],
      }),
    ).toBe(20104);
  });

  it("reads node count from the legacy nodes-field protocol shape", () => {
    expect(parseDomNodeCounters({ nodes: 20036, detachedNodes: 1, jsObjects: 8 })).toBe(
      20036,
    );
    expect(parseDomNodeCounters({ nodes: 0 })).toBe(0);
  });

  it("rejects null/non-object payloads (no fabrication)", () => {
    expect(parseDomNodeCounters(null)).toBeNull();
    expect(parseDomNodeCounters(undefined)).toBeNull();
    expect(parseDomNodeCounters("x")).toBeNull();
    expect(parseDomNodeCounters(42)).toBeNull();
  });

  it("rejects counters array without node entry / invalid count / invalid nodes", () => {
    expect(parseDomNodeCounters({ counters: [{ name: "jsObject", count: 9 }] })).toBeNull();
    expect(parseDomNodeCounters({ counters: [{ name: "node" }] })).toBeNull();
    expect(parseDomNodeCounters({ counters: [{ name: "node", count: -1 }] })).toBeNull();
    expect(parseDomNodeCounters({ counters: [{ name: "node", count: "5" }] })).toBeNull();
    expect(parseDomNodeCounters({ counters: "x" })).toBeNull();
    expect(parseDomNodeCounters({ nodes: -1 })).toBeNull();
    expect(parseDomNodeCounters({ nodes: Number.NaN })).toBeNull();
    expect(parseDomNodeCounters({ nodes: "5" })).toBeNull();
    expect(parseDomNodeCounters({})).toBeNull();
  });
});

describe("RENDERER_HEAP_PROBE_SOURCE", () => {
  it("reads DOM element count and document.hidden in the same script", () => {
    expect(RENDERER_HEAP_PROBE_SOURCE).toContain('document.getElementsByTagName("*").length');
    expect(RENDERER_HEAP_PROBE_SOURCE).toContain("document.hidden");
  });
});

describe("formatRendererHeapLine", () => {
  it("renders integer MB and one-decimal usage", () => {
    const line = formatRendererHeapLine({
      usedBytes: 512 * MB,
      totalBytes: 1024 * MB,
      limitBytes: 2048 * MB,
    });
    expect(line).toBe(
      "[renderer-heap] used=512MB total=1024MB limit=2048MB used_limit=25.0%",
    );
  });

  it("degrades usage to ? when limit is zero (no division by zero)", () => {
    const line = formatRendererHeapLine({
      usedBytes: 0,
      totalBytes: 0,
      limitBytes: 0,
    });
    expect(line).toContain("used_limit=?%");
  });

  it("appends dom/hidden/private after the base keys, in that order", () => {
    const line = formatRendererHeapLine({
      usedBytes: 512 * MB,
      totalBytes: 1024 * MB,
      limitBytes: 2048 * MB,
      domCount: 42000,
      hidden: false,
      privateBytes: 1500 * MB,
    });
    expect(line).toBe(
      "[renderer-heap] used=512MB total=1024MB limit=2048MB used_limit=25.0%" +
        " dom=42000 hidden=false private=1500MB",
    );
    expect(line.indexOf("dom=")).toBeGreaterThan(line.indexOf("used_limit="));
    expect(line.indexOf("hidden=")).toBeGreaterThan(line.indexOf("dom="));
    expect(line.indexOf("private=")).toBeGreaterThan(line.indexOf("hidden="));
  });

  it("appends only the fields that are present (legacy rows keep the exact old format)", () => {
    const line = formatRendererHeapLine({
      usedBytes: 512 * MB,
      totalBytes: 1024 * MB,
      limitBytes: 2048 * MB,
      privateBytes: 300 * MB,
    });
    expect(line).toBe(
      "[renderer-heap] used=512MB total=1024MB limit=2048MB used_limit=25.0% private=300MB",
    );
  });

  it("appends domNodes at line end after private, in that order (R4)", () => {
    const line = formatRendererHeapLine({
      usedBytes: 512 * MB,
      totalBytes: 1024 * MB,
      limitBytes: 2048 * MB,
      domCount: 42000,
      hidden: false,
      privateBytes: 1500 * MB,
      domNodeCount: 20104,
    });
    expect(line).toBe(
      "[renderer-heap] used=512MB total=1024MB limit=2048MB used_limit=25.0%" +
        " dom=42000 hidden=false private=1500MB domNodes=20104",
    );
    expect(line.indexOf("domNodes=")).toBeGreaterThan(line.indexOf("private="));
  });

  it("omits domNodes when absent (OB-1 rows keep the exact previous format)", () => {
    const line = formatRendererHeapLine({
      usedBytes: 512 * MB,
      totalBytes: 1024 * MB,
      limitBytes: 2048 * MB,
      domCount: 42000,
      hidden: true,
      privateBytes: 1500 * MB,
    });
    expect(line).toBe(
      "[renderer-heap] used=512MB total=1024MB limit=2048MB used_limit=25.0%" +
        " dom=42000 hidden=true private=1500MB",
    );
    expect(line).not.toContain("domNodes=");
  });
});

describe("sampleRendererHeap", () => {
  it("passes the probe source to the renderer and parses the reply", async () => {
    const target: HeapProbeTarget = {
      executeJavaScript: vi.fn(async () => ({ used: 3, total: 4, limit: 5 })),
    };
    await expect(sampleRendererHeap(target)).resolves.toEqual({
      usedBytes: 3,
      totalBytes: 4,
      limitBytes: 5,
    });
    expect(target.executeJavaScript).toHaveBeenCalledTimes(1);
  });

  it("attaches privateBytes from getProcessMemoryInfo (KB -> bytes)", async () => {
    const target: HeapProbeTarget = {
      executeJavaScript: vi.fn(async () => ({ used: 3, total: 4, limit: 5 })),
      getProcessMemoryInfo: vi.fn(async () => ({ private: 512 * 1024 })),
    };
    const sample = await sampleRendererHeap(target);
    expect(sample).toEqual({
      usedBytes: 3,
      totalBytes: 4,
      limitBytes: 5,
      privateBytes: 512 * MB,
    });
    expect(target.executeJavaScript).toHaveBeenCalledTimes(1);
  });

  it("keeps the sample and drops privateBytes when getProcessMemoryInfo fails", async () => {
    const target: HeapProbeTarget = {
      executeJavaScript: vi.fn(async () => ({ used: 3, total: 4, limit: 5 })),
      getProcessMemoryInfo: vi.fn(async () => {
        throw new Error("renderer process gone");
      }),
    };
    const sample = await sampleRendererHeap(target);
    expect(sample).not.toBeNull();
    expect(sample).toEqual({ usedBytes: 3, totalBytes: 4, limitBytes: 5 });
    expect(Object.keys(sample ?? {})).toEqual(["usedBytes", "totalBytes", "limitBytes"]);
  });

  it("does not call getProcessMemoryInfo when the probe itself fails", async () => {
    const target: HeapProbeTarget = {
      executeJavaScript: vi.fn(async () => null),
      getProcessMemoryInfo: vi.fn(async () => ({ private: 512 * 1024 })),
    };
    await expect(sampleRendererHeap(target)).resolves.toBeNull();
    expect(target.getProcessMemoryInfo).not.toHaveBeenCalled();
  });

  it("attaches domNodeCount from getDOMCounters (R4: CDP payload)", async () => {
    const target: HeapProbeTarget = {
      executeJavaScript: vi.fn(async () => ({ used: 3, total: 4, limit: 5 })),
      getDOMCounters: vi.fn(async () => ({
        counters: [{ name: "node", count: 20104 }],
      })),
    };
    await expect(sampleRendererHeap(target)).resolves.toEqual({
      usedBytes: 3,
      totalBytes: 4,
      limitBytes: 5,
      domNodeCount: 20104,
    });
  });

  it("keeps the sample and drops domNodeCount when getDOMCounters fails or parses empty", async () => {
    const failing: HeapProbeTarget = {
      executeJavaScript: vi.fn(async () => ({ used: 1, total: 2, limit: 3 })),
      getDOMCounters: vi.fn(async () => {
        throw new Error("Another debugger is already attached");
      }),
    };
    const invalid: HeapProbeTarget = {
      executeJavaScript: vi.fn(async () => ({ used: 1, total: 2, limit: 3 })),
      getDOMCounters: vi.fn(async () => ({ nodes: -5 })),
    };
    const noMethod: HeapProbeTarget = {
      executeJavaScript: vi.fn(async () => ({ used: 1, total: 2, limit: 3 })),
    };
    for (const target of [failing, invalid, noMethod]) {
      await expect(sampleRendererHeap(target)).resolves.toEqual({
        usedBytes: 1,
        totalBytes: 2,
        limitBytes: 3,
      });
    }
  });

  it("appends keys in line order: base + dom/hidden + private + domNodeCount (R4)", async () => {
    const target: HeapProbeTarget = {
      executeJavaScript: vi.fn(async () => ({
        used: 1,
        total: 2,
        limit: 3,
        dom: 10,
        hidden: true,
      })),
      getProcessMemoryInfo: vi.fn(async () => ({ private: 4 })),
      getDOMCounters: vi.fn(async () => ({ nodes: 20104 })),
    };
    const sample = await sampleRendererHeap(target);
    expect(Object.keys(sample ?? {})).toEqual([
      "usedBytes",
      "totalBytes",
      "limitBytes",
      "domCount",
      "hidden",
      "privateBytes",
      "domNodeCount",
    ]);
  });
});

describe("startRendererHeapSampling", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  function makeWindow(
    execute: () => Promise<unknown>,
    destroyed = false,
  ): HeapProbeWindow & { executeJavaScript: ReturnType<typeof vi.fn> } {
    const executeJavaScript = vi.fn(execute);
    return {
      isDestroyed: () => destroyed,
      webContents: { executeJavaScript },
      executeJavaScript,
    };
  }

  it("logs one line per interval and stops after stop()", async () => {
    const win = makeWindow(async () => ({
      used: 100 * MB,
      total: 200 * MB,
      limit: 400 * MB,
    }));
    const log = vi.fn();
    const stop = startRendererHeapSampling(win, log);

    await vi.advanceTimersByTimeAsync(RENDERER_HEAP_SAMPLE_INTERVAL_MS);
    expect(log).toHaveBeenCalledTimes(1);
    expect(log).toHaveBeenCalledWith(
      "[renderer-heap] used=100MB total=200MB limit=400MB used_limit=25.0%",
    );

    await vi.advanceTimersByTimeAsync(RENDERER_HEAP_SAMPLE_INTERVAL_MS);
    expect(log).toHaveBeenCalledTimes(2);

    stop();
    await vi.advanceTimersByTimeAsync(RENDERER_HEAP_SAMPLE_INTERVAL_MS * 3);
    expect(log).toHaveBeenCalledTimes(2);
  });

  it("skips the tick when the window is destroyed", async () => {
    const win = makeWindow(async () => ({ used: 1, total: 2, limit: 3 }), true);
    const log = vi.fn();
    startRendererHeapSampling(win, log);

    await vi.advanceTimersByTimeAsync(RENDERER_HEAP_SAMPLE_INTERVAL_MS * 2);
    expect(log).not.toHaveBeenCalled();
    expect(win.executeJavaScript).not.toHaveBeenCalled();
  });

  it("logs a single degraded line while the probe keeps failing, then re-arms on success", async () => {
    let shouldFail = true;
    const win = makeWindow(async () => {
      if (shouldFail) throw new Error("execution context destroyed");
      return { used: 1, total: 2, limit: 3 };
    });
    const log = vi.fn();
    startRendererHeapSampling(win, log);

    await vi.advanceTimersByTimeAsync(RENDERER_HEAP_SAMPLE_INTERVAL_MS);
    expect(log).toHaveBeenCalledTimes(1);
    expect(log.mock.calls[0][0]).toContain("[renderer-heap] 采样失败");

    // 持续失败不再刷屏
    await vi.advanceTimersByTimeAsync(RENDERER_HEAP_SAMPLE_INTERVAL_MS * 2);
    expect(log).toHaveBeenCalledTimes(1);

    // 恢复后正常落行，且后续再次失败会重新留一条降级说明
    shouldFail = false;
    await vi.advanceTimersByTimeAsync(RENDERER_HEAP_SAMPLE_INTERVAL_MS);
    expect(log).toHaveBeenCalledTimes(2);
    expect(log.mock.calls[1][0]).toContain("used=0MB");

    shouldFail = true;
    await vi.advanceTimersByTimeAsync(RENDERER_HEAP_SAMPLE_INTERVAL_MS);
    expect(log).toHaveBeenCalledTimes(3);
    expect(log.mock.calls[2][0]).toContain("[renderer-heap] 采样失败");
  });

  it("logs a single degraded line when performance.memory is unavailable", async () => {
    const win = makeWindow(async () => null);
    const log = vi.fn();
    startRendererHeapSampling(win, log);

    await vi.advanceTimersByTimeAsync(RENDERER_HEAP_SAMPLE_INTERVAL_MS * 2);
    expect(log).toHaveBeenCalledTimes(1);
    expect(log.mock.calls[0][0]).toContain("performance.memory 缺失");
  });

  it("carries dom/hidden/private segments through to the logged line", async () => {
    const win = makeWindow(async () => ({
      used: 100 * MB,
      total: 200 * MB,
      limit: 400 * MB,
      dom: 34897,
      hidden: true,
    }));
    (win.webContents as HeapProbeTarget).getProcessMemoryInfo = vi.fn(
      async () => ({ private: 1500 * 1024 }),
    );
    const log = vi.fn();
    const stop = startRendererHeapSampling(win, log);

    await vi.advanceTimersByTimeAsync(RENDERER_HEAP_SAMPLE_INTERVAL_MS);
    expect(log).toHaveBeenCalledTimes(1);
    expect(log).toHaveBeenCalledWith(
      "[renderer-heap] used=100MB total=200MB limit=400MB used_limit=25.0%" +
        " dom=34897 hidden=true private=1500MB",
    );
    stop();
  });

  it("carries domNodes through to the logged line (R4: mock getDOMCounters)", async () => {
    const win = makeWindow(async () => ({
      used: 100 * MB,
      total: 200 * MB,
      limit: 400 * MB,
      dom: 34897,
      hidden: true,
    }));
    (win.webContents as HeapProbeTarget).getProcessMemoryInfo = vi.fn(
      async () => ({ private: 1500 * 1024 }),
    );
    (win.webContents as HeapProbeTarget).getDOMCounters = vi.fn(
      async () => ({ counters: [{ name: "node", count: 20104 }] }),
    );
    const log = vi.fn();
    const stop = startRendererHeapSampling(win, log);

    await vi.advanceTimersByTimeAsync(RENDERER_HEAP_SAMPLE_INTERVAL_MS);
    expect(log).toHaveBeenCalledTimes(1);
    expect(log).toHaveBeenCalledWith(
      "[renderer-heap] used=100MB total=200MB limit=400MB used_limit=25.0%" +
        " dom=34897 hidden=true private=1500MB domNodes=20104",
    );
    stop();
  });

  it("keeps the OB-1 line format when getDOMCounters fails (domNodes omitted)", async () => {
    const win = makeWindow(async () => ({
      used: 100 * MB,
      total: 200 * MB,
      limit: 400 * MB,
    }));
    (win.webContents as HeapProbeTarget).getDOMCounters = vi.fn(async () => {
      throw new Error("Debugger is not attached");
    });
    const log = vi.fn();
    const stop = startRendererHeapSampling(win, log);

    await vi.advanceTimersByTimeAsync(RENDERER_HEAP_SAMPLE_INTERVAL_MS);
    expect(log).toHaveBeenCalledTimes(1);
    expect(log).toHaveBeenCalledWith(
      "[renderer-heap] used=100MB total=200MB limit=400MB used_limit=25.0%",
    );
    stop();
  });
});
