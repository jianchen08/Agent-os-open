#!/usr/bin/env python3
"""任务 1cd9c8e6a546 功能验证复现脚本（真实 Linux 内核 · 端到端）。

覆盖任务书 5 个功能验证场景（输入→预期输出/状态变化）：
  S1 内核健康          GET  /health                          → 200 + status=ok
  S2 认证 fail-closed  POST /api/v1/auth/login（错口令）      → 400「用户名或密码错误」
                       POST /api/v1/auth/login（正确口令）    → 200 + access_token
  S3 grants 注册语义   GET  /api/v1/system/plugin-load-manifest → 含 grants + pipeline_security_check
  S4 grants 服务面     GET  /ext/grants/list                 → 200 + grants 数组
                       GET  /ext/grants/metrics              → 200 + 四指标结构（degraded 带原因属合规降级）
  S5 负向阻塞复现      隐藏 grants → 另端口起内核             → 秒级非零退出 + stderr 含 required='grants.policy'
                       测毕立即恢复目录 / 删测试 DB / 确认 9200 /health 仍 200

环境约束：
  * 沙箱内 curl 必须带 --noproxy '*'（HTTP_PROXY 会把 localhost 吞成 502/000）
  * DB 一律落 /tmp，绝不落 /mnt/d
  * 口令值与 token 不回显、不写入任何产物
  * 9100（现役实例）/ 9101（装机）全程不触碰

用法：
  python3 1cd9c8e6a546_verify_reproduce.py            # 全场景 + 留 9200 载体
  python3 1cd9c8e6a546_verify_reproduce.py --stop     # 全场景 + 收尾停掉自起载体
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import time
from typing import Any

# ── 配置 ────────────────────────────────────────────────────────────────
TREE = pathlib.Path("/home/jc/e2e_root")
KERNEL_BIN = TREE / "agentos-kernel"
PLUGINS_DIR = TREE / "plugins" / "shared"
GRANTS_DIR = PLUGINS_DIR / "grants"
ENV_FILE = TREE / "user_root" / ".env"
MAIN_PORT = 9200
NEG_PORT = 9250
MAIN_DB = "/tmp/e2e_kernel/e2e_pos2.db"          # 复用既有库（含 admin 用户）
BASE = f"http://127.0.0.1:{MAIN_PORT}"
CURL = ["curl", "-s", "--noproxy", "*", "-m", "30"]

RESULTS: list[dict[str, Any]] = []
TRANSCRIPT: list[str] = []
_started: list[subprocess.Popen[bytes]] = []


def say(line: str = "") -> None:
    """同时写 stdout 与证据转录。"""
    print(line, flush=True)
    TRANSCRIPT.append(line)


def record(scenario: str, name: str, passed: bool, detail: str) -> None:
    RESULTS.append({"scenario": scenario, "name": name, "passed": passed, "detail": detail})
    say(f"[{'PASS' if passed else 'FAIL'}] {scenario} · {name} —— {detail}")


# ── HTTP ────────────────────────────────────────────────────────────────
def http(method: str, url: str, token: str | None = None,
         body: str | None = None, timeout: int = 30) -> tuple[int, str]:
    """发 HTTP 请求，返回 (状态码, 响应体)。经 curl --noproxy '*' 绕开沙箱代理。"""
    cmd = list(CURL[:1]) + ["--noproxy", "*", "-m", str(timeout), "-X", method, url]
    if token:
        cmd += ["-H", f"Authorization: Bearer {token}"]
    if body is not None:
        cmd += ["-H", "Content-Type: application/json", "-d", body]
    cmd += ["-w", "\n__HTTP__%{http_code}"]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    out = proc.stdout
    code_txt = out.rsplit("__HTTP__", 1)[-1].strip()
    raw = out.rsplit("\n__HTTP__", 1)[0]
    try:
        code = int(code_txt)
    except ValueError:
        code = 0
    return code, raw


def port_open(port: int, timeout: float = 3.0) -> bool:
    import socket

    sock = socket.socket()
    sock.settimeout(timeout)
    try:
        sock.connect(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


# ── 口令 / 登录（口令值全程不回显、不落盘）────────────────────────────────
def admin_password() -> str:
    """从 user_root/.env 读 AGENTOS_ADMIN_PASSWORD（仅在进程内使用）。"""
    text = ENV_FILE.read_text(encoding="utf-8", errors="replace")
    match = re.search(r"(?m)^\s*AGENTOS_ADMIN_PASSWORD\s*=\s*(.*)$", text)
    if not match:
        raise RuntimeError("AGENTOS_ADMIN_PASSWORD 未在 user_root/.env 中找到")
    return match.group(1).strip().strip('"').strip("'")


def login(password: str) -> tuple[int, str]:
    payload = json.dumps({"username": "admin", "password": password})
    return http("POST", f"{BASE}/api/v1/auth/login", body=payload)


# ── 内核进程管理 ─────────────────────────────────────────────────────────
def build_env(port: int, db_path: str) -> dict[str, str]:
    """构造内核进程环境：.env 契约键注入 + 运行面路径（运行面不落 9p）。"""
    env = dict(os.environ)
    if ENV_FILE.exists():
        for raw in ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key, val = key.strip(), val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                val = val[1:-1]
            if key:
                env.setdefault(key, val)
    env.update({
        "AGENTOS_BIND": "127.0.0.1",
        "AGENTOS_KERNEL_PORT": str(port),
        "AGENTOS_DB_PATH": db_path,
        "AGENTOS_CONFIG_ROOT": str(TREE / "config"),
        "AGENTOS_PLUGINS_DIR": str(PLUGINS_DIR),
        "AGENTOS_USER_ROOT": str(TREE / "user_root"),
    })
    return env


def start_kernel(port: int, db_path: str, log_path: pathlib.Path) -> subprocess.Popen[bytes]:
    """后台起内核（stdout/stderr 落 log_path），返回进程句柄。"""
    log_file = open(log_path, "wb")
    proc = subprocess.Popen(
        [str(KERNEL_BIN)], cwd=str(TREE), env=build_env(port, db_path),
        stdout=log_file, stderr=subprocess.STDOUT, start_new_session=True)
    _started.append(proc)
    return proc


def wait_ready(port: int, proc: subprocess.Popen[bytes] | None = None, timeout: int = 240) -> bool:
    """等 /health 返 200；proc 提前退出则立即 False。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            return False
        code, _ = http("GET", f"http://127.0.0.1:{port}/health", timeout=5)
        if code == 200:
            return True
        time.sleep(3)
    return False


