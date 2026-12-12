// @ci: frontend-test
/**
 * kernel-manager 纯函数层单测（node 环境，不触碰 Electron 运行时）。
 *
 * 覆盖口径：断行为（输入→输出），fetch 仅 mock 外部边界（内核 HTTP 端点）；
 * 时序用真实定时器 + 注入的可调小延迟，不用零延迟 mock。
 * spawn/taskkill 副作用层由打包件手工验收清单覆盖（见 ADR 验收节）。
 */

import * as path from "path";

import { describe, expect, it, vi } from "vitest";

import * as fs from "fs";
import * as os from "os";

// electron 包在 ELECTRON_SKIP_BINARY_DOWNLOAD=1 的 CI 环境 require 即抛
// （index.js 顶层自检二进制路径）；本套件是 node 纯函数层，依赖链上的
// auth-session 经空对象桩落 safeStorage=null → 文件内建回退密码学。
vi.mock("electron", () => ({}));

import {
  KERNEL_DEFAULT_PORT,
  KERNEL_HEALTH_URL,
  KERNEL_PORT,
  KERNEL_RESTART_DELAYS_MS,
  KERNEL_RESTART_STABLE_MS,
  DEV_KERNEL_PORT,
  KernelMissingError,
  KernelPortBusyError,
  buildDevInstanceConfigYaml,
  buildDevKernelEnv,
  buildKernelEnv,
  devPluginRoots,
  ensurePackagedKernelRunning,
  INSTANCE_CONFIG_ENV,
  INSTANCE_CONFIG_FILENAME,
  kernelResourcePaths,
  planKernelRestart,
  probeKernelHealth,
  resolveKernelPort,
  resolvePackagedConfigRootDir,
  resolvePackagedConfigUsersDir,
  resolvePackagedDbPath,
  resolveTokenSecret,
  seedConfigTree,
  shutdownManagedKernel,
  waitForKernelHealth,
  writeDevInstanceConfig,
  type DevInstanceConfig,
} from "../kernel-manager";

describe("kernelResourcePaths", () => {
  // 布局契约以 path.relative 断言（不硬编码分隔符，测试主机分隔符不影响）
  it("win32：内核 exe 带 .exe 后缀，工作目录/插件/配置指向 resources 布局", () => {
    const p = kernelResourcePaths("C:\\app\\resources", "win32");
    expect(path.basename(p.kernelExe)).toBe("agentos-kernel.exe");
    expect(path.relative("C:\\app\\resources", p.kernelExe)).toBe(
      path.join("kernel", "agentos-kernel.exe"),
    );
    expect(path.relative("C:\\app\\resources", p.kernelDir)).toBe("kernel");
    expect(path.relative("C:\\app\\resources", p.pluginsDir)).toBe(
      path.join("plugins", "shared"),
    );
    expect(path.relative("C:\\app\\resources", p.configRoot)).toBe("config");
    // MXC 执行器随包位（extraResources: build/mxc-runtime → resources/mxc）
    expect(p.mxcExe).toBeDefined();
    expect(path.relative("C:\\app\\resources", p.mxcExe as string)).toBe(
      path.join("mxc", "x64", "wxc-exec.exe"),
    );
  });

  it("linux/darwin：内核 exe 为无扩展名占位名（与 extraResources unix 产物名同口径）", () => {
    for (const platform of ["linux", "darwin"] as const) {
      const p = kernelResourcePaths("/opt/app/resources", platform);
      expect(path.basename(p.kernelExe)).toBe("agentos-kernel");
      expect(path.relative("/opt/app/resources", p.kernelExe)).toBe(
        path.join("kernel", "agentos-kernel"),
      );
      // MXC 是 Windows 专属后端，非 Windows 不注入执行器
      expect(p.mxcExe).toBeUndefined();
    }
  });

  it("性质：所有路径都落在 resourcesPath 之内（两平台）", () => {
    for (const [root, platform] of [
      ["C:\\app\\resources", "win32"],
      ["/opt/app/resources", "linux"],
    ] as const) {
      const p = kernelResourcePaths(root, platform);
      for (const v of [p.kernelExe, p.kernelDir, p.pluginsDir, p.configRoot]) {
        const rel = path.relative(root, v);
        expect(rel).not.toBe("");
        expect(rel.startsWith("..")).toBe(false);
      }
    }
  });
});

describe("buildKernelEnv", () => {
  const paths = kernelResourcePaths("C:\\app\\resources", "win32");

  it("空白基座：写入绑定面/插件根/配置根/venv 自愈/空闲回收等变量", () => {
    const env = buildKernelEnv({}, paths);
    expect(env.AGENTOS_BIND).toBe("127.0.0.1");
    expect(env.AGENTOS_PLUGINS_DIR).toBe(paths.pluginsDir);
    expect(env.AGENTOS_CONFIG_ROOT).toBe(paths.configRoot);
    expect(env.AGENTOS_PLUGIN_IDLE_TIMEOUT_SECS).toBe("300");
  });

  it("双源裁决 env 已退役：不再注入 AGENTOS_PLUGIN_SOURCE_PRIORITY（ADR 2026-11-07 §2.5）", () => {
    const env = buildKernelEnv({}, paths);
    expect(env.AGENTOS_PLUGIN_SOURCE_PRIORITY).toBeUndefined();
    // ambient 残留值经 base 原样透传（本文件通用继承语义）——内核侧读者已
    // 随裁决退役整体删除，透传值无消费面，无害。
    const legacy = buildKernelEnv({ AGENTOS_PLUGIN_SOURCE_PRIORITY: "builtin" }, paths);
    expect(legacy.AGENTOS_PLUGIN_SOURCE_PRIORITY).toBe("builtin");
  });

  it("AGENTOS_KERNEL_PORT 钉为解析端口：ambient 值不致内核监听与探测分叉", () => {
    const env = buildKernelEnv({ AGENTOS_KERNEL_PORT: "1" }, paths);
    expect(env.AGENTOS_KERNEL_PORT).toBe(String(KERNEL_PORT));
  });

  it("MXC 执行器注入：随包路径下发，ambient 显式设置优先", () => {
    const env = buildKernelEnv({}, paths);
    expect(env.AGENTOS_MXC_EXECUTOR).toBe(paths.mxcExe);
    const pinned = buildKernelEnv(
      { AGENTOS_MXC_EXECUTOR: "D:\\custom\\wxc-exec.exe" },
      paths,
    );
    expect(pinned.AGENTOS_MXC_EXECUTOR).toBe("D:\\custom\\wxc-exec.exe");
  });

  it("保留基座既有变量（Windows 子进程需要 SystemRoot 等）", () => {
    const env = buildKernelEnv({ SystemRoot: "C:\\Windows", PATH: "X" }, paths);
    expect(env.SystemRoot).toBe("C:\\Windows");
    expect(env.PATH).toBe("X");
  });

  it("打包确定性：ambient 的 AGENTOS_BIND 被覆盖为 127.0.0.1（不继承外部值）", () => {
    for (const ambient of ["0.0.0.0", "192.168.1.9"]) {
      const env = buildKernelEnv({ AGENTOS_BIND: ambient }, paths);
      expect(env.AGENTOS_BIND).toBe("127.0.0.1");
    }
  });

  it("性质：不修改传入的 base 对象", () => {
    const base: Record<string, string> = { A: "1" };
    buildKernelEnv(base, paths);
    expect(base).toEqual({ A: "1" });
  });
});

