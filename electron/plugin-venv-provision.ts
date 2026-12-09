/**
 * 插件 venv 供给触发器（刀5：供给归一 D1 + 启动屏障 + 自愈兜底）。
 *
 * 供给主体归一（ADR 2026-11-28-plugin-uv-provision-decouple-kernel D1）：
 * electron **不再自建 venv**（原 patrolPluginVenvs/uvSyncRunner 的 uv sync
 * 构建路径已退役）——本模块只「触发」uv_provision 插件的批量供给：以子进程
 * 运行插件目录内 `uv_provision_batch.py`（stdlib-only，包内 prereqs/python
 * 可直接解释），全部构建动作只发生在 uv_provision 内。
 *
 * 启动屏障（消灭刀4 实测的首启竞态窗）：boot 编排在 spawn 内核**之前**同步
 * 等待批量供给完成——G2 首 spawning 跑在 venv 就绪之后，合宿组不再跑在
 * `_host` 建成前（刀4：boot 预热/组宿主 spawn 先于巡逻建 venv → 熔断 +
 * 13 件 awaiting + 窗内 502 + 二次重启才能用）。
 *
 * 形态假设（任务书授权「形态自定最简可用」，逐条标注）：
 * 0. **venv 本体落位=用户空间登记处 active 位 `<USER_ROOT>/plugin-venvs/<id>/.venv`**
 *    （2026-12-08 落位迁移，2026-12-08 用户裁定）：NSIS 升级覆盖装先跑旧卸载器删
 *    安装目录整树——venv 落安装目录内=每次升级全量重建税（实测 331s>预算 150s）；
 *    迁用户空间后升级/重装走增量 skip（指纹一致零动作）。内核 spawn 兜底解析与
 *    electron 复活判定同源认该形态。
 * 1. **子进程直调而非经内核 HTTP 服务通道**：屏障要求供给先于内核 spawn，
 *    而插件服务须经运行中的内核 sidecar 通道（uv_provision 自身 venv 也
 *    尚未供给，鸡生蛋）；批量脚本直调 ProvisionService 本体方法，与
 *    `uv_provision.provision` 服务共享同一供给代码（D1 主体唯一性不受
 *    触发通道影响）。运行期补供给仍可走内核服务通道（本模块不动它）。
 * 2. **自愈兜底的复活杠杆 = PUT /api/v1/plugins/{id}/enabled**：内核对
 *    awaiting_provision 插件有复验预算豁免（30s 复验链自动转正），但宿主级
 *    熔断会盖住它（刀4：11 件粘滞不自愈）。熔断态的复活面=启用热路径
 *    （G2 复核 + 重注册，kernel routes/plugin_lifecycle.rs reenable_hot_path）
 *    ——venv 就绪后对粘滞插件重发一次 enable 触发复验，免二次重启。需要
 *    admin 凭据（自动登录 env 事实源）；凭据缺席只降级日志，不反噬启动。
 * 3. **观测面零反噬**：屏障失败（uv 缺席/批量崩）不阻断内核启动——降级为
 *    刀4 原态（插件 awaiting + 复验链），post-boot 轮次继续尝试补供给。
 */

import { spawn, type ChildProcess } from "child_process";

import * as fs from "fs";
import * as path from "path";

import { venvInterpreterPath } from "./kernel-manager";

/** 批量供给脚本（uv_provision 插件目录内，stdlib-only）。 */
export const VENV_BATCH_SCRIPT = "uv_provision_batch.py";

/** 首启屏障上限：冷缓存全量构建分钟级（刀4 实测 T+6min），上限盖过它。 */
export const VENV_PROVISION_BARRIER_TIMEOUT_MS = 20 * 60_000;

/** boot 后巡检节拍：先让内核完成首 spawning 与首轮复验，再开始观察。 */
export const POST_BOOT_INITIAL_DELAY_MS = 20_000;
/** 巡检轮间隔（对齐内核复验链 30s 节拍）。 */
export const POST_BOOT_ROUND_INTERVAL_MS = 30_000;
/** 巡检轮数上限（有界：观测面不无限燃烧）。 */
export const POST_BOOT_ROUNDS = 6;
/** 单轮批量供给的子进程上限（幂等重跑，正常近零时长）。 */
export const POST_BOOT_BATCH_TIMEOUT_MS = 5 * 60_000;

/** uv_provision_batch.py 的 stdout JSON 汇总（与 Python 侧契约同构）。 */
export interface VenvBatchReport {
  plugins_dir: string;
  target_count: number;
  summary: Record<string, number>;
  failed: Array<{ plugin_id: string; error: string }>;
  results: Array<Record<string, unknown>>;
  duration_secs: number;
}