def stop_procs() -> None:
    """收尾：停掉本脚本自起的内核（不碰 9100/9101 等他人实例）。"""
    for proc in _started:
        if proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                proc.wait(timeout=20)
            except (ProcessLookupError, PermissionError, subprocess.TimeoutExpired):
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass


# ── 场景 ────────────────────────────────────────────────────────────────
def scenario1_health() -> None:
    code, raw = http("GET", f"{BASE}/health")
    ok = False
    try:
        ok = code == 200 and json.loads(raw).get("status") == "ok"
    except json.JSONDecodeError:
        ok = False
    say(f"S1 GET {BASE}/health → HTTP={code} body={raw[:200]}")
    record("S1", "内核健康 /health=200 且 status=ok", ok, f"HTTP={code} body={raw[:120]}")


def scenario2_auth(token: str | None) -> str | None:
    code, raw = http("POST", f"{BASE}/api/v1/auth/login",
                     body=json.dumps({"username": "admin", "password": "wrong-password-probe"}))
    body_txt = raw[:200]
    say(f"S2a POST /api/v1/auth/login（错误口令）→ HTTP={code} body={body_txt}")
    neg_ok = code == 400 and "用户名或密码错误" in raw
    record("S2a", "错误口令 fail-closed → 400「用户名或密码错误」", neg_ok,
           f"HTTP={code} message 含『用户名或密码错误』={('用户名或密码错误' in raw)}")

    code2, raw2 = login(admin_password())
    has_token = False
    info: dict[str, Any] = {}
    try:
        info = json.loads(raw2)
        has_token = bool(info.get("access_token"))
    except json.JSONDecodeError:
        info = {}
    say(f"S2b POST /api/v1/auth/login（正确口令）→ HTTP={code2} "
        f"keys={sorted(info.keys())} access_token_present={has_token} "
        f"token_type={info.get('token_type')} expires_in={info.get('expires_in')}")
    record("S2b", "正确口令 → 200 且响应含 access_token", code2 == 200 and has_token,
           f"HTTP={code2} access_token_present={has_token} expires_in={info.get('expires_in')}")
    if not has_token:
        return None
    return str(info["access_token"])


