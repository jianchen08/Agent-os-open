#!/usr/bin/env python3
"""打包/CI 前置：plugin_check 静态契约校验（全量插件清单，--deny）。

`kernel/crates/plugin-loader/src/bin/plugin_check.rs` 是与内核注册闸共用语义的
契约校验引擎（必填字段 / entry / native 产物存在性 / output_schema 声明合法性 /
provides 声明 / 服务声明闭包）。本脚本负责打包链内的「构建 + 全量扫描」：

1. `cargo build --release -p agentos-plugin-loader --bin plugin_check`（增量，
   热 target 秒级；CARGO_TARGET_DIR 被设置时按重定向目录取件）；
2. `plugin_check --deny --root plugins/shared`——任一插件违约即非零退出。

挂接点：`npm run electron:build` 链首（打包 CI 钩子）与 `deploy/release_all.sh`
plugin-contract 段——包内插件清单有契约违约时在出包前红，而不是装后炸。

用法：
  python scripts/run_plugin_check.py
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
KERNEL_MANIFEST = REPO / "kernel" / "Cargo.toml"
PLUGINS_ROOT = REPO / "plugins" / "shared"


def _plugin_check_bin() -> Path:
    """构建并返回 plugin_check 可执行文件（遵循 CARGO_TARGET_DIR 重定向）。"""
    subprocess.run(
        [
            "cargo",
            "build",
            "--release",
            "-p",
            "agentos-plugin-loader",
            "--bin",
            "plugin_check",
            "--manifest-path",
            str(KERNEL_MANIFEST),
        ],
        check=True,
    )
    target_dir = os.environ.get("CARGO_TARGET_DIR", "").strip()
    base = Path(target_dir) if target_dir else REPO / "kernel" / "target"
    exe = "plugin_check.exe" if os.name == "nt" else "plugin_check"
    binary = base / "release" / exe
    if not binary.is_file():
        raise SystemExit(f"[plugin-check] 构建产物缺失: {binary}")
    return binary


def main() -> int:
    binary = _plugin_check_bin()
    proc = subprocess.run([str(binary), "--deny", "--root", str(PLUGINS_ROOT)], check=False)
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
