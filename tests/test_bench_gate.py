# @feature: FP-0.2.内核内存治理 基准判定门（bench_gate） | @ci: perf-harness
"""bench_gate 行为测试：判定公式（max/min/边界）、fail-closed（缺指标/缺场景/无效轮/摘要缺失）、
表格+末行 JSON 输出契约、退出码 0/1/2。

输入用手工构造的 baseline.json 与 bench_report stdout 样本，不读真实采集产物；
判定线样本取 Q11 C 构建读数（478.8 / 528.0）配同源容差公式，防硬编码期望值刷绿。
`TestRepoBaseline` 例外：读仓内 baseline.json 审计每条阈值的来源指针，防无源条目入库。
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

_BENCH_DIR = Path(__file__).resolve().parents[1] / "scripts" / "perf_baseline"
if str(_BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(_BENCH_DIR))

import bench_gate as bg  # noqa: E402

pytestmark = [pytest.mark.unit]

TOL = 15


def entry(
    scenario: str = "S1",
    metric: str = "ws_private_mean",
    value: float = 478.8,
    unit: str = "MB",
    direction: str = "max",
    tol: float = TOL,
) -> dict[str, object]:
    return {
        "scenario": scenario,
        "metric": metric,
        "value": value,
        "unit": unit,
        "direction": direction,
        "tolerance_pct": tol,
        "source": "test",
    }


def write_baseline(path: Path, metrics: dict[str, dict[str, object]]) -> Path:
    path.write_text(
        json.dumps({"version": 1, "updated": "2026-12-12", "metrics": metrics}, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


def s1_baseline(path: Path) -> Path:
    return write_baseline(
        path,
        {
            "S1.ws_private_mean": entry(),
            "S1.commit_mean": entry(metric="commit_mean", value=528.0),
        },
    )


def row(scenario: str = "S1", metric: str = "ws_private_mean", value: float | None = 500.0) -> str:
    return json.dumps(
        {
            "build": "t0",
            "scenario": scenario,
            "duration_s": 600.0,
            "metric": metric,
            "value": value,
            "method": "稳态均值",
            "unit": "MB",
        },
        ensure_ascii=False,
    )


def summary(valid: bool = True, problems: list[str] | None = None) -> str:
    return json.dumps({"valid": valid, "problems": problems or [], "memory": {}, "latency": {}}, ensure_ascii=False)


def write_report(path: Path, lines: list[str]) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TestFormula:
    def test_max_within_tolerance_passes(self, tmp_path: Path) -> None:
        baseline = s1_baseline(tmp_path / "b.json")
        report = write_report(
            tmp_path / "r.jsonl",
            [row(value=500.0), row(metric="commit_mean", value=600.0), summary()],
        )
        assert bg.main(["--report", str(report), "--baseline", str(baseline)]) == 0

    def test_max_over_tolerance_fails(self, tmp_path: Path) -> None:
        baseline = s1_baseline(tmp_path / "b.json")
        report = write_report(
            tmp_path / "r.jsonl",
            [row(value=478.8 * (1 + TOL / 100) + 1.0), row(metric="commit_mean", value=528.0), summary()],
        )
        assert bg.main(["--report", str(report), "--baseline", str(baseline)]) == 1

    def test_boundary_exact_limit_passes(self, tmp_path: Path) -> None:
        baseline = s1_baseline(tmp_path / "b.json")
        exact = 478.8 * (1 + TOL / 100)
        report = write_report(
            tmp_path / "r.jsonl",
            [row(value=exact), row(metric="commit_mean", value=528.0 * (1 + TOL / 100)), summary()],
        )
        assert bg.main(["--report", str(report), "--baseline", str(baseline)]) == 0

    def test_min_direction_floors_below_baseline(self, tmp_path: Path) -> None:
        # direction=min：value ≥ 基线 × (1 - 容差)；floor = 10 × 0.8 = 8.0
        baseline = write_baseline(
            tmp_path / "b.json",
            {"S3.n_ok": entry(scenario="S3", metric="n_ok", value=10.0, unit="轮", direction="min", tol=20)},
        )
        above = write_report(tmp_path / "above.jsonl", [row(scenario="S3", metric="n_ok", value=9.0), summary()])
        below = write_report(tmp_path / "below.jsonl", [row(scenario="S3", metric="n_ok", value=7.0), summary()])
        assert bg.main(["--report", str(above), "--baseline", str(baseline)]) == 0
        assert bg.main(["--report", str(below), "--baseline", str(baseline)]) == 1

    def test_zero_tolerance_requires_exact_match(self, tmp_path: Path) -> None:
        baseline = write_baseline(tmp_path / "b.json", {"S1.ws_private_mean": entry(tol=0)})
        exact = write_report(tmp_path / "exact.jsonl", [row(value=478.8), summary()])
        drifted = write_report(tmp_path / "drift.jsonl", [row(value=478.9), summary()])
        assert bg.main(["--report", str(exact), "--baseline", str(baseline)]) == 0
        assert bg.main(["--report", str(drifted), "--baseline", str(baseline)]) == 1


class TestFailClosed:
    def test_missing_metric_is_failure(self, tmp_path: Path) -> None:
        baseline = s1_baseline(tmp_path / "b.json")
        report = write_report(tmp_path / "r.jsonl", [row(value=500.0), summary()])
        assert bg.main(["--report", str(report), "--baseline", str(baseline)]) == 1

    def test_null_value_is_failure(self, tmp_path: Path) -> None:
        baseline = s1_baseline(tmp_path / "b.json")
        report = write_report(
            tmp_path / "r.jsonl", [row(value=500.0), row(metric="commit_mean", value=None), summary()]
        )
        assert bg.main(["--report", str(report), "--baseline", str(baseline)]) == 1

    def test_invalid_round_is_failure_with_problems(self, tmp_path: Path) -> None:
        baseline = s1_baseline(tmp_path / "b.json")
        report = write_report(
            tmp_path / "r.jsonl",
            [
                row(value=500.0),
                row(metric="commit_mean", value=540.0),
                summary(valid=False, problems=["采样错误 2 次"]),
            ],
        )
        assert bg.main(["--report", str(report), "--baseline", str(baseline)]) == 1

    def test_missing_summary_is_failure(self, tmp_path: Path) -> None:
        baseline = s1_baseline(tmp_path / "b.json")
        report = write_report(tmp_path / "r.jsonl", [row(value=500.0), row(metric="commit_mean", value=540.0)])
        assert bg.main(["--report", str(report), "--baseline", str(baseline)]) == 1

    def test_summary_without_rows_cannot_locate_scenario(self, tmp_path: Path) -> None:
        baseline = s1_baseline(tmp_path / "b.json")
        report = write_report(tmp_path / "r.jsonl", [summary()])
        assert bg.main(["--report", str(report), "--baseline", str(baseline)]) == 1

    def test_unknown_scenario_is_failure(self, tmp_path: Path) -> None:
        baseline = s1_baseline(tmp_path / "b.json")
        report = write_report(tmp_path / "r.jsonl", [row(scenario="S9"), summary()])
        assert bg.main(["--report", str(report), "--baseline", str(baseline)]) == 1

    def test_multi_scenario_report_is_failure(self, tmp_path: Path) -> None:
        baseline = s1_baseline(tmp_path / "b.json")
        report = write_report(
            tmp_path / "r.jsonl",
            [row(scenario="S1"), row(scenario="S2"), summary()],
        )
        assert bg.main(["--report", str(report), "--baseline", str(baseline)]) == 1

    def test_malformed_report_line_is_failure(self, tmp_path: Path) -> None:
        baseline = s1_baseline(tmp_path / "b.json")
        report = tmp_path / "r.jsonl"
        report.write_text("this-is-not-json\n", encoding="utf-8")
        assert bg.main(["--report", str(report), "--baseline", str(baseline)]) == 1

    def test_duplicate_metric_rows_are_failure(self, tmp_path: Path) -> None:
        baseline = s1_baseline(tmp_path / "b.json")
        report = write_report(tmp_path / "r.jsonl", [row(value=500.0), row(value=501.0), summary()])
        assert bg.main(["--report", str(report), "--baseline", str(baseline)]) == 1


class TestCliContract:
    def test_table_precedes_last_line_json(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        baseline = s1_baseline(tmp_path / "b.json")
        report = write_report(
            tmp_path / "r.jsonl",
            [row(value=560.0), row(metric="commit_mean", value=540.0), summary()],
        )
        assert bg.main(["--report", str(report), "--baseline", str(baseline)]) == 1
        out = capsys.readouterr().out
        lines = [x for x in out.splitlines() if x.strip()]
        assert lines[0].startswith("bench_gate 场景")  # 表格先行（标题行 → 列头行）
        assert "metric" in lines[1]
        payload = json.loads(lines[-1])  # 末行 JSON 机器可读
        assert payload["pass"] is False
        assert payload["scenario"] == "S1"
        assert any(c["verdict"] == "FAIL" and c["metric"] == "ws_private_mean" for c in payload["checks"])
        assert any(c["verdict"] == "PASS" for c in payload["checks"])

    def test_json_flag_outputs_machine_readable_only(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        baseline = s1_baseline(tmp_path / "b.json")
        report = write_report(
            tmp_path / "r.jsonl", [row(value=500.0), row(metric="commit_mean", value=540.0), summary()]
        )
        assert bg.main(["--report", str(report), "--baseline", str(baseline), "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["pass"] is True

    def test_stdin_report_input(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        baseline = s1_baseline(tmp_path / "b.json")
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO("\n".join([row(value=500.0), row(metric="commit_mean", value=540.0), summary()]) + "\n"),
        )
        assert bg.main(["--report", "-", "--baseline", str(baseline)]) == 0

    def test_missing_baseline_file_is_env_error(self, tmp_path: Path) -> None:
        report = write_report(tmp_path / "r.jsonl", [summary()])
        assert bg.main(["--report", str(report), "--baseline", str(tmp_path / "nope.json")]) == 2

    def test_missing_report_file_is_env_error(self, tmp_path: Path) -> None:
        baseline = s1_baseline(tmp_path / "b.json")
        assert bg.main(["--report", str(tmp_path / "nope.jsonl"), "--baseline", str(baseline)]) == 2

    def test_malformed_baseline_is_env_error(self, tmp_path: Path) -> None:
        baseline = tmp_path / "b.json"
        baseline.write_text("not-json", encoding="utf-8")
        report = write_report(tmp_path / "r.jsonl", [summary()])
        assert bg.main(["--report", str(report), "--baseline", str(baseline)]) == 2

    def test_baseline_entry_missing_field_is_env_error(self, tmp_path: Path) -> None:
        bad = dict(entry())
        bad.pop("source")
        baseline = write_baseline(tmp_path / "b.json", {"S1.ws_private_mean": bad})
        report = write_report(tmp_path / "r.jsonl", [summary()])
        assert bg.main(["--report", str(report), "--baseline", str(baseline)]) == 2

    def test_limit_matches_tolerance_formula(self, tmp_path: Path) -> None:
        assert bg.limit_of({"value": 100.0, "direction": "max", "tolerance_pct": 15}) == pytest.approx(115.0)
        assert bg.limit_of({"value": 100.0, "direction": "min", "tolerance_pct": 15}) == pytest.approx(85.0)
        assert bg.limit_of({"value": 100.0, "direction": "max", "tolerance_pct": 0}) == pytest.approx(100.0)


class TestRepoBaseline:
    """仓内基线文件的来源审计：每条阈值必须指到三份 final 报告之一的节/表。"""

    _SOURCES = (
        "docs/working/perf_20261209/Q11_基准测量报告.md",
        "docs/working/perf_20261209/内核前端实际场景分账.md",
        "docs/working/perf_20261209/FE-11_消息列表虚拟化.md",
    )

    def test_repo_baseline_entries_point_to_final_reports(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        data = json.loads((_BENCH_DIR / "baseline.json").read_text(encoding="utf-8"))
        metrics = data["metrics"]
        assert metrics
        for key, item in metrics.items():
            source = str(item["source"])
            matched = [rel for rel in self._SOURCES if source.startswith(rel)]
            assert matched, f"{key} 来源不在三份 final 报告内: {source}"
            text = (repo / matched[0]).read_text(encoding="utf-8")
            assert "status: final" in text, f"{key} 来源报告非 final: {matched[0]}"
            assert "§" in source or "表" in source, f"{key} 来源未指到节/表: {source}"
