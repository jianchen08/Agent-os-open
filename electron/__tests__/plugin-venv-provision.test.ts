import { EventEmitter } from "events";

import * as fs from "fs";
import * as os from "os";
import * as path from "path";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { venvInterpreterPath } from "../kernel-manager";
import {
  parseAwaitingPlugins,
  resolveProvisionPython,
  runPostBootProvisionWatch,
  runVenvProvisionBatch,
  summarizeBatchResult,
  venvPresent,
  VENV_BATCH_SCRIPT,
} from "../plugin-venv-provision";

// ── 假子进程（spawn 注入替身）────────────────────────────────────────

class FakeChild extends EventEmitter {
  stdout = new EventEmitter();
  stderr = new EventEmitter();
  pid: number | undefined;
  killed = false;

  constructor(opts: { pid?: number } = {}) {
    super();
    this.pid = opts.pid;
  }
}

type SpawnCall = { file: string; args: string[]; env: NodeJS.ProcessEnv };

/** 造 spawn 替身：记录调用，返回可控假子进程（事件异步 emit——真实子进程
 * 的 close 恒晚于监听器挂接，同步 emit 会抢在 once("close") 之前丢失）。 */
function makeSpawnFake(script: (child: FakeChild, call: SpawnCall) => void) {
  const calls: SpawnCall[] = [];
  const fake = ((file: string, args: string[], opts: { env?: NodeJS.ProcessEnv }) => {
    const call: SpawnCall = { file, args, env: opts.env ?? {} };
    calls.push(call);
    const child = new FakeChild({ pid: undefined });
    setImmediate(() => script(child, call));
    return child as unknown as import("child_process").ChildProcess;
  }) as unknown as typeof spawn;
  return { calls, fake };
}

const BATCH_REPORT = {
  plugins_dir: "X",
  target_count: 2,
  summary: { built: 1, hit: 0, skip: 0, noop: 1, shared_host_ok: 0, failed: 0 },
  failed: [],
  results: [],
  duration_secs: 0.1,
};

// ── 解释器解析 ───────────────────────────────────────────────────────

describe("resolveProvisionPython", () => {
  it("包内 prereqs/python 在场 → 用包内（离线供给口径）", () => {
    const bundled = path.join("res", "prereqs", "python", "python.exe");
    const picked = resolveProvisionPython("res", "win32", (p) => p === bundled);
    expect(picked).toBe(bundled);
  });

  it("包内缺席 → 回落 PATH 的 python", () => {
    expect(resolveProvisionPython("res", "win32", () => false)).toBe("python");
    expect(resolveProvisionPython("res", "linux", () => false)).toBe("python");
  });
});

// ── 批量触发 ─────────────────────────────────────────────────────────