/** 批量触发结果（失败=结构化，不抛——观测面不反噬主流程）。 */
export interface VenvBatchResult {
  ok: boolean;
  report: VenvBatchReport | null;
  error?: string;
  timedOut?: boolean;
}

/** 解析批量供给解释器：包内 prereqs/python 优先（离线供给口径），回落 PATH。 */
export function resolveProvisionPython(
  resourcesPath: string,
  platform: NodeJS.Platform = process.platform,
  exists: (p: string) => boolean = fs.existsSync,
): string {
  const rel =
    platform === "win32"
      ? path.join("prereqs", "python", "python.exe")
      : path.join("prereqs", "python", "bin", "python3");
  const bundled = path.join(resourcesPath, ...rel.split(path.sep));
  if (exists(bundled)) {
    return bundled;
  }
  return "python";
}

function killTree(child: ChildProcess): void {
  if (child.pid === undefined) {
    return;
  }
  if (process.platform === "win32") {
    spawn("taskkill", ["/PID", String(child.pid), "/T", "/F"], {
      stdio: "ignore",
      windowsHide: true,
    });
    return;
  }
  child.kill("SIGKILL");
}

export interface VenvBatchSpawnOpts {
  pluginsDir: string;
  resourcesPath: string;
  /** 用户根（登记处 `<USER_ROOT>/plugin-venvs` 的解析源，与内核同值同源）。 */
  userRoot: string;
  /** 子进程环境基座（UV_PYTHON/AGENTOS_UV_WHEELHOUSE 已由 applyOfflineVenvEnv 注入）。 */
  env: NodeJS.ProcessEnv;
  timeoutMs?: number;
  log?: (message: string) => void;
  spawnImpl?: typeof spawn;
}

/**
 * 触发一轮 uv_provision 批量供给（构建动作全在插件内；本函数只等待与解析）。
 * stdout=JSON 汇总、stderr=供给日志（INFO 起，逐插件进度可见）。
 */
export async function runVenvProvisionBatch(
  opts: VenvBatchSpawnOpts,
): Promise<VenvBatchResult> {
  const log = opts.log ?? ((message: string) => console.warn(message));
  const doSpawn = opts.spawnImpl ?? spawn;
  const timeoutMs = opts.timeoutMs ?? POST_BOOT_BATCH_TIMEOUT_MS;
  const batchScript = path.join(
    opts.pluginsDir,
    "uv_provision",
    VENV_BATCH_SCRIPT,
  );
  if (!fs.existsSync(batchScript)) {
    return { ok: false, report: null, error: `批量供给脚本缺失: ${batchScript}` };
  }
  const python = resolveProvisionPython(opts.resourcesPath);
  const child = doSpawn(python, [batchScript, "--plugins-dir", opts.pluginsDir], {
    env: { ...opts.env, AGENTOS_USER_ROOT: opts.userRoot },
    stdio: ["ignore", "pipe", "pipe"],
    windowsHide: true,
  });

  let stdout = "";
  let stderr = "";
  child.stdout?.on("data", (chunk: Buffer) => {
    stdout += chunk.toString("utf-8");
  });
  child.stderr?.on("data", (chunk: Buffer) => {
    for (const line of chunk.toString("utf-8").split("\n")) {
      const trimmed = line.trim();
      if (trimmed !== "") {
        log(`[venv-provision] ${trimmed}`);
      }
    }
    stderr += chunk.toString("utf-8");
  });

  const timedOut = await new Promise<boolean>((resolve) => {
    const timer = setTimeout(() => {
      killTree(child);
      resolve(true);
    }, timeoutMs);
    timer.unref();
    child.once("close", () => resolve(false));
    child.once("error", () => resolve(false));
  });

  if (timedOut) {
    return {
      ok: false,
      report: null,
      timedOut: true,
      error: `批量供给超时（>${Math.round(timeoutMs / 1000)}s），已终止（降级：内核照常启动，待供给插件走复验链）`,
    };
  }

  // close 事件晚于 stdout 尾包到达（Node 流水线），让出微任务队列再解析
  await new Promise((r) => setImmediate(r));
  try {
    const report = JSON.parse(stdout) as VenvBatchReport;
    return { ok: true, report };
  } catch {
    return {
      ok: false,
      report: null,
      error: `批量供给输出非 JSON（exit 异常？）: ${stderr.slice(-400) || stdout.slice(-400)}`,
    };
  }
}

