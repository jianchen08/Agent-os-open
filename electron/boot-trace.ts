// @ci: frontend-test
/**
 * 首屏渲染时间线插桩（观测埋点，WP-M §3.2 / §8 数据缺口①）。
 *
 * 背景：装机实测"导航 → 首帧（FCP）44 s"缺少壳侧时刻可对齐，无法二分
 * 「窗口未被呈现（后台/遮挡/合成器未出帧）」与「首屏仍在工作（分摊在多次
 * 子 1 s 任务里）」两种成因（详见 `docs/working/perf_20261209/WP-M_启动链路
 * 归因.md`）。
 *
 * 本模块在渲染文档内读 `performance.getEntriesByType("navigation")` 与
 * `paint` 条目，格式化为一行落 diag-log；与 `main.ts` 同前缀的壳侧时刻
 * （`win.created` / `ready-to-show` / `win.show` / `dom-ready` /
 * `did-finish-load`）拼出完整时间线。纯观测：取值缺失只按"不可用"留痕，
 * 不虚构数值、不改任何行为。
 *
 * 与 `renderer-heap.ts` 同构（探测脚本注入、解析纯函数、日志 sink 注入），
 * 可在 node 环境直接单测。
 */

import type { HeapProbeTarget } from "./renderer-heap";

/** 渲染文档内执行的探测脚本：取 navigation 与 paint 条目（无则空/ null） */
export const PAINT_TIMING_PROBE_SOURCE = `(() => {
  const nav = performance.getEntriesByType("navigation")[0];
  const paints = performance.getEntriesByType("paint")
    .map((e) => [e.name, Math.round(e.startTime)]);
  return {
    now: Math.round(performance.now()),
    dcl: nav ? Math.round(nav.domContentLoadedEventEnd) : null,
    load: nav ? Math.round(nav.loadEventEnd) : null,
    paints,
  };
})()`;

/** 首屏时间线采样（毫秒，相对渲染文档导航起点） */
export interface PaintTimingSample {
  /** 采样时刻（performance.now） */
  nowMs: number;
  /** DOMContentLoaded 结束时刻；尚未发生（或取值 0）为 null */
  dclMs: number | null;
  /** load 事件结束时刻；尚未发生（或取值 0）为 null */
  loadMs: number | null;
  /** paint 条目（name → startTime），按浏览器登记序 */
  paints: Array<[string, number]>;
}

/** 有限非负数判定（含 0） */
function isNonNegativeFinite(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value >= 0;
}

/**
 * 解析探测回包：`now` 非法 → null（不虚构）；时刻字段 0 视为"尚未发生"归一为
 * null（Chromium 在事件未触发时填 0）；paint 条目逐项校验、非法项丢弃。
 */
export function parsePaintTimingProbe(raw: unknown): PaintTimingSample | null {
  if (raw === null || typeof raw !== "object") return null;
  const record = raw as Record<string, unknown>;
  const now = record.now;
  if (!isNonNegativeFinite(now)) return null;
  const normalizeEventMs = (value: unknown): number | null =>
    isNonNegativeFinite(value) && value > 0 ? value : null;
  const paints: Array<[string, number]> = [];
  if (Array.isArray(record.paints)) {
    for (const entry of record.paints) {
      if (!Array.isArray(entry) || entry.length < 2) continue;
      const [name, start] = entry;
      if (typeof name !== "string" || !isNonNegativeFinite(start)) continue;
      paints.push([name, start]);
    }
  }
  return {
    nowMs: now,
    dclMs: normalizeEventMs(record.dcl),
    loadMs: normalizeEventMs(record.load),
    paints,
  };
}

/** 毫秒字段日志形态（null = 尚未发生） */
function formatMs(value: number | null): string {
  return value === null ? "null" : `${value}ms`;
}

/** 日志行（字段名即查询键：now/dcl/load/paints） */
export function formatBootTracePaintLine(sample: PaintTimingSample): string {
  const paints =
    sample.paints.length === 0
      ? "none"
      : sample.paints.map(([name, start]) => `${name}:${start}`).join(",");
  return (
    `[boot-trace] paint now=${formatMs(sample.nowMs)} ` +
    `dcl=${formatMs(sample.dclMs)} load=${formatMs(sample.loadMs)} paints=${paints}`
  );
}

/** 采样一次（脚本执行异常向上抛，由调用方决定降级留痕） */
export async function samplePaintTiming(
  target: HeapProbeTarget,
): Promise<PaintTimingSample | null> {
  const raw = await target.executeJavaScript(PAINT_TIMING_PROBE_SOURCE);
  return parsePaintTimingProbe(raw);
}
