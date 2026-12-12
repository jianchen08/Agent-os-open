// @ci: frontend-test
/**
 * 首屏渲染时间线插桩（electron/boot-trace.ts）单测。
 *
 * 行为契约：
 *  - 回包解析：`now` 非有限非负数 → null（不虚构）；`dcl`/`load` 的 0
 *    （Chromium 事件未触发时的占位）归一为 null；paint 条目逐项校验、
 *    非法项丢弃；
 *  - 日志行字段名稳定（now/dcl/load/paints），paint 多条目按登记序逗号拼接，
 *    无条目记 none；
 *  - 取样走注入的 executeJavaScript（唯一外部边界），异常向上抛由调用方降级。
 */

import { describe, expect, it } from "vitest";

import {
  PAINT_TIMING_PROBE_SOURCE,
  formatBootTracePaintLine,
  parsePaintTimingProbe,
  samplePaintTiming,
  type PaintTimingSample,
} from "../boot-trace";
import type { HeapProbeTarget } from "../renderer-heap";

const sample: PaintTimingSample = {
  nowMs: 1234,
  dclMs: 800,
  loadMs: 1200,
  paints: [
    ["first-paint", 320],
    ["first-contentful-paint", 340],
  ],
};

describe("parsePaintTimingProbe", () => {
  it("extracts navigation events and paint entries", () => {
    expect(
      parsePaintTimingProbe({
        now: 1234,
        dcl: 800,
        load: 1200,
        paints: [
          ["first-paint", 320],
          ["first-contentful-paint", 340],
        ],
      }),
    ).toEqual(sample);
  });

  it("normalizes zero/missing event markers to null", () => {
    expect(parsePaintTimingProbe({ now: 10, dcl: 0, load: 0, paints: [] })).toEqual({
      nowMs: 10,
      dclMs: null,
      loadMs: null,
      paints: [],
    });
    expect(parsePaintTimingProbe({ now: 10 })).toEqual({
      nowMs: 10,
      dclMs: null,
      loadMs: null,
      paints: [],
    });
  });

  it("rejects payloads without a valid now", () => {
    expect(parsePaintTimingProbe(null)).toBeNull();
    expect(parsePaintTimingProbe(undefined)).toBeNull();
    expect(parsePaintTimingProbe("x")).toBeNull();
    expect(parsePaintTimingProbe({ dcl: 1, load: 2 })).toBeNull();
    expect(parsePaintTimingProbe({ now: -1 })).toBeNull();
    expect(parsePaintTimingProbe({ now: Number.NaN })).toBeNull();
  });

  it("drops malformed paint entries and keeps valid ones", () => {
    expect(
      parsePaintTimingProbe({
        now: 5,
        paints: [["first-paint", 3], ["broken"], ["x", -2], [42, 7], ["ok", 9]],
      }),
    ).toEqual({ nowMs: 5, dclMs: null, loadMs: null, paints: [["first-paint", 3], ["ok", 9]] });
  });
});

describe("formatBootTracePaintLine", () => {
  it("renders stable field names and ordered paints", () => {
    expect(formatBootTracePaintLine(sample)).toBe(
      "[boot-trace] paint now=1234ms dcl=800ms load=1200ms " +
        "paints=first-paint:320,first-contentful-paint:340",
    );
  });

  it("renders nulls and none when events未发生/no paint", () => {
    expect(
      formatBootTracePaintLine({ nowMs: 7, dclMs: null, loadMs: null, paints: [] }),
    ).toBe("[boot-trace] paint now=7ms dcl=null load=null paints=none");
  });
});

describe("samplePaintTiming", () => {
  it("runs the injected probe source and parses the reply", async () => {
    const codes: string[] = [];
    const target: HeapProbeTarget = {
      executeJavaScript: (code: string) => {
        codes.push(code);
        return Promise.resolve({ now: 1, dcl: 0, load: 0, paints: [["first-paint", 1]] });
      },
    };
    await expect(samplePaintTiming(target)).resolves.toEqual({
      nowMs: 1,
      dclMs: null,
      loadMs: null,
      paints: [["first-paint", 1]],
    });
    expect(codes).toEqual([PAINT_TIMING_PROBE_SOURCE]);
  });

  it("rethrows script failures for the caller to degrade", async () => {
    const target: HeapProbeTarget = {
      executeJavaScript: () => Promise.reject(new Error("renderer gone")),
    };
    await expect(samplePaintTiming(target)).rejects.toThrow("renderer gone");
  });
});
