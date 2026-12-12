#!/usr/bin/env python3
"""kernel-fmt 执行壳：提交通道只判暂存面，CI / 手动 / 全量档跑 cargo fmt。

ADR 2026-12-10-commit-channel-staged-scope（用户裁定 2026-12-10：提交时只跑与本次
提交相关的检查，不扫整个目录）——原命令 ``cargo fmt --all -- --check`` 整面扫工作区：
别人的在途 Rust 改动会把本次提交拦下，提交期还要跟并行构建抢 cargo 锁。

- 提交通道（检查集旋钮 ``AGENTOS_GATE_CHECK_SET_FILE`` 在位）：检查集内 ``kernel/``
  下的 ``.rs`` 逐个取暂存 blob 喂 ``rustfmt``（不经 cargo，不碰 target 与包缓存锁）；
  格式化输出与暂存内容不一致即红。
- 全量档（旋钮不在位）：原命令原样，行为不变。

等价性：rustfmt 对单个文件的格式化只取决于该文件内容 + edition + rustfmt 配置，与
crate 内其他文件无关——cargo fmt 只是把 crate 根交给同一个 rustfmt 再沿 mod 声明
遍历。edition 取该文件所属包的 Cargo.toml（``[package].edition``；
``edition.workspace = true`` 时取 workspace 根的 ``[workspace.package].edition``；
未声明按 cargo 默认 2015），Cargo.toml 同样读暂存面；配置发现同 cargo fmt——从
kernel/ 向上找 rustfmt.toml（cwd=kernel/）。

退出码：绿 0 / 红 1 / 环境错 2（rustfmt / cargo 不在环境里；提交通道下判不了的
其余情形——检查集不可读、暂存内容读不到、rustfmt 解析失败——一律红）。
"""

from __future__ import annotations

import difflib
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gate_neighborhood as gn  # noqa: E402 —— 检查集读取（提交通道子集模式的唯一契约）

ROOT = Path(__file__).resolve().parent.parent
KERNEL = ROOT / "kernel"
SCOPE = "kernel/"
#: Cargo.toml 未声明 edition 时 cargo 的默认值。
DEFAULT_EDITION = "2015"


def resolve_exe(name: str) -> str | None:
    """可执行文件全路径：PATH → ``~/.cargo/bin``（run_gates.resolve_exe 同款兜底）；没有返回 None。"""
    found = shutil.which(name)
    if found:
        return found
    base = Path.home() / ".cargo" / "bin"
    for cand in (base / f"{name}.exe", base / name):
        if cand.is_file():
            return str(cand)
    return None


def _index_blob(rel: str) -> bytes | None:
    """暂存内容；不在索引面（未跟踪 / 已删除）返回 None。"""
    proc = subprocess.run(["git", "show", f":{rel}"], cwd=str(ROOT), capture_output=True, check=False)
    return proc.stdout if proc.returncode == 0 else None


def _find_table(start_dir: Path, table: str) -> tuple[str, dict] | None:
    """自 start_dir 起逐级向上，第一份在暂存面且含 ``[table]`` 节的 Cargo.toml → (路径, 全文数据)。"""
    d = start_dir
    while True:
        rel_toml = (d / "Cargo.toml").as_posix()
        blob = _index_blob(rel_toml)
        if blob is not None:
            data = tomllib.loads(blob.decode("utf-8", "replace"))
            if isinstance(data.get(table), dict):
                return rel_toml, data
        if len(d.parts) == 1:  # 已到仓根一级目录；再往上不属于任何 Cargo 包
            return None
        d = d.parent


def resolve_edition(rel: str) -> str:
    """文件所属包的 edition（Cargo.toml 取暂存面）；未声明回落 cargo 默认值。"""
    found = _find_table(Path(rel).parent, "package")
    if found is None:
        return DEFAULT_EDITION
    pkg_toml, data = found
    edition = data["package"].get("edition")
    if isinstance(edition, str):
        return edition
    if isinstance(edition, dict) and edition.get("workspace") is True:  # edition.workspace = true
        ws = _find_table(Path(pkg_toml).parent, "workspace")
        if ws is not None:
            inherited = ws[1]["workspace"].get("package", {}).get("edition")
            if isinstance(inherited, str):
                return inherited
    return DEFAULT_EDITION


def _rustfmt(blob: bytes, edition: str) -> subprocess.CompletedProcess[bytes]:
    """rustfmt 标准输入模式：无文件参数时读 stdin、把格式化结果写 stdout（解析失败退出非 0）。"""
    return subprocess.run(
        [resolve_exe("rustfmt") or "rustfmt", "--edition", edition],
        cwd=str(KERNEL),
        input=blob,
        capture_output=True,
        check=False,
    )


def needs_format(rel: str, blob: bytes, edition: str) -> tuple[bool, str]:
    """单文件判定：返回 (是否不合规, 说明)。rustfmt 解析失败同样判红。"""
    proc = _rustfmt(blob, edition)
    if proc.returncode != 0:
        return True, f"{rel}: rustfmt 退出码 {proc.returncode}\n{proc.stderr.decode('utf-8', 'replace')}"
    if proc.stdout == blob:
        return False, ""
    text = blob.decode("utf-8", "replace")
    diff = difflib.unified_diff(
        text.splitlines(keepends=True),
        proc.stdout.decode("utf-8", "replace").splitlines(keepends=True),
        fromfile=rel,
        tofile=f"{rel}（rustfmt 后）",
    )
    return True, "".join(diff)


def run_staged(check_set: frozenset[str]) -> int:
    """提交通道：检查集内 kernel/ 下的 .rs 逐个按暂存内容判 rustfmt。"""
    if resolve_exe("rustfmt") is None:
        sys.stderr.write("kernel-fmt: 环境缺失：rustfmt 不在 PATH（已试 PATH 与 ~/.cargo/bin）\n")
        return 2
    files = sorted(f for f in check_set if f.startswith(SCOPE) and f.endswith(".rs"))
    reds: list[str] = []
    for rel in files:
        blob = _index_blob(rel)
        if blob is None:
            continue  # 不在索引面 = 不属任何提交
        try:
            bad, note = needs_format(rel, blob, resolve_edition(rel))
        except tomllib.TOMLDecodeError as exc:
            reds.append(f"{rel}: 所属包的 Cargo.toml 不是合法 TOML：{exc}")
            continue
        if bad:
            reds.append(note)
    for note in reds:
        print(note)
    if reds:
        print(f"kernel-fmt: 暂存面 {len(reds)} 个 .rs 不符合 rustfmt——跑 cargo fmt 后重新暂存")
        return 1
    print(f"kernel-fmt: 暂存面 {len(files)} 个 .rs 全部符合 rustfmt")
    return 0


def run_full() -> int:
    """全量档：原命令 ``cargo fmt --all -- --check``（cwd=kernel）；cargo 缺失 = 环境错 2。"""
    cargo = resolve_exe("cargo")
    if cargo is None:
        sys.stderr.write("kernel-fmt: 环境缺失：cargo 不在 PATH（已试 PATH 与 ~/.cargo/bin）\n")
        return 2
    return subprocess.run([cargo, "fmt", "--all", "--", "--check"], cwd=str(KERNEL), check=False).returncode


def main() -> int:
    try:
        check_set = gn.load_check_set()
    except gn.CheckSetError as exc:
        print(f"kernel-fmt: {exc}", file=sys.stderr)
        return 1
    if check_set is None:
        return run_full()
    return run_staged(check_set)


if __name__ == "__main__":
    sys.exit(main())
