/**
 * 主窗口状态持久化（位置/尺寸/最大化）。
 *
 * 关闭窗口（收托盘）与退出应用前把当前状态写入 userData/window-state.json，
 * 下次启动恢复，使窗口跨启动记忆位置/尺寸/最大化。存的是「还原态」边界
 * （getNormalBounds）：最大化期间取到的仍是还原后应回到的普通边界，恢复侧
 * 先按普通边界建窗再 maximize，避免把最大化后的边界写死成普通边界。
 *
 * 恢复前做显示器校验与屏幕自适应：
 * - 按最大相交面积选出宿主显示器 workArea；完全屏外或无存档时按 fallback.workArea
 *   钳制尺寸（预留居中边距，极小工作区按 minWidth/minHeight 与工作区下限保护）并
 *   显式居中；
 * - 命中宿主显示器时仅按宿主 workArea 尺寸钳制（不扣居中留边，保留贴边/半屏 Snap
 *   真实宽高），并钳制位置确保标题栏可触达且不挂在屏外；
 * - 档案缺失/损坏/形态不符一律按无存档回落。
 *
 * 本模块不导入 electron：屏幕矩形由调用方传入（main.ts 的 screen），
 * 窗口探针以最小接口注入，纯 Node 环境可单测。
 */
import * as fs from "fs";
import * as path from "path";

export const WINDOW_STATE_FILE = "window-state.json";

/** 存档形态（文件格式，字段全部必填）。 */
export interface SavedWindowState {
  x: number;
  y: number;
  width: number;
  height: number;
  isMaximized: boolean;
}

/** 平面矩形（与 Electron Rectangle 同构，避免依赖 electron 类型）。 */
export interface Rect {
  x: number;
  y: number;
  width: number;
  height: number;
}

/** 窗口探针：BrowserWindow 的最小切面（测试注入替身用）。 */
export interface WindowBoundsProbe {
  getNormalBounds(): Rect;
  isMaximized(): boolean;
}

/** 从目录读窗口状态存档；缺失/不可读/损坏/形态不符返回 null。 */
export function loadWindowState(dir: string): SavedWindowState | null {
  let raw: string;
  try {
    raw = fs.readFileSync(path.join(dir, WINDOW_STATE_FILE), "utf-8");
  } catch {
    return null;
  }
  try {
    return parseSavedWindowState(JSON.parse(raw));
  } catch {
    return null;
  }
}

function parseSavedWindowState(value: unknown): SavedWindowState | null {
  if (typeof value !== "object" || value === null) {
    return null;
  }
  const v = value as Record<string, unknown>;
  const finiteNumber = (x: unknown): x is number =>
    typeof x === "number" && Number.isFinite(x);
  if (
    !finiteNumber(v.x) ||
    !finiteNumber(v.y) ||
    !finiteNumber(v.width) ||
    !finiteNumber(v.height) ||
    v.width <= 0 ||
    v.height <= 0 ||
    typeof v.isMaximized !== "boolean"
  ) {
    return null;
  }
  return {
    x: v.x,
    y: v.y,
    width: v.width,
    height: v.height,
    isMaximized: v.isMaximized,
  };
}

/** 存档写入（同步写，与 auth-session 同一落盘口径）。调用方保证目录存在。 */
export function saveWindowState(dir: string, state: SavedWindowState): void {
  fs.writeFileSync(
    path.join(dir, WINDOW_STATE_FILE),
    JSON.stringify(state),
    "utf-8",
  );
}

/** 从存活窗口捕获当前状态；最大化时 getNormalBounds 即还原态边界。 */
export function captureWindowState(win: WindowBoundsProbe): SavedWindowState {
  const b = win.getNormalBounds();
  return {
    x: b.x,
    y: b.y,
    width: b.width,
    height: b.height,
    isMaximized: win.isMaximized(),
  };
}

/** BrowserWindow 构造选项形态（主进程显式计算 x/y 与尺寸）。 */
export interface RestoredWindowOptions {
  x: number;
  y: number;
  width: number;
  height: number;
  isMaximized: boolean;
}

/** 回落与最小尺寸约束选项（workArea 必填，确保所有路径均可自适应定位）。 */
export interface WindowFallbackOptions {
  width: number;
  height: number;
  workArea: Rect;
  minWidth?: number;
  minHeight?: number;
}

