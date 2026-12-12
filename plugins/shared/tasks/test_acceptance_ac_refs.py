# @feature: FP-JUDGMENT 统一判断与验证体系 | @ci: python-coverage
"""C1 机制：task_submit 的 acceptance_criteria「引用功能点 AC + 本任务新增项」。

AC 依据（签发 active）：docs/req/M-ENGINE/M-ENGINE.md AC-2「任务可追溯到判定依据」
——任一任务能追出它依据了哪些功能点的哪些 AC（引用可解析，block）；设计形态真值
docs/req/M-ENGINE/FP-JUDGMENT/design.md §3.1「任务书不复制 AC 全文，只声明引用
哪些功能点 AC + 本任务新增哪些 AC」。

契约面：
- ``acceptance_criteria.ac_refs`` = 功能点 AC 引用清单（加法键，旧自由 dict
  形态 files/command/expect 与指标名深格式行为零变化——契约冻结面只增不删）；
- 引用写法（FP-JUDGMENT AC-7 引用写法口径）：双链 ``[[docs/req/<FP>/<FP>.md]] AC-n``、
  ``<path>.md#AC-n``、``<path>.md AC-n`` 三形态，归一为 ``{"doc","ac_id"}``；
- 引用可解析 fail-closed：doc 必须是仓内真实功能点主文件（type=feature 且
  目录名=stem，与 check_ac_traceability 同口径）且 AC-n 真实存在于该文件；
  任一引用不可解析 → 拒绝提交（追溯断链不得静默降级）；
- 引用-only（无新增项）合法——本任务新增项是可选项。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_DIR = Path(__file__).resolve().parent
_SHARED = _DIR.parent


def _load(name: str, filename: str) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _DIR / filename)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def acceptance_mod() -> Any:
    sys.path.insert(0, str(_SHARED))
    return _load("task_acceptance_ac_refs_mod", "acceptance.py")


@pytest.fixture(scope="module")
def submit_mod() -> Any:
    sys.path.insert(0, str(_DIR))
    sys.path.insert(0, str(_SHARED))
    return _load("task_submit_ac_refs_mod", "submit_tool.py")


_FP_DOC = """---
doc_id: 20261208-fp-demo
type: feature
status: active
---

# 演示功能点

## AC

### AC-1 演示条一

### AC-2 演示条二
"""

_NOT_FEATURE = """---
doc_id: x
type: record
status: active
---