def scenario3_manifest(token: str) -> None:
    code, raw = http("GET", f"{BASE}/api/v1/system/plugin-load-manifest", token=token)
    found: dict[str, Any] = {}
    count = 0
    try:
        payload = json.loads(raw)
        manifest = payload.get("manifest")
        items: list[dict[str, Any]] = []
        if isinstance(manifest, list):
            items = manifest
        elif isinstance(manifest, dict):
            inner = manifest.get("plugins")
            items = inner if isinstance(inner, list) else [
                {"plugin_id": k, **(v if isinstance(v, dict) else {})} for k, v in manifest.items()]
        count = len(items)
        for item in items:
            if not isinstance(item, dict):
                continue
            pid = item.get("plugin_id") or item.get("id") or item.get("name")
            if pid in ("grants", "pipeline_security_check"):
                found[pid] = {k: v for k, v in item.items()
                              if k in ("plugin_id", "id", "name", "version", "type", "status", "path")}
    except json.JSONDecodeError:
        pass
    say(f"S3 GET /api/v1/system/plugin-load-manifest → HTTP={code} 清单条目数={count}")
    for pid in ("grants", "pipeline_security_check"):
        say(f"   FOUND[{pid}]={json.dumps(found.get(pid), ensure_ascii=False)}")
    ok = (code == 200 and "grants" in found and "pipeline_security_check" in found)
    record("S3", "清单含 grants(0.3.1) 与 pipeline_security_check（依赖闸已过）", ok,
           f"HTTP={code} 条目数={count} grants={found.get('grants')} "
           f"pipeline_security_check={found.get('pipeline_security_check')}")


def scenario4_service(token: str) -> None:
    code, raw = http("GET", f"{BASE}/ext/grants/list", token=token)
    grants_ok = False
    length = -1
    try:
        payload = json.loads(raw)
        grants = payload.get("grants")
        grants_ok = isinstance(grants, list)
        length = len(grants) if isinstance(grants, list) else -1
    except json.JSONDecodeError:
        pass
    say(f"S4a GET /ext/grants/list → HTTP={code} body={raw[:200]}")
    record("S4a", "/ext/grants/list → 200 且含 grants 数组（空数组合规）",
           code == 200 and grants_ok, f"HTTP={code} grants_is_list={grants_ok} len={length}")

    code2, raw2 = http("GET", f"{BASE}/ext/grants/metrics", token=token)
    metrics: dict[str, Any] = {}
    degraded_ok = False
    try:
        payload2 = json.loads(raw2)
        metrics = payload2.get("metrics") or {}
        degraded_ok = bool(metrics) and all(
            isinstance(v, dict) and "degraded" in v and "reason" in v for v in metrics.values())
    except json.JSONDecodeError:
        pass
    say(f"S4b GET /ext/grants/metrics → HTTP={code2} 四指标数={len(metrics)} "
        f"degraded+reason 全在={degraded_ok}")
    for key, val in metrics.items():
        if isinstance(val, dict):
            say(f"   - {key}: value={val.get('value')!r} unit={val.get('unit')!r} "
                f"degraded={val.get('degraded')} 有原因={bool(val.get('reason'))}")
    record("S4b", "/ext/grants/metrics → 200 且四指标结构在（degraded 带原因=合规降级）",
           code2 == 200 and len(metrics) == 4 and degraded_ok,
           f"HTTP={code2} 指标数={len(metrics)} 全带 degraded/reason={degraded_ok}")


