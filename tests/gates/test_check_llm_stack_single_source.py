# @feature: FP-T07 llm api | @ci: python-coverage
"""LLM wire 栈物理单源闸的行为契约锁（FP-LLM-STACK-SINGLE-SOURCE AC-1）。

临时树上的判定面（复制件回潮逐路径红、同名分叉逐名红、别名赋值与 import 不算
定义、测试件与 venv 不计、受检目录缺席环境不可判）+ 真实仓库活体（闸绿）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_SCRIPTS = str(Path(__file__).resolve().parents[2] / "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import check_llm_stack_single_source as gate  # noqa: E402

_REPO = Path(__file__).resolve().parents[2]


def _write(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _clean_tree(tmp_path: Path) -> Path:
    """已收敛的最小树：共享件定义两件，两插件只经出口取用（属性链 / 别名）。"""
    root = tmp_path / "repo"
    _write(
        root / "plugins/shared/_llm_wire_stack/wire.py",
        "def _auth_headers(api_key):\n    return {}\n\n\nclass WireStreamAdapter:\n    pass\n",
    )
    _write(root / "plugins/shared/_llm_wire_stack/stream.py", "class LLMResponse:\n    pass\n")
    _write(
        root / "plugins/shared/llm/adapter.py",
        "import _root_api\n\nKeyPool = _root_api._llm_wire_stack.WireStreamAdapter\n",
    )
    _write(
        root / "plugins/shared/llm_core/adapter.py",
        "import _root_api\n\n_wire_stack = _root_api._llm_wire_stack\nLLMResponse = _wire_stack.LLMResponse\n",
    )
    return root


def test_clean_tree_is_green(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """两插件只经出口取用：复制件清单与同名分叉清单都为空，命令行退出 0。"""
    root = _clean_tree(tmp_path)

    assert gate.collect(root) == []
    assert gate.main(["--root", str(root)]) == 0
    assert "通过" in capsys.readouterr().out


@pytest.mark.parametrize("rel", gate.RETIRED_COPIES)
def test_lingering_copy_is_red_naming_the_path(tmp_path: Path, rel: str) -> None:
    """七个复制件路径逐个回潮（文件或目录）→ 恰一条违例并点名该路径。"""
    root = _clean_tree(tmp_path)
    target = root / rel
    if rel.endswith("/"):
        target.mkdir(parents=True)
    else:
        _write(target, "x = 1\n")

    assert gate.collect(root) == [f"复制件仍在仓库树: {rel}"]


@pytest.mark.parametrize(
    ("plugin_file", "body", "hit"),
    [
        ("plugins/shared/llm/stream_copy.py", "def _auth_headers(api_key):\n    return {}\n", "plugins/shared/llm/stream_copy.py::_auth_headers"),
        ("plugins/shared/llm_core/adapter.py", "class LLMResponse:\n    pass\n", "plugins/shared/llm_core/adapter.py::LLMResponse"),
        ("plugins/shared/llm_core/wire.py", "class WireStreamAdapter:\n    pass\n", "plugins/shared/llm_core/wire.py::WireStreamAdapter"),
    ],
)
def test_same_name_redefinition_in_either_plugin_is_red(
    tmp_path: Path, plugin_file: str, body: str, hit: str
) -> None:
    """插件生产源码再定义共享件的 def / class（任一插件、两种定义形态）→ 点名「文件::名字」。"""
    root = _clean_tree(tmp_path)
    _write(root / plugin_file, body)

    assert gate.source_forks(root) == [hit]
    assert gate.main(["--root", str(root)]) == 1


def test_alias_import_tests_and_venv_are_not_definitions(tmp_path: Path) -> None:
    """别名赋值、import、测试件（test_ 前缀 / tests 目录）与 venv 里的同名定义都不算分叉——清单仍为空。"""
    root = _clean_tree(tmp_path)
    _write(root / "plugins/shared/llm/test_wire_stack_copy.py", "class WireStreamAdapter:\n    pass\n")
    _write(root / "plugins/shared/llm_core/tests/test_stream.py", "class LLMResponse:\n    pass\n")
    _write(root / "plugins/shared/llm_core/.venv/site-pkg/wire.py", "def _auth_headers(k):\n    return {}\n")

    assert gate.source_forks(root) == []


@pytest.mark.parametrize("missing", [gate.SHARED_STACK, gate.PLUGINS[0], gate.PLUGINS[1]])
def test_missing_judged_directory_is_unjudgeable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], missing: str
) -> None:
    """共享件或任一受检插件目录缺失 = 判定面不存在：命令行退出 2 并说明，不当绿放行。"""
    root = _clean_tree(tmp_path)
    for path in sorted((root / missing).rglob("*"), reverse=True):
        path.rmdir() if path.is_dir() else path.unlink()
    (root / missing).rmdir()

    assert gate.main(["--root", str(root)]) == 2
    assert "环境不可判" in capsys.readouterr().out


def test_unparsable_source_is_unjudgeable(tmp_path: Path) -> None:
    """受检源码语法错误同样不判绿：抛 Unjudgeable（调用方归环境不可判）。"""
    root = _clean_tree(tmp_path)
    _write(root / "plugins/shared/llm/broken.py", "def broken(:\n")

    with pytest.raises(gate.Unjudgeable, match="broken.py"):
        gate.collect(root)


def test_live_repo_is_single_source() -> None:
    """活体：真实仓库两判据全绿（llm ↔ llm_core 不再各持一份线材机器）。"""
    assert gate.collect(_REPO) == []