# 不是功能点
"""


@pytest.fixture
def repo_root(tmp_path: Path) -> Path:
    (tmp_path / "docs" / "req" / "FP-DEMO").mkdir(parents=True)
    (tmp_path / "docs" / "req" / "FP-DEMO" / "FP-DEMO.md").write_text(_FP_DOC, encoding="utf-8")
    (tmp_path / "docs" / "records").mkdir(parents=True)
    (tmp_path / "docs" / "records" / "some_record.md").write_text(_NOT_FEATURE, encoding="utf-8")
    return tmp_path


# ── 引用解析与归一 ──


@pytest.mark.parametrize(
    ("raw", "doc", "ac"),
    [
        ("[[docs/req/FP-DEMO/FP-DEMO.md]] AC-1", "docs/req/FP-DEMO/FP-DEMO.md", "AC-1"),
        ("docs/req/FP-DEMO/FP-DEMO.md#AC-2", "docs/req/FP-DEMO/FP-DEMO.md", "AC-2"),
        ("docs/req/FP-DEMO/FP-DEMO.md AC-1", "docs/req/FP-DEMO/FP-DEMO.md", "AC-1"),
    ],
)
def test_ac_ref_three_forms_normalized(
    acceptance_mod: Any, repo_root: Path, raw: str, doc: str, ac: str,
) -> None:
    """三种引用写法（AC-7 口径）都归一为 {doc, ac_id}。"""
    refs, fail = acceptance_mod._normalize_ac_refs([raw], repo_root=repo_root)
    assert fail is None
    assert refs == [{"doc": doc, "ac_id": ac}]


def test_ac_refs_dedup_preserves_order(acceptance_mod: Any, repo_root: Path) -> None:
    """重复引用去重且保持首现顺序（同一 AC 多次声明只记一条）。"""
    refs, fail = acceptance_mod._normalize_ac_refs(
        [
            "docs/req/FP-DEMO/FP-DEMO.md#AC-2",
            "[[docs/req/FP-DEMO/FP-DEMO.md]] AC-1",
            "docs/req/FP-DEMO/FP-DEMO.md AC-2",
        ],
        repo_root=repo_root,
    )
    assert fail is None
    assert refs == [
        {"doc": "docs/req/FP-DEMO/FP-DEMO.md", "ac_id": "AC-2"},
        {"doc": "docs/req/FP-DEMO/FP-DEMO.md", "ac_id": "AC-1"},
    ]


def test_ac_refs_empty_and_absent_legal(acceptance_mod: Any, repo_root: Path) -> None:
    """缺省/空清单 = 无引用（合法；旧调用方不传该键零影响）。"""
    raw_values: list[Any] = [None, []]
    for raw in raw_values:
        refs, fail = acceptance_mod._normalize_ac_refs(raw, repo_root=repo_root)
        assert fail is None
        assert refs == []


# ── 引用可解析 fail-closed ──


@pytest.mark.parametrize(
    "raw",
    [
        "docs/req/FP-DEMO/FP-DEMO.md#AC-9",  # AC 编号不存在
        "docs/req/FP-DEMO/FP-DEMO.md#",  # 缺编号
        "docs/req/FP-NOT_exist/FP-NOT_EXIST.md#AC-1",  # 文件不存在
        "docs/records/some_record.md#AC-1",  # 非 feature 文档
        "not-a-doc-path.md#AC-1",  # 不在功能点根下
    ],
)
def test_unresolvable_ref_rejected(
    acceptance_mod: Any, repo_root: Path, raw: str,
) -> None:
    """任一引用不可解析 → 拒绝（error_code=INVALID_AC_REF，错误自描述）。"""
    refs, fail = acceptance_mod._normalize_ac_refs([raw], repo_root=repo_root)
    assert refs == []
    assert fail is not None
    assert fail.error_code == "INVALID_AC_REF"


def test_unresolvable_ref_error_names_entry(acceptance_mod: Any, repo_root: Path) -> None:
    """拒绝信封带 error_code 且点名坏引用原文（LLM 可自修）。"""
    bad = "docs/req/FP-DEMO/FP-DEMO.md#AC-9"
    refs, fail = acceptance_mod._normalize_ac_refs([bad], repo_root=repo_root)
    assert refs == []
    assert fail is not None
    assert "AC-9" in str(fail.error)


def test_non_string_entry_rejected(acceptance_mod: Any, repo_root: Path) -> None:
    """ac_refs 元素须为字符串（dict/数字形态拒收并指明元素序号）。"""
    refs, fail = acceptance_mod._normalize_ac_refs(
        ["docs/req/FP-DEMO/FP-DEMO.md#AC-1", {"doc": "x", "ac_id": "AC-1"}],
        repo_root=repo_root,
    )
    assert refs == []
    assert fail is not None
    assert "1" in str(fail.error)


def test_ac_refs_non_list_rejected(acceptance_mod: Any, repo_root: Path) -> None:
    """ac_refs 须为数组；字符串散值拒收（形态自描述）。"""
    refs, fail = acceptance_mod._normalize_ac_refs(
        "docs/req/FP-DEMO/FP-DEMO.md#AC-1", repo_root=repo_root,
    )
    assert refs == []
    assert fail is not None


def test_repo_root_absent_skips_existence_keeps_form(acceptance_mod: Any) -> None:
    """repo 根不可用（文档化降级）：形态照常解析，存在性不判。"""
    refs, fail = acceptance_mod._normalize_ac_refs(
        ["docs/req/FP-DEMO/FP-DEMO.md#AC-1"], repo_root=None,
    )
    assert fail is None
    assert refs == [{"doc": "docs/req/FP-DEMO/FP-DEMO.md", "ac_id": "AC-1"}]


# ── acceptance_criteria 加法兼容（契约冻结面只增不删）──


def test_flat_fields_unchanged_with_refs(submit_mod: Any, repo_root: Path) -> None:
    """引用 + 白话新增项共存：旧扁平字段行为零变化，ac_refs 原样保留。"""
    criteria, fail = submit_mod.TaskSubmitTool._normalize_acceptance_criteria(
        {
            "ac_refs": ["docs/req/FP-DEMO/FP-DEMO.md#AC-1"],
            "files": ["chapters/chapter_025.md"],
            "command": "pytest tests/ -q",
        },
        repo_root=repo_root,
    )
    assert fail is None
    assert criteria["ac_refs"] == [{"doc": "docs/req/FP-DEMO/FP-DEMO.md", "ac_id": "AC-1"}]
    assert "file_check::chapters/chapter_025.md" in criteria
    assert "bash_check" in criteria


def test_refs_only_no_new_items_legal(submit_mod: Any, repo_root: Path) -> None:
    """引用-only（无新增项）合法——新增项是可选项，不得 EMPTY 拒绝。"""
    criteria, fail = submit_mod.TaskSubmitTool._normalize_acceptance_criteria(
        {"ac_refs": ["docs/req/FP-DEMO/FP-DEMO.md#AC-1"]},
        repo_root=repo_root,
    )
    assert fail is None
    assert criteria["ac_refs"] == [{"doc": "docs/req/FP-DEMO/FP-DEMO.md", "ac_id": "AC-1"}]


def test_old_free_dict_shape_untouched(submit_mod: Any) -> None:
    """旧自由 dict（无 ac_refs）逐字段行为与修前一致（契约冻结）。"""
    criteria, fail = submit_mod.TaskSubmitTool._normalize_acceptance_criteria(
        {"files": ["a.md"], "command": "pytest -q"},
    )
    assert fail is None
    assert criteria == {
        "file_check::a.md": {"input_params": {"path": "a.md", "check": "not_empty"}},
        "bash_check": {"input_params": {"command": "pytest -q"}},
    }


def test_bad_ref_blocks_submission(submit_mod: Any, repo_root: Path) -> None:
    """坏引用 → 提交期失败信封（fail-closed，不静默剔除）。"""
    criteria, fail = submit_mod.TaskSubmitTool._normalize_acceptance_criteria(
        {"ac_refs": ["docs/req/FP-DEMO/FP-DEMO.md#AC-99"]},
        repo_root=repo_root,
    )
    assert criteria == {}
    assert fail is not None


def test_refs_not_counted_as_metric_keys(submit_mod: Any, repo_root: Path) -> None:
    """ac_refs 不按指标名键判混用（ac_refs+白话字段合法组合）。"""
    criteria, fail = submit_mod.TaskSubmitTool._normalize_acceptance_criteria(
        {"ac_refs": ["docs/req/FP-DEMO/FP-DEMO.md#AC-1"], "files": ["x.md"]},
        repo_root=repo_root,
    )
    assert fail is None
    assert "file_check::x.md" in criteria


def test_input_schema_declares_ac_refs(submit_mod: Any) -> None:
    """工具声明 schema 描述 ac_refs（声明面与实现一致，加法描述）。"""
    schema = submit_mod._TASK_SUBMIT_INPUT_SCHEMA
    desc = str(schema["properties"]["acceptance_criteria"]["description"])
    assert "ac_refs" in desc


# ── 功能点主文件判据的三个分支（与 check_ac_traceability 同口径的降级面）──

_FEAT_DOC = """---
type: feature
---

