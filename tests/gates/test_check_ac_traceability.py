# @feature: FP-JUDGMENT 统一判断与验证体系
"""check_ac_traceability 回归（D9 AC 追溯闸：代码 @ac 标记双向可解析）。

设计真值：docs/req/M-ENGINE/M-ENGINE.md AC-2「引用可解析」（active，block）
+ FP-JUDGMENT AC-3「AC 标记 / 双向可解析」。

锁定两类判定：

- 前向（dangling_ac_ref）：代码里的 ``@ac: AC-n`` 指向的 AC 在功能点文档
  全集里真实存在——坏样本 = 指向不存在编号即红（AC 存在于任一功能点即
  可解析，编号按文档各自编号、裸标记跨文档无归属歧义时的存在性口径）；
- 后向（misbound_ac_marker）：判定条件行声明的代码载体**带了标记却一个都
  不指向本行 AC**——坏样本 = 标记集存在但全是他行 AC（错绑征兆）；
  带标记且含本行 AC / 不带标记（绑定归 ac-judgment-coverage 四形态棘轮）
  均不判。

防拟合：临时仓 ≥2 组区分度输入（存在/不存在编号、含行 AC/不含行 AC 的
标记集），性质断言（可解析性只依赖编号存在性，与文件路径无关）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import check_ac_traceability as at  # noqa: E402
import judgment_gate as jg  # noqa: E402
from tests.gates.judgment_testkit import write_base_baseline  # noqa: E402


def _marker(ac_no: str) -> str:
    """标记文本（拼接构造：避免本测试源码自身带真实标记进全仓扫描面）。"""
    return "# @ac: AC-" + ac_no + "\n"


def _feature_doc(ac_id: str, carrier: str, extra_ac: str = "") -> str:
    """带代码执行者判定条件行的功能点文档（extra_ac 追加一条保证编号存在）。"""
    extra = ""
    if extra_ac:
        extra = (
            f"\n### {extra_ac} 补充示例\n**需求描述**\n补充需求。\n**判定条件**\n"
            "| 维度 | 契约 | 执行者 | 载体 | 阻断 |\n|---|---|---|---|---|\n"
            "| 校验 | 结果非空 | 代码 | `tests/test_z.py::test_z` | warn |\n"
        )
    return (
        "---\ndoc_id: 20990101-fp-x\ntype: feature\nstatus: active\n---\n\n"
        "# FP-X\n\n## 说明\n\n测试用功能点。\n\n## AC\n\n"
        f"### {ac_id} 示例\n**需求描述**\n示例需求。\n**判定条件**\n"
        "| 维度 | 契约 | 执行者 | 载体 | 阻断 |\n|---|---|---|---|---|\n"
        f"| 渲染 | 行数=数据行数 | 代码 | `{carrier}` | block |\n{extra}"
    )


def _put(root: Path, rel: str, text: str, commit: bool = True) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    if commit:
        jg.commit_all(root, f"add {rel}")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = jg.init_temp_repo(tmp_path)
    _put(root, "docs/req/FP-X/FP-X.md", _feature_doc("AC-1", "tests/test_x.py::test_y"))
    return root


def test_clean_tree_green(repo: Path) -> None:
    """干净树（无标记、无载体绑定需求）→ 零违例。"""
    _put(repo, "pkg/impl.py", "def run():\n    return 1\n")
    result = at.scan(repo)
    assert result.violations == []


def test_valid_marker_resolves(repo: Path) -> None:
    """前向正向：标记指向存在编号（AC-1）→ 绿（性质：可解析只看编号存在性）。"""
    _put(repo, "pkg/impl.py", _marker("1") + "def run():\n    return 1\n")
    result = at.scan(repo)
    assert not any(v.kind == "dangling_ac_ref" for v in result.violations)


def test_valid_marker_in_second_doc(repo: Path) -> None:
    """编号存在于另一功能点同样可解析（存在性口径与路径无关）。"""
    _put(repo, "docs/req/FP-Y/FP-Y.md", _feature_doc("AC-7", "tests/test_y.py::test_y"))
    _put(repo, "pkg/other.py", _marker("7") + "def run():\n    return 2\n")
    result = at.scan(repo)
    assert not any(v.kind == "dangling_ac_ref" for v in result.violations)


def test_dangling_marker_flagged(repo: Path) -> None:
    """前向反向：标记指向不存在编号（AC-99）→ block。"""
    _put(repo, "pkg/bad.py", _marker("99") + "def run():\n    return 3\n")
    result = at.scan(repo)
    dang = [v for v in result.violations if v.kind == "dangling_ac_ref"]
    assert len(dang) == 1
    assert dang[0].severity == "block"
    assert "AC-99" in dang[0].message


def test_marker_in_non_code_file_ignored(repo: Path) -> None:
    """docs/ 与非代码后缀不进扫描面（docstring 示例不判）。"""
    _put(repo, "docs/req/FP-X/notes.py.txt", _marker("99") + "示例\n")
    _put(repo, "docs/guides/x.md", _marker("99"))
    result = at.scan(repo)
    assert not any(v.kind == "dangling_ac_ref" for v in result.violations)


def test_carrier_markers_covering_row_ac_green(repo: Path) -> None:
    """后向正向：载体带标记且含本行 AC → 不判（绑定成立）。"""
    _put(repo, "docs/req/FP-X/FP-X.md", _feature_doc("AC-1", "pkg/impl.py"), commit=False)
    _put(repo, "pkg/impl.py", _marker("1") + "def run():\n    return 1\n")
    jg.commit_all(repo, "update doc")
    result = at.scan(repo)
    assert not any(v.kind == "misbound_ac_marker" for v in result.violations)


def test_carrier_with_foreign_markers_only_flagged(repo: Path) -> None:
    """后向反向：载体带标记但全是别的 AC（本行 AC 缺席）→ misbound。"""
    # 本行 AC=AC-3，而载体只有 AC-1 的标记（AC-1 在同文档另一条 AC 真实存在，
    # 前向可解析）——标记集存在却无一指向本行
    _put(repo, "docs/req/FP-X/FP-X.md", _feature_doc("AC-3", "pkg/impl.py", extra_ac="AC-1"), commit=False)
    _put(repo, "pkg/impl.py", _marker("1"))
    jg.commit_all(repo, "misbound sample")
    result = at.scan(repo)
    assert not any(v.kind == "dangling_ac_ref" for v in result.violations)
    mis = [v for v in result.violations if v.kind == "misbound_ac_marker"]
    assert len(mis) == 1
    assert "AC-3" in mis[0].message


def test_markerless_carrier_not_judged_here(repo: Path) -> None:
    """载体不带任何标记 → 本闸不判（绑定缺口归 ac-judgment-coverage 棘轮）。"""
    _put(repo, "docs/req/FP-X/FP-X.md", _feature_doc("AC-1", "pkg/impl.py"))
    _put(repo, "pkg/impl.py", "def run():\n    return 1\n")
    result = at.scan(repo)
    assert not any(v.kind == "misbound_ac_marker" for v in result.violations)


def test_gate_missing_baseline_fail_closed(repo: Path) -> None:
    """基线缺位 = fail-closed 退出 2（不留无基线放行口子）。"""
    code = at.main([], root=repo)
    assert code == 2


def test_gate_green_and_red_with_baseline(repo: Path) -> None:
    """棘轮两端：基线吸收存量（misbound=1）绿；同类新增超基线红。"""
    _put(repo, "docs/req/FP-X/FP-X.md", _feature_doc("AC-3", "pkg/impl.py", extra_ac="AC-1"), commit=False)
    _put(repo, "pkg/impl.py", _marker("1"))
    jg.commit_all(repo, "misbound sample")
    write_base_baseline(repo, "ac-traceability-baseline.txt", {"misbound_ac_markers": 1})
    assert at.main([], root=repo) == 0
    # 新增第二个 misbound 载体（另一功能点另一文件）→ 2 > 1 红
    _put(repo, "docs/req/FP-Y/FP-Y.md", _feature_doc("AC-5", "pkg/other.py", extra_ac="AC-1"), commit=False)
    _put(repo, "pkg/other.py", _marker("1"))
    jg.commit_all(repo, "second misbound")
    assert at.main([], root=repo) == 1


def test_json_and_init_baseline_flags(repo: Path) -> None:
    """CLI 契约：--json 输出纯 JSON 结果；--init-baseline 打印计数行。"""
    _put(repo, "pkg/bad.py", _marker("99") + "def run():\n    return 1\n")
    write_base_baseline(repo, "ac-traceability-baseline.txt", {"misbound_ac_markers": 0})
    import contextlib
    import io
    import json

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = at.main(["--json"], root=repo)
    assert code == 1
    payload = json.loads(buf.getvalue())
    assert payload["checker"] == "ac-traceability"
    assert any(v["kind"] == "dangling_ac_ref" for v in payload["violations"])
    buf2 = io.StringIO()
    with contextlib.redirect_stdout(buf2):
        assert at.main(["--init-baseline"], root=repo) == 0
    assert "dangling_ac_refs: 1" in buf2.getvalue()
    assert "misbound_ac_markers: 0" in buf2.getvalue()
