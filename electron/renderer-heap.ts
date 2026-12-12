/**
 * 渲染器 JS 堆周期采样（观测埋点，2026-11-12 装机渲染进程 1.6GB 排查缺口）。
 *
 * 现有内存面全是**进程级**：mem_watch 采进程 RSS、app:metrics 采
 * workingSet、内核采 mimalloc 统计——渲染器内部 JS 堆此前零采样，长跑增长
 * 只能开 DevTools 手工看，事后无时间序列可回溯。
 *
 * 本模块按固定周期在渲染进程里读 `performance.memory`（Chromium 专有 API），
 * 一行落 diag-log（`userData/logs/electron-main.log`）。采样失败不虚构数值：
 * 连续失败只在首次留一条降级说明，恢复后重新武装——不在日志里刷屏。
 *
 * 观测扩面（OB-1，2026-12-10，依据 =
 * docs/working/perf_20261209/WP-A_渲染进程原生内存取证.md §14.9 P2）：
 *  - 同一条 executeJavaScript 探针顺带取 DOM 元素数（dom）与页面可见性
 *    （hidden），用于把池 A 整片驻留的分钟对上 DOM 规模与前后台；
 *  - 主进程侧补记渲染进程私有提交（private，KB 换算字节落行）：生产接线 =
 *    renderer-probe-readers.ts 经 app.getAppMetrics() 按 osPid 取
 *    memory.privateBytes（Electron 39 的 WebContents 并无自带
 *    getProcessMemoryInfo，OB-1 提交时的假设有误，2026-12-10 订正）；该读取
 *    是主进程直接查 OS，不增加对渲染进程的 IPC 往返；失败/缺失时该键缺省，
 *    不影响既有行。
 *  - 既有键（used/total/limit/used_limit）名与顺序不变，新键只追加在行尾。
 *
 * 观测再扩面（R4，2026-12-10，依据 = 同报告 §15.5 R4）：页面内
 * `performance.getEntriesByType('resource')` 在本机恒为空（§14.4 与三续派
 * 复测双证），资源条目观测无产出，改经 CDP `Memory.getDOMCounters` 记 DOM
 * 节点数（domNodes，取证口径，dom 键的元素数与之互补）；读取通道见
 * renderer-probe-readers.ts（webContents.debugger 惰性会话，调试通道被他占/
 * 读失败时该键缺省，不影响既有行）。
 *
 * 处理函数不 import electron、日志与窗口均注入——可在 node 环境直接单测；
 * 接线（主窗口创建时启动 + 主进程侧读取器装配）在 main.ts，见
 * renderer-probe-readers.ts。
 */

import type { DiagLineSink } from "./renderer-health";

/** 采样周期：60s 与内核 mimalloc 快照同节奏（分钟级足够看出小时级增长） */
export const RENDERER_HEAP_SAMPLE_INTERVAL_MS = 60_000;

/** 渲染器堆采样结果（字节） */
export interface RendererHeapSample {
  /** 已用堆字节（V8 used heap） */
  usedBytes: number;
  /** 已分配堆总量（含未使用的已分配页） */
  totalBytes: number;
  /** 堆上限（V8 old space 上限，Electron 默认约 4GB 量级） */
  limitBytes: number;
  /** DOM 元素节点数（document.getElementsByTagName('*').length；取不到缺省） */
  domCount?: number;
  /** 页面可见性（document.hidden；取不到缺省） */
  hidden?: boolean;
  /** 渲染进程私有提交字节（getProcessMemoryInfo().private，KB 换算；取不到缺省） */
  privateBytes?: number;
  /** DOM 节点数（CDP Memory.getDOMCounters 的 node 计数；取不到缺省） */
  domNodeCount?: number;
}

/** 主进程侧渲染进程内存回包（Electron ProcessMemoryInfo 的消费子集，KB） */
export interface RendererProcessMemoryInfo {
  /** 私有提交（KB）——不与其他进程共享的内存 */
  private?: number;
}

/** 渲染进程内执行的采样脚本：API 缺失返回 null（不猜 0） */
export const RENDERER_HEAP_PROBE_SOURCE = `(() => {
  const m = typeof performance !== "undefined" ? performance.memory : undefined;
  if (!m) return null;
  return {
    used: m.usedJSHeapSize,
    total: m.totalJSHeapSize,
    limit: m.jsHeapSizeLimit,
    dom: document.getElementsByTagName("*").length,
    hidden: document.hidden,
  };
})()`;

