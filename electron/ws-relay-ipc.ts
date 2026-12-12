/**
 * WS 中继控制面 IPC（自 main.ts 移出，WP-A §15.5 R2 惰性启动，2026-12-10）。
 *
 * 远端内核实时通道中继（2026-10-22）：app:// 源=安全源，安全源发 ws:// 远端
 * 属混合内容 → 渲染层 WS 握手被浏览器拦（fetch/XHR 有 allow-running-insecure-content
 * 放行，WS 不在其列）。主进程起回环 WS 端点代转接；只转发到渲染层显式声明的
 * 当前内核基址（非开放代理）。内核零改动。中继实现见 ws-relay.ts。
 *
 * 惰性启动：**不在 whenReady 急启**——首次中继使用意图（ws:relay:allow /
 * ws:relay:url 任一 IPC）到达时才 startWsRelay。直连场景（内核基址为空）渲染层
 * resolveRelayWsUrl 首行即返回 null、这两个 IPC 一次都不会发出，监听器全程
 * 不存在（WP-A §15.2 T13/T14：装机实测急启监听器整生命周期零客户端）；远端
 * 场景首个 allow IPC 起监听器（回环随机端口绑定，毫秒级），url IPC 本就 await
 * ready 后再回 URL（端口必已分配的既有契约），无竞态。
 *
 * 仅打包态起中继：dev 渲染页是 http://localhost（Vite），直连内核 WS 本就
 * 可用（无混合内容约束），无需中继；测试 import 本模块也不带监听副作用。
 */
import { app, ipcMain } from "electron";

import { startWsRelay, type WsRelayHandle } from "./ws-relay";

let wsRelay: WsRelayHandle | null = null;

/**
 * 取（或按需启动）WS 中继。未打包态恒 null；已启动则复用同一句柄（幂等）。
 */
export function ensureWsRelay(): WsRelayHandle | null {
  if (!app.isPackaged) return null;
  if (wsRelay) return wsRelay;
  wsRelay = startWsRelay();
  wsRelay.ready
    .then((p) => console.info(`[Electron] WS 中继就绪: ws://127.0.0.1:${p}/relay`))
    .catch((err) => console.warn("[Electron] WS 中继启动失败（远端实时通道不可用）:", err));
  return wsRelay;
}

/** 注册中继控制面 IPC（main.ts registerIpcHandlers 内调用一次）。 */
export function registerWsRelayIpc(): void {
  // WS 中继控制面（远端内核实时通道）：
  //  - allow：渲染层声明当前内核基址（中继只转发到它，非开放代理）
  //  - url：取中继 URL（票据/协议版本/补漏游标随行）
  ipcMain.handle("ws:relay:allow", (_event, target: unknown) => {
    ensureWsRelay()?.setAllowedTarget(typeof target === "string" ? target : null);
    return true;
  });
  ipcMain.handle("ws:relay:url", async (_event, params: unknown) => {
    const relay = ensureWsRelay();
    if (!relay) return null;
    await relay.ready.catch(() => 0);
    return relay.buildUrl((params ?? {}) as Record<string, unknown>);
  });
}