describe("runVenvProvisionBatch", () => {
  let root = "";
  beforeEach(() => {
    root = fs.mkdtempSync(path.join(os.tmpdir(), "venvprov-"));
    // 造批量脚本存在面（modules 只查存在性，不真执行）
    fs.mkdirSync(path.join(root, "plugins", "uv_provision"), { recursive: true });
    fs.writeFileSync(
      path.join(root, "plugins", "uv_provision", VENV_BATCH_SCRIPT),
      "# placeholder",
      "utf-8",
    );
  });
  afterEach(() => {
    fs.rmSync(root, { recursive: true, force: true });
  });

  function baseOpts(overrides: Record<string, unknown> = {}) {
    return {
      pluginsDir: path.join(root, "plugins"),
      resourcesPath: root,
      userRoot: path.join(root, "user_root"),
      env: {} as NodeJS.ProcessEnv,
      log: () => {},
      ...overrides,
    };
  }

  it("脚本缺失 → 结构化失败（不抛）", async () => {
    const result = await runVenvProvisionBatch(
      baseOpts({ pluginsDir: path.join(root, "nowhere") }),
    );
    expect(result.ok).toBe(false);
    expect(result.report).toBeNull();
    expect(result.error).toContain("批量供给脚本缺失");
  });

  it("spawn 形态：包内 python + 批量脚本 + --plugins-dir + AGENTOS_USER_ROOT 注入", async () => {
    const { calls, fake } = makeSpawnFake((child) => {
      child.stdout?.emit("data", Buffer.from(JSON.stringify(BATCH_REPORT)));
      child.emit("close", 0);
    });
    const result = await runVenvProvisionBatch(baseOpts({ spawnImpl: fake }));
    expect(result.ok).toBe(true);
    expect(result.report?.target_count).toBe(2);
    expect(calls).toHaveLength(1);
    expect(calls[0].file).toBe("python");
    expect(calls[0].args[0]).toContain(VENV_BATCH_SCRIPT);
    expect(calls[0].args).toContain("--plugins-dir");
    expect(calls[0].env.AGENTOS_USER_ROOT).toBe(path.join(root, "user_root"));
  });

  it("stderr 逐行进日志（供给进度可见）", async () => {
    const { fake } = makeSpawnFake((child) => {
      child.stderr?.emit("data", Buffer.from("uv_provision: _host building\n\nuv_provision: indep hit\n"));
      child.stdout?.emit("data", Buffer.from(JSON.stringify(BATCH_REPORT)));
      child.emit("close", 0);
    });
    const lines: string[] = [];
    await runVenvProvisionBatch(baseOpts({ spawnImpl: fake, log: (m) => lines.push(m) }));
    expect(lines.some((l) => l.includes("[venv-provision]") && l.includes("_host building"))).toBe(true);
    expect(lines.some((l) => l.includes("indep hit"))).toBe(true);
  });

  it("非 JSON stdout → 结构化失败（不留半解析）", async () => {
    const { fake } = makeSpawnFake((child) => {
      child.stdout?.emit("data", Buffer.from("not json"));
      child.emit("close", 1);
    });
    const result = await runVenvProvisionBatch(baseOpts({ spawnImpl: fake }));
    expect(result.ok).toBe(false);
    expect(result.error).toContain("非 JSON");
  });

  it("超时 → 终止并结构化上报（不挂死 boot）", async () => {
    const { fake } = makeSpawnFake(() => {
      // 假子进程永不 close（建模挂死）
    });
    const result = await runVenvProvisionBatch(baseOpts({ spawnImpl: fake, timeoutMs: 30 }));
    expect(result.ok).toBe(false);
    expect(result.timedOut).toBe(true);
  }, 10_000);
});

describe("summarizeBatchResult", () => {
  it("失败态带原因与 timeout 标记", () => {
    const line = summarizeBatchResult({ ok: false, report: null, timedOut: true, error: "超时" });
    expect(line).toContain("failed(timeout)");
    expect(line).toContain("超时");
  });

  it("成功态带计数与失败插件清单", () => {
    const line = summarizeBatchResult({
      ok: true,
      report: {
        ...BATCH_REPORT,
        failed: [{ plugin_id: "bad", error: "x" }],
        summary: { ...BATCH_REPORT.summary, failed: 1 },
      },
    });
    expect(line).toContain("targets=2");
    expect(line).toContain("built=1");
    expect(line).toContain("skip=0");
    expect(line).toContain("failed=1");
    expect(line).toContain("(bad)");
  });

  it("增量判定轮：skip 计数进摘要行（健康同指纹目标零重建）", () => {
    const line = summarizeBatchResult({
      ok: true,
      report: {
        ...BATCH_REPORT,
        summary: { ...BATCH_REPORT.summary, built: 0, skip: 2 },
      },
    });
    expect(line).toContain("built=0");
    expect(line).toContain("skip=2");
  });
});

// ── boot 后自愈巡检 ─────────────────────────────────────────────────

describe("parseAwaitingPlugins", () => {
  it("只取 awaiting_provision===true 的插件 id", () => {
    const payload = {
      plugins: [
        { plugin_id: "a", gates: { awaiting_provision: true } },
        { plugin_id: "b", gates: { awaiting_provision: false } },
        { plugin_id: "c", gates: {} },
        { plugin_id: "d" },
      ],
    };
    expect(parseAwaitingPlugins(payload)).toEqual(["a"]);
    expect(parseAwaitingPlugins(null)).toEqual([]);
    expect(parseAwaitingPlugins({})).toEqual([]);
  });
});

