# @feature: FP-JUDGMENT 统一判断与验证体系
"""check_single_completion_authority 回归（D11 任务完成写面单权威闸）。

设计真值：docs/req/M-ENGINE/M-ENGINE.md AC-4「完成写面单源」（active，block）
（FP-TASK AC-6「完成写面单权威」为同域行为测试面）。

锁定判定：

- 任务域 completion 方法调用（complete_task / complete_evaluation /
  force_transition）出现在 plugins/shared/tasks/ 白名单之外 → block；
- ``task.status`` 键位 + completed 字面量的写形态出现在白名单之外 → block；
- 自有域同名状态（bash 执行状态 / 交互票据状态 / 批次状态）不携带
  ``task.status`` 键位 → 不判（域内状态，不是任务完成写面）；
- Rust ``#[cfg(test)]`` 模块内的键位写形态 → 不判（测试面）。

防拟合：临时仓 ≥2 组区分度输入（白名单内绿 / 白名单外红 / 自有域同名词
绿 / Rust 测试模块豁免绿），性质断言（白名单外任何写形态都红，与文件
所在目录层级无关）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import check_single_completion_authority as sca  # noqa: E402
import judgment_gate as jg  # noqa: E402
from tests.gates.judgment_testkit import write_base_baseline  # noqa: E402


def _call(method: str) -> str:
    """任务域方法调用文本（拼接构造：避免本测试源码自身命中写形态）。"""
    return "await svc" + "." + method + "(task_id)\n"


def _task_key_write() -> str:
    return 'updates["task" + ".status"] = "completed"\n'


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = jg.init_temp_repo(tmp_path)
    jg.commit_all(root, "init")
    return root


def test_task_domain_calls_green(repo: Path) -> None:
    """白名单内（任务域插件目录）的方法调用与键位写 → 绿。"""
    (repo / "plugins" / "shared" / "tasks").mkdir(parents=True)
    (repo / "plugins" / "shared" / "tasks" / "_task_state.py").write_text(
        "async def h():\n    " + _call("complete_task") + _task_key_write(),
        encoding="utf-8",
    )
    jg.commit_all(repo, "task domain writes")
    result = sca.scan(repo)
    assert result.violations == []


def test_foreign_python_call_red(repo: Path) -> None:
    """白名单外的 Python 代码调任务域 completion 方法 → block。"""
    p = repo / "plugins" / "shared" / "other" / "tool.py"
    p.parent.mkdir(parents=True)
    p.write_text("async def h():\n    " + _call("complete_task"), encoding="utf-8")
    jg.commit_all(repo, "foreign call")
    result = sca.scan(repo)
    viol = [v for v in result.violations if v.kind == "foreign_completed_write"]
    assert len(viol) == 1
    assert viol[0].severity == "block"


def test_foreign_task_key_write_red(repo: Path) -> None:
    """白名单外的 ``task.status`` 键位 completed 写形态 → block。"""
    p = repo / "kernel" / "crates" / "engine" / "src" / "store.rs"
    p.parent.mkdir(parents=True)
    p.write_text(
        'pub fn f() {\n    owned.insert("task" + ".status", json!("completed"));\n}\n'.replace(
            '" + "', ""
        ),
        encoding="utf-8",
    )
    jg.commit_all(repo, "foreign rs write")
    result = sca.scan(repo)
    viol = [v for v in result.violations if v.kind == "foreign_completed_write"]
    assert len(viol) == 1


def test_rust_test_module_exempt(repo: Path) -> None:
    """Rust ``#[cfg(test)]`` 模块内的键位写形态 → 豁免（测试面）。"""
    p = repo / "kernel" / "crates" / "engine" / "src" / "live_writes.rs"
    p.parent.mkdir(parents=True)
    body = 'owned.insert("task.status", json!("completed"));'
    p.write_text(
        "pub fn f() {}\n\n#[cfg(test)]\nmod tests {\n    fn t() {\n        "
        + body
        + "\n    }\n}\n",
        encoding="utf-8",
    )
    jg.commit_all(repo, "rs test module")
    result = sca.scan(repo)
    assert result.violations == []


def test_own_domain_status_literal_not_judged(repo: Path) -> None:
    """自有域同名词（无 ``task.status`` 键位、非任务域方法）→ 不判。"""
    p = repo / "plugins" / "shared" / "bash" / "tool.py"
    p.parent.mkdir(parents=True)
    p.write_text('status: str = "completed"\nresult = {"status": "completed"}\n', encoding="utf-8")
    jg.commit_all(repo, "own domain")
    result = sca.scan(repo)
    assert result.violations == []


def test_test_files_exempt(repo: Path) -> None:
    """测试文件（test_* / _test.py / tests/ 目录）→ 不进扫描面。"""
    p = repo / "plugins" / "shared" / "other" / "test_probe.py"
    p.parent.mkdir(parents=True)
    p.write_text("async def t():\n    " + _call("force_transition"), encoding="utf-8")
    jg.commit_all(repo, "test file")
    result = sca.scan(repo)
    assert result.violations == []


def test_docs_working_exempt(repo: Path) -> None:
    """docs/working 临时区脚本 → 不进扫描面。"""
    p = repo / "docs" / "working" / "verify.py"
    p.parent.mkdir(parents=True)
    p.write_text("async def t():\n    " + _call("complete_task"), encoding="utf-8")
    jg.commit_all(repo, "working script")
    result = sca.scan(repo)
    assert result.violations == []


def test_gate_missing_baseline_fail_closed(repo: Path) -> None:
    """基线缺位 = fail-closed 退出 2。"""
    assert sca.main([], root=repo) == 2


def test_gate_green_and_red_with_baseline(repo: Path) -> None:
    """零基线（存量 0）下白名单外写形态即红；豁免登记后吸收存量。"""
    p = repo / "plugins" / "shared" / "legacy" / "adapter.py"
    p.parent.mkdir(parents=True)
    p.write_text("async def h():\n    " + _call("complete_task"), encoding="utf-8")
    jg.commit_all(repo, "legacy write")
    write_base_baseline(repo, "single-completion-authority-baseline.txt", {"foreign_completed_writes": 0})
    assert sca.main([], root=repo) == 1
    # 豁免登记（逐路径）后从执法面剔除 → 绿
    write_base_baseline(repo, "single-completion-authority-baseline.txt", {"foreign_completed_writes": 0},
                        exempt={"plugins/shared/legacy/adapter.py"})
    assert sca.main([], root=repo) == 0


def test_json_flag(repo: Path) -> None:
    """CLI 契约：--json 输出机器可读结果。"""
    import contextlib
    import io
    import json

    p = repo / "plugins" / "shared" / "other" / "x.py"
    p.parent.mkdir(parents=True)
    p.write_text("async def h():\n    " + _call("complete_evaluation"), encoding="utf-8")
    jg.commit_all(repo, "foreign call")
    write_base_baseline(repo, "single-completion-authority-baseline.txt", {"foreign_completed_writes": 0})
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = sca.main(["--json"], root=repo)
    assert code == 1
    payload = json.loads(buf.getvalue())
    assert payload["checker"] == "single-completion-authority"
    assert payload["violations"]
