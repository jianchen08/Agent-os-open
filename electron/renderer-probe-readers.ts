/**
 * 渲染器堆采样的主进程侧读取器（renderer-heap.ts 的生产接线，本模块不 import
 * electron 运行时——宿主能力经参数注入，可在 node 环境直接单测）。
 *
 * ① DOM 节点计数（WP-A §15.5 R4 观测项，2026-12-10）：CDP
 * `Memory.getDOMCounters` 的 node 计数是取证口径的 DOM 节点数（WP-A 用它对齐
 * 池 A/V8 笼峰值分钟；页面内 `performance.getEntriesByType('resource')` 在本机
 * 恒为空——§14.4 与三续派复测双证——资源条目观测无产出，改记节点计数）。
 * 通道 = `webContents.debugger`（主进程内唯一能发 CDP 命令的面）。会话惰性
 * 建立——首次读取才 attach，建好后常驻复用（不逐拍拆装）；被动读域（仅
 * Memory.getDOMCounters）对页面零副作用，不碰 Debugger/HeapProfiler 等干预域。
 * 调试通道被他占（如 DevTools 打开）时读取返回 null——renderer-heap 按既有
 * 「取不到缺省」口径不落 domNodes 键，不影响既有行。
 *
 * ② 渲染进程私有提交（OB-1 死键修复，2026-12-10）：Electron 39 的
 * `WebContents` **没有** `getProcessMemoryInfo`（d.ts 与官方文档双证；OB-1
 * 提交时假设其存在，private 键在生产从未落盘）。正确生产源 =
 * `app.getAppMetrics()` 按 `webContents.getOSProcessId()` 匹配渲染进程，取
 * `memory.privateBytes`（KB，win32 提供）。
 */

import type { HeapProbeTarget, HeapProbeWindow, RendererProcessMemoryInfo } from "./renderer-heap";

/** webContents.debugger 的消费子集（Electron.WebContents['debugger'] 满足；
 * attach 为同步风格——失败抛错而非 reject） */
export interface DebuggerLike {
  attach(protocolVersion?: string): void;
  sendCommand(method: string, params?: unknown): Promise<unknown>;
  on(event: string, listener: () => void): unknown;
  isAttached(): boolean;
  detach(): void;
}

/** 读取器返回 CDP 原始回包（形态交给 renderer-heap.parseDomNodeCounters 解析） */
export type DomCountersReader = () => Promise<unknown>;

/** 会提供 debugger 的宿主（生产 = Electron.WebContents） */
export interface DebuggerHost {
  debugger: DebuggerLike;
}

/** 采样窗口输入面（生产 = BrowserWindow；测试注入桩） */
interface ProbeSourceWindow {
  isDestroyed(): boolean;
  webContents: DebuggerHost & {
    executeJavaScript(code: string): Promise<unknown>;
    getOSProcessId(): number;
  };
}

/** app.getAppMetrics() 的消费子集（Electron.ProcessMetric 满足） */
export interface AppMetricsLike {
  pid: number;
  memory: { privateBytes?: number };
}

const CDP_PROTOCOL_VERSION = "1.3";

/**
 * 给采样窗口接上主进程侧读取：返回窗口的 webContents 上多了 getDOMCounters
 * 与可用的 getProcessMemoryInfo（renderer-heap 的 HeapProbeTarget 可选方法），
 * executeJavaScript / isDestroyed 原样转发——探针与日志行的既有取值路径
 * 零改动。
 *
 * getAppMetrics 注入（生产 = () => app.getAppMetrics()）：本模块保持
 * electron-free 以便单测。
 */
export function wireRendererProbeReaders(
  win: ProbeSourceWindow,
  opts: { getAppMetrics(): AppMetricsLike[] },
): HeapProbeWindow {
  const wc = win.webContents;
  const osPid = wc.getOSProcessId();
  const target: HeapProbeTarget = {
    executeJavaScript: (code) => wc.executeJavaScript(code),
    getProcessMemoryInfo: async (): Promise<RendererProcessMemoryInfo> => {
      const kb = findRendererPrivateKb(opts.getAppMetrics(), osPid);
      return kb === null ? {} : { private: kb };
    },
    getDOMCounters: createDomNodeCountReader(wc),
  };
  return {
    isDestroyed: () => win.isDestroyed(),
    webContents: target,
  };
}

/**
 * 创建 DOM 节点计数读取器。会话状态：未 attach → attach 后常驻；被外部
 * detach（'detach' 事件）→ 下次读取重建；attach 失败 → 该拍返回 null、下拍
 * 重试 attach；sendCommand 失败 → 该拍返回 null，会话位不清（命令失败≠会话
 * 断开——真实断开必有 'detach' 事件清位，清位后 isAttached 恒真会把自己误判
 * 成他占）。
 */
export function createDomNodeCountReader(host: DebuggerHost): DomCountersReader {
  const dbg = host.debugger;
  let attached = false;
  dbg.on("detach", () => {
    attached = false;
  });

  return async () => {
    try {
      if (!attached) {
        // 他占调试通道（DevTools 等 isAttached=true 且非本会话）：不抢占，缺省
        if (dbg.isAttached()) return null;
        dbg.attach(CDP_PROTOCOL_VERSION); // 失败同步抛错 → 兜底缺省
        attached = true;
      }
      return await dbg.sendCommand("Memory.getDOMCounters");
    } catch {
      return null;
    }
  };
}

/**
 * 从 app.getAppMetrics() 里按 OS pid 找渲染进程，取私有提交 KB
 * （memory.privateBytes，win32 提供）；进程不在表/字段缺失/非法数值 → null
 * （不虚构 0，renderer-heap 按缺省口径不落键）。
 */
export function findRendererPrivateKb(
  metrics: AppMetricsLike[],
  osPid: number,
): number | null {
  const kb = metrics.find((m) => m.pid === osPid)?.memory.privateBytes;
  return typeof kb === "number" && Number.isFinite(kb) && kb >= 0 ? kb : null;
}
