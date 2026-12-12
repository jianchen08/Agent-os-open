#!/usr/bin/env python
"""上游副本登记完整性检查：`UPSTREAM.toml` 与 `third_party/codex/` 实物对得上。

口径：
- 逐条登记的文件必须在、且 SHA-256 与登记一致（`verbatim` / `derived` / `test` / `shim` 一律校验；
  垫片由适配层维护，改动后重跑落副本会刷新登记）。
- 登记里没有的文件不允许出现在树里。允许的例外只有生成件（工作区清单、锁、登记文件与许可）
  和 `shim-crates/` 下的适配层文件（垫片 crate 的真身不来自上游）。
- 登记本身要能解析：仓库、rev、拉取日期非空，`(dir, path)` 不重复。

用法：
    python scripts/check_derived_upstream.py --root third_party/codex
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import tomllib
from pathlib import Path

REGISTRY = "UPSTREAM.toml"
TOP_LEVEL_EXTRAS = {
    "Cargo.toml",
    "Cargo.lock",
    "INVENTORY.md",
    "UPSTREAM.toml",
    "LEDGER.md",
    "LICENSE",
    "NOTICE",
}
ADAPTER_PREFIX = "shim-crates/"
FORMS = {"verbatim", "derived", "test", "shim"}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def registered_files(registry: dict) -> tuple[dict[str, dict], list[str]]:
    """登记表 → {相对路径: 记录}；同时返回结构性问题。"""
    problems: list[str] = []
    files: dict[str, dict] = {}
    for crate in registry.get("crates", []):
        directory = crate.get("dir")
        if not isinstance(directory, str) or not directory:
            problems.append("crate 条目缺 dir")
            continue
        for record in crate.get("files", []):
            relative = record.get("path")
            if not isinstance(relative, str) or not relative:
                problems.append(f"{directory}: 文件条目缺 path")
                continue
            key = f"{directory}/{relative}"
            if key in files:
                problems.append(f"{key}: 重复登记")
                continue
            if record.get("form") not in FORMS:
                problems.append(f"{key}: 未知形态 {record.get('form')!r}")
            files[key] = record
    return files, problems


def header_problems(registry: dict) -> list[str]:
    return [
        f"登记缺 {key}"
        for key in ("repo", "rev", "fetched")
        if not isinstance(registry.get(key), str) or not registry.get(key)
    ]


def allowed_extra(relative: str) -> bool:
    return relative in TOP_LEVEL_EXTRAS or relative.startswith(ADAPTER_PREFIX)


def check(root: Path) -> list[str]:
    path = root / REGISTRY
    if not path.is_file():
        return [f"{path} 不存在"]
    try:
        registry = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        return [f"{path} 解析失败：{exc}"]
    problems = header_problems(registry)
    files, structural = registered_files(registry)
    problems += structural

    present: set[str] = set()
    for relative, record in sorted(files.items()):
        target = root / relative
        if not target.is_file():
            problems.append(f"{relative}: 登记了但文件不在")
            continue
        present.add(relative)
        actual = sha256(target)
        if actual != record.get("sha256"):
            problems.append(f"{relative}: 哈希与登记不符（登记 {record.get('sha256')}，实际 {actual}）")

    for target in sorted(p for p in root.rglob("*") if p.is_file()):
        relative = target.relative_to(root).as_posix()
        if relative in present or allowed_extra(relative):
            continue
        problems.append(f"{relative}: 未登记的文件（上游副本里不允许自造件）")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检查上游副本登记与实物是否一致")
    parser.add_argument("--root", type=Path, default=Path("third_party/codex"))
    args = parser.parse_args(argv)
    problems = check(args.root)
    if problems:
        print(f"derived-upstream: {len(problems)} 处不一致")
        for item in problems:
            print(f"  - {item}")
        return 1
    print(f"derived-upstream: {args.root} 登记与实物一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