/** 采样目标（生产 = renderer-probe-readers.ts 接线的适配面；测试注入桩） */
export interface HeapProbeTarget {
  executeJavaScript(code: string): Promise<unknown>;
  /** 私有提交（KB）；生产经 getAppMetrics 供给，桩缺省时该字段缺省 */
  getProcessMemoryInfo?(): Promise<RendererProcessMemoryInfo>;
  /**
   * CDP Memory.getDOMCounters 原始回包（生产 = renderer-probe-readers.ts 的
   * webContents.debugger 读取器；桩缺省时 domNodes 键缺省）
   */
  getDOMCounters?(): Promise<unknown>;
}

/** 采样窗口（生产 = BrowserWindow；测试注入桩） */
export interface HeapProbeWindow {
  isDestroyed(): boolean;
  webContents: HeapProbeTarget;
}

/** 解析采样脚本回包：结构不符/非有限非负数一律 null（不虚构） */
export function parseRendererHeapProbe(raw: unknown): RendererHeapSample | null {
  if (raw === null || typeof raw !== "object") return null;
  const record = raw as Record<string, unknown>;
  const used = record.used;
  const total = record.total;
  const limit = record.limit;
  if (typeof used !== "number" || typeof total !== "number" || typeof limit !== "number") {
    return null;
  }
  if (
    !Number.isFinite(used) ||
    !Number.isFinite(total) ||
    !Number.isFinite(limit) ||
    used < 0 ||
    total < 0 ||
    limit < 0
  ) {
    return null;
  }
  // 新字段（OB-1）：有效才落键——旧行（历史回包无这些字段）解析结果与改动前一致
  const sample: RendererHeapSample = { usedBytes: used, totalBytes: total, limitBytes: limit };
  const dom = record.dom;
  if (typeof dom === "number" && Number.isFinite(dom) && dom >= 0) {
    sample.domCount = dom;
  }
  if (typeof record.hidden === "boolean") {
    sample.hidden = record.hidden;
  }
  return sample;
}

/** Electron 私有提交（KB）→ 字节；非法值返回 null（不虚构 0） */
function parsePrivateBytes(info: RendererProcessMemoryInfo): number | null {
  const kb = info?.private;
  return typeof kb === "number" && Number.isFinite(kb) && kb >= 0 ? kb * 1024 : null;
}

/**
 * CDP Memory.getDOMCounters 回包 → DOM 节点数；非法值返回 null（不虚构 0）。
 * 兼容两种协议形态：新=`{counters:[{name,count},…]}`（取 name=="node"），
 * 旧=`{nodes,detachedNodes,jsObjects}`；形态不符/字段缺失/非法数值一律 null。
 */
export function parseDomNodeCounters(raw: unknown): number | null {
  if (raw === null || typeof raw !== "object") return null;
  const record = raw as Record<string, unknown>;
  const counters = record.counters;
  if (Array.isArray(counters)) {
    for (const entry of counters) {
      if (entry === null || typeof entry !== "object") continue;
      const item = entry as Record<string, unknown>;
      if (item.name !== "node") continue;
      const count = item.count;
      return typeof count === "number" && Number.isFinite(count) && count >= 0
        ? count
        : null;
    }
    return null;
  }
  const nodes = record.nodes;
  return typeof nodes === "number" && Number.isFinite(nodes) && nodes >= 0 ? nodes : null;
}

/** CDP DOM 节点计数（主进程经 webContents.debugger 读，不加渲染进程往返）。
 * 失败/缺失返回 null——该字段缺省，不影响既有采样行（与 private 同口径）。 */
async function readRendererDomNodeCount(target: HeapProbeTarget): Promise<number | null> {
  if (typeof target.getDOMCounters !== "function") return null;
  try {
    return parseDomNodeCounters(await target.getDOMCounters());
  } catch (err) {
    // 契约降级为"字段缺省"：节点计数读不到不代表堆采样失效，错误经返回值
    // 表现为缺键，既有行照常落盘（不吞栈——与 private 缺省路径同注释口径）
    void err;
    return null;
  }
}