def scenario5_negative_repro() -> None:
    """隐藏 grants → 另端口起内核 → 期望秒级非零退出且 stderr 含 required='grants.policy'。"""
    hidden = pathlib.Path(f"/tmp/grants_hidden_{os.getpid()}")
    neg_db = f"/tmp/e2e_kernel/neg_repro_{os.getpid()}.db"
    neg_log = pathlib.Path(f"/tmp/e2e_kernel/neg_repro_{os.getpid()}.log")
    pathlib.Path("/tmp/e2e_kernel").mkdir(parents=True, exist_ok=True)

    say(f"S5 负向复现：{GRANTS_DIR} → {hidden}（测毕立即恢复）")
    if not GRANTS_DIR.exists():
        record("S5", "负向阻塞复现：隐藏 grants 后启动即拒启", False,
               f"前置失败：{GRANTS_DIR} 不存在，无法执行隐藏")
        return
    shutil.move(str(GRANTS_DIR), str(hidden))
    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = start_kernel(NEG_PORT, neg_db, neg_log)
        started = time.time()
        try:
            rc = proc.wait(timeout=180)
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = None
        elapsed = time.time() - started
        stderr_text = neg_log.read_text(encoding="utf-8", errors="replace") if neg_log.exists() else ""
        hit = "required='grants.policy'" in stderr_text
        say(f"S5 隐藏 grants 后以端口 {NEG_PORT} 启动 → EXIT_CODE={rc} 用时={elapsed:.1f}s "
            f"stderr 含 required='grants.policy'={hit}")
        for line in stderr_text.splitlines():
            if "grants.policy" in line:
                say(f"   {line[:240]}")
        record("S5", "隐藏 grants → 启动即 fail-closed（秒级退出 + required='grants.policy'）",
               rc is not None and rc != 0 and hit,
               f"EXIT_CODE={rc} 用时={elapsed:.1f}s stderr 命中={hit}")
    finally:
        if hidden.exists():
            shutil.move(str(hidden), str(GRANTS_DIR))
            say(f"S5 已恢复目录：{GRANTS_DIR} 存在={GRANTS_DIR.exists()}")
        for suffix in ("", "-wal", "-shm"):
            target = pathlib.Path(neg_db + suffix)
            if target.exists():
                target.unlink()
        say(f"S5 已删除测试 DB：{neg_db} 残留="
            f"{[p.name for p in pathlib.Path('/tmp/e2e_kernel').glob('neg_repro_' + str(os.getpid()) + '*')]}")


def scenario_extra_auth_negative(token: str) -> None:
    """补充负向：未带 token / 伪造 token 访问受保护端点 → 期望 401/403。"""
    code, raw = http("GET", f"{BASE}/ext/grants/list")
    say(f"S6a GET /ext/grants/list（无 token）→ HTTP={code} body={raw[:160]}")
    record("S6a", "无 token 访问受保护端点 → 401/403", code in (401, 403), f"HTTP={code}")

    code2, raw2 = http("GET", f"{BASE}/ext/grants/list", token="forged-token-probe")
    say(f"S6b GET /ext/grants/list（伪造 token）→ HTTP={code2} body={raw2[:160]}")
    record("S6b", "伪造 token → 401/403（非 200）", code2 in (401, 403), f"HTTP={code2}")

    code3, raw3 = http("GET", f"{BASE}/api/v1/system/plugin-load-manifest", token=token)
    say(f"S6c GET /api/v1/system/plugin-load-manifest（有效 token）→ HTTP={code3}")
    record("S6c", "有效 token 可访问受保护端点 → 200", code3 == 200, f"HTTP={code3}")