/**
 * 把存档换算成 BrowserWindow 构造选项：
 * - 无存档：按 fallback.workArea 钳制尺寸并显式居中留边，不最大化；
 * - 存档完全落在所有已接显示器之外：丢位置保尺寸（按 fallback.workArea 钳制居中），
 *   保留 isMaximized 标志；
 * - 存档命中显示器：以最大相交面积显示器为宿主 host，尺寸仅按 host.width/height
 *   钳制（不扣居中留边，保留贴边/半屏 Snap 宽高）；y 钳入宿主工作区保证标题栏可触达，
 *   尺寸发生钳制或仅命中单屏时 x 同步钳入宿主工作区防挂屏外，多屏跨放保留跨屏 x。
 */
export function restoredWindowOptions(
  saved: SavedWindowState | null,
  displays: Rect[],
  fallback: WindowFallbackOptions,
): RestoredWindowOptions {
  const minWidth = fallback.minWidth ?? 0;
  const minHeight = fallback.minHeight ?? 0;
  if (saved === null) {
    return centeredOnWorkArea(
      fallback.width,
      fallback.height,
      fallback.workArea,
      minWidth,
      minHeight,
    );
  }
  const bounds: Rect = {
    x: saved.x,
    y: saved.y,
    width: saved.width,
    height: saved.height,
  };
  let host: Rect | undefined;
  let maxOverlapArea = 0;
  let overlappingCount = 0;
  for (const d of displays) {
    const area = intersectionArea(bounds, d);
    if (area > 0) {
      overlappingCount += 1;
      if (area > maxOverlapArea) {
        maxOverlapArea = area;
        host = d;
      }
    }
  }
  if (!host) {
    return {
      ...centeredOnWorkArea(
        bounds.width,
        bounds.height,
        fallback.workArea,
        minWidth,
        minHeight,
      ),
      isMaximized: saved.isMaximized,
    };
  }
  const width = clampRestoredDimension(bounds.width, host.width, minWidth);
  const height = clampRestoredDimension(bounds.height, host.height, minHeight);
  const sizeClamped = width !== bounds.width || height !== bounds.height;
  const y = clamp(bounds.y, host.y, host.y + host.height - height);
  const x =
    sizeClamped || overlappingCount === 1
      ? clamp(bounds.x, host.x, host.x + host.width - width)
      : bounds.x;
  return {
    x,
    y,
    width,
    height,
    isMaximized: saved.isMaximized,
  };
}

/** 回落居中留边：窗口与工作区边缘各留 32px（视觉呼吸空间）。 */
const CENTER_MARGIN_PX = 32;

function clamp(value: number, min: number, max: number): number {
  return Math.min(Math.max(value, min), Math.max(min, max));
}

/** 存档恢复路径尺寸钳制：仅按宿主工作区上限钳制，不扣居中留边。 */
function clampRestoredDimension(
  desired: number,
  available: number,
  minSize: number,
): number {
  const safeAvailable = Math.max(1, available);
  const clamped = Math.min(desired, safeAvailable);
  return Math.max(1, Math.min(safeAvailable, Math.max(minSize, clamped)));
}

/** 居中回落路径尺寸钳制：常规屏预留边距，极小工作区保底不缩 0 且不顶出屏外。 */
function clampCenteredDimension(
  desired: number,
  available: number,
  minSize: number,
): number {
  const safeAvailable = Math.max(1, available);
  const withMargin = safeAvailable - CENTER_MARGIN_PX * 2;
  const upper =
    withMargin > 0
      ? Math.min(safeAvailable, Math.max(withMargin, minSize))
      : safeAvailable;
  return Math.max(
    1,
    Math.min(safeAvailable, Math.max(minSize, Math.min(desired, upper))),
  );
}

/** 按工作区钳制尺寸后显式居中（无存档/屏外回落路径）。 */
function centeredOnWorkArea(
  width: number,
  height: number,
  workArea: Rect,
  minWidth: number,
  minHeight: number,
): RestoredWindowOptions {
  const clampedWidth = clampCenteredDimension(width, workArea.width, minWidth);
  const clampedHeight = clampCenteredDimension(
    height,
    workArea.height,
    minHeight,
  );
  return {
    x:
      workArea.x +
      Math.max(0, Math.round((workArea.width - clampedWidth) / 2)),
    y:
      workArea.y +
      Math.max(0, Math.round((workArea.height - clampedHeight) / 2)),
    width: clampedWidth,
    height: clampedHeight,
    isMaximized: false,
  };
}

function intersectionArea(a: Rect, b: Rect): number {
  const overlapW = Math.min(a.x + a.width, b.x + b.width) - Math.max(a.x, b.x);
  const overlapH =
    Math.min(a.y + a.height, b.y + b.height) - Math.max(a.y, b.y);
  return overlapW > 0 && overlapH > 0 ? overlapW * overlapH : 0;
}