/** 批量结果单行摘要（日志面）。 */
export function summarizeBatchResult(result: VenvBatchResult): string {
  if (!result.ok || result.report === null) {
    return `failed${result.timedOut ? "(timeout)" : ""}: ${result.error ?? "未知"}`;
  }
  const s = result.report.summary;
  const failedIds = result.report.failed.map((f) => f.plugin_id);
  return (
    `targets=${result.report.target_count} duration=${result.report.duration_secs}s ` +
    `built=${s.built ?? 0} hit=${s.hit ?? 0} skip=${s.skip ?? 0} ` +
    `shared_host_ok=${s.shared_host_ok ?? 0} noop=${s.noop ?? 0} failed=${s.failed ?? 0}` +
    (failedIds.length > 0 ? ` (${failedIds.join(",")})` : "")
  );
}

// ── boot 后自愈巡检（awaiting 清零观察 + 粘滞插件复活）──────────────────

/** contract-status 条目（本模块消费的字段子集）。 */
export interface ContractStatusEntry {
  plugin_id: string;
  gates?: { awaiting_provision?: boolean | null };
}
export interface ContractStatusResponse {
  plugins?: ContractStatusEntry[];
}

/** 解析 awaiting_provision 插件 id 清单（纯函数）。 */
export function parseAwaitingPlugins(payload: unknown): string[] {
  const plugins = (payload as ContractStatusResponse | null)?.plugins;
  if (!Array.isArray(plugins)) {
    return [];
  }
  return plugins
    .filter((p) => p?.gates?.awaiting_provision === true)
    .map((p) => p.plugin_id);
}

/**
 * 用户空间 venv 登记处根（与 uv_provision 插件 `registry_root_from_env` 同键序）：
 * `AGENTOS_PLUGIN_VENVS_DIR` 显式覆盖 > `<userRoot>/plugin-venvs`。
 */
export function pluginVenvsDir(
  userRoot: string,
  env: NodeJS.ProcessEnv = process.env,
): string {
  const override = (env.AGENTOS_PLUGIN_VENVS_DIR ?? "").trim();
  if (override !== "") {
    return override;
  }
  return path.join(userRoot, "plugin-venvs");
}

/**
 * venv 解释器是否已在位（纯函数壳，fs 可注入）。落位=用户空间登记处 active 位
 * `<registry>/<id>/.venv`（2026-12-08 落位迁移：venv 本体随用户空间，NSIS 升级
 * 卸载器只删安装目录 → 免删除税；与内核 spawn 兜底解析、uv_provision 落位同源）。
 */
export function venvPresent(
  userRoot: string,
  pluginId: string,
  env: NodeJS.ProcessEnv = process.env,
): boolean {
  return fs.existsSync(
    venvInterpreterPath(
      path.join(pluginVenvsDir(userRoot, env), pluginId, ".venv"),
    ),
  );
}

export interface PostBootWatchOpts {
  pluginsDir: string;
  resourcesPath: string;
  userRoot: string;
  env: NodeJS.ProcessEnv;
  /** 内核 API 基址（http://127.0.0.1:<port>）。 */
  baseUrl: string;
  /** 自动登录凭据（admin env 事实源；null=巡检降级为只补供给不观察）。 */
  credential: { username: string; password: string } | null;
  fetchImpl?: typeof fetch;
  spawnImpl?: typeof spawn;
  /** 延迟注入（测试）；缺省真实 setTimeout。 */
  delay?: (ms: number) => Promise<void>;
  log?: (message: string) => void;
  rounds?: number;
  roundIntervalMs?: number;
  initialDelayMs?: number;
  batchTimeoutMs?: number;
}

async function defaultDelay(ms: number): Promise<void> {
  await new Promise((r) => setTimeout(r, ms));
}

