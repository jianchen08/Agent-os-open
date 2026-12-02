// @feature: FP-0.2.三 宿主接入 | @ci: frontend-test
/**
 * 主窗口状态持久化（window-state.ts）。
 *
 * 行为契约：
 * - 存档读写往返等值；缺失/损坏 JSON/形态不符一律按无存档（null）回落，
 *   任何坏档案不得让启动失败；
 * - 恢复选项：按最大相交面积选择宿主显示器；存档恢复仅按宿主工作区宽高钳制
 *   （不扣居中留边，保留贴边/半屏 Snap 真实尺寸），并确保标题栏可触达且单屏
 *   出界或尺寸钳制时不挂屏外；多屏跨放保留跨屏 x；无存档或完全屏外回落按
 *   fallback.workArea 钳制（含极小工作区下限保护）并显式居中留边；最大化标志透传；
 * - 捕获：最大化窗口存的是还原态边界（getNormalBounds），而非最大化后的边界。
 *
 * 纯 Node 单测：模块不导入 electron，屏幕矩形与窗口探针均为注入值。
 */

import * as fs from "fs";
import * as os from "os";
import * as path from "path";

import { describe, expect, it } from "vitest";

import {
  captureWindowState,
  loadWindowState,
  restoredWindowOptions,
  saveWindowState,
  type Rect,
  type SavedWindowState,
  type WindowBoundsProbe,
} from "../window-state";

/** 1080p 主屏工作区（高 1040 = 扣任务栏）。 */
const DISPLAY_MAIN: Rect = { x: 0, y: 0, width: 1920, height: 1040 };
/** 右侧副屏工作区（2560×1440 扣任务栏，起点 x=1920）。 */
const DISPLAY_RIGHT: Rect = { x: 1920, y: 0, width: 2560, height: 1392 };
/** 左侧负坐标副屏工作区（1080p 扣任务栏，起点 x=-1920）。 */
const DISPLAY_LEFT: Rect = { x: -1920, y: 0, width: 1920, height: 1040 };

function tmpDir(): string {
  return fs.mkdtempSync(path.join(os.tmpdir(), "win-state-"));
}

function state(overrides?: Partial<SavedWindowState>): SavedWindowState {
  return {
    x: 100,
    y: 80,
    width: 1200,
    height: 800,
    isMaximized: false,
    ...overrides,
  };
}

function probe(
  bounds: Rect,
  isMaximized: boolean,
): WindowBoundsProbe {
  return { getNormalBounds: () => bounds, isMaximized: () => isMaximized };
}

describe("loadWindowState：坏档案一律回落 null，不抛错", () => {
  it.each([
    ["目录中无档案", null],
    ["档案不是合法 JSON", "{not json{{"],
    ["JSON 不是对象", "[1,2,3]"],
    ["缺 y 字段", { x: 1, width: 100, height: 100, isMaximized: false }],
    ["width 非数字", { x: 0, y: 0, width: "100", height: 100, isMaximized: false }],
    ["width 非正数", { x: 0, y: 0, width: 0, height: 100, isMaximized: false }],
    ["坐标为 NaN 字面量", { x: "NaN", y: 0, width: 100, height: 100, isMaximized: false }],
    ["isMaximized 非布尔", { x: 0, y: 0, width: 100, height: 100, isMaximized: 1 }],
  ])("%s → null", (_label, content) => {
    const dir = tmpDir();
    if (content !== null) {
      fs.writeFileSync(path.join(dir, "window-state.json"), JSON.stringify(content));
    }
    expect(loadWindowState(dir)).toBeNull();
  });
});

describe("saveWindowState → loadWindowState 往返", () => {
  it.each([
    [state()],
    [
      state({
        x: -1920,
        y: 3000,
        width: 2560,
        height: 1392,
        isMaximized: true,
      }),
    ],
  ])("%j 往返等值", (expected) => {
    const dir = tmpDir();
    saveWindowState(dir, expected);
    expect(loadWindowState(dir)).toEqual(expected);
  });

  it("重复覆写取最后一次（幂等落盘）", () => {
    const dir = tmpDir();
    saveWindowState(dir, state({ x: 10, y: 10 }));
    saveWindowState(dir, state({ x: 20, y: 20 }));
    const loaded = loadWindowState(dir);
    expect(loaded?.x).toBe(20);
    expect(loaded?.y).toBe(20);
  });
});