describe("venvPresent", () => {
  it("用户空间登记处 active 位解释器在位判真，缺席判假", () => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), "venvpresent-"));
    try {
      const userRoot = path.join(root, "user_root");
      const interp = venvInterpreterPath(
        path.join(userRoot, "plugin-venvs", "alpha", ".venv"),
      );
      expect(venvPresent(userRoot, "alpha")).toBe(false);
      fs.mkdirSync(path.dirname(interp), { recursive: true });
      fs.writeFileSync(interp, "", "utf-8");
      expect(venvPresent(userRoot, "alpha")).toBe(true);
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });

  it("AGENTOS_PLUGIN_VENVS_DIR 覆盖优先于 userRoot/plugin-venvs（与供给子进程同键序）", () => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), "venvpresent2-"));
    try {
      const userRoot = path.join(root, "user_root");
      const overrideDir = path.join(root, "custom_registry");
      const interp = venvInterpreterPath(
        path.join(overrideDir, "beta", ".venv"),
      );
      fs.mkdirSync(path.dirname(interp), { recursive: true });
      fs.writeFileSync(interp, "", "utf-8");
      expect(venvPresent(userRoot, "beta")).toBe(false);
      expect(
        venvPresent(userRoot, "beta", { AGENTOS_PLUGIN_VENVS_DIR: overrideDir }),
      ).toBe(true);
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });
});

