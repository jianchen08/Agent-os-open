# @feature: FP-DOCS 文档体系 | @vision: V3 可嵌入 | @ci: python-coverage
"""D17 check_ac_judgment_coverage 回归（AC 判断点覆盖 + 测试质量机械判据）。

防拟合：≥2 组区分输入（func 绑定/标记绑定/名称 token 绑定/文件缺/函数缺/
待建跳过/散文跳过/gate 脚本载体/非测试路径载体 × 质量四维各有正反两组），
绑定行为配性质断言（加标记即翻绿——判定随输入证据变化，非字面量拟合）。
棘轮走 per-kind 基线，CLI 三态真 exit code 断言。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
for p in (str(_REPO_ROOT / "scripts"), str(_REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import check_ac_judgment_coverage as ajc  # noqa: E402

from tests.gates.judgment_testkit import (  # noqa: E402
    make_feature_doc,
    write_base_baseline,
)

MAIN = "docs/req/FP-X/FP-X.md"


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _carrier_py(repo: Path, func: str = "test_y", body: str = "assert True") -> str:
    _write(repo, "tests/test_x.py", f"def {func}():\n    {body}\n")
    return "tests/test_x.py"


def _doc_with_carrier(repo: Path, carrier: str, contract: str = "行数=数据行数") -> None:
    _write(repo, MAIN, make_feature_doc(carrier=f"{carrier}").replace("行数=数据行数", contract))


def _doc_with_rows(repo: Path, rows: str) -> None:
    """构造多判定条件行的功能点文档（rows = 管道表数据行文本）。"""
    text = make_feature_doc().split("**判定条件**")[0] + (
        "**判定条件**\n| 维度 | 契约 | 执行者 | 载体 | 阻断 |\n|---|---|---|---|---|\n" + rows
    )
    _write(repo, MAIN, text)


def _kinds(repo: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    for v in ajc.scan(repo).violations:
        counts[v.kind] = counts.get(v.kind, 0) + 1
    return counts


class TestBinding:
    """AC 判断点 → 测试的四形态绑定识别。"""

    def test_AC1_func_resolves_green(self, repo):
        _carrier_py(repo)
        assert ajc.scan(repo).violations == []

    def test_AC1_missing_func_is_uncovered(self, repo):
        _write(repo, "tests/test_x.py", "def other():\n    pass\n")
        bad = [v for v in ajc.scan(repo).violations if v.kind == "uncovered_judgment"]
        assert len(bad) == 1
        assert "test_y" in bad[0].message  # 函数名不可解析 → 未对上

    def test_AC1_missing_file_is_uncovered(self, repo):
        bad = [v for v in ajc.scan(repo).violations if v.kind == "uncovered_judgment"]
        assert len(bad) == 1
        assert "tests/test_x.py" in bad[0].message

    def test_AC1_ac_marker_binds(self, repo):
        # 性质断言：同一文件，加标记即翻绿——绑定随证据变化，不靠字面量
        _write(repo, "tests/test_x.py", "def helper():\n    pass\n")
        bad = [v for v in ajc.scan(repo).violations if v.kind == "uncovered_judgment"]
        assert len(bad) == 1
        _write(repo, "tests/test_x.py", "# @ac: AC-1\ndef helper():\n    assert True\n")
        assert ajc.scan(repo).violations == []

    def test_AC1_test_name_token_binds(self, repo):
        _write(repo, "tests/test_x.py", "def test_AC1_renders():\n    assert True\n")
        assert ajc.scan(repo).violations == []

    def test_AC1_test_file_without_evidence_is_uncovered(self, repo):
        _write(repo, "tests/test_x.py", "def unrelated():\n    pass\n")
        bad = [v for v in ajc.scan(repo).violations if v.kind == "uncovered_judgment"]
        assert len(bad) == 1  # 测试形态文件但无标记/无 AC token/无函数绑定

    def test_AC1_non_test_path_is_carrier_not_test(self, repo):
        _write(repo, "scripts/foo_impl.py", "def helper():\n    pass\n")
        _doc_with_carrier(repo, "scripts/foo_impl.py::helper")
        bad = [v for v in ajc.scan(repo).violations if v.kind == "carrier_not_test"]
        assert len(bad) == 1
        assert "scripts/foo_impl.py" in bad[0].message

    def test_AC1_gate_script_carrier_covered(self, repo):
        # 执法脚本载体：run_gates.py 引用的 check_*.py = gate 即验证，不算未对上
        _write(repo, "scripts/check_probe_gate.py", "def main():\n    pass\n")
        _write(repo, "scripts/run_gates.py", 'command=("python", "scripts/check_probe_gate.py")\n')
        _doc_with_carrier(repo, "scripts/check_probe_gate.py")
        assert ajc.scan(repo).violations == []

    def test_AC1_pending_and_prose_skipped(self, repo):
        _doc_with_carrier(repo, "tests/test_x.py::test_y ⏳待建")
        assert ajc.scan(repo).violations == []
        _doc_with_carrier(repo, "截图 + 判断卡")
        assert ajc.scan(repo).violations == []

    def test_AC1_model_executor_row_skipped(self, repo):
        _doc_with_rows(repo, "| 语义 | 说法不过头 | 模型 | 判定记录/judgment/ | warn |\n")
        assert ajc.scan(repo).violations == []

    def test_AC1_two_docs_each_scanned(self, repo):
        # ≥2 组输入：两份功能点文档同口径判定（性质：判定按文档逐一展开）
        _carrier_py(repo)
        _write(repo, "docs/req/FP-Z/FP-Z.md", make_feature_doc(carrier="tests/none.py::t"))
        kinds = _kinds(repo)
        assert kinds.get("uncovered_judgment") == 1  # 仅 FP-Z 缺载体文件


class TestQuality:
    """绑定测试文件的四维质量机械判据（每维正反两组输入）。"""

    def test_AC1_no_assert_flagged_and_assert_clears(self, repo):
        _carrier_py(repo, body="pass")  # 无断言证据
        bad = [v for v in ajc.scan(repo).violations if v.kind == "no_assert"]
        assert len(bad) == 1
        _carrier_py(repo, body="assert True")  # 性质：加断言即翻绿
        assert [v for v in ajc.scan(repo).violations if v.kind == "no_assert"] == []

    def test_AC1_boundary_contract_untested_flagged(self, repo):
        _carrier_py(repo)  # 测试体无边界证据词
        _doc_with_carrier(repo, "tests/test_x.py::test_y", contract="超时恒 deny 无 approved 分支")
        bad = [v for v in ajc.scan(repo).violations if v.kind == "boundary_untested"]
        assert len(bad) == 1
        # 性质：测试出现边界证据词即翻绿
        _write(repo, "tests/test_x.py", "def test_y():\n    assert True  # 超时 deny 分支\n")
        assert [v for v in ajc.scan(repo).violations if v.kind == "boundary_untested"] == []

    def test_AC1_plain_contract_no_boundary_violation(self, repo):
        _carrier_py(repo)
        _doc_with_carrier(repo, "tests/test_x.py::test_y", contract="行数=数据行数")
        assert [v for v in ajc.scan(repo).violations if v.kind == "boundary_untested"] == []

    def test_AC1_parametrize_contract_missing_flagged(self, repo):
        _carrier_py(repo)
        _doc_with_carrier(repo, "tests/test_x.py::test_y", contract="参数化三组输入各有区分度")
        bad = [v for v in ajc.scan(repo).violations if v.kind == "parametrize_missing"]
        assert len(bad) == 1
        _write(repo, "tests/test_x.py", "import pytest\n\n\n@pytest.mark.parametrize('x', [1, 2])\ndef test_y(x):\n    assert x\n")
        assert [v for v in ajc.scan(repo).violations if v.kind == "parametrize_missing"] == []

    def test_AC1_mocks_own_target_flagged(self, repo):
        _write(repo, "tests/test_x.py", "from unittest import mock\n\n\ndef test_y():\n    with mock.patch('m.test_y'):\n        pass\n")
        bad = [v for v in ajc.scan(repo).violations if v.kind == "mocks_own_target"]
        assert len(bad) == 1
        assert "test_y" in bad[0].message
        # 性质：patch 别的目标不红（mock 外部依赖合法）
        _write(repo, "tests/test_x.py", "from unittest import mock\n\n\ndef test_y():\n    with mock.patch('m.send_http'):\n        pass\n")
        assert [v for v in ajc.scan(repo).violations if v.kind == "mocks_own_target"] == []

    def test_AC1_decorator_adherent_def_assert_visible(self, repo):
        """D1 回归钉（假阳性方向）：装饰器紧贴 def + func 绑定形态，函数体内
        assert 证据必须可见——块提取自截断时此处误报 no_assert。"""
        _write(repo, "tests/test_x.py", "@pytest.mark.parametrize('v', [1, 2])\ndef test_y(v):\n    assert v\n")
        _doc_with_carrier(repo, "tests/test_x.py::test_y")
        assert [v for v in ajc.scan(repo).violations if v.kind == "no_assert"] == []

    def test_AC1_decorator_adherent_def_boundary_visible(self, repo):
        """D1 回归钉（假阳性方向）：同形态下函数体内边界证据词必须可见——
        截断时契约写明边界而证据不可见，误报 boundary_untested。"""
        _write(repo, "tests/test_x.py", "@pytest.mark.parametrize('v', [0, 1])\ndef test_y(v):\n    assert v in (0, 1)  # 超时 deny 分支\n")
        _doc_with_carrier(repo, "tests/test_x.py::test_y", contract="超时恒 deny 无 approved 分支")
        assert [v for v in ajc.scan(repo).violations if v.kind == "boundary_untested"] == []

    def test_AC1_decorator_adherent_def_mock_target_visible(self, repo):
        """D1 回归钉（假阴性方向）：同形态下函数体内 mock 被测函数必须被抓到——
        截断使 patch 目标行不可见即漏报（比假阳性更危险）。"""
        _write(repo, "tests/test_x.py", "@pytest.mark.parametrize('v', [1])\ndef test_y(v):\n    with mock.patch('m.test_y'):\n        pass\n")
        _doc_with_carrier(repo, "tests/test_x.py::test_y")
        bad = [v for v in ajc.scan(repo).violations if v.kind == "mocks_own_target"]
        assert len(bad) == 1

    def test_AC1_scope_stops_at_next_def(self, repo):
        """作用域收窄性质：块提取修复不得过宽——下一函数体内的证据不 rescue
        本函数的边界缺证据判定。"""
        _write(repo, "tests/test_x.py", "def test_y():\n    assert True\n\n\ndef other():\n    pass  # 超时 deny 证据在别的函数里\n")
        _doc_with_carrier(repo, "tests/test_x.py::test_y", contract="超时恒 deny 无 approved 分支")
        bad = [v for v in ajc.scan(repo).violations if v.kind == "boundary_untested"]
        assert len(bad) == 1


class TestGate:
    def _baseline(self, repo: Path, **counts: int) -> None:
        write_base_baseline(repo, "ac-judgment-coverage-baseline.txt", counts)

    def _all_kinds(self, **overrides: int) -> dict[str, int]:
        counts = dict.fromkeys(ajc.KEYS_BY_KIND.values(), 0)
        counts.update(overrides)
        return counts

    def test_uncovered_red_then_ratchet_green(self, repo):
        self._baseline(repo, **self._all_kinds())
        assert ajc.run_gate(repo) == 1  # 夹具载体缺文件 → 未对上红
        self._baseline(repo, **self._all_kinds(uncovered_judgments=1))
        assert ajc.run_gate(repo) == 0  # 基线吸收存量 → 绿（棘轮只罚超出）

    def test_kind_ratchet_separate(self, repo):
        _carrier_py(repo)
        _doc_with_carrier(repo, "tests/test_x.py::test_y", contract="参数化多组输入")
        self._baseline(repo, **self._all_kinds())
        assert ajc.run_gate(repo) == 1  # parametrize_missing 超线
        self._baseline(repo, **self._all_kinds(parametrize_missings=1))
        assert ajc.run_gate(repo) == 0

    def test_baseline_missing_env_error(self, repo):
        assert ajc.run_gate(repo) == 2  # fail-closed：基线缺位 ≠ 放行


class TestCli:
    def test_init_baseline_and_json(self, repo, capsys):
        ajc.print_baseline(repo)
        out = capsys.readouterr().out
        assert "uncovered_judgments: 1" in out  # 夹具 FP-X 缺载体文件
        write_base_baseline(repo, "ac-judgment-coverage-baseline.txt", dict.fromkeys(ajc.KEYS_BY_KIND.values(), 0))
        assert ajc.main(["--json"], root=repo) == 1
        data = json.loads(capsys.readouterr().out)
        assert data["checker"] == "ac-judgment-coverage"
        assert any(v["kind"] == "uncovered_judgment" for v in data["violations"])
