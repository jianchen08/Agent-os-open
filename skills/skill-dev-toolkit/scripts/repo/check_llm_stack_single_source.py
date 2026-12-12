#!/usr/bin/env python3
"""LLM wire 栈物理单源闸（FP-LLM-STACK-SINGLE-SOURCE AC-1）。

设计真值：docs/req/M-ENGINE/FP-LLM-STACK-SINGLE-SOURCE/FP-LLM-STACK-SINGLE-SOURCE.md。

llm（网关）与 llm_core（管道适配面）的线材机器收敛为共享件
``plugins/shared/_llm_wire_stack/`` 一份。两判据：

1. **复制件退役**：收敛前的 wire 栈复制件路径在仓库树中不存在；
2. **无同名分叉**：共享件生产源码的顶层 def / class 名，llm 与 llm_core 的生产
   源码（测试件、venv 与缓存目录不计）不得再定义——再定义即分叉回潮。别名赋值
   （``X = _root_api._llm_wire_stack.X``）是转出口，不算定义。

共享件或受检插件目录缺失、源码不可解析时判定面不存在，按环境不可判（fail-closed）。

退出码：0 = 绿；1 = 红；2 = 环境不可判。

用法：
    python scripts/check_llm_stack_single_source.py [--root <仓库根>]
"""

from __future__ import annotations

import argparse
import ast
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SHARED_STACK = "plugins/shared/_llm_wire_stack"
PLUGINS = ("plugins/shared/llm", "plugins/shared/llm_core")

#: 收敛前的 wire 栈复制件（目录条目以 / 结尾）
RETIRED_COPIES = (
    "plugins/shared/llm_core/llm_stream.py",
    "plugins/shared/llm_core/llm_wire.py",
    "plugins/shared/llm_core/llm_minimax.py",
    "plugins/shared/llm_core/llm_provider_adapters/",
    "plugins/shared/llm/wire_client.py",
    "plugins/shared/llm/adapter_minimax.py",
    "plugins/shared/llm/provider_adapters/",
)

#: 非生产源码目录（测试件另按 test_ 前缀排除）
_NON_SOURCE_DIRS = frozenset({".venv", "venv", "__pycache__", "tests"})
_DEFINITION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


class Unjudgeable(Exception):
    """受检目录缺失或源码不可解析：判定面不存在。"""


def production_sources(base: Path) -> list[Path]:
    """base 下的生产源码件（.py；测试件与 venv / 缓存目录不计）；base 缺席抛 Unjudgeable。"""
    if not base.is_dir():
        raise Unjudgeable(f"受检目录缺失: {base.as_posix()}")
    out: list[Path] = []
    for dirpath, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in _NON_SOURCE_DIRS)
        out.extend(
            Path(dirpath) / name
            for name in sorted(files)
            if name.endswith(".py") and not name.startswith("test_")
        )
    return out


def top_level_definitions(path: Path) -> set[str]:
    """模块顶层 def / class 名；不可读或语法错误抛 Unjudgeable。"""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError) as exc:
        raise Unjudgeable(f"源码不可解析: {path.as_posix()}（{exc}）") from exc
    return {node.name for node in tree.body if isinstance(node, _DEFINITION_NODES)}


def lingering_copies(root: Path) -> list[str]:
    """判据 1：仍在仓库树里的复制件路径。"""
    return [rel for rel in RETIRED_COPIES if (root / rel).exists()]


def source_forks(root: Path) -> list[str]:
    """判据 2：插件生产源码里再定义的共享件顶层定义 → [插件文件::名字]。"""
    names: set[str] = set()
    for path in production_sources(root / SHARED_STACK):
        names |= top_level_definitions(path)
    forks: list[str] = []
    for plugin in PLUGINS:
        for path in production_sources(root / plugin):
            forks.extend(
                f"{path.relative_to(root).as_posix()}::{name}"
                for name in sorted(top_level_definitions(path) & names)
            )
    return forks


def collect(root: Path) -> list[str]:
    """两判据的违例清单（空 = 绿）。"""
    copies = [f"复制件仍在仓库树: {rel}" for rel in lingering_copies(root)]
    return copies + [
        f"同名分叉（共享件顶层定义不得在插件里再定义）: {hit}" for hit in source_forks(root)
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LLM wire 栈物理单源闸（复制件退役 + 无同名分叉）")
    parser.add_argument("--root", help="仓库根（缺省脚本所在仓）")
    ns = parser.parse_args(argv)
    root = Path(ns.root).resolve() if ns.root else ROOT

    try:
        violations = collect(root)
    except Unjudgeable as exc:
        print(f"llm-stack-single-source: FAIL 环境不可判：{exc}")
        return 2
    if violations:
        print(f"llm-stack-single-source: ❌ {len(violations)} 处违反物理单源（爆红）：")
        for item in violations:
            print(f"  - {item}")
        return 1
    print("llm-stack-single-source: 复制件已退役、无同名分叉（通过）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
