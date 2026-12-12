#!/usr/bin/env python3
# @feature: FP-0.2.内核内存治理 同负载基准测量脚手架（单命令编排） | @ci: scripts-lint
"""同负载基准：单命令跑一轮标准场景（stub → sampler → load → report → 可选 gate）。

编排的是规程 §9 的第 4/7/8/9 步（起桩 / 逐场景跑 / 出结果 / 判定）；内核拉起与
隔离环境准备（规程 §8 三要件、§9 第 5 步）属环境动作，不在本脚本内——内核必须
已在 ``--kernel-port`` 上就绪，采样根 pid 由 ``--kernel-pid`` 显式给出。设计真值 =
docs/working/perf_20261209/基准场景与测量规程.md + ADR
docs/decisions/2026-12-12-perf-harness-ci-gate.md。

真实模式步骤：preflight（复用 ``bench_load.preflight``，fail-closed）→ 起桩
（子进程）→ 起采样（子进程）→ ``bench_load`` threaded（子进程，真实睡眠开环发车）
→ 停采样 → ``bench_report``（子进程，stdout 落 report.jsonl）→ 可选 ``bench_gate``。
任何一步异常或中断，finally 必杀全部子进程（先 terminate 后 kill）。

``--dry-run``：只打印执行计划与参数校验（场景 / 端口 / 时长 / 将执行的命令 /
基线可解析），不启动任何进程、不读环境变量、不写任何文件。

退出码：0 = 全链成功且（给了基线时）判定通过；1 = 任一步失败或判定不过；
2 = 参数/预检环境错（开跑前就判死，无子进程产出）。
"""

from __future__ import annotations

import json
import math
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_BENCH_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_BENCH_DIR))

import bench_gate  # noqa: E402 —— 基线解析复用（同一校验口径，防双源漂移）
from bench_load import _FORBIDDEN_PORTS, preflight  # noqa: E402 —— 预检与端口黑名单单源复用
from bench_schedule import STANDARD_SCENARIOS, find_scenario  # noqa: E402

#: 退出码契约（FP-DOCS AC-9：绿=0 红=1 环境错=2）。
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_ENV = 2

#: 默认替身端口（规程 §9 第 4 步用 19300；测量实例端口另行显式给）。
DEFAULT_STUB_PORT = 19300

#: 替身就绪等待（秒）：桩是本机回环 bind，起不来说明端口被占或脚本损坏。
_STUB_READY_TIMEOUT_S = 10.0


class StepError(RuntimeError):
    """真实模式某一步无法继续（子进程起不来/未就绪）。"""


def _validate_port(value: int, label: str) -> list[str]:
    problems: list[str] = []
    if not 1 <= value <= 65535:
        problems.append(f"{label} 须落在 1–65535，现 {value}")
    elif str(value) in _FORBIDDEN_PORTS:
        problems.append(f"{label} 不得用默认面端口 {_FORBIDDEN_PORTS}（装机/开发栈），现 {value}")
    return problems


def validate_args(
    *,
    scenario_id: str,
    kernel_port: int,
    stub_port: int,
    kernel_pid: int | None,
    warmup_s: float,
    measure_s: float,
    baseline: Path | None,
) -> list[str]:
    """开跑前的参数校验（dry-run 与真实模式共用；返回全部问题，空 = 通过）。"""
    problems: list[str] = []
    try:
        find_scenario(scenario_id)
    except KeyError as exc:
        known = ",".join(s.id for s in STANDARD_SCENARIOS)
        problems.append(f"未登记的标准场景：{exc}（合法值 {known}）")
    problems.extend(_validate_port(kernel_port, "--kernel-port"))
    problems.extend(_validate_port(stub_port, "--stub-port"))
    if kernel_port == stub_port:
        problems.append(f"--kernel-port 与 --stub-port 同值（{kernel_port}）：替身与内核端口必须分离")
    if not math.isfinite(warmup_s) or warmup_s < 0:
        problems.append(f"--warmup 须为非负有限数，现 {warmup_s}")
    if not math.isfinite(measure_s) or measure_s <= 0:
        problems.append(f"--measure 须为正的有限数，现 {measure_s}")
    if baseline is not None:
        try:
            bench_gate.load_baseline(baseline)
        except (OSError, json.JSONDecodeError, bench_gate.BaselineError) as exc:
            problems.append(f"--baseline 不可用（{baseline}）：{exc}")
    _ = kernel_pid  # 真实模式必填（run_real 判）；dry-run 只提示不校验取值
    return problems


