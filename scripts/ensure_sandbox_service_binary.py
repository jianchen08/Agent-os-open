#!/usr/bin/env python3
"""sandbox_service 二进制填充配方：从 `plugins/shared/sandbox_service/rust/`
源码构建，产物复制到插件 `bin/`（构建产物不入库）。

依赖面说明：本 crate 链接搬运的 Codex 执行器（`third_party/codex/exec-server`），
首次构建需可解析 788 包锁（`rust/Cargo.lock` 随仓）。离线环境把
`CARGO_HOME` 指到预置了 registry 缓存与四条 git 源的目录（B0 台账 §环境）。

用法：
  python scripts/ensure_sandbox_service_binary.py          # 构建并落位
  python scripts/ensure_sandbox_service_binary.py --check  # 只校验 bin/ 已有产物
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PLUGIN_DIR = REPO / "plugins" / "shared" / "sandbox_service"
RUST_DIR = PLUGIN_DIR / "rust"
TARGET_DIR = RUST_DIR / "target"
BIN_DIR = PLUGIN_DIR / "bin"
ENTRY_NAME = "sandbox_service"


def cargo_binary_name() -> str:
    return "sandbox_service.exe" if os.name == "nt" else "sandbox_service"


def build() -> Path:
    subprocess.run(
        ["cargo", "build", "--release", "--target-dir", str(TARGET_DIR)],
        check=True,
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
    entry = BIN_DIR / ENTRY_NAME
    return entry.is_file() and os.access(entry, os.X_OK)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建 sandbox_service 二进制边车")
    parser.add_argument("--check", action="store_true", help="只校验已有 bin/ 产物")
    args = parser.parse_args(argv)
    if args.check:
        return 0 if check() else 1
    build()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
