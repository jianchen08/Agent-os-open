# @feature: FP-JUDGMENT 统一判断与验证体系 | @vision: V2 全能闭环 | @ci: python-coverage
"""check_ac_signed_before_dispatch 回归（FP-JUDGMENT AC-8 签发闸载体，P4 建）。

防拟合：≥2 组区分输入（active 引用绿 / draft 引用红 / 文档缺失红 / 无引用绿 /
多引用混合红），断言行为性质（引用可解析→按 status 裁决；缺文档→红）而非字面
计数；查询面与审计面各一组行为断言。全部夹具落独立临时目录，不碰仓跟踪面。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import check_ac_signed_before_dispatch as gate  # noqa: E402


def _make_doc(root: Path, rel: str, status: str) -> str:
    """构造带 frontmatter 的功能点文档（签发状态可控）。"""
    full = root / rel
    full.parent.mkdir(parents=True, exist_ok=True)
    text = (
        f"---\ndoc_id: 20990101-fp-x\ntype: feature\nstatus: {status}\n---\n\n"
        "# FP-X\n\n### AC-5 检测在任务收尾执行\n\n**判定条件**\n"
        "| 维度 | 契约 | 执行者 | 载体 | 阻断 |\n|---|---|---|---|---|\n"
        "| 全绿才完成 | AC 全满足 | 代码 | test_x.py::test_a | block |\n"
    )
    full.write_text(text, encoding="utf-8")
    return text


@pytest.fixture
def doc_root(tmp_path: Path) -> Path:
    (tmp_path / "docs" / "req" / "FP-X").mkdir(parents=True)
    return tmp_path


class TestCheckTaskText:
    """核心检测面：任务书内 AC 引用按所属文档 status 裁决。"""

    def test_active_ref_passes(self, doc_root: Path) -> None:
        """active 文档的 AC 引用 → 绿（性质：签发即合法）。"""
        _make_doc(doc_root, "docs/req/FP-X/FP-X.md", "active")
        task = "实现收尾检测，引用 [[docs/req/FP-X/FP-X.md]] AC-5"
        assert gate.check_task_text(task, doc_root) == []

    def test_draft_ref_is_violation(self, doc_root: Path) -> None:
        """draft 文档的 AC 引用 → draft_ref 违例（草稿不驱动）。"""
        _make_doc(doc_root, "docs/req/FP-X/FP-X.md", "draft")
        task = "引用 [[docs/req/FP-X/FP-X.md]] AC-5 派任务"
        vs = gate.check_task_text(task, doc_root)
        assert len(vs) == 1
        assert vs[0].kind == "draft_ref"

    def test_missing_doc_is_violation(self, doc_root: Path) -> None:
        """引用目标不存在 → unresolvable_ref（不可静默放行）。"""
        task = "引用 [[docs/req/NOPE/NOPE.md]] AC-1"
        vs = gate.check_task_text(task, doc_root)
        assert len(vs) == 1
        assert vs[0].kind == "unresolvable_ref"

    def test_no_refs_passes(self, doc_root: Path) -> None:
        """无 AC 双链引用的任务书 → 绿（闸只管 AC 引用）。"""
        task = "纯文本任务书，无任何双链引用"
        assert gate.check_task_text(task, doc_root) == []

    def test_mixed_refs_each_judged(self, doc_root: Path) -> None:
        """混合引用逐条独立裁决：active 绿、draft 红并存（逐条独立，不整单否决）。"""
        (doc_root / "docs" / "req" / "FP-A").mkdir(parents=True)
        (doc_root / "docs" / "req" / "FP-B").mkdir(parents=True)
        _make_doc(doc_root, "docs/req/FP-A/FP-A.md", "active")
        _make_doc(doc_root, "docs/req/FP-B/FP-B.md", "draft")
        task = (
            "引用 [[docs/req/FP-A/FP-A.md]] AC-1 与 [[docs/req/FP-B/FP-B.md]] AC-2"
        )
        vs = gate.check_task_text(task, doc_root)
        assert [v.kind for v in vs] == ["draft_ref"]
        assert vs[0].path == "docs/req/FP-B/FP-B.md"

    def test_annotation_ref_parsed(self, doc_root: Path) -> None:
        """双链 + AC + 括注声明面（AC-7 引用写法）可解析，active → 绿。"""
        _make_doc(doc_root, "docs/req/FP-X/FP-X.md", "active")
        task = "引用 [[docs/req/FP-X/FP-X.md]] AC-5（收尾门控）"
        assert gate.check_task_text(task, doc_root) == []


class TestQuery:
    """查询面：AC 的签发状态与签发时间可查（AC-8「状态可查」）。"""

    def test_query_active_doc(self, doc_root: Path) -> None:
        _make_doc(doc_root, "docs/req/FP-X/FP-X.md", "active")
        out = gate.query_ac("docs/req/FP-X/FP-X.md AC-5", doc_root)
        assert out["status"] == "active"
        assert out["ac_id"] == "AC-5"

    def test_query_missing_doc(self, doc_root: Path) -> None:
        out = gate.query_ac("docs/req/NOPE/NOPE.md AC-1", doc_root)
        assert out.get("error") == "文档不存在"


class TestAudit:
    """审计面：全量功能点签发清单（AC-8「签发留痕」）。"""

    def test_audit_lists_feature_docs(self, doc_root: Path) -> None:
        _make_doc(doc_root, "docs/req/FP-X/FP-X.md", "active")
        _make_doc(doc_root, "docs/req/FP-Y/FP-Y.md", "draft")
        out = gate.audit(doc_root, "docs/req")
        assert out["total"] == 2
        by_path = {e["path"]: e["status"] for e in out["entries"]}
        assert by_path["docs/req/FP-X/FP-X.md"] == "active"
        assert by_path["docs/req/FP-Y/FP-Y.md"] == "draft"
        # 签发时间：active 有值、draft 无值
        by_signed = {e["path"]: e["signed_at"] for e in out["entries"]}
        assert by_signed["docs/req/FP-Y/FP-Y.md"] is None


class TestMain:
    """CLI 契约：三态退出码与 JSON 输出。"""

    def _write_task(self, tmp_path: Path, text: str) -> str:
        tf = tmp_path / "task.md"
        tf.write_text(text, encoding="utf-8")
        return str(tf)

    def test_exit_codes(self, doc_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        _make_doc(doc_root, "docs/req/FP-X/FP-X.md", "draft")
        bad = self._write_task(tmp_path, "引用 [[docs/req/FP-X/FP-X.md]] AC-5")
        assert gate.main(["--task-file", bad], root=doc_root) == 1
        good = self._write_task(tmp_path, "无引用")
        assert gate.main(["--task-file", good], root=doc_root) == 0
        # 环境错：任务书不存在 → 2
        assert gate.main(["--task-file", str(tmp_path / "nope.md")], root=doc_root) == 2

    def test_json_output(self, doc_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        _make_doc(doc_root, "docs/req/FP-X/FP-X.md", "draft")
        bad = self._write_task(tmp_path, "引用 [[docs/req/FP-X/FP-X.md]] AC-5")
        assert gate.main(["--task-file", bad, "--json"], root=doc_root) == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is False
        assert payload["violations"][0]["kind"] == "draft_ref"

    def test_missing_task_file_arg(self, tmp_path, capsys: pytest.CaptureFixture) -> None:
        assert gate.main([], root=tmp_path) == 2