### AC-1 x
"""

_RECORD_DOC = """---
doc_id: x
type: record
status: active
---

### AC-1 x
"""


def test_non_main_file_doc_rejected(acceptance_mod: Any, repo_root: Path) -> None:
    """引用 docs/req/ 下非主文件（目录名≠文件名，如 design.md）→ 拒绝。"""
    (repo_root / "docs" / "req" / "FP-DEMO" / "design.md").write_text(
        _FEAT_DOC, encoding="utf-8",
    )
    refs, fail = acceptance_mod._normalize_ac_refs(
        ["docs/req/FP-DEMO/design.md#AC-1"], repo_root=repo_root,
    )
    assert refs == []
    assert fail is not None
    assert fail.error_code == "INVALID_AC_REF"
    assert "功能点主文件" in str(fail.error)


def test_doc_read_failure_degrades_to_reject(
    acceptance_mod: Any, repo_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """主文件读盘失败（OSError）→ 按不可解析拒绝（不假装校验通过）。"""
    import pathlib

    original = pathlib.Path.read_text

    def _boom(self: pathlib.Path, *args: Any, **kwargs: Any) -> str:
        if self.name == "FP-DEMO.md":
            raise OSError("disk unavailable")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", _boom)
    refs, fail = acceptance_mod._normalize_ac_refs(
        ["docs/req/FP-DEMO/FP-DEMO.md#AC-1"], repo_root=repo_root,
    )
    assert refs == []
    assert fail is not None
    assert fail.error_code == "INVALID_AC_REF"


def test_req_doc_with_non_feature_type_rejected(acceptance_mod: Any, repo_root: Path) -> None:
    """docs/req/ 下主文件形态但 frontmatter type≠feature → 拒绝（非功能点）。"""
    bad = repo_root / "docs" / "req" / "FP-BAD"
    bad.mkdir()
    (bad / "FP-BAD.md").write_text(
        _RECORD_DOC,
        encoding="utf-8",
    )
    refs, fail = acceptance_mod._normalize_ac_refs(
        ["docs/req/FP-BAD/FP-BAD.md#AC-1"], repo_root=repo_root,
    )
    assert refs == []
    assert fail is not None
    assert "功能点主文件" in str(fail.error)
# ── execute 深链：提交期引用校验接线 + kickoff 引用渲染 ──


@pytest.mark.asyncio
async def test_execute_rejects_bad_ref_at_gate(submit_mod: Any, repo_root: Path) -> None:
    """execute 全链在归一化闸短路：坏引用 → INVALID_AC_REF 失败信封（提交期拒绝）。"""
    result = await submit_mod.TaskSubmitTool().execute(
        {
            "target_id": "some_agent",
            "goal": {"title": "T", "description": "D"},
            "acceptance_criteria": {"ac_refs": ["docs/req/FP-DEMO/FP-DEMO.md#AC-99"]},
            "parent_agent_level": 1,
        },
    )
    text = result.model_dump_json() if hasattr(result, "model_dump_json") else str(result)
    assert "INVALID_AC_REF" in text
    assert "AC-99" in text


@pytest.mark.asyncio
async def test_dispatch_kickoff_renders_ac_refs(submit_mod: Any, monkeypatch: Any) -> None:
    """派发段 kickoff 渲染引用清单（执行者开场即知道要对齐哪些 AC）。"""
    captured: dict[str, Any] = {}

    async def _fake_birth(sender: Any, **kwargs: Any) -> str:
        captured.update(kwargs)
        return "pipeline-123"

    monkeypatch.setattr(submit_mod, "_get_chat_sender", object)
    monkeypatch.setattr(submit_mod, "birth_task_pipeline", _fake_birth)
    monkeypatch.setattr(
        submit_mod.TaskSubmitTool, "_build_execution_context",
        lambda _self, _inputs, _explicit: {"workspace": {}},
    )
    tool = submit_mod.TaskSubmitTool()
    out = await tool._dispatch_task_pipeline(
        "标题",
        "描述",
        {"ac_refs": [{"doc": "docs/req/M-ENGINE/FP-X/FP-X.md", "ac_id": "AC-5"}]},
        [],
        {"user_id": "u1"},
        agent_id="agent-1",
    )
    assert out.get("pipeline_id") == "pipeline-123"
    kickoff = str(captured.get("kickoff") or "")
    assert "docs/req/M-ENGINE/FP-X/FP-X.md AC-5" in kickoff
    assert "收尾按这些 AC 逐条判定完成" in kickoff