/**
 * 读渲染进程私有提交（主进程直接查 OS，不加渲染进程 IPC 往返）。
 * 失败/缺失返回 null——该字段缺省，不影响既有采样行。
 */
async function readRendererPrivateBytes(target: HeapProbeTarget): Promise<number | null> {
  if (typeof target.getProcessMemoryInfo !== "function") return null;
  try {
    return parsePrivateBytes(await target.getProcessMemoryInfo());
  } catch (err) {
    // 按契约降级为"字段缺省"：私有提交读不到不代表堆采样失效，留注释说明
    // 处理方式（不吞栈——错误经返回值表现为缺键，既有行照常落盘）
    void err;
    return null;
  }
}

/** 采样一次（脚本执行异常向上抛，由调用方决定降级留痕） */
export async function sampleRendererHeap(
  target: HeapProbeTarget,
): Promise<RendererHeapSample | null> {
  const raw = await target.executeJavaScript(RENDERER_HEAP_PROBE_SOURCE);
  const sample = parseRendererHeapProbe(raw);
  if (sample === null) return null;
  const privateBytes = await readRendererPrivateBytes(target);
  if (privateBytes !== null) sample.privateBytes = privateBytes;
  const domNodeCount = await readRendererDomNodeCount(target);
  if (domNodeCount !== null) sample.domNodeCount = domNodeCount;
  return sample;
}

/** 字节 → MB（四舍五入取整；日志只做人读量级，不做精确统计） */
function toMb(bytes: number): number {
  return Math.round(bytes / (1024 * 1024));
}

/** 日志行（字段名即查询键：used/total/limit/used_rate + OB-1 追加 dom/hidden/private + R4 追加 domNodes） */
export function formatRendererHeapLine(sample: RendererHeapSample): string {
  const usagePercent =
    sample.limitBytes > 0
      ? ((sample.usedBytes / sample.limitBytes) * 100).toFixed(1)
      : "?";
  // 既有键名与顺序不变（下游解析脚本依赖）；新键只追加在行尾，取不到不输出
  let line =
    `[renderer-heap] used=${toMb(sample.usedBytes)}MB ` +
    `total=${toMb(sample.totalBytes)}MB limit=${toMb(sample.limitBytes)}MB ` +
    `used_limit=${usagePercent}%`;
  if (sample.domCount !== undefined) line += ` dom=${sample.domCount}`;
  if (sample.hidden !== undefined) line += ` hidden=${sample.hidden ? "true" : "false"}`;
  if (sample.privateBytes !== undefined) line += ` private=${toMb(sample.privateBytes)}MB`;
  if (sample.domNodeCount !== undefined) line += ` domNodes=${sample.domNodeCount}`;
  return line;
}

/**
 * 启动周期采样，返回停止函数。
 *
 * 首拍延后到第一个周期（页面未就绪时 executeJavaScript 会失败，立即首采
 * 只会制造一条假降级）；窗口已销毁则静默跳过该拍。
 */
export function startRendererHeapSampling(
  win: HeapProbeWindow,
  logDiag: DiagLineSink,
  intervalMs: number = RENDERER_HEAP_SAMPLE_INTERVAL_MS,
): () => void {
  let stopped = false;
  let degradedLogged = false;

  const tick = async (): Promise<void> => {
    if (stopped || win.isDestroyed()) return;
    try {
      const sample = await sampleRendererHeap(win.webContents);
      if (sample === null) {
        if (!degradedLogged) {
          degradedLogged = true;
          logDiag("[renderer-heap] 采样不可用：performance.memory 缺失");
        }
        return;
      }
      degradedLogged = false;
      logDiag(formatRendererHeapLine(sample));
    } catch (err) {
      if (!degradedLogged) {
        degradedLogged = true;
        const message = err instanceof Error ? err.message : String(err);
        logDiag(`[renderer-heap] 采样失败: ${message}`);
      }
    }
  };

  const timer = setInterval(() => {
    void tick();
  }, intervalMs);
  // 采样不阻止应用退出（窗口全关后主进程仍可能因托盘存活，定时器不该是
  // 退出与否的决策因素）
  (timer as { unref?: () => void }).unref?.();

  return () => {
    stopped = true;
    clearInterval(timer);
  };
}