describe("runPostBootProvisionWatch", () => {
  let root = "";
  beforeEach(() => {
    root = fs.mkdtempSync(path.join(os.tmpdir(), "postboot-"));
    fs.mkdirSync(path.join(root, "plugins", "uv_provision"), { recursive: true });
    fs.writeFileSync(
      path.join(root, "plugins", "uv_provision", VENV_BATCH_SCRIPT),
      "# placeholder",
      "utf-8",
    );
  });
  afterEach(() => {
    fs.rmSync(root, { recursive: true, force: true });
  });

  function opts(overrides: Record<string, unknown> = {}) {
    return {
      pluginsDir: path.join(root, "plugins"),
      resourcesPath: root,
      userRoot: path.join(root, "user_root"),
      env: {} as NodeJS.ProcessEnv,
      baseUrl: "http://127.0.0.1:9101",
      credential: { username: "admin", password: "pw" },
      delay: vi.fn().mockResolvedValue(undefined),
      log: (m: string) => lines.push(m),
      rounds: 3,
      roundIntervalMs: 1,
      initialDelayMs: 0,
      batchTimeoutMs: 1000,
      ...overrides,
    };
  }

  const lines: string[] = [];
  beforeEach(() => {
    lines.length = 0;
  });

  function makeCleanBatchSpawn() {
    return makeSpawnFake((child) => {
      child.stdout?.emit("data", Buffer.from(JSON.stringify(BATCH_REPORT)));
      child.emit("close", 0);
    }).fake;
  }

  it("awaiting 清零 → 收束（不再跑剩余轮次）", async () => {
    const fetchMock = vi.fn().mockImplementation(async (url: string) => {
      if (url.endsWith("/auth/login")) {
        return { ok: true, json: async () => ({ access_token: "t" }) } as Response;
      }
      if (url.endsWith("/contract-status")) {
        return {
          ok: true,
          json: async () => ({ plugins: [{ plugin_id: "a", gates: { awaiting_provision: false } }] }),
        } as Response;
      }
      return { ok: false } as Response;
    });
    const delay = vi.fn().mockResolvedValue(undefined);
    await runPostBootProvisionWatch(
      opts({ spawnImpl: makeCleanBatchSpawn(), fetchImpl: fetchMock as unknown as typeof fetch, delay }) as never,
    );
    expect(lines.some((l) => l.includes("awaiting_provision=0"))).toBe(true);
    expect(delay).toHaveBeenCalledTimes(1); // 只有 initial delay，无轮间隔
  });

  it("供给收敛而内核粘滞 → 对 venv 在位的粘滞插件重发 enable 复活", async () => {
    // 磁盘面：粘滞插件 venv 已在用户空间登记处 active 位（供给完成、内核复验
    // 被熔断盖住的形态；刀3 落位迁移后复活判定同源对账）
    const interp = venvInterpreterPath(
      path.join(root, "user_root", "plugin-venvs", "stuck", ".venv"),
    );
    fs.mkdirSync(path.dirname(interp), { recursive: true });
    fs.writeFileSync(interp, "", "utf-8");
    const puts: Array<{ url: string; body: string }> = [];
    const fetchMock = vi.fn().mockImplementation(async (url: string, init?: { method?: string; body?: string }) => {
      if (url.endsWith("/auth/login")) {
        return { ok: true, json: async () => ({ access_token: "t" }) } as Response;
      }
      if (url.endsWith("/contract-status")) {
        return {
          ok: true,
          json: async () => ({
            plugins: [
              { plugin_id: "stuck", gates: { awaiting_provision: true } },
              { plugin_id: "ghost", gates: { awaiting_provision: true } },
            ],
          }),
        } as Response;
      }
      if (init?.method === "PUT") {
        puts.push({ url, body: init.body ?? "" });
        return { ok: true } as Response;
      }
      return { ok: false } as Response;
    });
    const delay = vi.fn().mockResolvedValue(undefined);
    await runPostBootProvisionWatch(
      opts({ spawnImpl: makeCleanBatchSpawn(), fetchImpl: fetchMock as unknown as typeof fetch, delay }) as never,
    );
    expect(puts).toHaveLength(1); // ghost 无 venv → 保守跳过，只复活 stuck
    expect(puts[0].url).toContain("/plugins/stuck/enabled");
    expect(JSON.parse(puts[0].body)).toEqual({ enabled: true });
    expect(lines.some((l) => l.includes("复活 stuck"))).toBe(true);
  });

  it("批量仍有失败 → 不复活（venv 未就绪，等补供给）", async () => {
    const failingBatch = makeSpawnFake((child) => {
      child.stdout?.emit(
        "data",
        Buffer.from(
          JSON.stringify({
            ...BATCH_REPORT,
            summary: { ...BATCH_REPORT.summary, failed: 1 },
            failed: [{ plugin_id: "stuck", error: "构建失败" }],
          }),
        ),
      );
      child.emit("close", 1);
    }).fake;
    const fetchMock = vi.fn().mockImplementation(async (url: string) => {
      if (url.endsWith("/auth/login")) {
        return { ok: true, json: async () => ({ access_token: "t" }) } as Response;
      }
      if (url.endsWith("/contract-status")) {
        return {
          ok: true,
          json: async () => ({ plugins: [{ plugin_id: "stuck", gates: { awaiting_provision: true } }] }),
        } as Response;
      }
      return { ok: false } as Response;
    });
    const interp = venvInterpreterPath(
      path.join(root, "user_root", "plugin-venvs", "stuck", ".venv"),
    );
    fs.mkdirSync(path.dirname(interp), { recursive: true });
    fs.writeFileSync(interp, "", "utf-8");
    const delay = vi.fn().mockResolvedValue(undefined);
    await runPostBootProvisionWatch(
      opts({ spawnImpl: failingBatch, fetchImpl: fetchMock as unknown as typeof fetch, delay }) as never,
    );
    const puts = fetchMock.mock.calls.filter((c) => (c[1] as { method?: string })?.method === "PUT");
    expect(puts).toHaveLength(0);
    expect(lines.some((l) => l.includes("供给未收敛"))).toBe(true);
  });

  it("无凭据 → 降级为只补供给（明确日志，不假装观察）", async () => {
    const delay = vi.fn().mockResolvedValue(undefined);
    const fetchMock = vi.fn();
    await runPostBootProvisionWatch(
      opts({
        spawnImpl: makeCleanBatchSpawn(),
        credential: null,
        fetchImpl: fetchMock as unknown as typeof fetch,
        delay,
      }) as never,
    );
    expect(fetchMock).not.toHaveBeenCalled();
    expect(lines.some((l) => l.includes("无自动登录凭据"))).toBe(true);
  });

  it("轮数有界（rounds 耗尽即收）", async () => {
    const fetchMock = vi.fn().mockImplementation(async (url: string) => {
      if (url.endsWith("/auth/login")) {
        return { ok: true, json: async () => ({ access_token: "t" }) } as Response;
      }
      if (url.endsWith("/contract-status")) {
        return {
          ok: true,
          json: async () => ({ plugins: [{ plugin_id: "stuck", gates: { awaiting_provision: true } }] }),
        } as Response;
      }
      return { ok: false } as Response;
    });
    const delay = vi.fn().mockResolvedValue(undefined);
    await runPostBootProvisionWatch(
      opts({
        spawnImpl: makeCleanBatchSpawn(),
        fetchImpl: fetchMock as unknown as typeof fetch,
        delay,
        rounds: 2,
      }) as never,
    );
    // stuck 有 venv？未建 → 保守跳过复活；轮数耗尽收束
    expect(lines.some((l) => l.includes("2 轮结束"))).toBe(true);
  });
});