describe("restoredWindowOptions：显示器校验、最大相交宿主与位置钳制", () => {
  it("存档位置与尺寸均在显示器内 → 原样保留，最大化标志透传", () => {
    const saved = state({ x: 300, y: 200, width: 1440, height: 800, isMaximized: true });
    const restored = restoredWindowOptions(saved, [DISPLAY_MAIN], {
      width: 1200,
      height: 800,
      workArea: DISPLAY_MAIN,
    });
    expect(restored).toEqual({ x: 300, y: 200, width: 1440, height: 800, isMaximized: true });
  });

  it("底部越界（下沿超出宿主工作区）→ y 钳回工作区内，其余保留", () => {
    const saved = state({ x: 300, y: 200, width: 1440, height: 900 });
    const restored = restoredWindowOptions(saved, [DISPLAY_MAIN], {
      width: 1200,
      height: 800,
      workArea: DISPLAY_MAIN,
    });
    expect(restored).toEqual({
      x: 300,
      y: DISPLAY_MAIN.height - 900,
      width: 1440,
      height: 900,
      isMaximized: false,
    });
  });

  it("部分跨界（横跨主屏与右副屏）→ 跨屏位置保留（双屏跨放是用户意图）", () => {
    const saved = state({ x: 1700, y: 100, width: 1200, height: 800 });
    const restored = restoredWindowOptions(saved, [DISPLAY_MAIN, DISPLAY_RIGHT], {
      width: 1200,
      height: 800,
      workArea: DISPLAY_MAIN,
    });
    expect(restored.x).toBe(1700);
    expect(restored.y).toBe(100);
    expect(restored.width).toBe(1200);
    expect(restored.height).toBe(800);
  });

  it("仅剩副屏（主屏已拔）→ 落在副屏内的存档位置保留", () => {
    const saved = state({ x: 2400, y: 120, width: 1000, height: 700 });
    const restored = restoredWindowOptions(saved, [DISPLAY_RIGHT], {
      width: 1200,
      height: 800,
      workArea: DISPLAY_RIGHT,
    });
    expect(restored.x).toBe(2400);
    expect(restored.y).toBe(120);
  });

  it("负坐标副屏：屏内存档原样保留；左/上出界时钳回负坐标宿主工作区内", () => {
    const inside = state({ x: -1700, y: 120, width: 1200, height: 800 });
    expect(
      restoredWindowOptions(inside, [DISPLAY_LEFT, DISPLAY_MAIN], {
        width: 1200,
        height: 800,
        workArea: DISPLAY_MAIN,
      }),
    ).toEqual({ x: -1700, y: 120, width: 1200, height: 800, isMaximized: false });

    const overhang = state({ x: -2500, y: -60, width: 1200, height: 800 });
    const clamped = restoredWindowOptions(overhang, [DISPLAY_LEFT, DISPLAY_MAIN], {
      width: 1200,
      height: 800,
      workArea: DISPLAY_MAIN,
    });
    expect(clamped).toEqual({
      x: DISPLAY_LEFT.x,
      y: DISPLAY_LEFT.y,
      width: 1200,
      height: 800,
      isMaximized: false,
    });
  });

  it("跨屏 1px 微重叠：按最大相交面积选主屏为宿主，不被排列在前的左侧小屏误裁", () => {
    const smallLeft: Rect = { x: -1366, y: 0, width: 1366, height: 728 };
    const saved = state({ x: -1, y: 60, width: 1600, height: 900 });
    const restored = restoredWindowOptions(saved, [smallLeft, DISPLAY_MAIN], {
      width: 1200,
      height: 800,
      workArea: DISPLAY_MAIN,
    });
    expect(restored.width).toBe(1600);
    expect(restored.height).toBe(900);
    expect(restored.x).toBe(-1);
    expect(restored.y).toBe(60);
  });

  it.each([
    ["左半屏 Snap", { x: 0, y: 0, width: 960, height: 1040 }],
    ["右半屏 Snap", { x: 960, y: 0, width: 960, height: 1040 }],
  ])("贴满高度 %s：仅按宿主工作区尺寸钳制，不扣 64px 居中留边", (_label, snap) => {
    const restored = restoredWindowOptions(state(snap), [DISPLAY_MAIN], {
      width: 1200,
      height: 800,
      workArea: DISPLAY_MAIN,
    });
    expect(restored).toEqual({ ...snap, isMaximized: false });
  });

  it("大屏档案迁到小屏：按小屏真实宽高钳制并将位置钳回工作区内（右下角不挂屏外）", () => {
    const small: Rect = { x: 0, y: 0, width: 1366, height: 728 };
    const saved = state({ x: 50, y: 40, width: 1920, height: 1040 });
    const restored = restoredWindowOptions(saved, [small], {
      width: 1200,
      height: 800,
      workArea: small,
    });
    expect(restored).toEqual({
      x: 0,
      y: 0,
      width: small.width,
      height: small.height,
      isMaximized: false,
    });
  });

  it("单屏出界与标题栏越顶：位置钳回宿主边界保证标题栏可触达且不挂屏外", () => {
    const saved = state({ x: 1500, y: -40, width: 1200, height: 800 });
    const restored = restoredWindowOptions(saved, [DISPLAY_MAIN], {
      width: 1200,
      height: 800,
      workArea: DISPLAY_MAIN,
    });
    expect(restored.x).toBe(DISPLAY_MAIN.width - 1200);
    expect(restored.y).toBe(DISPLAY_MAIN.y);
    expect(restored.x + restored.width).toBeLessThanOrEqual(DISPLAY_MAIN.x + DISPLAY_MAIN.width);
    expect(restored.y + restored.height).toBeLessThanOrEqual(DISPLAY_MAIN.y + DISPLAY_MAIN.height);
  });
});

