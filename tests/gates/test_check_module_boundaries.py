# @feature: FP-JUDGMENT 统一判断与验证体系 | @vision: V2 全能闭环 | @ci: python-coverage
"""check_module_boundaries 回归（D21 模块分层检查器，P4 建）。

锁定 design.md §二 边界契约两条：

- 判定面 import 状态机内部实现（私有成员/非公开面）→ block；
- 管理面内部实现模块 import 判定面 → block；组装层（server.py）装配三面豁免。

防拟合：临时 git 仓 ≥2 组区分输入（公开面绿/私有成员红/组装层豁免绿/
管理面反向 import 红/测试文件豁免），性质断言（公开面 can_transition 恒绿）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import check_module_boundaries as mb  # noqa: E402
import judgment_gate as jg  # noqa: E402

TASKS = mb.TASK_PLUGIN_DIR


@pytest.fixture
def plugin_root(tmp_path: Path) -> Path:
    """独立临时仓，镜像任务域插件目录结构。"""
    root = jg.init_temp_repo(tmp_path)
    (root / TASKS).mkdir(parents=True, exist_ok=True)
    return root


def _put(root: Path, name: str, text: str) -> None:
    (root / TASKS / name).write_text(text, encoding="utf-8")
    jg.commit_all(root, f"add {name}")


def test_judgment_importing_private_state_member_flagged(plugin_root: Path) -> None:
    """判定面 import 状态机私有成员 → 违例（block）。"""
    _put(plugin_root, "verdict.py", "from state_machine import _internal_helper\n")
    result = mb.scan(plugin_root)
    assert any(v.kind == "judgment_imports_state_internals" for v in result.violations)


def test_judgment_importing_public_surface_green(plugin_root: Path) -> None:
    """判定面只调 can_transition 公开面 → 绿（契约正向）。"""
    _put(plugin_root, "verdict.py", "from state_machine import can_transition\n")
    _put(plugin_root, "storage.py", "from task_types import TaskStatus\n")
    result = mb.scan(plugin_root)
    assert result.violations == []


def test_state_importing_judgment_flagged(plugin_root: Path) -> None:
    """管理面内部实现模块 import 判定面 → 违例（服务间边界单向）。"""
    _put(plugin_root, "storage.py", "import task_reminder_impl\n")
    result = mb.scan(plugin_root)
    assert any(v.kind == "state_imports_judgment" for v in result.violations)


def test_assembly_layer_exempt(plugin_root: Path) -> None:
    """组装层（server.py）装配三面 → 豁免（合法接线）。"""
    _put(plugin_root, "server.py", "import task_reminder_impl\nimport tool\n")
    result = mb.scan(plugin_root)
    assert result.violations == []


def test_test_files_exempt(plugin_root: Path) -> None:
    """测试文件白盒消费同参照 → 不判边界。"""
    _put(plugin_root, "test_x.py", "from state_machine import _private\n")
    result = mb.scan(plugin_root)
    assert result.violations == []


def test_cli_contract(plugin_root: Path) -> None:
    assert mb.main(["--init-baseline"], root=plugin_root) == 0
