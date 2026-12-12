#!/usr/bin/env python3
# @feature: FP-0.2.内核内存治理 同负载基准测量脚手架（负载生成） | @ci: scripts-lint
"""同负载基准：负载生成器——管道槽与查询端按发车计划开环执行。

设计真值 = docs/working/perf_20261209/基准场景与测量规程.md。

- 开环：发车时刻钉在计划的栅格上，不随系统快慢变化；栅格点已过（上一轮在飞）
  就跳过并落事件，不补发、不堆积——修复前后两次测量的名义负载逐时刻相同，
  跳过数是场景有效性的判据之一。
- 查询端模拟的是「用户的查询动作」（打开页面触发的聚合端点序列），不是应用
  内部轮询——轮询本身是被优化的对象。
- 预检 fail-closed：内核端口、库路径、用户空间必须显式且不得指到装机版；hindsight
  三变量（HINDSIGHT_PORT / HINDSIGHT_API_DATABASE_URL / HINDSIGHT_DATA_DIR）在
  装载向量相关插件时必须显式给出独立值——本机 pg0 按实例名全局识别，装机版
  的生产记忆库（API 8420）默认实例名就叫 hindsight，缺省不安全就不开跑。
  干跑（dry_run=True）是离线校验，不要求任何环境变量。

执行模式：sequential（合并全部负载源后按计划时刻顺序同步执行，供干跑与测试）
与 threaded（每源一线程真实睡眠，供阶段 B 实测）。
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from bench_sampler import JsonlLog, read_jsonl
from bench_schedule import Plan

#: 装机默认端口与目录（fail-closed 黑名单；命中即拒绝开跑）。
#: `%APPDATA%\agentos` 展开后形如 `...\AppData\Roaming\agentos`。
_FORBIDDEN_SUBSTRINGS = ("roaming\\agentos", "agentos-r297-main")
_FORBIDDEN_PORTS = frozenset({"9100", "9101", "8420"})
_KERNEL_PORT_KEY = "AGENTOS_KERNEL_PORT"
_HINDSIGHT_KEYS = ("HINDSIGHT_PORT", "HINDSIGHT_API_DATABASE_URL", "HINDSIGHT_DATA_DIR")


def _norm(value: str) -> str:
    return value.replace("/", "\\").lower()


def preflight(env: Mapping[str, str], *, hindsight_enabled: bool = True, dry_run: bool = False) -> list[str]:
    """开跑前的环境预检；返回全部违规（空 = 通过）。

    hindsight_enabled=False 表示测量配置已不装载向量相关插件（口径注明
    「不含向量模型进程」），此时不要求三变量。
    """
    if dry_run:
        return []  # 干跑是离线校验：不接触内核，不要求环境
    problems: list[str] = []
    port = env.get(_KERNEL_PORT_KEY, "").strip()
    if not port or not port.isdigit() or port in _FORBIDDEN_PORTS:
        problems.append(
            f"{_KERNEL_PORT_KEY} 必须显式设为非默认端口（不得为 9100/9101/8420），现 {port or '（未设）'!r}"
        )
    for key in ("AGENTOS_DB_PATH", "AGENTOS_USER_ROOT"):
        value = env.get(key, "").strip()
        if not value:
            problems.append(f"{key} 必须显式设置（隔离数据目录 / 用户空间）")
            continue
        if any(token in _norm(value) for token in _FORBIDDEN_SUBSTRINGS):
            problems.append(f"{key} 指向装机版目录（{_norm(value)}），禁止——测量实例必须用独立数据目录")
    if hindsight_enabled:
        for key in _HINDSIGHT_KEYS:
            value = env.get(key, "").strip()
            if not value:
                problems.append(f"{key} 必须显式设置（hindsight 本机按实例名全局识别，缺省可能连上装机生产库）")
                continue
            if key == "HINDSIGHT_PORT" and value in _FORBIDDEN_PORTS:
                problems.append(f"{key} 不得用装机默认端口 8420，现 {value!r}")
            if key != "HINDSIGHT_PORT" and any(token in _norm(value) for token in _FORBIDDEN_SUBSTRINGS):
                problems.append(f"{key} 指向装机版目录（{_norm(value)}），禁止")
    return problems


@dataclass(frozen=True)
class RunOutcome:
    """一次负载动作的结果。"""

    ok: bool
    ms: float
    error: str | None = None


class ChatRunner(Protocol):
    """执行一个管道轮（发消息到收束）。"""

    def __call__(self, slot: int, run_no: int) -> RunOutcome: ...


class QueryRunner(Protocol):
    """执行一个查询轮（固定端点序列）。"""

    def __call__(self, client: int, round_no: int) -> RunOutcome: ...


@dataclass(frozen=True)
class LoadStats:
    """一轮负载的发车 / 跳过 / 出错计数。"""

    chat_issues: int = 0
    chat_skips: int = 0
    chat_errors: int = 0
    query_issues: int = 0
    query_skips: int = 0
    query_errors: int = 0

    def __add__(self, other: LoadStats) -> LoadStats:
        return LoadStats(
            chat_issues=self.chat_issues + other.chat_issues,
            chat_skips=self.chat_skips + other.chat_skips,
            chat_errors=self.chat_errors + other.chat_errors,
            query_issues=self.query_issues + other.query_issues,
            query_skips=self.query_skips + other.query_skips,
            query_errors=self.query_errors + other.query_errors,
        )


class _InstantChat:
    def __call__(self, slot: int, run_no: int) -> RunOutcome:
        return RunOutcome(True, 0.0, None)


class _InstantQuery:
    def __call__(self, client: int, round_no: int) -> RunOutcome:
        return RunOutcome(True, 0.0, None)


class LoadExecutor:
    """开环执行器。sequential = 合并全部负载源按计划时刻顺序同步执行（干跑/测试）；
    threaded = 每源一线程真实睡眠（阶段 B 实测）。"""

    def __init__(
        self,
        plan: Plan,
        *,
        chat: ChatRunner,
        query: QueryRunner | None,
        log: JsonlLog,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        lag_tolerance_s: float = 0.5,
        dry_run: bool = False,
    ) -> None:
        self._plan = plan
        self._chat: ChatRunner = _InstantChat() if dry_run else chat
        self._query: QueryRunner | None = None
        if query is not None:
            self._query = _InstantQuery() if dry_run else query
        self._log = log
        self._clock = clock
        self._wall = wall
        self._sleep = sleep
        self._lag = lag_tolerance_s

    def run(self, *, threaded: bool = False) -> LoadStats:
        if threaded:
            return self._run_threaded()
        stats = LoadStats()
        start = self._clock()
        for t, kind, source, run_no in self._merged_issues():
            now = self._clock() - start
            if now > t + self._lag:
                stats = stats + self._record_skip(kind, source, run_no, t, start)
                continue
            if t > now:
                self._sleep(t - now)
            stats = stats + self._record_issue(kind, source, run_no, start)
        return stats

    def _run_threaded(self) -> LoadStats:
        """每源一线程：同一源内按时刻表顺序同步执行，源与源之间真实并发。

        开环语义不变——某源上一轮在飞拖过了下一班栅格点，该班直接记跳过；
        不同源互不等待。（线程池异常原样上抛：那属于执行器缺陷，不许静默吞掉。）
        """
        start = self._clock()
        groups: list[tuple[str, int, tuple[float, ...]]] = [
            ("chat", slot, times) for slot, times in enumerate(self._plan.pipeline_issues)
        ]
        if self._query is not None:
            groups.extend(("query", client, times) for client, times in enumerate(self._plan.query_issues))
        if not groups:
            return LoadStats()
        with ThreadPoolExecutor(max_workers=len(groups), thread_name_prefix="bench-load") as pool:
            futures = [pool.submit(self._run_source, kind, source, times, start) for kind, source, times in groups]
            stats = LoadStats()
            for future in futures:
                stats = stats + future.result()
        return stats

    def _run_source(self, kind: str, source: int, times: tuple[float, ...], start: float) -> LoadStats:
        stats = LoadStats()
        for run_no, t in enumerate(times, start=1):
            now = self._clock() - start
            if now > t + self._lag:
                stats = stats + self._record_skip(kind, source, run_no, t, start)
                continue
            if t > now:
                self._sleep(t - now)
            stats = stats + self._record_issue(kind, source, run_no, start)
        return stats

    def _merged_issues(self) -> list[tuple[float, str, int, int]]:
        """合并全部负载源的发车时刻，按计划顺序输出 (t, "chat"|"query", 源号, 轮号)。"""
        events: list[tuple[float, str, int, int]] = []
        for slot, times in enumerate(self._plan.pipeline_issues):
            events.extend((t, "chat", slot, run_no + 1) for run_no, t in enumerate(times))
        if self._query is not None:
            for client, times in enumerate(self._plan.query_issues):
                events.extend((t, "query", client, run_no + 1) for run_no, t in enumerate(times))
        events.sort(key=lambda item: (item[0], item[1], item[2]))
        return events

    def _emit(
        self,
        kind: str,
        source: int,
        run_no: int,
        phase: str,
        t_rel: float,
        outcome: RunOutcome | None,
        skip_reason: str | None,
    ) -> None:
        record: dict[str, object] = {
            "t": self._wall(),
            "t_rel": round(t_rel, 3),
            "kind": f"{kind}_{phase}",
            # issue 拍的 ok = 已按计划发车；done 拍带 runner 结果；skip 拍恒 False
            "ok": True if phase == "issue" else (outcome.ok if outcome is not None else False),
            "ms": outcome.ms if outcome is not None else 0.0,
            "error": outcome.error if outcome is not None else skip_reason,
        }
        if kind == "chat":
            record["slot"] = source
            record["run"] = run_no
        else:
            record["client"] = source
            record["round"] = run_no
        self._log.append(record)

    def _record_issue(self, kind: str, source: int, run_no: int, start: float) -> LoadStats:
        t_rel = self._clock() - start
        self._emit(kind, source, run_no, "issue", t_rel, None, None)
        runner: Callable[[int, int], RunOutcome]
        if kind == "chat":
            runner = self._chat
        else:
            assert self._query is not None, "query 事件要求注入查询执行器"
            runner = self._query
        started = self._clock()
        try:
            outcome = runner(source, run_no)
        except Exception as exc:  # noqa: BLE001 —— 负载线程里的任何异常都按该轮失败入账，不许静默丢
            outcome = RunOutcome(False, (self._clock() - started) * 1000.0, f"runner 异常: {exc!r}")
        self._emit(kind, source, run_no, "done", self._clock() - start, outcome, None)
        if kind == "chat":
            return LoadStats(chat_issues=1, chat_errors=0 if outcome.ok else 1)
        return LoadStats(query_issues=1, query_errors=0 if outcome.ok else 1)

    def _record_skip(self, kind: str, source: int, run_no: int, t: float, start: float) -> LoadStats:
        self._emit(
            kind,
            source,
            run_no,
            "skip",
            self._clock() - start,
            None,
            f"发车栅格已过（上一轮在飞未完，t={t:.1f}s），开环跳过不补发",
        )
        return LoadStats(chat_skips=1) if kind == "chat" else LoadStats(query_skips=1)


def read_events(path: Path) -> Iterator[dict[str, object]]:
    """读负载事件 JSONL（逐行；缺 kind 的行上抛）。"""
    for record in read_jsonl(path):
        if "kind" not in record:
            raise ValueError(f"负载事件缺 kind 字段：{record!r}")
        yield record


class KernelClient:
    """内核 HTTP 薄客户端：健康闸 + 一个管道轮（每槽建一次会话、逐轮发消息）。"""

    def __init__(self, base_url: str, *, token: str, timeout_s: float = 60.0) -> None:
        self._base = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout_s
        self._sessions: dict[int, str] = {}

    def health(self) -> bool:
        try:
            with urllib.request.urlopen(f"{self._base}/health", timeout=5) as resp:  # noqa: S310 —— 隔离实例回环地址
                return resp.status == 200
        except (urllib.error.URLError, OSError):
            return False

    def _post(self, path: str, payload: dict[str, object]) -> tuple[int, dict[str, object]]:
        req = urllib.request.Request(
            f"{self._base}{path}",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self._token}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self._timeout) as resp:  # noqa: S310 —— 隔离实例回环地址
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
            return resp.status, body if isinstance(body, dict) else {}

    def _session(self, slot: int) -> str:
        if slot not in self._sessions:
            _status, body = self._post("/api/v1/sessions", {"title": f"bench-slot-{slot}"})
            thread_id = body.get("thread_id")
            if not isinstance(thread_id, str) or not thread_id:
                raise RuntimeError(f"创建会话失败：响应缺 thread_id（{body!r}）")
            self._sessions[slot] = thread_id
        return self._sessions[slot]

    def chat(self, slot: int, run_no: int, message: str) -> RunOutcome:
        """发一轮消息并等收束（内核 HTTP chat 同步等 outcome）。"""
        t0 = time.monotonic()
        try:
            session_id = self._session(slot)
        except (urllib.error.URLError, RuntimeError, OSError) as exc:
            return RunOutcome(False, (time.monotonic() - t0) * 1000.0, f"建会话失败: {exc}")
        try:
            status, body = self._post("/api/v1/chat", {"message": message, "session_id": session_id})
        except (urllib.error.URLError, OSError) as exc:
            return RunOutcome(False, (time.monotonic() - t0) * 1000.0, f"chat 请求失败: {exc}")
        ms = (time.monotonic() - t0) * 1000.0
        if status != 200:
            return RunOutcome(False, ms, f"chat HTTP {status}")
        if body.get("failed"):
            return RunOutcome(False, ms, f"chat failed: {str(body.get('content'))[:200]}")
        content = body.get("content")
        if not isinstance(content, str) or not content.strip():
            return RunOutcome(False, ms, "chat 响应缺 content")
        return RunOutcome(True, ms, None)


class KernelQueryClient:
    """用户的「打开页面」查询动作：固定端点序列，每轮按序打完全部 GET。

    §1：查询端模拟用户页面触发的聚合端点序列（不是应用内部轮询——轮询本身是被
    优化的对象）。路径与顺序写死；任一端点非 200 或请求异常即该轮失败。
    """

    #: 固定顺序（规程 §1）；改序列须同步改规程并在报告回显。
    PATHS: tuple[str, ...] = (
        "/api/v1/pipelines/state",
        "/api/v1/pipelines/runs?limit=500",
        "/ext/monitoring/token-usage",
        "/ext/monitoring/token-usage/by-time",
        "/ext/approval_service/approval/inbox",
        "/ext/cost_control/usage/statistics",
        "/api/v1/plugins/hosts",
    )

    def __init__(
        self, base_url: str, *, token: str, timeout_s: float = 30.0, paths: tuple[str, ...] | None = None
    ) -> None:
        self._base = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}"}
        self._timeout = timeout_s
        self._paths = self.PATHS if paths is None else paths

    def _get(self, path: str) -> None:
        req = urllib.request.Request(f"{self._base}{path}", headers=self._headers, method="GET")
        with urllib.request.urlopen(req, timeout=self._timeout) as resp:  # noqa: S310 —— 隔离实例回环地址
            if resp.status != 200:
                raise RuntimeError(f"{path} HTTP {resp.status}")
            resp.read()

    def __call__(self, client: int, round_no: int) -> RunOutcome:
        t0 = time.monotonic()
        try:
            for path in self._paths:
                self._get(path)
        except (urllib.error.URLError, OSError, RuntimeError) as exc:
            return RunOutcome(False, (time.monotonic() - t0) * 1000.0, f"查询端序列失败: {exc}")
        return RunOutcome(True, (time.monotonic() - t0) * 1000.0, None)


def main(argv: list[str] | None = None) -> int:
    """CLI：干跑离线校验发车计划；非干跑做环境预检后按计划真实发车（threaded）。"""
    import argparse
    import sys

    from bench_schedule import Timing, WorkloadSpec, build_plan, find_scenario

    parser = argparse.ArgumentParser(description="负载发车（干跑校验 / 真实开环 threaded）")
    parser.add_argument("--scenario", default="S1", help="标准场景号（S0–S4 或 make_scenario 组合）")
    parser.add_argument("--warmup", type=float, default=300.0)
    parser.add_argument("--measure", type=float, default=600.0)
    parser.add_argument("--dry-run", action="store_true", help="离线校验：假执行器零耗时走完整时间轴")
    parser.add_argument("--out", required=True, type=Path, help="事件 JSONL 输出路径")
    parser.add_argument("--base-url", default=None, help="内核地址；缺省取 http://127.0.0.1:$AGENTOS_KERNEL_PORT")
    parser.add_argument("--token", default=None, help="登录 token（非干跑必填）")
    parser.add_argument("--timeout", type=float, default=60.0, help="单个请求超时（秒）")
    parser.add_argument(
        "--no-hindsight",
        action="store_true",
        help="测量配置不装载向量相关插件（口径注明『不含向量模型进程』），预检不要求三变量",
    )
    args = parser.parse_args(argv)
    scenario = find_scenario(args.scenario)
    timing = Timing(warmup_s=args.warmup, measure_s=args.measure)
    if args.dry_run:
        with JsonlLog(args.out) as log:
            stats = LoadExecutor(
                build_plan(scenario, timing),
                chat=lambda _slot, _run_no: RunOutcome(True, 0.0, None),
                query=lambda _client, _round_no: RunOutcome(True, 0.0, None),
                log=log,
                dry_run=True,
                # 干跑零等待、不判跳过：校验的是计划形状（每班都能按序发车），
                # 不复现真实时序——真实时序归阶段 B 的 threaded 模式
                sleep=lambda _seconds: None,
                lag_tolerance_s=1e18,
            ).run()
        print(json.dumps({"scenario": scenario.id, "timing": timing.__dict__, **stats.__dict__}, ensure_ascii=False))
        return 0
    problems = preflight(os.environ, hindsight_enabled=not args.no_hindsight)
    if problems:
        for problem in problems:
            print(f"[preflight] {problem}", file=sys.stderr)
        return 2
    if not args.token:
        print("[preflight] 非干跑模式必须给 --token（登录 token）", file=sys.stderr)
        return 2
    base_url = args.base_url or f"http://127.0.0.1:{os.environ['AGENTOS_KERNEL_PORT'].strip()}"
    client = KernelClient(base_url, token=args.token, timeout_s=args.timeout)
    if not client.health():
        print(f"[preflight] 内核健康闸失败：{base_url}/health 未返回 200", file=sys.stderr)
        return 3
    spec = WorkloadSpec()
    query = KernelQueryClient(base_url, token=args.token, timeout_s=args.timeout)
    with JsonlLog(args.out) as log:
        stats = LoadExecutor(
            build_plan(scenario, timing),
            chat=lambda slot, run_no: client.chat(slot, run_no, spec.message(slot, run_no)),
            query=query,
            log=log,
            # 真实发车每源一线程：管道轮是长请求，顺序模式会把各源串行化
            # 并让后发的班次全部判成超期跳过（那测的不是被测系统）。
        ).run(threaded=True)
    print(json.dumps({"scenario": scenario.id, "timing": timing.__dict__, **stats.__dict__}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