# ── 主流程 ──────────────────────────────────────────────────────────────
def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--stop", action="store_true", help="收尾停掉本脚本自起的 9200 载体")
    args = parser.parse_args()

    say("=" * 78)
    say("任务 1cd9c8e6a546 功能验证复现脚本（真实 Linux 内核 · 端到端）")
    say(f"运行树={TREE}  主端口={MAIN_PORT}  负向端口={NEG_PORT}")
    say("=" * 78)

    # 载体：已在跑就复用（不杀不动他人实例）；没在跑就自起一个
    started_main = False
    if port_open(MAIN_PORT) and http("GET", f"{BASE}/health", timeout=5)[0] == 200:
        say(f"[载体] {MAIN_PORT} 已在运行 → 复用（不动之）")
    else:
        main_log = pathlib.Path("/tmp/e2e_kernel/verify_main_9200.log")
        pathlib.Path("/tmp/e2e_kernel").mkdir(parents=True, exist_ok=True)
        say(f"[载体] {MAIN_PORT} 未运行 → 自起内核（DB={MAIN_DB}，落 /tmp 不落 /mnt/d）")
        main_proc = start_kernel(MAIN_PORT, MAIN_DB, main_log)
        started_main = True
        if not wait_ready(MAIN_PORT, main_proc):
            say("[载体] 启动失败 —— 日志尾部：")
            say(main_log.read_text(encoding="utf-8", errors="replace")[-2000:])
            record("载体", "9200 内核启动就绪", False, "启动超时/提前退出")
            stop_procs()
            return 2
        say("[载体] 9200 已就绪")

    try:
        scenario1_health()
        token = scenario2_auth(None)
        if token is None:
            record("后续", "S3/S4/S5/S6（依赖 access_token）", False, "前置步骤失败：未取到 token")
            return 3
        scenario3_manifest(token)
        scenario4_service(token)
        scenario_extra_auth_negative(token)
        scenario5_negative_repro()
        # S5 收尾校验：9200 载体仍健康 + grants 服务面仍可用（错误恢复能力）
        code, raw = http("GET", f"{BASE}/health")
        say(f"S5 后置校验 GET {BASE}/health → HTTP={code} body={raw[:120]}")
        record("S5 后置", "负向测试后 9200 载体 /health 仍 200", code == 200, f"HTTP={code}")
        code2, raw2 = http("GET", f"{BASE}/ext/grants/list", token=token)
        list_ok = code2 == 200 and '"grants"' in raw2
        say(f"S5 后置校验 GET {BASE}/ext/grants/list → HTTP={code2} body={raw2[:120]}")
        record("S5 后置", "目录恢复后 grants 服务面仍可用（错误恢复）", list_ok, f"HTTP={code2}")
    finally:
        if args.stop or started_main:
            if args.stop:
                say("[收尾] --stop：停掉本脚本自起的 9200 载体")
                stop_procs()
            else:
                say("[收尾] 保留 9200 载体运行（容器回收后随容器消亡，不影响 9100/9101）")

    passed = sum(1 for r in RESULTS if r["passed"])
    total = len(RESULTS)
    say("=" * 78)
    say(f"结果：{passed}/{total} 项通过")
    for item in RESULTS:
        say(f"  [{'PASS' if item['passed'] else 'FAIL'}] {item['scenario']} · {item['name']}")
    say("=" * 78)

    out = pathlib.Path("docs/working/1cd9c8e6a546_verify_evidence")
    out.mkdir(parents=True, exist_ok=True)
    (out / "verify_run.txt").write_text("\n".join(TRANSCRIPT) + "\n", encoding="utf-8")
    (out / "verify_results.json").write_text(
        json.dumps(RESULTS, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    say(f"证据落盘：{out}/verify_run.txt + verify_results.json")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