/** admin 登录取 token（失败=null，观测面不抛）。 */
export async function loginAdmin(
  fetchImpl: typeof fetch,
  baseUrl: string,
  credential: { username: string; password: string },
): Promise<string | null> {
  try {
    const res = await fetchImpl(`${baseUrl}/api/v1/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(credential),
      signal: AbortSignal.timeout(10_000),
    });
    if (!res.ok) {
      return null;
    }
    const body = (await res.json()) as { access_token?: string };
    return body.access_token ?? null;
  } catch {
    return null;
  }
}

async function fetchContractStatus(
  fetchImpl: typeof fetch,
  baseUrl: string,
  token: string | null,
): Promise<unknown | null> {
  try {
    const res = await fetchImpl(`${baseUrl}/api/v1/plugins/contract-status`, {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
      signal: AbortSignal.timeout(10_000),
    });
    if (!res.ok) {
      return null;
    }
    return (await res.json()) as unknown;
  } catch {
    return null;
  }
}

/** 复活粘滞插件：重发 enable 触发 G2 复核 + 重注册（热路径，免重启）。 */
async function revivePlugin(
  fetchImpl: typeof fetch,
  baseUrl: string,
  token: string | null,
  pluginId: string,
): Promise<boolean> {
  try {
    const res = await fetchImpl(
      `${baseUrl}/api/v1/plugins/${encodeURIComponent(pluginId)}/enabled`,
      {
        method: "PUT",
        headers: {
          "Content-Type": "application/json",
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
        body: JSON.stringify({ enabled: true }),
        signal: AbortSignal.timeout(60_000),
      },
    );
    return res.ok;
  } catch {
    return false;
  }
}

/**
 * boot 后自愈巡检主循环（有界）：每轮补供给（幂等，正常近零时长）→ 拉
 * contract-status 观察 awaiting_provision → 供给已收敛而内核仍 awaiting 的
 * 粘滞插件重发 enable 复活。awaiting 清零即收束；全程只日志，任何失败不抛。
 */
export async function runPostBootProvisionWatch(
  opts: PostBootWatchOpts,
): Promise<void> {
  const log = opts.log ?? ((message: string) => console.warn(message));
  const delay = opts.delay ?? defaultDelay;
  const fetchImpl = opts.fetchImpl ?? fetch;
  const rounds = opts.rounds ?? POST_BOOT_ROUNDS;
  const roundIntervalMs = opts.roundIntervalMs ?? POST_BOOT_ROUND_INTERVAL_MS;
  await delay(opts.initialDelayMs ?? POST_BOOT_INITIAL_DELAY_MS);

  let token: string | null = null;
  // 复活每插件只发一次：enable 热路径成功后内核账本换新，重发只会重复打
  // （账本粘滞场景下重复 PUT = 轰炸面）；未复活成功的留给后续轮批量+复验链。
  const revivalAttempted = new Set<string>();
  for (let round = 1; round <= rounds; round += 1) {
    const batch = await runVenvProvisionBatch({
      pluginsDir: opts.pluginsDir,
      resourcesPath: opts.resourcesPath,
      userRoot: opts.userRoot,
      env: opts.env,
      timeoutMs: opts.batchTimeoutMs,
      spawnImpl: opts.spawnImpl,
      log,
    });
    log(`[venv-provision] 巡检第 ${round}/${rounds} 轮: ${summarizeBatchResult(batch)}`);

    if (opts.credential !== null) {
      token = token ?? (await loginAdmin(fetchImpl, opts.baseUrl, opts.credential));
      const contract = token
        ? await fetchContractStatus(fetchImpl, opts.baseUrl, token)
        : null;
      if (contract === null) {
        log("[venv-provision] contract-status 不可达（内核未就绪或无凭据），下轮再试");
      } else {
        const awaiting = parseAwaitingPlugins(contract);
        if (awaiting.length === 0) {
          log("[venv-provision] awaiting_provision=0，供给面收敛（自愈巡检收束）");
          return;
        }
        const batchClean = batch.ok && batch.report !== null && batch.report.failed.length === 0;
        if (batchClean) {
          // 供给已收敛而内核仍 awaiting：粘滞（熔断盖住复验豁免）→ 复活杠杆
          for (const pluginId of awaiting) {
            if (revivalAttempted.has(pluginId)) {
              continue;
            }
            if (!venvPresent(opts.userRoot, pluginId, opts.env)) {
              continue; // 磁盘事实与账本不一致的保守处理：等复验链自行追
            }
            revivalAttempted.add(pluginId);
            const revived = await revivePlugin(fetchImpl, opts.baseUrl, token, pluginId);
            log(
              `[venv-provision] 复活 ${pluginId}: ${revived ? "enable 重发成功（G2 复核+重注册）" : "enable 重发失败"}`,
            );
          }
        } else {
          log("[venv-provision] 供给未收敛（批量仍有失败），等待下轮补供给");
        }
      }
    } else if (round === 1) {
      log(
        "[venv-provision] 无自动登录凭据：boot 后巡检只补供给，不复观察 awaiting（降级）",
      );
    }
    await delay(roundIntervalMs);
  }
  log(`[venv-provision] 自愈巡检 ${rounds} 轮结束（未观察到 awaiting 清零；如仍有插件不可用请查看 contract-status）`);
}

/** 触发 boot 后巡检（fire-and-forget；观测面零反噬）。 */
export function startPostBootProvisionWatch(opts: PostBootWatchOpts): void {
  void runPostBootProvisionWatch(opts).catch((err) => {
    (opts.log ?? ((m: string) => console.warn(m)))(
      `[venv-provision] 巡检异常终止: ${String(err)}`,
    );
  });
}
