#!/usr/bin/env python3
"""shell_tool 二进制填充配方：从 `plugins/shared/shell_tool/rust/` 源码构建，
产物复制到插件 `bin/`（构建产物不入库，ADR 2026-12-01 构建产物政策）。

用法：
  python scripts/ensure_shell_tool_binary.py          # 构建并落位（幂等）
  python scripts/ensure_shell_tool_binary.py --check  # 只校验 bin/ 已有产物

纪律：
- 独立 target 目录（`rust/target/`），绝不写内核 `kernel/target`；
- 工具链由 `rust/rust-toolchain.toml` 锁定（1.99.1）；
- entry 固定 `bin/shell_tool`（无扩展名）：Windows 侧同时落 `shell_tool.exe`，
  Linux/macOS 侧无扩展名即真实二进制。
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PLUGIN_DIR = REPO / "plugins" / "shared" / "shell_tool"
RUST_DIR = PLUGIN_DIR / "rust"
TARGET_DIR = RUST_DIR / "target"
BIN_DIR = PLUGIN_DIR / "bin"
ENTRY_NAME = "shell_tool"


def cargo_binary_name() -> str:
    """cargo 产物名（Windows 带 .exe）。"""
    return "shell_tool.exe" if os.name == "nt" else "shell_tool"


def build() -> Path:
    """构建 release 二进制并复制到插件 bin/，返回 entry 路径。"""
    subprocess.run(
        [
            "cargo",
            "build",
            "--release",
            "--target-dir",
            str(TARGET_DIR),
        ],
        check=True,
        # cwd 必须是 rust/：rustup 按当前目录的 rust-toolchain.toml 选工具链
        # （仓库根没有该文件时会落默认 1.88，低于本 crate 的 MSRV）。
        cwd=RUST_DIR,
    )
    produced = TARGET_DIR / "release" / cargo_binary_name()
    if not produced.is_file():
        raise SystemExit(f"构建成功但未找到产物: {produced}")
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    entry = BIN_DIR / ENTRY_NAME
    shutil.copy2(produced, entry)
    if os.name == "nt":
        shutil.copy2(produced, BIN_DIR / cargo_binary_name())
    return entry


def check() -> bool:
    """bin/ 已有可执行产物（不构建）。"""
    entry = BIN_DIR / ENTRY_NAME
    return entry.is_file() and os.access(entry, os.X_OK)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建 shell_tool 二进制边车")
    parser.add_argument("--check", action="store_true", help="只校验已有 bin/ 产物")
    args = parser.parse_args(argv)
    if args.check:
        return 0 if check() else 1
    build()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