def _render_plan(
    *,
    scenario_id: str,
    scenario_note: str,
    pipelines: int,
    query_clients: int,
    kernel_port: int,
    stub_port: int,
    kernel_pid: int | None,
    warmup_s: float,
    measure_s: float,
    build_name: str,
    has_token: bool,
    no_hindsight: bool,
    baseline: Path | None,
    out_dir: Path,
    baseline_entries: int | None,
) -> str:
    """干跑计划文本（也作真实模式开跑前的回显；无副作用）。"""
    mask = "***" if has_token else "（真实模式必填 --token）"
    pid_text = str(kernel_pid) if kernel_pid is not None else "（真实模式必填 --kernel-pid）"
    gate_line = (
        f"  6. gate:   python scripts/perf_baseline/bench_gate.py --report {out_dir / 'report.jsonl'} "
        f"--baseline {baseline}"
        if baseline is not None
        else "  6. gate:   （未给 --baseline：跑完 report 不判定）"
    )
    entries = f"（已解析，{baseline_entries} 条阈值）" if baseline_entries is not None else ""
    return "\n".join(
        [
            f"[bench_run] 场景 {scenario_id} {scenario_note}（pipelines={pipelines}, query_clients={query_clients}）",
            f"[bench_run] 时长：热身 {warmup_s:g}s + 取数 {measure_s:g}s（采样 5s 栅格，duration={warmup_s + measure_s:g}s）",
            f"[bench_run] 端口：内核 {kernel_port} / 替身 {stub_port} / 采样根 pid {pid_text} / 构建 {build_name}",
            f"[bench_run] hindsight：{'不装载（--no-hindsight，预检不要求三变量）' if no_hindsight else '装载（预检要求三变量显式）'}",
            f"[bench_run] 基线：{baseline if baseline is not None else '未给'}{entries}",
            "[bench_run] 步骤：",
            "  1. preflight（复用 bench_load.preflight，fail-closed）",
            f"  2. stub:    python scripts/perf_baseline/bench_llm_stub.py --port {stub_port} --log {out_dir / 'stub_log.jsonl'}",
            f"  3. sampler: python scripts/perf_baseline/bench_sampler.py --root-pid {pid_text} "
            f"--duration {warmup_s + measure_s:g} --interval 5 --out {out_dir / 'samples.jsonl'}",
            f"  4. load:    python scripts/perf_baseline/bench_load.py --scenario {scenario_id} --warmup {warmup_s:g} "
            f"--measure {measure_s:g} --out {out_dir / 'events.jsonl'} "
            f"--base-url http://127.0.0.1:{kernel_port} --token {mask}",
            f"  5. report:  python scripts/perf_baseline/bench_report.py --samples {out_dir / 'samples.jsonl'} "
            f"--events {out_dir / 'events.jsonl'} --stub-log {out_dir / 'stub_log.jsonl'} "
            f"--scenario {scenario_id} --build {build_name} --warmup {warmup_s:g} --measure {measure_s:g}",
            gate_line,
            f"[bench_run] 产物：{out_dir} 下的 stub_log.jsonl / samples.jsonl / events.jsonl / report.jsonl",
        ]
    )


def _wait_stub_ready(port: int, proc: subprocess.Popen[bytes], timeout_s: float) -> bool:
    """等替身端口可连；进程先死立即返回 False（不等满超时）。"""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.2)
    return False


def _stop(proc: subprocess.Popen[bytes] | None) -> None:
    """终止子进程：terminate → wait(10s) → kill；已退出则只回收退出码（幂等）。"""
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass  # kill 后仍不退（Windows 句柄悬挂）：不再阻塞编排面，如实留痕
    else:
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass


