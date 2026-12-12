# @feature: FP-GATE-META req反向索引生成器 | @ci: python-coverage
"""gen_req_reverse_index 判定面：req 载体扫描 → 「测试文件 → [rq_id]」反向索引。

意图（方法论 P3.3，真值 docs/req/README.md + 历史方案 c966daacaf83 §四/§十）：
需求文档引用测试路径（断言载体），反向索引由扫描需求文档生成——测试失效时
反查承载断言的需求条目，评估影响面。

防拟合：fixture 树 ≥2 组有区分度输入（Python/Rust 双载体形态；单 rq / 双 rq
共享载体聚合）；性质断言（rq_id 必来自真实扫描集、index 与 skipped 按存在性
互补）；关键路径走真实 docs/req 活体（真实链路兜底，不 mock 文件系统）。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "gen_req_reverse_index.py"
_REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("gen_req_reverse_index", _SCRIPT)
assert _spec is not None
assert _spec.loader is not None
_mod = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("gen_req_reverse_index", _mod)
_spec.loader.exec_module(_mod)
_gm_spec = importlib.util.spec_from_file_location("graph_model", _REPO / "scripts" / "graph_model.py")
assert _gm_spec is not None
assert _gm_spec.loader is not None
_gm = importlib.util.module_from_spec(_gm_spec)
sys.modules.setdefault("graph_model", _gm)
_gm_spec.loader.exec_module(_gm)


@pytest.fixture
def req_tree(tmp_path: Path) -> Path:
    """最小 req 目录：双 rq 共享 Python 载体 + Rust 载体 + 缺位载体 + 模板/README。"""
    req_dir = tmp_path / "docs" / "req" / "features"
    req_dir.mkdir(parents=True)
    (tmp_path / "docs" / "req" / "modules").mkdir()
    (req_dir / "RQ-A.md").write_text(
        "载体：`tests/a/test_x.py::test_one` + `tests/missing/test_gone.py`\n",
        encoding="utf-8",
    )
    (req_dir / "RQ-B.md").write_text(
        "载体：`tests/a/test_x.py`（与 RQ-A 共享）＋ `kernel/crates/engine/tests/b_test.rs`\n",
        encoding="utf-8",
    )
    (req_dir / "RQ-TEMPLATE.md").write_text(
        "模板占位：`plugins/shared/fake/test_placeholder.py`\n", encoding="utf-8"
    )
    (tmp_path / "docs" / "req" / "README.md").write_text(
        "方法论文档：`plugins/shared/fake/test_readme.py`\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "a").mkdir(parents=True)
    (tmp_path / "tests" / "a" / "test_x.py").write_text("def test_one(): ...\n", encoding="utf-8")
    rust_dir = tmp_path / "kernel" / "crates" / "engine" / "tests"
    rust_dir.mkdir(parents=True)
    (rust_dir / "b_test.rs").write_text("// rust test\n", encoding="utf-8")
    return tmp_path


def test_two_rq_share_carrier_aggregated(req_tree: Path) -> None:
    """同一载体被多条需求引用 → 聚合为排序 rq_id 列表（反向索引的核心价值）。"""
    index = _mod.build_index(req_tree)
    assert index["tests/a/test_x.py"] == ["RQ-A", "RQ-B"]


def test_case_suffix_stripped_carrier_granularity_is_file(req_tree: Path) -> None:
    """`::test_case` 用例后缀剥离——载体粒度是文件，用例只是定位信息。"""
    index = _mod.build_index(req_tree)
    assert "tests/a/test_x.py::test_one" not in index
    assert index["tests/a/test_x.py"]  # 剥后缀后的文件键存在


def test_missing_carrier_goes_to_skipped_not_index(req_tree: Path) -> None:
    """载体写了但文件不存在 → 进 skipped（带 rq 关联）而非伪造索引条目；
    index 与 skipped 按存在性互斥（性质断言）。"""
    index = _mod.build_index(req_tree)
    skipped = _mod.build_skipped(req_tree)
    assert "tests/missing/test_gone.py" not in index
    assert skipped["tests/missing/test_gone.py"] == ["RQ-A"]
    assert not (set(index) & set(skipped))


def test_template_and_readme_not_scanned(req_tree: Path) -> None:
    """模板件与 README 是占位/方法论载体，不进索引（防占位示例伪关联）。"""
    index = _mod.build_index(req_tree)
    assert all("test_placeholder" not in k for k in index)
    assert all("test_readme" not in k for k in index)


def test_rust_carrier_shape(req_tree: Path) -> None:
    """Rust `crates/*/tests/*.rs` 载体形态被识别（第二组载体形态输入）。"""
    index = _mod.build_index(req_tree)
    assert index["kernel/crates/engine/tests/b_test.rs"] == ["RQ-B"]


def test_rq_ids_come_from_real_scanned_set(req_tree: Path) -> None:
    """性质断言：索引里的 rq_id 必来自真实扫描的（非模板/README）rq 集合。"""
    index = _mod.build_index(req_tree)
    real_rqs = {"RQ-A", "RQ-B"}
    seen = {rq for rqs in index.values() for rq in rqs}
    assert seen == real_rqs


def test_live_repo_index_real_chain() -> None:
    """活体：真实 docs/req 全集生成非空索引，样例关联可复现（真实链路兜底）。

    断言性质而非具体条目数（req 集合会增长；同一载体可被多条需求共享）：
    RQ-APV-01 的样例载体 test_approval_m1.py 关联稳定存在，且 rq_id 全部来自
    真实 docs/req stem 集。
    """
    index = _mod.build_index(_REPO)
    assert len(index) >= 5  # 三层 req（features/modules/project）均有代码载体
    assert "RQ-APV-01" in index["plugins/shared/human/test_approval_m1.py"]
    real_stems = {p.stem for p in (_REPO / "docs" / "req").rglob("*.md")}
    for rqs in index.values():
        assert set(rqs) <= real_stems


def test_rendered_frontmatter_within_doc_gate_enums() -> None:
    """落盘件的 frontmatter 须落在文档门禁的枚举内（真值单源 = graph_model，
    与 check_doc_frontmatter 同一集合）；类型 / 状态 / doc_id 三字段逐项判。"""
    fields, _ = _gm.parse_frontmatter(_mod.render_markdown({"tests/a/test_x.py": ["RQ-A"]}))
    assert fields["type"] in _gm.DOC_TYPES
    assert fields["status"] in _gm.DOC_STATUSES
    assert _gm.DOC_ID_RE.match(fields["doc_id"])


def test_json_output_roundtrip(req_tree: Path) -> None:
    """--json 机器可读输出可解析且与 build_index 同源（消费面契约）。"""
    import subprocess

    proc = subprocess.run(
        [sys.executable, str(_SCRIPT), "--root", str(req_tree), "--json"],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout)
    assert data["index"] == _mod.build_index(req_tree)
    assert data["skipped"] == _mod.build_skipped(req_tree)
