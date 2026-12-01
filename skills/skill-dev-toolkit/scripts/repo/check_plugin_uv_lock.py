#!/usr/bin/env python3
"""插件交付完整性门禁：含 pyproject.toml 的插件目录必须带 uv.lock。

装机首启 venv 自愈（autoprovision）对每个独立插件 ``uv sync --frozen``——
--frozen 无 lock 必败（exit 2，fail-closed）：2026-11-22 装机首启实证
（llm_provider_gateway 交付缺口 → venv 永久重建失败 + G2 每 30s 复验空转）。
该路径只在真实装机首启暴露，CI/本地门禁此前无车道覆盖——本闸把它变成
机械可拦截面（ADR 2026-11-22-plugin-uv-lock-delivery-gate）。

口径：
- 扫描 <plugins-root> 下全部目录，凡含 pyproject.toml 即要求同目录 uv.lock；
- 修剪 .venv*（含 .venv-hindsight 等别名 venv，与打包排除 glob 同约定）/
  node_modules/__pycache__/target/.git——依赖树内的元数据不算插件交付面；
- WAIVED 显式豁免集（当前为空——豁免即声明该插件不走 frozen 自愈，须附理由）；
- 插件根本不存在 = fail-closed 红（无法取证 ≠ 通过，同 check_ci_gate 语义）；
- stdlib-only（CI 裸 Python 可跑），exit 0=全绿 / 1=有缺口。

用法：
  python scripts/check_plugin_uv_lock.py                # 真源 plugins/
  python scripts/check_plugin_uv_lock.py --plugins-root <dir>   # 参数注入（单测）
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PLUGINS_ROOT = ROOT / "plugins"

#: 显式豁免集（相对 <plugins-root> 的 posix 路径）。当前为空：本仓 100 个
#: pyproject 面（除 venv 内元数据）全部带 lock。豁免 = 声明不走 frozen 自愈，
#: 新增须在行内注释附理由并过 ADR。
WAIVED: frozenset[str] = frozenset()

#: 目录修剪：venv 别名族（.venv / .venv-hindsight / .venv-* —— 装机排除 glob
#: 同约定）+ 依赖树/构建树噪声。venv 内第三方包自带 pyproject 元数据
#: （pandas 实证），不修剪即假红。
PRUNED_DIR_PREFIXES = (".venv",)
PRUNED_DIR_NAMES = {"node_modules", "__pycache__", "target", ".git"}


def find_missing_locks(plugins_root: Path) -> list[str]:
    """返回缺 uv.lock 的插件目录（相对 <plugins-root> 的 posix 路径，排序稳定）。"""
    if not plugins_root.is_dir():
        return [f"插件根不存在（fail-closed）：{plugins_root}"]
    violations: list[str] = []
    for dirpath, dirnames, filenames in os.walk(plugins_root):
        dirnames[:] = [
            d
            for d in dirnames
            if d not in PRUNED_DIR_NAMES and not d.startswith(PRUNED_DIR_PREFIXES)
        ]
        if "pyproject.toml" not in filenames:
            continue
        plugin_dir = Path(dirpath)
        rel = plugin_dir.relative_to(plugins_root).as_posix()
        if rel in WAIVED:
            continue
        if not (plugin_dir / "uv.lock").is_file():
            violations.append(rel)
    return sorted(violations)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--plugins-root",
        type=Path,
        default=DEFAULT_PLUGINS_ROOT,
        help="插件根目录（默认仓内 plugins/；单测参数注入）",
    )
    args = parser.parse_args()
    violations = find_missing_locks(args.plugins_root)
    if violations:
        print(f"插件交付完整性缺口 {len(violations)} 项（pyproject.toml 无 uv.lock，"
              f"装机首启 uv sync --frozen 必败）：")
        for rel in violations:
            print(f"  - {rel}")
        print("修复：在插件目录生成 uv.lock（uv lock）后 commit；"
              "确不走 frozen 自愈的进脚本 WAIVED 并附理由。")
        return 1
    print(f"插件交付完整性全绿：{args.plugins_root} 下 pyproject 面全部带 uv.lock")
    return 0


if __name__ == "__main__":
    sys.exit(main())
