#!/usr/bin/env python3
"""发布链首 preflight 一把梭（D6，ADR 2026-11-28-plugin-uv-provision-decouple-kernel）。

背景（2026-11-28 打包轮 12 连挂复盘）：发布前置条件散在链中后段，缺一件都要
跑几十分钟才撞红——本脚本把全部前置条件机械断言前置到链首，缺一非零退出 +
红点直达。检查面（各为独立函数，``--only <name>`` 可单跑）：

  node_modules      发布 worktree node_modules 四处为 junction 形态（目标在位）
                    或健康实目录（非空）；worktree 未创建=放行（prep 段自建）；
                    缺失单处=放行注记（prep 自愈），空实目录/悬空 junction=红
                    （2026-11-28 实证：11-19 陈旧实目录缺新依赖致 frontend TS2307）
  kernel-exe        内核 exe 因果序：kernel/target/release/agentos-kernel.exe
                    mtime 不早于 ``git log -1 -- kernel/`` 提交时间（陈旧=必然
                    孤儿件，修复动作 cd kernel && cargo build --release）
  cargo-target-dir  CARGO_TARGET_DIR 已卸载/为空（环境重定向免疫复核：开发壳
                    profile 的共享缓存把产物重定向出仓，freshness 闸与
                    extraResources 按仓内 kernel/target 取件必得孤儿陈旧 exe
                    ——2026-11-28 pack 实证；本检查只断言环境，不代改）
  mobile-cache      mobile-cache 输入件清单齐（ubuntu-base/uv/pbs-python ×2
                    架构 + proot ×2 + arm64 proot 三件），tar 件可解开，缺件
                    列明缺哪个
  win32-jdk         win32 JDK 可达：jdk21/jdk-win32/bin/java.exe 在位
                    （2026-11-28 实证：目录在而 java.exe 不在判「无可用 JDK」）
  mirrors           GitHub 加速镜像可达性探测（ghproxy.net / github.moeyy.xyz
                    HEAD 请求，超时 10s，仅探测不下载；≥1 可达=过——下载链
                    按候选序兜底，全倒才真断）

CI 面（AGENTOS_PREFLIGHT_CI=1，ADR 2026-12-04-envgate-preflight-ci-scope）：
检查面按消费方分档。mobile-cache 与 win32-jdk 的消费方是 deploy/build_mobile.sh
（APK 段）与 deploy/release_all.sh（本机全量发布面），``npm run electron:build``
（NSIS 安装器链）不消费二者——CI runner 净树上（.zctmp 一次性供给面不可入库）
这两项恒红属结构性误配而非供给缺失。env-gate pack-windows 车道（只跑安装器链）
设 AGENTOS_PREFLIGHT_CI=1 切到安装器链真实输入面：保留 node_modules/kernel-exe/
cargo-target-dir/mirrors 四项照常执法，被收窄两项以 OK-NOTE 留痕不静默。本机
（不设该变量，含 release_all.sh 与直接 electron:build）恒全量面，2026-11-28
语义不变——本机供给面检查只在本机执法。

接线（两处失败都非零即拦）：package.json electron:build 链首（check_ci_gate
之后）+ deploy/release_all.sh ci-gate 取证后。release_all.sh 作用域内已 unset
CARGO_TARGET_DIR 并 export BUILD_MOBILE_CACHE/BUILD_MOBILE_TOOLS 钉主仓——
worktree 内嵌 electron:build 的同调用经环境变量继承同源复核面（不设 CI 面
变量，恒全量）。

用法::

  python scripts/check_release_preflight.py                        # 全检查
  python scripts/check_release_preflight.py --only mobile-cache    # 单跑
  python scripts/check_release_preflight.py --json

退出码：0 全绿；1 任一选中检查红；2 参数错（--only 未知名）。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from io import TextIOWrapper
from pathlib import Path

REPO_DEFAULT = Path(__file__).resolve().parents[1]
NODE_MODULES_RELS = ("", "frontend", "electron", "app-mobile")
KERNEL_EXE_REL = Path("kernel") / "target" / "release" / "agentos-kernel.exe"
MOBILE_CACHE_REQUIRED = (
    "ubuntu-base-amd64.tar.gz",
    "ubuntu-base-arm64.tar.gz",
    "uv-amd64.tar.gz",
    "uv-arm64.tar.gz",
    "proot-amd64",
    "proot-arm64",
    "pbs-python-amd64.tar.gz",
    "pbs-python-arm64.tar.gz",
    "libtalloc-arm64.so",
    "libandroid-shmem-arm64.so",
    "proot-loader-arm64",
)
JDK_WIN32_REL = Path("jdk21") / "jdk-win32" / "bin" / "java.exe"
MIRROR_URLS = ("https://ghfast.top/", "https://ghproxy.net/", "https://github.moeyy.xyz/")
MIRROR_TIMEOUT_S = 10
MOUNT_POINT_TAG = 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT（junction）
PREFLIGHT_CI_ENV = "AGENTOS_PREFLIGHT_CI"
# CI 面收窄清单：仅限非安装器链输入的本机供给面检查（消费方见 CI_EXCLUDED_NOTES；
# 语义=scope 到消费方，非豁免——本机面照常执法，留痕见各 OK-NOTE 行）。
CI_EXCLUDED_NOTES = {
    "mobile-cache": (
        "CI 面收窄（AGENTOS_PREFLIGHT_CI=1）：mobile-cache 非安装器链输入"
        "（消费方=deploy/build_mobile.sh APK 段），CI 净树不铺件不检查——本机面仍执法"
    ),
    "win32-jdk": (
        "CI 面收窄（AGENTOS_PREFLIGHT_CI=1）：win32-jdk 非安装器链输入"
        "（消费方=deploy/build_mobile.sh gradlew / deploy/release_all.sh），"
        "CI 净树不铺件不检查——本机面仍执法"
    ),
}


@dataclass
class CheckResult:
    """单检查结果：ok=过；lines=报告行（前缀 OK/OK-NOTE/FAIL 直达红点）。"""

    name: str
    ok: bool
    lines: list[str] = field(default_factory=list)


# ---------- 检查 a：发布 worktree node_modules 形态 ----------


def link_target(path: Path) -> Path | None:
    """junction/symlink → 解析目标路径；普通条目/不存在 → None。

    Windows junction 不会 ``is_symlink()``——经 lstat 的 reparse tag 判定
    （Python ≥3.12 有 os.path.isjunction，低版本退 st_reparse_tag）。lstat
    对悬空 junction 照常工作（先于存在性判定，漏检会误报「缺失」放行）。
    """
    try:
        if hasattr(os.path, "isjunction"):
            is_link = os.path.isjunction(path) or path.is_symlink()
        else:
            is_link = getattr(path.lstat(), "st_reparse_tag", 0) == MOUNT_POINT_TAG or path.is_symlink()
    except OSError:
        return None
    if not is_link:
        return None
    return Path(os.path.realpath(path, strict=False))


def check_node_modules(wt_root: Path, link_target_fn: Callable[[Path], Path | None] = link_target) -> CheckResult:
    """四处 node_modules 形态复核（junction 目标在位 / 实目录非空）。"""
    if not wt_root.is_dir():
        return CheckResult(
            "node_modules",
            True,
            [f"OK-NOTE 发布 worktree 未创建（{wt_root}）——prep 段将自建，无形态可复核"],
        )
    lines: list[str] = []
    ok = True
    for rel in NODE_MODULES_RELS:
        label = f"{rel}/node_modules" if rel else "node_modules(根)"
        p = wt_root / rel / "node_modules"
        target = link_target_fn(p)
        if target is not None:
            # junction/symlink 形态（悬空件 lstat 可见，先于存在性判定）
            if target.is_dir():
                lines.append(f"OK {label} junction → {target}")
            else:
                lines.append(f"FAIL {label} junction 悬空（目标不存在）: {target}")
                ok = False
        elif not p.exists():
            lines.append(f"OK-NOTE {label} 缺失——prep 段将自建（junction/npm install 自愈）")
        elif not p.is_dir():
            lines.append(f"FAIL {label} 非目录形态（{p}）")
            ok = False
        else:
            entries = list(p.iterdir())
            if entries:
                lines.append(f"OK {label} 实目录健康（{len(entries)} 项）——prep 段将规范化为 junction")
            else:
                lines.append(f"FAIL {label} 空实目录（npm install 未落，重建/装依赖后再发）")
                ok = False
    return CheckResult("node_modules", ok, lines)


# ---------- 检查 b：内核 exe 因果序 ----------


def _git_kernel_commit_ts(repo: Path) -> tuple[int, int | None]:
    """`git log -1 --format=%ct -- kernel/` → (returncode, 提交 epoch 秒)。"""
    proc = subprocess.run(
        ["git", "-C", str(repo), "log", "-1", "--format=%ct", "--", "kernel/"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return proc.returncode or 1, None
    return 0, int(proc.stdout.strip())


def check_kernel_exe_fresh(
    repo: Path,
    exe: Path | None = None,
    git_runner: Callable[[Path], tuple[int, int | None]] = _git_kernel_commit_ts,
) -> CheckResult:
    """内核 exe mtime 不早于内核侧最后提交（陈旧=孤儿件，与 freshness 闸同口径）。"""
    exe = exe or repo / KERNEL_EXE_REL
    if not exe.is_file():
        return CheckResult(
            "kernel-exe",
            False,
            [f"FAIL 内核 exe 不存在: {exe}", "FAIL 修复动作: cd kernel && cargo build --release --bin agentos-kernel"],
        )
    rc, commit_ts = git_runner(repo)
    if rc != 0 or commit_ts is None:
        return CheckResult("kernel-exe", False, [f"FAIL 取不到内核侧最后提交（git log -1 -- kernel/，rc={rc}）"])
    exe_ts = exe.stat().st_mtime
    if exe_ts < commit_ts:
        return CheckResult(
            "kernel-exe",
            False,
            [
                f"FAIL exe mtime({exe_ts:.0f}) 早于内核侧最后提交({commit_ts:.0f})——必然陈旧孤儿件",
                "FAIL 修复动作: cd kernel && cargo build --release --bin agentos-kernel（记得 unset CARGO_TARGET_DIR）",
            ],
        )
    delta_min = (exe_ts - commit_ts) / 60
    return CheckResult("kernel-exe", True, [f"OK 因果序成立: exe 晚于内核侧最后提交 {delta_min:.0f} 分钟（{exe}）"])


# ---------- 检查 c：CARGO_TARGET_DIR 已卸载 ----------


def check_cargo_target_dir(env: dict[str, str] | None = None) -> CheckResult:
    """环境重定向免疫复核：CARGO_TARGET_DIR 必须已卸载/为空（只断言不代改）。"""
    value = (env if env is not None else os.environ).get("CARGO_TARGET_DIR", "")
    if value.strip():
        return CheckResult(
            "cargo-target-dir",
            False,
            [
                f"FAIL CARGO_TARGET_DIR 仍指向 {value}——产物会重定向出仓，链上按仓内"
                " kernel/target 取件必得孤儿陈旧 exe（2026-11-28 pack 实证）",
                "FAIL 修复动作: unset CARGO_TARGET_DIR（release_all.sh 已内置卸载；直接跑"
                " electron:build 前须自行卸载）",
            ],
        )
    return CheckResult("cargo-target-dir", True, ["OK CARGO_TARGET_DIR 已卸载/为空（环境重定向免疫）"])


# ---------- 检查 d：mobile-cache 输入件清单 ----------


def _tar_readable(path: Path) -> str | None:
    """gzip+tar 全结构解析；损坏/截断返回错误描述（None=可解）。"""
    try:
        with tarfile.open(path, "r:gz") as tf:
            tf.getmembers()
    except (tarfile.TarError, OSError, EOFError) as exc:
        return f"{exc}"
    return None


def check_mobile_cache(cache_root: Path, tar_checker: Callable[[Path], str | None] = _tar_readable) -> CheckResult:
    """输入件清单齐 + tar 件可解开；缺件/坏件逐项列明。"""
    if not cache_root.is_dir():
        return CheckResult(
            "mobile-cache",
            False,
            [
                f"FAIL mobile-cache 根不存在: {cache_root}",
                "FAIL 修复动作: 铺 .zctmp/mobile-cache 输入件（build_mobile.sh 缺时自动下载面"
                " / 历史 release/mobile/cache 拷贝），或经 BUILD_MOBILE_CACHE 钉到已有缓存根",
            ],
        )
    missing = [name for name in MOBILE_CACHE_REQUIRED if not (cache_root / name).is_file()]
    corrupt: list[str] = []
    for name in MOBILE_CACHE_REQUIRED:
        path = cache_root / name
        if name.endswith(".tar.gz") and path.is_file():
            err = tar_checker(path)
            if err is not None:
                corrupt.append(f"{name}: {err}")
    lines: list[str] = []
    ok = not missing and not corrupt
    for name in missing:
        lines.append(f"FAIL 缺件: {name}")
    for item in corrupt:
        lines.append(f"FAIL tar 不可解: {item}")
    if ok:
        lines.append(
            f"OK 输入件 {len(MOBILE_CACHE_REQUIRED)}/{len(MOBILE_CACHE_REQUIRED)} 齐全，tar 件全可解（{cache_root}）"
        )
    else:
        lines.append(
            f"FAIL 清单 {len(MOBILE_CACHE_REQUIRED) - len(missing)}/{len(MOBILE_CACHE_REQUIRED)} 在位（缺 {len(missing)}、坏 {len(corrupt)}）"
        )
    return CheckResult("mobile-cache", ok, lines)


# ---------- 检查 e：win32 JDK 可达 ----------


def check_win32_jdk(tools_root: Path) -> CheckResult:
    java = tools_root / JDK_WIN32_REL
    if java.is_file():
        return CheckResult("win32-jdk", True, [f"OK java.exe 在位: {java}"])
    return CheckResult(
        "win32-jdk",
        False,
        [
            f"FAIL win32 JDK 不可达: {java}",
            "FAIL 修复动作: 铺 .zctmp/tools/jdk21/jdk-win32（目录在而 bin/java.exe 不在同样判红"
            "——2026-11-28 打包轮实证 gradlew 报「无可用 Windows JDK」）",
        ],
    )


# ---------- 检查 f：镜像可达性探测 ----------


def _probe_mirror(url: str, timeout_s: int, attempts: int = 2) -> bool:
    """HEAD 探测（对齐链上 curl 语义）：env 代理有则用之，否则直连（剥注册表
    系统代理——curl 只认 env）；收到任何 HTTP 应答（含 403/404）=可达；网络
    错/超时按 attempts 重试（链上下载 curl --retry 2 同款容错，探测单发会在
    慢路由上误报——2026-11-28 实测 ghproxy.net 直连 HEAD 8.7~11.6s 贴着 10s）。"""
    handlers: list[urllib.request.BaseHandler] = []
    if not urllib.request.getproxies_environment():
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    for _ in range(max(1, attempts)):
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "curl/8"})
        try:
            with opener.open(req, timeout=timeout_s):
                return True
        except urllib.error.HTTPError:
            return True
        except (urllib.error.URLError, OSError, ValueError):
            continue
    return False


def check_mirrors(
    probe_fn: Callable[[str, int], bool] = _probe_mirror,
    urls: tuple[str, ...] = MIRROR_URLS,
    timeout_s: int = MIRROR_TIMEOUT_S,
) -> CheckResult:
    """镜像可达性：逐个 HEAD 探测（仅探测不下载），≥1 可达=过（下载链候选序兜底）。"""
    probes = [(url, probe_fn(url, timeout_s)) for url in urls]
    lines = [
        f"{'OK' if reachable else 'FAIL'} {url} HEAD 探测{'可达' if reachable else '不可达'}（超时 {timeout_s}s）"
        for url, reachable in probes
    ]
    ok = any(reachable for _, reachable in probes)
    if not ok:
        lines.append("FAIL 全部镜像不可达——GitHub 下载面无兜底，mobile 缓存缺件将无法自愈")
    return CheckResult("mirrors", ok, lines)


# ---------- CI 面开关 ----------


def resolve_ci_face(env: dict[str, str] | None = None) -> bool:
    """AGENTOS_PREFLIGHT_CI 恒等于 "1"（单一正形）→ CI 面；其余值/未设 → 全量面。"""
    return (env if env is not None else os.environ).get(PREFLIGHT_CI_ENV, "").strip() == "1"


# ---------- CLI ----------

CHECK_ORDER = (
    "node_modules",
    "kernel-exe",
    "cargo-target-dir",
    "mobile-cache",
    "win32-jdk",
    "mirrors",
)


def resolve_roots(args: argparse.Namespace) -> dict[str, Path]:
    """复核面解析：CLI 显式 > 环境变量（BUILD_MOBILE_CACHE/BUILD_MOBILE_TOOLS/
    RELEASE_WT_ROOT）> 仓相对缺省（与 release_all.sh 同式）。"""
    repo = args.repo.resolve()
    wt = args.worktree or os.environ.get("RELEASE_WT_ROOT") or repo.parent / f"{repo.name}_release_wt"
    cache = args.cache_root or os.environ.get("BUILD_MOBILE_CACHE") or repo / ".zctmp" / "mobile-cache"
    tools = args.tools_root or os.environ.get("BUILD_MOBILE_TOOLS") or repo / ".zctmp" / "tools"
    return {"repo": repo, "worktree": Path(wt), "cache": Path(cache), "tools": Path(tools)}


def run_preflight(selected: list[str], roots: dict[str, Path], ci_face: bool = False) -> list[CheckResult]:
    """按 CHECK_ORDER 序执行选中检查；CI 面下被收窄项以 OK-NOTE 结果占位留痕。"""
    runners: dict[str, Callable[[], CheckResult]] = {
        "node_modules": lambda: check_node_modules(roots["worktree"]),
        "kernel-exe": lambda: check_kernel_exe_fresh(roots["repo"]),
        "cargo-target-dir": check_cargo_target_dir,
        "mobile-cache": lambda: check_mobile_cache(roots["cache"]),
        "win32-jdk": lambda: check_win32_jdk(roots["tools"]),
        "mirrors": check_mirrors,
    }
    results: list[CheckResult] = []
    for name in selected:
        if ci_face and name in CI_EXCLUDED_NOTES:
            results.append(CheckResult(name, True, [f"OK-NOTE {CI_EXCLUDED_NOTES[name]}"]))
        else:
            results.append(runners[name]())
    return results


def main(argv: list[str] | None = None) -> int:
    if isinstance(sys.stdout, TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="发布链首 preflight（D6 一把梭，缺一非零退出）")
    parser.add_argument("--repo", type=Path, default=REPO_DEFAULT, help="仓库根（默认脚本所在仓）")
    parser.add_argument(
        "--worktree",
        type=Path,
        default=None,
        help="发布 worktree 根（缺省=RELEASE_WT_ROOT 或 <repo>/../<repo名>_release_wt）",
    )
    parser.add_argument(
        "--cache-root",
        type=Path,
        default=None,
        help="mobile-cache 根（缺省=BUILD_MOBILE_CACHE 或 <repo>/.zctmp/mobile-cache）",
    )
    parser.add_argument(
        "--tools-root", type=Path, default=None, help="工具链根（缺省=BUILD_MOBILE_TOOLS 或 <repo>/.zctmp/tools）"
    )
    parser.add_argument(
        "--only", action="append", default=[], metavar="NAME", help="只跑指定检查（可重复；名集见 docstring）"
    )
    parser.add_argument("--json", action="store_true", help="JSON 输出（机器消费）")
    args = parser.parse_args(argv)

    names = list(CHECK_ORDER)
    if args.only:
        unknown = [n for n in args.only if n not in CHECK_ORDER]
        if unknown:
            parser.error(f"--only 未知名: {', '.join(unknown)}（合法: {', '.join(CHECK_ORDER)}）")
        names = args.only

    roots = resolve_roots(args)
    ci_face = resolve_ci_face()
    results = run_preflight(names, roots, ci_face=ci_face)

    if args.json:
        print(
            json.dumps(
                {
                    "roots": {k: str(v) for k, v in roots.items()},
                    "face": "ci" if ci_face else "full",
                    "checks": [{"name": r.name, "ok": r.ok, "lines": r.lines} for r in results],
                    "ok": all(r.ok for r in results),
                },
                ensure_ascii=False,
                indent=1,
            )
        )
    else:
        print(f"[release-preflight] repo={roots['repo']} worktree={roots['worktree']}")
        print(f"[release-preflight] cache={roots['cache']} tools={roots['tools']}")
        print(f"[release-preflight] face={'CI(安装器链输入面)' if ci_face else 'full(全量)'}")
        for r in results:
            print(f"[release-preflight] ── {r.name} {'PASS' if r.ok else 'FAIL'} ──")
            for line in r.lines:
                print(f"  {line}")
        summary = " ".join(f"{r.name}={'OK' if r.ok else 'RED'}" for r in results)
        print(f"[release-preflight] {'PASS' if all(r.ok for r in results) else 'FAIL'}: {summary}")

    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