def _run_step(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    """跑一个收尾型子进程步骤（load/report/gate），输出捕获不丢。"""
    return subprocess.run(  # noqa: S603 —— argv 由本模块参数白名单构造
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def run_real(
    *,
    scenario_id: str,
    kernel_port: int,
    kernel_pid: int,
    stub_port: int,
    out_dir: Path,
    build_name: str,
    token: str | None,
    warmup_s: float,
    measure_s: float,
    baseline: Path | None,
    no_hindsight: bool,
) -> int:
    """真实模式：按计划编排五步；任何异常/中断 finally 必杀子进程。"""
    if not token:
        print("[bench_run] 非干跑模式必须给 --token（登录 token）", file=sys.stderr)
        return EXIT_ENV
    if kernel_pid <= 0:
        print(f"[bench_run] --kernel-pid 须为正整数（采样根），现 {kernel_pid}", file=sys.stderr)
        return EXIT_ENV
    problems = preflight(os.environ, hindsight_enabled=not no_hindsight)
    if problems:
        for problem in problems:
            print(f"[bench_run] [preflight] {problem}", file=sys.stderr)
        return EXIT_ENV

    out_dir.mkdir(parents=True, exist_ok=True)
    stub_log = out_dir / "stub_log.jsonl"
    samples = out_dir / "samples.jsonl"
    events = out_dir / "events.jsonl"
    report_path = out_dir / "report.jsonl"
    duration = warmup_s + measure_s

    print(
        _render_plan(
            scenario_id=scenario_id,
            scenario_note=find_scenario(scenario_id).note,
            pipelines=find_scenario(scenario_id).pipelines,
            query_clients=find_scenario(scenario_id).query_clients,
            kernel_port=kernel_port,
            stub_port=stub_port,
            kernel_pid=kernel_pid,
            warmup_s=warmup_s,
            measure_s=measure_s,
            build_name=build_name,
            has_token=bool(token),
            no_hindsight=no_hindsight,
            baseline=baseline,
            out_dir=out_dir,
            baseline_entries=None,
        )
    )

    stub: subprocess.Popen[bytes] | None = None
    sampler: subprocess.Popen[bytes] | None = None
    load_rc: int | None = None
    try:
        print(f"[bench_run] 起桩：:{stub_port} → {stub_log}", flush=True)
        stub = subprocess.Popen(  # noqa: S603 —— argv 由本模块参数白名单构造
            [
                sys.executable,
                str(_BENCH_DIR / "bench_llm_stub.py"),
                "--port",
                str(stub_port),
                "--log",
                str(stub_log),
            ]
        )
        if not _wait_stub_ready(stub_port, stub, _STUB_READY_TIMEOUT_S):
            alive = "已退出" if stub.poll() is not None else "未监听"
            raise StepError(f"上游替身未就绪（端口 {stub_port}，{alive}）——检查端口占用后重跑")
        print(f"[bench_run] 起采样：root-pid {kernel_pid} → {samples}", flush=True)
        sampler = subprocess.Popen(  # noqa: S603
            [
                sys.executable,
                str(_BENCH_DIR / "bench_sampler.py"),
                "--root-pid",
                str(kernel_pid),
                "--duration",
                str(duration),
                "--interval",
                "5",
                "--out",
                str(samples),
            ]
        )
        load_cmd = [
            sys.executable,
            str(_BENCH_DIR / "bench_load.py"),
            "--scenario",
            scenario_id,
            "--warmup",
            str(warmup_s),
            "--measure",
            str(measure_s),
            "--out",
            str(events),
            "--base-url",
            f"http://127.0.0.1:{kernel_port}",
            "--token",
            token or "",
        ]
        if no_hindsight:
            load_cmd.append("--no-hindsight")
        print("[bench_run] 发车（threaded 开环，真实睡眠）……", flush=True)
        load = _run_step(load_cmd)
        load_rc = load.returncode
        if load.stdout.strip():
            print(load.stdout, end="" if load.stdout.endswith("\n") else "\n")
        if load_rc != 0:
            print(f"[bench_run] 负载步退出码 {load_rc}（预检/健康闸/发车失败）", file=sys.stderr)
    finally:
        # 停采样 → 停桩（口径对齐规程 §9 第 7 步「停采样」收尾）；异常/中断同路径必杀
        _stop(sampler)
        _stop(stub)
        print("[bench_run] 子进程已全部终止（sampler/stub）", flush=True)

    report_rc: int | None = None
    gate_rc: int | None = None
    if load_rc == 0 and events.exists():
        report = _run_step(
            [
                sys.executable,
                str(_BENCH_DIR / "bench_report.py"),
                "--samples",
                str(samples),
                "--events",
                str(events),
                "--stub-log",
                str(stub_log),
                "--scenario",
                scenario_id,
                "--build",
                build_name,
                "--warmup",
                str(warmup_s),
                "--measure",
                str(measure_s),
            ]
        )
        report_rc = report.returncode
        report_path.write_text(report.stdout, encoding="utf-8")
        if report.stdout.strip():
            print(report.stdout, end="" if report.stdout.endswith("\n") else "\n")
        if report_rc == 0 and baseline is not None:
            gate = _run_step(
                [
                    sys.executable,
                    str(_BENCH_DIR / "bench_gate.py"),
                    "--report",
                    str(report_path),
                    "--baseline",
                    str(baseline),
                ]
            )
            gate_rc = gate.returncode
            if gate.stdout.strip():
                print(gate.stdout, end="" if gate.stdout.endswith("\n") else "\n")
    else:
        print(
            f"[bench_run] 负载未产出事件（load_rc={load_rc}），跳过 report/gate——该轮按规程作废重跑",
            file=sys.stderr,
        )

    summary: dict[str, Any] = {
        "scenario": scenario_id,
        "out_dir": str(out_dir),
        "load_rc": load_rc,
        "report_rc": report_rc,
        "gate_rc": gate_rc,
    }
    print(json.dumps(summary, ensure_ascii=False))
    ok = load_rc == 0 and report_rc == 0 and gate_rc in (None, 0)
    return EXIT_PASS if ok else EXIT_FAIL


def main(argv: list[str] | None = None) -> int:
    """CLI：--dry-run 只打印计划与参数校验；否则跑真实编排。"""
    import argparse

    parser = argparse.ArgumentParser(description="同负载基准单命令编排（stub→sampler→load→report→gate）")
    parser.add_argument("--scenario", required=True, help="标准场景号（S0–S4）")
    parser.add_argument("--kernel-port", required=True, type=int, help="测量内核端口（不得为 9100/9101/8420）")
    parser.add_argument("--kernel-pid", type=int, default=None, help="采样根 pid（真实模式必填；干跑仅提示）")
    parser.add_argument("--out-dir", required=True, type=Path, help="产物目录（stub/sampler/events/report 落这里）")
    parser.add_argument("--build-name", required=True, help="构建标识（进 bench_report 报告行，如提交哈希）")
    parser.add_argument("--token", default=None, help="登录 token（真实模式必填）")
    parser.add_argument("--warmup", type=float, default=300.0, help="热身时长（秒）")
    parser.add_argument("--measure", type=float, default=600.0, help="取数时长（秒）")
    parser.add_argument(
        "--stub-port", type=int, default=DEFAULT_STUB_PORT, help=f"上游替身端口（默认 {DEFAULT_STUB_PORT}）"
    )
    parser.add_argument("--baseline", type=Path, default=None, help="基线阈值 JSON（给了则跑完 report 后判定）")
    parser.add_argument("--no-hindsight", action="store_true", help="测量配置不装载向量相关插件（预检不要求三变量）")
    parser.add_argument(
        "--dry-run", action="store_true", help="只打印计划与参数校验：零进程、零环境变量读取、零文件写入"
    )
    args = parser.parse_args(argv)

    problems = validate_args(
        scenario_id=args.scenario,
        kernel_port=args.kernel_port,
        stub_port=args.stub_port,
        kernel_pid=args.kernel_pid,
        warmup_s=args.warmup,
        measure_s=args.measure,
        baseline=args.baseline,
    )
    if problems:
        for problem in problems:
            print(f"[bench_run] {problem}", file=sys.stderr)
        return EXIT_ENV

    if args.dry_run:
        scenario = find_scenario(args.scenario)
        entries: int | None = None
        if args.baseline is not None:
            entries = len(bench_gate.load_baseline(args.baseline))
        print("[bench_run] 干跑计划（不启动任何进程、不读环境变量、不写任何文件）")
        print(
            _render_plan(
                scenario_id=args.scenario,
                scenario_note=scenario.note,
                pipelines=scenario.pipelines,
                query_clients=scenario.query_clients,
                kernel_port=args.kernel_port,
                stub_port=args.stub_port,
                kernel_pid=args.kernel_pid,
                warmup_s=args.warmup,
                measure_s=args.measure,
                build_name=args.build_name,
                has_token=bool(args.token),
                no_hindsight=args.no_hindsight,
                baseline=args.baseline,
                out_dir=args.out_dir,
                baseline_entries=entries,
            )
        )
        print("[bench_run] 干跑通过")
        return EXIT_PASS

    try:
        return run_real(
            scenario_id=args.scenario,
            kernel_port=args.kernel_port,
            kernel_pid=args.kernel_pid if args.kernel_pid is not None else 0,
            stub_port=args.stub_port,
            out_dir=args.out_dir,
            build_name=args.build_name,
            token=args.token,
            warmup_s=args.warmup,
            measure_s=args.measure,
            baseline=args.baseline,
            no_hindsight=args.no_hindsight,
        )
    except (StepError, KeyboardInterrupt) as exc:
        print(f"[bench_run] 编排中止：{exc}", file=sys.stderr)
        return EXIT_FAIL


if __name__ == "__main__":
    raise SystemExit(main())