describe("probeKernelHealth", () => {
  it("200 → true，且探测的是内核 /health 端点", async () => {
    const calls: string[] = [];
    const fetchImpl = (async (url: string) => {
      calls.push(String(url));
      return new Response("{}", { status: 200 });
    }) as typeof fetch;
    await expect(probeKernelHealth(fetchImpl)).resolves.toBe(true);
    expect(calls).toEqual([KERNEL_HEALTH_URL]);
  });

  it("非 200 → false（404/500 两档区分输入）", async () => {
    for (const status of [404, 500]) {
      const fetchImpl = (async () =>
        new Response("err", { status })) as typeof fetch;
      await expect(probeKernelHealth(fetchImpl)).resolves.toBe(false);
    }
  });

  it("网络异常（连接拒绝）→ false 而非抛出", async () => {
    const fetchImpl = (async () => {
      throw new Error("ECONNREFUSED");
    }) as typeof fetch;
    await expect(probeKernelHealth(fetchImpl)).resolves.toBe(false);
  });

  it("默认探测 URL 钉在 127.0.0.1:<解析端口>/health（与内核 spawn/app:// 回源同源）", () => {
    expect(KERNEL_HEALTH_URL).toBe(`http://127.0.0.1:${KERNEL_PORT}/health`);
  });
});

describe("waitForKernelHealth", () => {
  it("探测翻转后返回 true（真实小间隔轮询）", async () => {
    let calls = 0;
    const probe = async (): Promise<boolean> => {
      calls += 1;
      return calls >= 3;
    };
    await expect(
      waitForKernelHealth(probe, { intervalMs: 5, timeoutMs: 2000 }),
    ).resolves.toBe(true);
    expect(calls).toBeGreaterThanOrEqual(3);
  });

  it("超时未就绪返回 false（不抛出、不无限等待，耗时不少于 timeoutMs）", async () => {
    const probe = async (): Promise<boolean> => false;
    const start = Date.now();
    await expect(
      waitForKernelHealth(probe, { intervalMs: 10, timeoutMs: 80 }),
    ).resolves.toBe(false);
    expect(Date.now() - start).toBeGreaterThanOrEqual(80);
  });
});

describe("KernelMissingError", () => {
  it("是 Error，消息带缺失路径与重装指引（fail-closed 语义可读）", () => {
    const err = new KernelMissingError("C:\\r\\kernel\\agentos-kernel.exe");
    expect(err).toBeInstanceOf(Error);
    expect(err.message).toContain("agentos-kernel.exe");
    expect(err.message).toContain("重新安装");
    expect(err.name).toBe("KernelMissingError");
  });
});