describe("captureWindowState：最大化时存还原态边界", () => {
  it("最大化窗口 → 输出 getNormalBounds（还原态）+ isMaximized=true", () => {
    const captured = captureWindowState(
      probe({ x: 40, y: 30, width: 1280, height: 720 }, true),
    );
    expect(captured).toEqual({
      x: 40,
      y: 30,
      width: 1280,
      height: 720,
      isMaximized: true,
    });
  });

  it("普通窗口 → 边界与最大化标志等值透传", () => {
    const bounds: Rect = { x: -500, y: 600, width: 1000, height: 640 };
    expect(captureWindowState(probe(bounds, false))).toEqual({
      ...bounds,
      isMaximized: false,
    });
  });
});

describe("restoredWindowOptions：居中回落钳制与极小工作区保护", () => {
  const WORK_AREA = DISPLAY_MAIN;
  const MARGIN = 32;

  it("无存档：fallback 在工作区内 → 尺寸原样保留，显式居中", () => {
    const restored = restoredWindowOptions(null, [WORK_AREA], {
      width: 1200,
      height: 800,
      minWidth: 800,
      minHeight: 600,
      workArea: WORK_AREA,
    });
    expect(restored.width).toBe(1200);
    expect(restored.height).toBe(800);
    expect(restored.x).toBe(Math.round((WORK_AREA.width - 1200) / 2));
    expect(restored.y).toBe(Math.round((WORK_AREA.height - 800) / 2));
    expect(restored.isMaximized).toBe(false);
  });

  it("小屏不超出：fallback 高度超出工作区 → 高度钳制、宽度保持，整体居中", () => {
    const small: Rect = { x: 0, y: 0, width: 1366, height: 728 };
    const restored = restoredWindowOptions(null, [small], {
      width: 1200,
      height: 800,
      minWidth: 800,
      minHeight: 600,
      workArea: small,
    });
    expect(restored.width).toBe(1200);
    expect(restored.height).toBe(664);
    expect(restored.x).toBe(83);
    expect(restored.y).toBe(MARGIN);
  });

  it("非原点工作区（右副屏/左负坐标副屏）居中相对该工作区原点", () => {
    const restored = restoredWindowOptions(null, [WORK_AREA, DISPLAY_RIGHT], {
      width: 1200,
      height: 800,
      workArea: DISPLAY_RIGHT,
    });
    expect(restored.x).toBe(
      DISPLAY_RIGHT.x + Math.round((DISPLAY_RIGHT.width - 1200) / 2),
    );
    expect(restored.y).toBe(Math.round((DISPLAY_RIGHT.height - 800) / 2));
  });

  it("存档位置完全屏外 → 丢位置保尺寸，按工作区钳制后显式居中并保留最大化标志", () => {
    const small: Rect = { x: 0, y: 0, width: 1366, height: 728 };
    const saved = state({
      x: 20000,
      y: -30000,
      width: 1920,
      height: 1040,
      isMaximized: true,
    });
    const restored = restoredWindowOptions(saved, [small], {
      width: 1200,
      height: 800,
      workArea: small,
    });
    expect(restored.x).toBe(MARGIN);
    expect(restored.y).toBe(MARGIN);
    expect(restored.width).toBe(small.width - MARGIN * 2);
    expect(restored.height).toBe(small.height - MARGIN * 2);
    expect(restored.isMaximized).toBe(true);
  });

  it.each([
    [
      "800×600 贴合最小尺寸下限",
      { x: 0, y: 0, width: 800, height: 600 },
      { width: 1200, height: 800, minWidth: 800, minHeight: 600 },
      { x: 0, y: 0, width: 800, height: 600 },
    ],
    [
      "800×560 低于最小高度",
      { x: 0, y: 0, width: 800, height: 560 },
      { width: 1200, height: 800, minWidth: 800, minHeight: 600 },
      { x: 0, y: 0, width: 800, height: 560 },
    ],
    [
      "60×40 小于双侧居中留边",
      { x: 100, y: 50, width: 60, height: 40 },
      { width: 1200, height: 800 },
      { x: 100, y: 50, width: 60, height: 40 },
    ],
  ])("极小工作区不缩成 0 且不溢出：%s", (_label, workArea, opts, expected) => {
    const restored = restoredWindowOptions(null, [workArea], {
      ...opts,
      workArea,
    });
    expect(restored).toEqual({ ...expected, isMaximized: false });
    expect(restored.width).toBeGreaterThan(0);
    expect(restored.height).toBeGreaterThan(0);
    expect(restored.x).toBeGreaterThanOrEqual(workArea.x);
    expect(restored.y).toBeGreaterThanOrEqual(workArea.y);
    expect(restored.x + restored.width).toBeLessThanOrEqual(workArea.x + workArea.width);
    expect(restored.y + restored.height).toBeLessThanOrEqual(workArea.y + workArea.height);
  });
});
