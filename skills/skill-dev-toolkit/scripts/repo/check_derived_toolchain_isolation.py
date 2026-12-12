#!/usr/bin/env python
"""二进制边车的工具链隔离检查（FP-EXEC AC-7）。

口径：
- 每个插件自带 `rust-toolchain.toml`（显式 channel）与独立 `[workspace]`；
- 插件 Rust 工作区不是内核工作区成员，内核依赖锁不含派生栈与插件包；
- 构建配方在插件 `rust/` 内跑 cargo，`--target-dir` 落插件目录（不写 kernel/target）。

用法：
    python scripts/check_derived_toolchain_isolation.py [--repo <仓根>]
"""

from __future__ import annotations

import argparse
import sys
import tomllib
from pathlib import Path

PLUGINS = ("shell_tool", "sandbox_service")
PLUGIN_CRATE_NAMES = {"shell_tool": "shell_tool", "sandbox_service": "sandbox_service"}
BUILD_SCRIPTS = {
    "shell_tool": "ensure_shell_tool_binary.py",
    "sandbox_service": "ensure_sandbox_service_binary.py",
}


def _read_toml(path: Path) -> dict:
    with path.open("rb") as handle:
        return tomllib.load(handle)


def _check_plugin(repo: Path, plugin_id: str) -> list[str]:
    problems: list[str] = []
    rust_dir = repo / "plugins" / "shared" / plugin_id / "rust"
    if not rust_dir.is_dir():
        return [f"{plugin_id}: rust 工作区不存在: {rust_dir}"]

    toolchain = rust_dir / "rust-toolchain.toml"
    if not toolchain.is_file():
        problems.append(f"{plugin_id}: 缺 rust-toolchain.toml（工具链未钉）")
    else:
        try:
            channel = _read_toml(toolchain).get("toolchain", {}).get("channel")
        except (OSError, tomllib.TOMLDecodeError) as exc:
            problems.append(f"{plugin_id}: rust-toolchain.toml 不可解析: {exc}")
        else:
            if not isinstance(channel, str) or not channel.strip():
                problems.append(f"{plugin_id}: rust-toolchain.toml 缺非空 channel")

    cargo_toml = rust_dir / "Cargo.toml"
    if not cargo_toml.is_file():
        problems.append(f"{plugin_id}: 缺 rust/Cargo.toml")
    else:
        try:
            _read_toml(cargo_toml)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            problems.append(f"{plugin_id}: rust/Cargo.toml 不可解析: {exc}")
        # 隐式独立工作区即可（父目录无 workspace 根）；若有上层 workspace 根，
        # 必须显式排除插件 rust 目录，否则 cargo 会把插件并进别人的工作区。
        for parent in rust_dir.parents:
            if parent != repo and repo not in parent.parents:
                break
            ancestor = parent / "Cargo.toml"
            if ancestor.is_file():
                try:
                    workspace = _read_toml(ancestor).get("workspace")
                except (OSError, tomllib.TOMLDecodeError):
                    workspace = None
                if workspace is not None:
                    members = workspace.get("members", [])
                    excludes = workspace.get("exclude", [])
                    rel = rust_dir.relative_to(parent).as_posix()
                    if any(
                        "plugins/" in str(m).replace("\\", "/") for m in members
                    ) and not any(
                        str(rel).startswith(str(e).rstrip("/") + "/") for e in excludes
                    ):
                        problems.append(f"{plugin_id}: 被上层工作区纳入: {ancestor}")
            if parent == repo:
                break

    script = repo / "scripts" / BUILD_SCRIPTS[plugin_id]
    if not script.is_file():
        problems.append(f"{plugin_id}: 缺构建配方 scripts/{BUILD_SCRIPTS[plugin_id]}")
    else:
        text = script.read_text(encoding="utf-8")
        if '"--target-dir"' not in text or 'TARGET_DIR = RUST_DIR / "target"' not in text:
            problems.append(f"{plugin_id}: 构建配方未把 --target-dir 钉在插件 rust/target")
        if "cwd=RUST_DIR" not in text:
            problems.append(f"{plugin_id}: 构建配方未在插件 rust/ 内运行 cargo（工具链不生效）")
    return problems


def _check_kernel(repo: Path) -> list[str]:
    problems: list[str] = []
    kernel_dir = repo / "kernel"
    kernel_cargo = kernel_dir / "Cargo.toml"
    if kernel_cargo.is_file():
        try:
            members = _read_toml(kernel_cargo).get("workspace", {}).get("members", [])
        except (OSError, tomllib.TOMLDecodeError) as exc:
            problems.append(f"kernel/Cargo.toml 不可解析: {exc}")
        else:
            offenders = [m for m in members if "plugins/" in m.replace("\\", "/")]
            if offenders:
                problems.append(f"内核工作区成员含插件工作区: {offenders}")
    else:
        problems.append("缺 kernel/Cargo.toml")

    kernel_lock = kernel_dir / "Cargo.lock"
    if not kernel_lock.is_file():
        problems.append("缺 kernel/Cargo.lock")
        return problems
    try:
        packages = _read_toml(kernel_lock).get("package", [])
    except (OSError, tomllib.TOMLDecodeError) as exc:
        problems.append(f"kernel/Cargo.lock 不可解析: {exc}")
        return problems
    names = {p.get("name") for p in packages if isinstance(p, dict)}
    derived = sorted(n for n in names if isinstance(n, str) and n.startswith("codex-"))
    if derived:
        problems.append(f"内核依赖锁含派生栈包: {derived}")
    plugin_names = sorted(n for n in names if isinstance(n, str) and n in PLUGIN_CRATE_NAMES.values())
    if plugin_names:
        problems.append(f"内核依赖锁含插件包: {plugin_names}")
    return problems


def check(repo: Path) -> list[str]:
    problems: list[str] = []
    for plugin_id in PLUGINS:
        problems.extend(_check_plugin(repo, plugin_id))
    problems.extend(_check_kernel(repo))
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="二进制边车工具链隔离检查")
    parser.add_argument("--repo", default=Path(__file__).resolve().parent.parent, type=Path)
    args = parser.parse_args(argv)
    problems = check(args.repo)
    if problems:
        for problem in problems:
            print(f"VIOLATION: {problem}")
        print(f"check_derived_toolchain_isolation: {len(problems)} 项违规")
        return 1
    print(f"check_derived_toolchain_isolation: OK（{len(PLUGINS)} 个插件独立工作区）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
