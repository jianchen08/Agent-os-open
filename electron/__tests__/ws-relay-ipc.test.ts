// @feature: FP-0.2.三 宿主接入 | @ci: frontend-test
/**
 * WS 中继控制面 IPC（electron/ws-relay-ipc.ts）单测——WP-A §15.5 R2 惰性启动。
 *
 * 行为契约：
 *  - 注册（registerWsRelayIpc）本身零副作用：不 startWsRelay，只登记两个
 *    IPC 通道（ws:relay:allow / ws:relay:url）；
 *  - 非空 base_url（远端场景）：首个 allow IPC 才拉起中继并声明目标；
 *    其后 allow/url 复用同一句柄（startWsRelay 全程恰一次）；
 *  - url IPC await ready 后返回 buildUrl 结果（端口必已分配的既有契约）；
 *    ready reject 时降级照常返回（catch(() => 0) 兜底），不向渲染层抛错；
 *  - 未打包态（dev）：allow 返回 true、url 返回 null，中继永不拉起；
 *  - allow 收到非字符串 target → 声明 null（不放行）。
 *
 * electron 与 ws-relay 是本测试 mock 的全部外部边界；startWsRelay 返回桩
 * 句柄，不绑定真实端口。模块级 wsRelay 缓存经 vi.resetModules 每例重置。
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => {
  const state = {
    isPackaged: true,
    startCount: 0,
    port: 45876,
    rejectReady: false,
    allowedTargets: [] as Array<string | null>,
    buildUrlParams: [] as unknown,
  };
  const handlers = new Map<string, (event: unknown, ...args: unknown[]) => unknown>();
  const setAllowedTarget = vi.fn((target: string | null) => {
    state.allowedTargets.push(target);
  });
  const buildUrl = vi.fn((params: unknown) => {
    state.buildUrlParams = params;
    return `ws://127.0.0.1:${state.port}/relay`;
  });
  return { state, handlers, setAllowedTarget, buildUrl };
});

vi.mock("electron", () => ({
  app: {
    get isPackaged() {
      return h.state.isPackaged;
    },
  },
  ipcMain: {
    handle: (channel: string, handler: (event: unknown, ...args: unknown[]) => unknown) => {
      h.handlers.set(channel, handler);
    },
  },
}));

vi.mock("../ws-relay", () => ({
  startWsRelay: vi.fn(() => {
    h.state.startCount += 1;
    return {
      port: h.state.port,
      ready: h.state.rejectReady
        ? Promise.reject(new Error("listen failed"))
        : Promise.resolve(h.state.port),
      setAllowedTarget: h.setAllowedTarget,
      buildUrl: h.buildUrl,
      close: vi.fn(),
    };
  }),
}));

async function loadModule() {
  return import("../ws-relay-ipc");
}

describe("registerWsRelayIpc（WP-A R2 惰性启动）", () => {
  let mod: typeof import("../ws-relay-ipc");

  beforeEach(async () => {
    vi.resetModules();
    vi.spyOn(console, "info").mockImplementation(() => {});
    vi.spyOn(console, "warn").mockImplementation(() => {});
    h.state.isPackaged = true;
    h.state.startCount = 0;
    h.state.rejectReady = false;
    h.state.allowedTargets.length = 0;
    h.state.buildUrlParams = undefined;
    h.handlers.clear();
    h.setAllowedTarget.mockClear();
    h.buildUrl.mockClear();
    mod = await loadModule();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("注册本身零副作用：只登记两个通道，不启动中继", () => {
    mod.registerWsRelayIpc();
    expect([...h.handlers.keys()].sort()).toEqual(["ws:relay:allow", "ws:relay:url"]);
    expect(h.state.startCount).toBe(0);
  });

  it("非空 base_url：首个 allow IPC 拉起中继并声明目标（远端场景正确拉起）", async () => {
    mod.registerWsRelayIpc();
    const allow = h.handlers.get("ws:relay:allow")!;
    const base = "http://10.0.0.8:9101";

    expect(allow(null, base)).toBe(true);
    expect(h.state.startCount).toBe(1);
    expect(h.setAllowedTarget).toHaveBeenCalledTimes(1);
    expect(h.state.allowedTargets).toEqual([base]);
  });

  it("allow→url 序列：url await ready 后取到中继 URL，句柄幂等（startWsRelay 全程一次）", async () => {
    mod.registerWsRelayIpc();
    const base = "https://kernel.example.com";
    h.handlers.get("ws:relay:allow")!(null, base);

    const url = h.handlers.get("ws:relay:url")!;
    await expect(url(null, { target: base, ticket: "tk", version: "1", last_sequence: 7 })).resolves.toBe(
      `ws://127.0.0.1:${h.state.port}/relay`,
    );
    expect(h.buildUrl).toHaveBeenCalledTimes(1);
    expect(h.state.buildUrlParams).toEqual({
      target: base,
      ticket: "tk",
      version: "1",
      last_sequence: 7,
    });

    // 复用：二次 allow 不再 startWsRelay
    h.handlers.get("ws:relay:allow")!(null, base);
    expect(h.state.startCount).toBe(1);
    expect(h.setAllowedTarget).toHaveBeenCalledTimes(2);
  });

  it("ready reject 时 url 照常返回 buildUrl 结果（catch 兜底，不向渲染层抛错）", async () => {
    h.state.rejectReady = true;
    mod.registerWsRelayIpc();
    h.handlers.get("ws:relay:allow")!(null, "http://10.0.0.8:9101");

    await expect(h.handlers.get("ws:relay:url")!(null, { target: "http://10.0.0.8:9101", ticket: "t" })).resolves.toBe(
      `ws://127.0.0.1:${h.state.port}/relay`,
    );
    expect(console.warn).toHaveBeenCalledWith(
      "[Electron] WS 中继启动失败（远端实时通道不可用）:",
      expect.any(Error),
    );
  });

  it("未打包态（dev）：allow/url 都不拉起中继（url 返回 null、目标不声明）", async () => {
    h.state.isPackaged = false;
    mod.registerWsRelayIpc();

    expect(h.handlers.get("ws:relay:allow")!(null, "http://10.0.0.8:9101")).toBe(true);
    await expect(h.handlers.get("ws:relay:url")!(null, { target: "http://10.0.0.8:9101", ticket: "t" })).resolves.toBeNull();
    expect(h.state.startCount).toBe(0);
    expect(h.setAllowedTarget).not.toHaveBeenCalled();
    expect(h.buildUrl).not.toHaveBeenCalled();
  });

  it("allow 非字符串 target → 声明 null（不放行）", () => {
    mod.registerWsRelayIpc();
    expect(h.handlers.get("ws:relay:allow")!(null, 42)).toBe(true);
    expect(h.state.allowedTargets).toEqual([null]);
  });
});
