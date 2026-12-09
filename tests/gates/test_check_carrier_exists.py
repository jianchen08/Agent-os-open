# -*- coding: utf-8 -*-
# @feature: FP-DOCS 文档体系
"""D8 check_carrier_exists 回归（FP-JUDGMENT AC-3「载体真实存在」）。

防拟合：≥2 组区分输入（文件在+函数在/文件缺/函数缺/继承路径/待建跳过/
散文载体跳过/多载体段落/目录形态 warn），block 存量走基线豁免行断言。
夹具 repo 的 FP-X.md 载体指向 tests/test_x.py::test_y（不存在）——每测
先写载体文件或预期违例。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
for p in (str(_REPO_ROOT / "scripts"), str(_REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import check_carrier_exists as ce  # noqa: E402
from tests.gates.judgment_testkit import (  # noqa: E402
    make_feature_doc,
    make_record_doc,
    write_base_baseline,
)

MAIN = "docs/req/FP-X/FP-X.md"


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _carrier_py(repo: Path, func: str = "test_y") -> str:
    _write(repo, "tests/test_x.py", f"def {func}():\n    assert True\n\n\ndef other():\n    pass\n")
    return "tests/test_x.py"


class TestAC10_CarrierExistence:
    def test_AC10_file_and_func_exist_green(self, repo):
        _carrier_py(repo)
        assert ce.scan(repo).violations == []

    def test_AC10_missing_file_is_block(self, repo):
        bad = [v for v in ce.scan(repo).violations if v.kind == "missing_file"]
        assert len(bad) == 1 and bad[0].severity == "block"
        assert "tests/test_x.py" in bad[0].message

    def test_AC10_missing_func_is_block(self, repo):
        _write(repo, "tests/test_x.py", "def other():\n    pass\n")  # 无 test_y
        bad = [v for v in ce.scan(repo).violations if v.kind == "missing_func"]
        assert len(bad) == 1 and "test_y" in bad[0].message

    def test_AC10_async_def_resolves(self, repo):
        _write(repo, "tests/test_x.py", "async def test_y():\n    pass\n")
        assert ce.scan(repo).violations == []

    def test_AC10_two_variants_distinguished(self, repo):
        # ≥2 组区分输入：两份文档分别指向存在/不存在的载体
        _carrier_py(repo)
        _write(repo, "docs/req/FP-Z/FP-Z.md", make_feature_doc(carrier="tests/test_absent.py::t"))
        bads = {v.path: v.kind for v in ce.scan(repo).violations if v.kind == "missing_file"}
        assert list(bads) == ["docs/req/FP-Z/FP-Z.md"]


class TestAC10_SkipFaces:
    def test_AC10_pending_carrier_skipped(self, repo):
        text = make_feature_doc(carrier="scripts/check_future.py ⏳待建")
        _write(repo, MAIN, text)
        assert ce.scan(repo).violations == []

    def test_AC10_prose_carrier_skipped(self, repo):
        text = make_feature_doc().split("**判定条件**")[0] + (
            "**判定条件**\n| 维度 | 契约 | 执行者 | 载体 | 阻断 |\n|---|---|---|---|---|\n"
            "| 视觉 | 一眼能找到最急项 | 人类 | 截图 + 判断卡 | warn |\n"
        )
        _write(repo, MAIN, text)
        assert ce.scan(repo).violations == []

    def test_AC10_bare_func_inherits_prev_path(self, repo):
        # ::func 无路径形态继承上一行路径（FP-DOCS AC-1 判定条件表写法）
        _write(repo, "tests/test_x.py", "def test_y():\n    pass\n\n\ndef test_z():\n    pass\n")
        text = make_feature_doc().replace(
            "| 渲染 | 行数=数据行数 | 代码 | tests/test_x.py::test_y | block |",
            "| 渲染 | 行数=数据行数 | 代码 | tests/test_x.py::test_y | block |\n"
            "| 编码 | BOM 正确 | 代码 | ::test_z | block |",
        )
        _write(repo, MAIN, text)
        assert ce.scan(repo).violations == []

    def test_AC10_record_doc_not_scanned(self, repo):
        _write(repo, "docs/records/2026-12/a.md", make_record_doc("active"))
        result = ce.scan(repo)
        assert all(v.path.startswith("docs/req/") for v in result.violations)

    def test_AC10_supplement_not_scanned(self, repo):
        # 补充说明（design.md 等）不是主文件，无 AC 表不进扫描面
        _write(repo, "docs/req/FP-X/design.md", make_feature_doc(carrier="tests/absent.py::t"))
        bads = [v for v in ce.scan(repo).violations if "absent" in v.message]
        assert bads == []

    def test_AC10_multi_segment_plus_split(self, repo):
        # `A + B` 多载体段落：两段各判
        _carrier_py(repo)
        _write(repo, "scripts/extra.py", "def probe():\n    pass\n")
        text = make_feature_doc().replace(
            "tests/test_x.py::test_y", "tests/test_x.py::test_y + scripts/extra.py::probe")
        _write(repo, MAIN, text)
        assert ce.scan(repo).violations == []


class TestAC10_RecordDir:
    def test_AC10_missing_record_dir_is_warn(self, repo):
        text = make_feature_doc().split("**判定条件**")[0] + (
            "**判定条件**\n| 维度 | 契约 | 执行者 | 载体 | 阻断 |\n|---|---|---|---|---|\n"
            "| 语义 | 说法不过头 | 模型 | 判定记录/judgment/ | warn |\n"
        )
        _write(repo, MAIN, text)
        bad = [v for v in ce.scan(repo).violations if v.kind == "missing_record_dir"]
        assert len(bad) == 1 and bad[0].severity == "warn"


class TestAC10_Gate:
    def _baseline(self, repo: Path, **counts: int) -> None:
        write_base_baseline(repo, "carrier-exists-baseline.txt", counts, exempt=set())

    def test_missing_file_red_then_exempt_green(self, repo):
        self._baseline(repo, missing_files=0, missing_funcs=0, missing_record_dirs=0)
        assert ce.run_gate(repo) == 1  # 夹具载体不存在 → block 红
        write_base_baseline(repo, "carrier-exists-baseline.txt",
                            {"missing_files": 0, "missing_funcs": 0, "missing_record_dirs": 0},
                            exempt={"docs/req/FP-X/FP-X.md"})
        assert ce.run_gate(repo) == 0  # 存量豁免 → 绿

    def test_func_ratchet_counts_separately(self, repo):
        _write(repo, "tests/test_x.py", "def other():\n    pass\n")
        self._baseline(repo, missing_files=0, missing_funcs=0, missing_record_dirs=0)
        assert ce.run_gate(repo) == 1
        self._baseline(repo, missing_files=0, missing_funcs=1, missing_record_dirs=0)
        assert ce.run_gate(repo) == 0

    def test_baseline_missing_env_error(self, repo):
        assert ce.run_gate(repo) == 2


class TestAC10_Cli:
    def test_init_baseline_and_json(self, repo, capsys):
        _write(repo, "docs/req/FP-Z/FP-Z.md", make_feature_doc(carrier="tests/none.py::t"))
        ce.print_baseline(repo)
        out = capsys.readouterr().out
        assert "missing_files: 2" in out  # 夹具 FP-X + FP-Z 各一份
        # 基线 1 < 现值 2 → 超线红（棘轮只罚超出；相等即绿）
        write_base_baseline(repo, "carrier-exists-baseline.txt",
                            {"missing_files": 1, "missing_funcs": 0, "missing_record_dirs": 0},
                            exempt=set())
        assert ce.main(["--json"], root=repo) == 1
        data = json.loads(capsys.readouterr().out)
        assert data["checker"] == "carrier-exists"
        assert any(v["kind"] == "missing_file" for v in data["violations"])