describe("ensurePackagedKernelRunning", () => {
  /** 造一个「内核 exe 存在」的临时 resources 布局 */
  const makeFakeResources = (): string => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "km-test-"));
    const exeName =
      process.platform === "win32" ? "agentos-kernel.exe" : "agentos-kernel";
    const exe = path.join(dir, "kernel", exeName);
    fs.mkdirSync(path.dirname(exe), { recursive: true });
    fs.writeFileSync(exe, "");
    return dir;
  };

  it("解析端口被外部内核占用 → KernelPortBusyError（fail-closed，绝不连接外部内核）", async () => {
    const dir = makeFakeResources();
    try {
      await expect(
        ensurePackagedKernelRunning({
          resourcesPath: dir,
          probe: async () => true,
        }),
      ).rejects.toMatchObject({ name: "KernelPortBusyError" });
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("占用报错消息含端口号与「先关闭占用者」指引（可读 fail-closed）", async () => {
    const dir = makeFakeResources();
    try {
      await expect(
        ensurePackagedKernelRunning({
          resourcesPath: dir,
          probe: async () => true,
        }),
      ).rejects.toThrow(new RegExp(`${KERNEL_PORT}.*关闭.*占用`, "s"));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("KernelPortBusyError 是独立错误类型（main 侧可与其他失败区分呈现）", () => {
    const err = new KernelPortBusyError(9101);
    expect(err).toBeInstanceOf(Error);
    expect(err.name).toBe("KernelPortBusyError");
    expect(err.message).toContain("9101");
  });

  /** 造一个「spawn 成功但立即退出」的内核 exe（win=cmd 副本，unix=/bin/true 副本；
   *  两者无参 + stdio ignore 下都立即以 code=0 退出，走真实 spawn 不 mock） */
  const makeQuickExitResources = (): string => {
    const dir = makeFakeResources();
    const exeName =
      process.platform === "win32" ? "agentos-kernel.exe" : "agentos-kernel";
    const src =
      process.platform === "win32"
        ? path.join(
            process.env.SystemRoot ?? "C:\\Windows",
            "System32",
            "cmd.exe",
          )
        : "/bin/true";
    fs.copyFileSync(src, path.join(dir, "kernel", exeName));
    return dir;
  };

  it("内核进程启动期间秒退 → 抛错带退出码（BUG-86：秒退必须可见反馈，绝不静默孤儿窗口）", async () => {
    const dir = makeQuickExitResources();
    try {
      await expect(
        ensurePackagedKernelRunning({
          resourcesPath: dir,
          probe: async () => false,
        }),
      ).rejects.toThrow(/启动期间退出.*code=0/s);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }, 15_000);

  it("内核 exe spawn 失败（非可执行文件）→ 拒绝带原因，不静默（BUG-86 同面反馈契约）", async () => {
    const dir = makeFakeResources(); // 零字节 exe：win 下 spawn 直接失败
    try {
      await expect(
        ensurePackagedKernelRunning({
          resourcesPath: dir,
          probe: async () => false,
        }),
      ).rejects.toThrow(/spawn|启动失败/);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("spawn 前清理过期内核日志（P-29c）：过期 kernel.log 被删，边界内文件与 stderr 面保留", async () => {
    const dir = makeFakeResources();
    try {
      const logDir = path.join(dir, "kernel", "logs");
      fs.mkdirSync(logDir, { recursive: true });
      // 日期取 40 天前（必过期）与今天（必保留）：不依赖用例运行时刻
      const dayMs = 24 * 60 * 60 * 1000;
      const iso = (d: Date) => d.toISOString().slice(0, 10);
      const expired = `kernel.log.${iso(new Date(Date.now() - 40 * dayMs))}`;
      const fresh = `kernel.log.${iso(new Date())}`;
      fs.writeFileSync(path.join(logDir, expired), "old");
      fs.writeFileSync(path.join(logDir, fresh), "new");
      fs.writeFileSync(path.join(logDir, "kernel-stderr.log"), "stderr");

      await expect(
        ensurePackagedKernelRunning({
          resourcesPath: dir,
          probe: async () => false,
        }),
      ).rejects.toThrow(/spawn|启动失败/); // 零字节 exe：清理已跑、spawn 随后失败

      expect(fs.existsSync(path.join(logDir, expired))).toBe(false);
      expect(fs.existsSync(path.join(logDir, fresh))).toBe(true);
      expect(fs.existsSync(path.join(logDir, "kernel-stderr.log"))).toBe(true);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("shutdownManagedKernel", () => {
  it("无受管内核时幂等空操作（reuse/dev 态重复调用不外抛）", () => {
    expect(() => shutdownManagedKernel()).not.toThrow();
    expect(() => shutdownManagedKernel()).not.toThrow();
  });
});

describe("planKernelRestart（内核意外退出重启决策，纯函数）", () => {
  const crash = {
    intentionalShutdown: false,
    runDurationMs: 10_000,
    consecutiveRestarts: 0,
  };

  it("主动关闭 → 不重启（退出清理不触发守护）", () => {
    expect(planKernelRestart({ ...crash, intentionalShutdown: true })).toEqual({
      action: "none",
    });
  });

  it("首次意外退出 → 第 1 档退避", () => {
    expect(planKernelRestart(crash)).toEqual({
      action: "restart",
      delayMs: KERNEL_RESTART_DELAYS_MS[0],
      attempt: 1,
    });
  });

  it("连续退出逐档退避（前 3 档 2s/5s/15s 且严格递增）", () => {
    const delays = [0, 1, 2].map((n) => {
      const d = planKernelRestart({ ...crash, consecutiveRestarts: n });
      if (d.action !== "restart") {
        throw new Error(`连续第 ${n + 1} 次应给 restart，得到 ${d.action}`);
      }
      return d.delayMs;
    });
    expect(delays).toEqual(KERNEL_RESTART_DELAYS_MS.slice(0, 3));
    for (let i = 1; i < delays.length; i++) {
      expect(delays[i]).toBeGreaterThan(delays[i - 1]);
    }
  });

  it("稳定运行满窗口 → 计数清零回第 1 档（偶发崩溃不积累退避档位）", () => {
    const d = planKernelRestart({
      intentionalShutdown: false,
      runDurationMs: KERNEL_RESTART_STABLE_MS + 1,
      consecutiveRestarts: 4,
    });
    expect(d).toEqual({
      action: "restart",
      delayMs: KERNEL_RESTART_DELAYS_MS[0],
      attempt: 1,
    });
  });

  it("边界：恰好稳定窗口时长即视为稳定（>= 语义）", () => {
    const d = planKernelRestart({
      intentionalShutdown: false,
      runDurationMs: KERNEL_RESTART_STABLE_MS,
      consecutiveRestarts: 3,
    });
    expect(d.action === "restart" && d.attempt).toBe(1);
  });

  it("退避表用尽 → 放弃（连续次数超过表长，attempt = 表长 + 1）", () => {
    expect(
      planKernelRestart({
        ...crash,
        consecutiveRestarts: KERNEL_RESTART_DELAYS_MS.length,
      }),
    ).toEqual({
      action: "give-up",
      attempt: KERNEL_RESTART_DELAYS_MS.length + 1,
    });
  });

  it("边界：最后一次退避（第 5 次连续）仍给最后一档 60s", () => {
    const d = planKernelRestart({
      ...crash,
      consecutiveRestarts: KERNEL_RESTART_DELAYS_MS.length - 1,
    });
    expect(d.action === "restart" && d.delayMs).toBe(
      KERNEL_RESTART_DELAYS_MS[KERNEL_RESTART_DELAYS_MS.length - 1],
    );
  });

  it("性质：退避表严格递增且非空（重启语义的前提）", () => {
    expect(KERNEL_RESTART_DELAYS_MS.length).toBeGreaterThan(0);
    for (let i = 1; i < KERNEL_RESTART_DELAYS_MS.length; i++) {
      expect(KERNEL_RESTART_DELAYS_MS[i]).toBeGreaterThan(
        KERNEL_RESTART_DELAYS_MS[i - 1],
      );
    }
  });
});

describe("resolveTokenSecret（token 签名密钥持久化，自动登录跨重启）", () => {
  it("首次调用生成 ≥32 字符密钥并落盘；再次调用读回同一份（跨重启稳定）", () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "km-secret-"));
    try {
      const s1 = resolveTokenSecret(dir);
      expect(s1).not.toBeNull();
      expect(s1!.length).toBeGreaterThanOrEqual(32);
      expect(resolveTokenSecret(dir)).toBe(s1);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("过弱/空存量文件轮换为新强密钥（旧 token 本已全失效，无额外损失）", () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "km-secret-"));
    try {
      const file = path.join(dir, "kernel-token-secret");
      fs.writeFileSync(file, "short");
      const s = resolveTokenSecret(dir);
      expect(s!.length).toBeGreaterThanOrEqual(32);
      expect(s).not.toBe("short");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("性质：不同安装身份生成不同密钥（互不伪造对方 token）", () => {
    const d1 = fs.mkdtempSync(path.join(os.tmpdir(), "km-s1-"));
    const d2 = fs.mkdtempSync(path.join(os.tmpdir(), "km-s2-"));
    try {
      expect(resolveTokenSecret(d1)).not.toBe(resolveTokenSecret(d2));
    } finally {
      fs.rmSync(d1, { recursive: true, force: true });
      fs.rmSync(d2, { recursive: true, force: true });
    }
  });
});

describe("buildKernelEnv token 密钥注入", () => {
  const paths = kernelResourcePaths("C:\\app\\resources", "win32");
  it("提供密钥时注入 AGENTOS_TOKEN_SECRET（跨重启自动登录的前提）", () => {
    const env = buildKernelEnv({}, paths, "x".repeat(48));
    expect(env.AGENTOS_TOKEN_SECRET).toBe("x".repeat(48));
  });
  it("不提供时不注入该键（dev 形态零变化）", () => {
    const env = buildKernelEnv({}, paths);
    expect(env.AGENTOS_TOKEN_SECRET).toBeUndefined();
  });
});

describe("buildKernelEnv AGENTOS_DB_PATH 注入（BUG-85：装机形态默认库=用户根，卸载不删用户数据）", () => {
  const paths = kernelResourcePaths("C:\\app\\resources", "win32");
  const appData = "C:\\Users\\u\\AppData\\Roaming";
  // ensure 侧真实链路：先 resolvePackagedDbPath 解析，再传 buildKernelEnv 注入
  const resolved = resolvePackagedDbPath({}, appData);

  /** 布局契约以 path.relative 断言（不硬编码分隔符，测试主机分隔符不影响） */
  it("提供 dbPath 时注入 AGENTOS_DB_PATH=<appData>/agentos/agentos_kernel.db（用户根直下）", () => {
    const env = buildKernelEnv({}, paths, undefined, resolved);
    expect(env.AGENTOS_DB_PATH).toBeDefined();
    expect(
      path.relative(
        path.join(appData, "agentos", "agentos_kernel.db"),
        env.AGENTOS_DB_PATH!,
      ),
    ).toBe("");
  });

  it("基座已有非空 AGENTOS_DB_PATH → 原样保留（AGENTOS_DB_PATH 覆盖能力不夺）", () => {
    const env = buildKernelEnv(
      { AGENTOS_DB_PATH: "E:\\custom\\ledger.db" },
      paths,
      undefined,
      resolved,
    );
    expect(env.AGENTOS_DB_PATH).toBe("E:\\custom\\ledger.db");
  });

  it("基座 AGENTOS_DB_PATH 为空白串视为未设 → 注入默认（空白覆盖值不得劫持装机默认）", () => {
    const env = buildKernelEnv(
      { AGENTOS_DB_PATH: "  " },
      paths,
      undefined,
      resolved,
    );
    expect(
      path.relative(
        path.join(appData, "agentos", "agentos_kernel.db"),
        env.AGENTOS_DB_PATH!,
      ),
    ).toBe("");
  });

  it("不提供 dbPath → 不注入（调用方零变化，dev 形态零变化）", () => {
    const env = buildKernelEnv({}, paths);
    expect(env.AGENTOS_DB_PATH).toBeUndefined();
  });
});

describe("buildKernelEnv AGENTOS_ADMIN_PASSWORD 透传（ADR 2026-10-02 自动登录 env 事实源）", () => {
  const paths = kernelResourcePaths("C:\app\resources", "win32");
  it("ambient 值经原样继承直达内核（env 是自动登录口令唯一事实源）", () => {
    const env = buildKernelEnv({ AGENTOS_ADMIN_PASSWORD: "env-pw" }, paths);
    expect(env.AGENTOS_ADMIN_PASSWORD).toBe("env-pw");
  });
  it("未设时该键不存在（绝不自造口令，内核保持随机播种语义）", () => {
    const env = buildKernelEnv({}, paths);
    expect(env.AGENTOS_ADMIN_PASSWORD).toBeUndefined();
  });
});

describe("resolvePackagedDbPath（装机形态默认库位置=用户根）", () => {
  it("无 AGENTOS_USER_ROOT → <appData>/agentos/agentos_kernel.db（与内核 user_root 回落同源）", () => {
    const p = resolvePackagedDbPath({}, "C:\\ad");
    expect(
      path.relative(path.join("C:\\ad", "agentos", "agentos_kernel.db"), p),
    ).toBe("");
  });

  it("AGENTOS_USER_ROOT 显式生效；空白串视为未设回落默认（两档区分输入）", () => {
    expect(
      path.relative(
        path.join("D:\\ur", "agentos_kernel.db"),
        resolvePackagedDbPath({ AGENTOS_USER_ROOT: "D:\\ur" }, "C:\\ad"),
      ),
    ).toBe("");
    expect(
      path.relative(
        path.join("C:\\ad", "agentos", "agentos_kernel.db"),
        resolvePackagedDbPath({ AGENTOS_USER_ROOT: " " }, "C:\\ad"),
      ),
    ).toBe("");
  });

  it("性质：结果恒在用户根之内且文件名钉 agentos_kernel.db（与内核 DB_FILENAME 同名）", () => {
    for (const [env, appData] of [
      [{}, "C:\\ad"],
      [{ AGENTOS_USER_ROOT: "D:\\ur" }, "C:\\ad"],
    ] as const) {
      const p = resolvePackagedDbPath(env, appData);
      const root =
        env.AGENTOS_USER_ROOT?.trim() || path.join(appData, "agentos");
      expect(path.relative(root, p)).not.toContain("..");
      expect(path.basename(p)).toBe("agentos_kernel.db");
    }
  });
});

describe("resolveKernelPort（AGENTOS_KERNEL_PORT 错峰解析）", () => {
  it("缺省/非法值回落默认端口", () => {
    expect(resolveKernelPort({})).toBe(KERNEL_DEFAULT_PORT);
    for (const raw of ["", "abc", "0", "-1", "65536"]) {
      expect(resolveKernelPort({ AGENTOS_KERNEL_PORT: raw })).toBe(
        KERNEL_DEFAULT_PORT,
      );
    }
  });

  it("默认端口 9101：与 dev 栈默认 9100 错峰，两套环境可并存（ADR 2026-09-20 用户裁决）", () => {
    expect(KERNEL_DEFAULT_PORT).toBe(9101);
    expect(KERNEL_DEFAULT_PORT).not.toBe(9100);
  });

  it("dev 栈回落端口 9100：显式 env 仍优先，缺省/非法值落 dev 端口（不串到装机 9101）", () => {
    expect(DEV_KERNEL_PORT).toBe(9100);
    expect(resolveKernelPort({}, DEV_KERNEL_PORT)).toBe(DEV_KERNEL_PORT);
    for (const raw of ["", "abc", "0", "65536"]) {
      expect(
        resolveKernelPort({ AGENTOS_KERNEL_PORT: raw }, DEV_KERNEL_PORT),
      ).toBe(DEV_KERNEL_PORT);
    }
    expect(
      resolveKernelPort({ AGENTOS_KERNEL_PORT: "9200" }, DEV_KERNEL_PORT),
    ).toBe(9200);
  });

  it("合法端口透传（边界 1/65535 与常规错峰值，两档以上区分输入）", () => {
    expect(resolveKernelPort({ AGENTOS_KERNEL_PORT: "1" })).toBe(1);
    expect(resolveKernelPort({ AGENTOS_KERNEL_PORT: "65535" })).toBe(65535);
    expect(resolveKernelPort({ AGENTOS_KERNEL_PORT: "19200" })).toBe(19200);
  });

  it("模块加载期解析一次：常量 = 同环境解析值；stub 错峰后重载模块整体迁移", async () => {
    expect(KERNEL_PORT).toBe(resolveKernelPort());
    expect(KERNEL_HEALTH_URL).toBe(`http://127.0.0.1:${KERNEL_PORT}/health`);
    vi.stubEnv("AGENTOS_KERNEL_PORT", "19200");
    try {
      vi.resetModules();
      const shifted = await import("../kernel-manager");
      expect(shifted.KERNEL_PORT).toBe(19200);
      expect(shifted.KERNEL_HEALTH_URL).toBe("http://127.0.0.1:19200/health");
      const paths = shifted.kernelResourcePaths("C:\\app\\resources", "win32");
      expect(shifted.buildKernelEnv({}, paths).AGENTOS_KERNEL_PORT).toBe(
        "19200",
      );
    } finally {
      vi.unstubAllEnvs();
      vi.resetModules();
    }
  });
});

describe("resolvePackagedConfigUsersDir + AGENTOS_CONFIG_USERS_DIR 注入（ADR 2026-09-24 决策5：授权名单真值=用户空间）", () => {
  const paths = kernelResourcePaths("C:\\app\\resources", "win32");
  const appData = "C:\\Users\\u\\AppData\\Roaming";
  // ensure 侧真实链路：先 resolve 再传 buildKernelEnv 注入
  const resolved = resolvePackagedConfigUsersDir({}, appData);

  it("无 AGENTOS_USER_ROOT → <appData>/agentos/config/users（与插件侧 user_config_dir 同源）", () => {
    expect(
      path.relative(path.join(appData, "agentos", "config", "users"), resolved),
    ).toBe("");
  });

  it("AGENTOS_USER_ROOT 显式 → <userRoot>/config/users", () => {
    const p = resolvePackagedConfigUsersDir(
      { AGENTOS_USER_ROOT: "D:\\ur" },
      appData,
    );
    expect(path.relative(path.join("D:\\ur", "config", "users"), p)).toBe("");
  });

  it("提供 configUsersDir 时注入；基座非空值原样保留；空白串视为未设；不提供不注入", () => {
    const injected = buildKernelEnv({}, paths, undefined, undefined, resolved);
    expect(injected.AGENTOS_CONFIG_USERS_DIR).toBeDefined();
    const kept = buildKernelEnv(
      { AGENTOS_CONFIG_USERS_DIR: "E:\\z" },
      paths,
      undefined,
      undefined,
      resolved,
    );
    expect(kept.AGENTOS_CONFIG_USERS_DIR).toBe("E:\\z");
    const blank = buildKernelEnv(
      { AGENTOS_CONFIG_USERS_DIR: " " },
      paths,
      undefined,
      undefined,
      resolved,
    );
    expect(blank.AGENTOS_CONFIG_USERS_DIR).toBeDefined();
    expect(buildKernelEnv({}, paths).AGENTOS_CONFIG_USERS_DIR).toBeUndefined();
  });
});

describe("seedZonePolicyFiles 已被 seedConfigTree 吸收（授权名单段是配置树子树）", () => {
  it("授权名单段随整树播种落盘，语义与原单段播种一致", () => {
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "seedusers-"));
    try {
      const configRoot = path.join(tmp, "resources", "config");
      fs.mkdirSync(path.join(configRoot, "users", "default"), {
        recursive: true,
      });
      fs.writeFileSync(
        path.join(configRoot, "users", "default", "project_whitelist.yaml"),
        "entries: []\n",
        "utf-8",
      );
      // 用户空间配置根（不再单指 users/）
      const target = path.join(tmp, "target", "config");

      seedConfigTree(fs, configRoot, target);
      const targetFile = path.join(
        target,
        "users",
        "default",
        "project_whitelist.yaml",
      );
      expect(fs.readFileSync(targetFile, "utf-8")).toBe("entries: []\n");

      // 幂等非破坏：已批准的永久授权不被包内版本冲掉
      fs.writeFileSync(targetFile, "entries:\n  - D:\\mine\n", "utf-8");
      seedConfigTree(fs, configRoot, target);
      expect(fs.readFileSync(targetFile, "utf-8")).toContain("D:\\mine");
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });
});

/**
 * 装机版配置根指向用户空间（ADR 2026-10-17-installed-config-root-user-space）。
 *
 * 回归根因：`AGENTOS_CONFIG_ROOT` 曾恒指包内 `resources/config`，用户空间
 * `%APPDATA%\agentos\config/**` 对按路径直读配置的插件（isolation 的
 * `_isolation_config_path()`）完全不被读取——用户写的 `workspace.root`
 * 静默失效，且安装目录是升级/卸载抹除面。
 */
describe("resolvePackagedConfigRootDir（配置根真值 = 用户空间，非安装目录）", () => {
  const appData = "C:\\Users\\u\\AppData\\Roaming";

  it("缺省落 <userRoot>/config（与内核 user_space::user_config_dir 同源同值）", () => {
    expect(resolvePackagedConfigRootDir({}, appData)).toBe(
      path.join(appData, "agentos", "config"),
    );
  });

  it("AGENTOS_USER_ROOT 显式设置时随之改锚", () => {
    expect(
      resolvePackagedConfigRootDir(
        { AGENTOS_USER_ROOT: "D:\\customroot" },
        appData,
      ),
    ).toBe(path.join("D:\\customroot", "config"));
  });

  it("ambient AGENTOS_CONFIG_ROOT 显式设置优先（显式覆盖能力归用户，空白串视为未设）", () => {
    expect(
      resolvePackagedConfigRootDir(
        { AGENTOS_CONFIG_ROOT: "D:\\pinned" },
        appData,
      ),
    ).toBe("D:\\pinned");
    expect(
      resolvePackagedConfigRootDir({ AGENTOS_CONFIG_ROOT: "  " }, appData),
    ).toBe(path.join(appData, "agentos", "config"));
  });

  it("AGENTOS_USER_CONFIG_DIR 覆盖生效——与内核 user_config_dir() 同链（不分叉）", () => {
    expect(
      resolvePackagedConfigRootDir(
        { AGENTOS_USER_CONFIG_DIR: "E:\\ucfg" },
        appData,
      ),
    ).toBe("E:\\ucfg");
    // 配置根显式钉 > 用户层覆盖
    expect(
      resolvePackagedConfigRootDir(
        { AGENTOS_CONFIG_ROOT: "D:\\pinned", AGENTOS_USER_CONFIG_DIR: "E:\\ucfg" },
        appData,
      ),
    ).toBe("D:\\pinned");
  });

  it("性质：解析值恒在用户根之下，绝不回指安装目录（安装目录是卸载抹除面）", () => {
    const resolved = resolvePackagedConfigRootDir({}, appData);
    expect(path.basename(resolved)).toBe("config");
    expect(resolved.startsWith(path.join(appData, "agentos"))).toBe(true);
  });
});

describe("buildKernelEnv 配置根面（核心回归）", () => {
  const paths = kernelResourcePaths("C:\\app\\resources", "win32");
  const userConfigDir = "C:\\Users\\u\\AppData\\Roaming\\agentos\\config";

  it("注入用户空间配置根，不再指向包内 resources/config", () => {
    const env = buildKernelEnv({}, paths, undefined, undefined, undefined, userConfigDir);
    expect(env.AGENTOS_CONFIG_ROOT).toBe(userConfigDir);
    // 回归断言：不得等于包内资源
    expect(env.AGENTOS_CONFIG_ROOT).not.toBe(paths.configRoot);
  });

  it("ambient 显式设置时不被覆盖（用户显式钉配置根的能力保留）", () => {
    const env = buildKernelEnv(
      { AGENTOS_CONFIG_ROOT: "D:\\pinned" },
      paths,
      undefined,
      undefined,
      undefined,
      userConfigDir,
    );
    expect(env.AGENTOS_CONFIG_ROOT).toBe("D:\\pinned");
  });

  it("未解析到用户空间配置根时保持旧行为（退路注入路径不变，不静默留空）", () => {
    expect(buildKernelEnv({}, paths).AGENTOS_CONFIG_ROOT).toBe(
      paths.configRoot,
    );
  });
});

describe("seedConfigTree（包内出厂配置树首次播种到用户空间，幂等非破坏）", () => {
  // 每个用例一套干净的临时布局：resources/config = 出厂种子，user/config = 用户空间
  const makeTree = (): {
    root: string;
    pkg: string;
    user: string;
  } => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), "seedcfg-"));
    const pkg = path.join(root, "resources", "config");
    const user = path.join(root, "user", "config");
    fs.mkdirSync(path.join(pkg, "pipelines"), { recursive: true });
    fs.writeFileSync(
      path.join(pkg, "pipelines", "default.yaml"),
      "steps: []\n",
      "utf-8",
    );
    fs.mkdirSync(path.join(pkg, "plugins", "isolation"), { recursive: true });
    fs.writeFileSync(
      path.join(pkg, "plugins", "isolation", "isolation_config.yaml"),
      "workspace:\n  root: .ai_workspaces\n",
      "utf-8",
    );
    return { root, pkg, user };
  };

  const withTree = (body: (t: ReturnType<typeof makeTree>) => void): void => {
    const t = makeTree();
    try {
      body(t);
    } finally {
      fs.rmSync(t.root, { recursive: true, force: true });
    }
  };

  it("整树复制到用户空间：内核保留段（pipelines）与插件配置段一并落盘", () => {
    withTree(({ pkg, user }) => {
      seedConfigTree(fs, pkg, user);
      expect(
        fs.readFileSync(path.join(user, "pipelines", "default.yaml"), "utf-8"),
      ).toBe("steps: []\n");
      expect(
        fs.readFileSync(
          path.join(user, "plugins", "isolation", "isolation_config.yaml"),
          "utf-8",
        ),
      ).toContain(".ai_workspaces");
    });
  });

  it("用户空间既有文件绝不覆盖（用户改过的 workspace.root 不被出厂版本冲掉）", () => {
    withTree(({ pkg, user }) => {
      const mine = path.join(
        user,
        "plugins",
        "isolation",
        "isolation_config.yaml",
      );
      fs.mkdirSync(path.dirname(mine), { recursive: true });
      fs.writeFileSync(mine, "workspace:\n  root: D:\\mine\n", "utf-8");

      seedConfigTree(fs, pkg, user);

      expect(fs.readFileSync(mine, "utf-8")).toContain("D:\\mine");
      // 缺项仍补齐（用户空间半配置不让整体失效）
      expect(
        fs.existsSync(path.join(user, "pipelines", "default.yaml")),
      ).toBe(true);
    });
  });

  it("幂等：重复播种结果一致（每次启动都跑，不得漂移）", () => {
    withTree(({ pkg, user }) => {
      const target = path.join(
        user,
        "plugins",
        "isolation",
        "isolation_config.yaml",
      );
      seedConfigTree(fs, pkg, user);
      const snap = fs.readFileSync(target, "utf-8");
      seedConfigTree(fs, pkg, user);
      expect(fs.readFileSync(target, "utf-8")).toBe(snap);
    });
  });

  it("应用升级新增的出厂文件能被补播种（用户已有文件不动，新增文件落盘）", () => {
    withTree(({ pkg, user }) => {
      seedConfigTree(fs, pkg, user);
      // 升级：新包多了一个出厂文件
      fs.mkdirSync(path.join(pkg, "kernel"), { recursive: true });
      fs.writeFileSync(
        path.join(pkg, "kernel", "plugin_allowlist.yaml"),
        "allow: []\n",
        "utf-8",
      );
      seedConfigTree(fs, pkg, user);
      expect(
        fs.readFileSync(
          path.join(user, "kernel", "plugin_allowlist.yaml"),
          "utf-8",
        ),
      ).toBe("allow: []\n");
    });
  });

  it("包内无配置树（异常包/extraResources 未随包）时目标目录不创建，播种零动作", () => {
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "seedcfg-"));
    try {
      const missingPkg = path.join(tmp, "resources", "config");
      const user = path.join(tmp, "user", "config");
      seedConfigTree(fs, missingPkg, user);
      expect(fs.existsSync(user)).toBe(false);
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });

  // ── 版本裁决（ADR 2026-10-24-config-seed-version-arbitration）──
  // 受管出厂默认（包内 yaml 顶层 version: 点分整数）：用户副本不严格大于
  // 包内即覆盖——治「用户空间陈旧副本遮蔽包内修复」（2026-10-24 事故根因）。
  // 非受管文件保持 copy-if-missing 旧语义（用户数据真值永不被冲）。

  it("受管文件：用户副本无版本（=0）被包内覆盖，返回计数可观测", () => {
    withTree(({ pkg, user }) => {
      const pkgYaml = path.join(pkg, "pipelines", "autonomous.yaml");
      const userYaml = path.join(user, "pipelines", "autonomous.yaml");
      fs.writeFileSync(
        pkgYaml,
        "version: 2\nname: new\n",
        "utf-8",
      );
      fs.mkdirSync(path.dirname(userYaml), { recursive: true });
      // 2026-10-24 事故形态：用户空间是修复前的陈旧副本（无 version 字段）
      fs.writeFileSync(userYaml, "name: stale-no-version\n", "utf-8");

      const result = seedConfigTree(fs, pkg, user);

      expect(fs.readFileSync(userYaml, "utf-8")).toBe("version: 2\nname: new\n");
      expect(result.overwritten).toBe(1);
    });
  });

  it("受管文件：用户副本版本严格更大则保留（声明所有权=改完抬版本）", () => {
    withTree(({ pkg, user }) => {
      const pkgYaml = path.join(pkg, "pipelines", "autonomous.yaml");
      const userYaml = path.join(user, "pipelines", "autonomous.yaml");
      fs.writeFileSync(pkgYaml, "version: 2\nname: pkg\n", "utf-8");
      fs.mkdirSync(path.dirname(userYaml), { recursive: true });
      fs.writeFileSync(
        userYaml,
        "version: 3\nname: mine-edited\n",
        "utf-8",
      );

      const result = seedConfigTree(fs, pkg, user);

      expect(fs.readFileSync(userYaml, "utf-8")).toContain("mine-edited");
      expect(result.overwritten).toBe(0);
    });
  });

  it("受管文件：版本持平也覆盖（CI 强制改内容必抬版本，持平=内容应同）", () => {
    withTree(({ pkg, user }) => {
      const pkgYaml = path.join(pkg, "pipelines", "autonomous.yaml");
      const userYaml = path.join(user, "pipelines", "autonomous.yaml");
      fs.writeFileSync(pkgYaml, "version: 2\nname: pkg\n", "utf-8");
      fs.mkdirSync(path.dirname(userYaml), { recursive: true });
      fs.writeFileSync(userYaml, "version: 2\nname: user-touched\n", "utf-8");

      seedConfigTree(fs, pkg, user);

      expect(fs.readFileSync(userYaml, "utf-8")).toBe("version: 2\nname: pkg\n");
    });
  });

  it("受管文件：用户副本版本不可解析（非点分整数）fail 向包内（视为 0 覆盖）", () => {
    withTree(({ pkg, user }) => {
      const pkgYaml = path.join(pkg, "pipelines", "autonomous.yaml");
      const userYaml = path.join(user, "pipelines", "autonomous.yaml");
      fs.writeFileSync(pkgYaml, "version: 1\nname: pkg\n", "utf-8");
      fs.mkdirSync(path.dirname(userYaml), { recursive: true });
      fs.writeFileSync(userYaml, "version: v9\nname: mine\n", "utf-8");

      seedConfigTree(fs, pkg, user);

      expect(fs.readFileSync(userYaml, "utf-8")).toBe("version: 1\nname: pkg\n");
    });
  });

  it("嵌套缩进的 version: 不算顶层声明（只有列首键是所有权声明位）", () => {
    withTree(({ pkg, user }) => {
      const pkgYaml = path.join(pkg, "pipelines", "autonomous.yaml");
      const userYaml = path.join(user, "pipelines", "autonomous.yaml");
      fs.writeFileSync(pkgYaml, "version: 1\nname: pkg\n", "utf-8");
      fs.mkdirSync(path.dirname(userYaml), { recursive: true });
      // 用户副本只有嵌套在 map 里的 version（缩进两格）——顶层无声明 = 0
      fs.writeFileSync(
        userYaml,
        "name: mine\nmetadata:\n  version: 99\n",
        "utf-8",
      );

      seedConfigTree(fs, pkg, user);

      expect(fs.readFileSync(userYaml, "utf-8")).toBe("version: 1\nname: pkg\n");
    });
  });

  it("非受管文件不受版本裁决影响：包内无 version 的 yaml 与非 yaml 既有文件永不覆盖", () => {
    withTree(({ pkg, user }) => {
      // 包内 yaml 无顶层 version → 非受管（copy-if-missing 旧语义）
      const plainYaml = path.join(pkg, "plugins", "isolation", "isolation_config.yaml");
      fs.writeFileSync(plainYaml, "workspace:\n  root: .ai_workspaces\n", "utf-8");
      const userYaml = path.join(user, "plugins", "isolation", "isolation_config.yaml");
      fs.mkdirSync(path.dirname(userYaml), { recursive: true });
      fs.writeFileSync(userYaml, "workspace:\n  root: D:\\mine\n", "utf-8");
      // 非 yaml 文本带 version: 行 → 不入受管面
      const pkgReadme = path.join(pkg, "README.txt");
      fs.writeFileSync(pkgReadme, "version: 9\nfactory readme\n", "utf-8");
      const userReadme = path.join(user, "README.txt");
      fs.writeFileSync(userReadme, "user readme\n", "utf-8");

      const result = seedConfigTree(fs, pkg, user);

      expect(fs.readFileSync(userYaml, "utf-8")).toContain("D:\\mine");
      expect(fs.readFileSync(userReadme, "utf-8")).toBe("user readme\n");
      expect(result.overwritten).toBe(0);
    });
  });

  it("用户独有文件（包内没有）永不被播种触碰", () => {
    withTree(({ pkg, user }) => {
      const mineOnly = path.join(user, "pipelines", "my_custom.yaml");
      fs.mkdirSync(path.dirname(mineOnly), { recursive: true });
      fs.writeFileSync(mineOnly, "name: mine\n", "utf-8");

      seedConfigTree(fs, pkg, user);

      expect(fs.readFileSync(mineOnly, "utf-8")).toBe("name: mine\n");
    });
  });

  // ── markdown 内容资产版本裁决（ADR 2026-11-09-seed-version-content-assets）──
  // md 首行 `<!-- seed-version: N -->` 与 yaml 顶层 version: 同权；无标记
  // 维持 copy-if-missing，用户数据真值不被冲。

  it("受管 md：用户副本无标记（=0）被包内覆盖，返回计数可观测", () => {
    withTree(({ pkg, user }) => {
      const pkgMd = path.join(pkg, "rules", "execution_review_rules.md");
      const userMd = path.join(user, "rules", "execution_review_rules.md");
      fs.mkdirSync(path.dirname(pkgMd), { recursive: true });
      fs.writeFileSync(pkgMd, "<!-- seed-version: 2 -->\n新版规则\n", "utf-8");
      fs.mkdirSync(path.dirname(userMd), { recursive: true });
      fs.writeFileSync(userMd, "旧版规则（无标记）\n", "utf-8");

      const result = seedConfigTree(fs, pkg, user);

      expect(fs.readFileSync(userMd, "utf-8")).toBe(
        "<!-- seed-version: 2 -->\n新版规则\n",
      );
      expect(result.overwritten).toBe(1);
    });
  });

  it("受管 md：用户副本版本严格更大则保留（改完抬版本=声明所有权）", () => {
    withTree(({ pkg, user }) => {
      const pkgMd = path.join(pkg, "rules", "execution_review_rules.md");
      const userMd = path.join(user, "rules", "execution_review_rules.md");
      fs.mkdirSync(path.dirname(pkgMd), { recursive: true });
      fs.writeFileSync(pkgMd, "<!-- seed-version: 2 -->\n包内规则\n", "utf-8");
      fs.mkdirSync(path.dirname(userMd), { recursive: true });
      fs.writeFileSync(userMd, "<!-- seed-version: 3 -->\n我的规则\n", "utf-8");

      const result = seedConfigTree(fs, pkg, user);

      expect(fs.readFileSync(userMd, "utf-8")).toContain("我的规则");
      expect(result.overwritten).toBe(0);
    });
  });

  it("非受管 md（包内无首行标记）维持 copy-if-missing，不覆盖用户副本", () => {
    withTree(({ pkg, user }) => {
      const pkgMd = path.join(pkg, "rules", "README.md");
      const userMd = path.join(user, "rules", "README.md");
      fs.mkdirSync(path.dirname(pkgMd), { recursive: true });
      fs.writeFileSync(pkgMd, "# 出厂说明\n", "utf-8");
      fs.mkdirSync(path.dirname(userMd), { recursive: true });
      fs.writeFileSync(userMd, "# 用户改过的说明\n", "utf-8");

      const result = seedConfigTree(fs, pkg, user);

      expect(fs.readFileSync(userMd, "utf-8")).toBe("# 用户改过的说明\n");
      expect(result.overwritten).toBe(0);
    });
  });

  it("md 标记须在首个非空行：第二行标记不算受管声明", () => {
    withTree(({ pkg, user }) => {
      const pkgMd = path.join(pkg, "rules", "late_marker.md");
      const userMd = path.join(user, "rules", "late_marker.md");
      fs.mkdirSync(path.dirname(pkgMd), { recursive: true });
      fs.writeFileSync(pkgMd, "# 标题\n<!-- seed-version: 9 -->\n", "utf-8");
      fs.mkdirSync(path.dirname(userMd), { recursive: true });
      fs.writeFileSync(userMd, "# 用户副本\n", "utf-8");

      const result = seedConfigTree(fs, pkg, user);

      expect(fs.readFileSync(userMd, "utf-8")).toBe("# 用户副本\n");
      expect(result.overwritten).toBe(0);
    });
  });
});

describe("dev 实例启动配置（分级单副本刀 1+2，ADR 2026-11-07）", () => {
  it("devPluginRoots：三根同指仓内 plugins/shared（dev 退化配置，ADR §2.2）", () => {
    const roots = devPluginRoots(path.join("D:", "repo"));
    expect(roots.tier1Root).toBe(path.join("D:", "repo", "plugins", "shared"));
    expect(roots.tier2Root).toBe(roots.tier1Root);
    expect(roots.sharedRoot).toBe(roots.tier1Root);
  });

  it("buildDevInstanceConfigYaml：schema 1 + 三根单引号包裹（Windows 反斜杠字面保留）", () => {
    const shared = path.join("D:", "repo", "plugins", "shared");
    const yaml = buildDevInstanceConfigYaml({
      tier1Root: shared,
      tier2Root: shared,
      sharedRoot: shared,
    });
    expect(yaml).toContain("schema: 1");
    expect(yaml).toContain(`tier1_root: '${shared}'`);
    expect(yaml).toContain(`tier2_root: '${shared}'`);
    expect(yaml).toContain(`shared_root: '${shared}'`);
    // 单引号标量：无双引号转义歧义（yaml 解析侧字面保留反斜杠）
    expect(yaml).not.toMatch(/tier1_root: "/);
  });

  it("writeDevInstanceConfig：写 <userRoot>/config/kernel/instance.yaml 并返回配置文件路径与三根", () => {
    const user = fs.mkdtempSync(path.join(os.tmpdir(), "dev-instance-"));
    const repo = path.join("D:", "repo");
    const shared = path.join(repo, "plugins", "shared");
    try {
      const dev = writeDevInstanceConfig({ repoRoot: repo, userRoot: user });
      expect(dev.configPath).toBe(
        path.join(user, "config", "kernel", INSTANCE_CONFIG_FILENAME),
      );
      const body = fs.readFileSync(dev.configPath, "utf-8");
      expect(body).toContain("schema: 1");
      expect(body).toContain(`tier1_root: '${shared}'`);
      expect(dev.tier2Root).toBe(dev.tier1Root);
      // 幂等覆盖：重写不抛、内容一致
      const again = writeDevInstanceConfig({ repoRoot: repo, userRoot: user });
      expect(again.configPath).toBe(dev.configPath);
      expect(fs.readFileSync(again.configPath, "utf-8")).toBe(body);
    } finally {
      fs.rmSync(user, { recursive: true, force: true });
    }
  });

  it("buildDevKernelEnv：交付实例配置路径 + 三根载体（tier1/tier2），不修改 base", () => {
    const base = { SYSTEMROOT: "C:/Windows" } as NodeJS.ProcessEnv;
    const dev: DevInstanceConfig = {
      configPath: path.join("D:", "repo", "user_root", "config", "kernel", "instance.yaml"),
      tier1Root: path.join("D:", "repo", "plugins", "shared"),
      tier2Root: path.join("D:", "repo", "plugins", "shared"),
      sharedRoot: path.join("D:", "repo", "plugins", "shared"),
    };
    const env = buildDevKernelEnv(base, dev);
    expect(env[INSTANCE_CONFIG_ENV]).toBe(dev.configPath);
    expect(env.AGENTOS_PLUGINS_DIR).toBe(dev.tier1Root);
    expect(env.AGENTOS_PLUGIN_TIER2_ROOT).toBe(dev.tier2Root);
    expect(env.SYSTEMROOT).toBe("C:/Windows");
    expect(base[INSTANCE_CONFIG_ENV]).toBeUndefined();
  });
});
