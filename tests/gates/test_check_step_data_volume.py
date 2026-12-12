# @feature: FP-JUDGMENT 统一判断与验证体系
"""check_step_data_volume 回归（D19 步骤数据量可观测闸）。

设计真值：docs/req/M-ENGINE/M-ENGINE.md AC-3「数据量可观测」（active，warn）——
「每步读写的记录数/字节数落 trace，超阈值可告警」。

锁定判定（观测机制面在位，fail-closed）：

- 每步写入落 trace（append_window_trace）、trace 内显式记录数/字节数记账
  （trace_mirror_digest + ``_trace_digest`` count/chars）、字节记账原语
  （approx_value_bytes）、字节阈值与超阈执法（MAX_KEY_BYTES_PER_PROCESS /
  MAX_ACCUM_BYTES_PER_PROCESS / evict_accum_over_budget）、步骤命中原语
  （inc_step_hit）——任一缺席 → volume_surface_missing（观测面退化即红）。

design.md §三 待建半边（每步读写显式记录数/字节数字段落库、阈值告警发射）
如实上报 extra.pending_surface，不在本闸执法；运行时行为由内核测试锁定。

防拟合：临时仓 ≥2 组区分度输入（锚点齐绿 / 缺 digest 红 / 缺预算阈值红），
性质断言（违例逐锚点独立报告，消息含锚点名）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import check_step_data_volume as sdv  # noqa: E402
import judgment_gate as jg  # noqa: E402
from tests.gates.judgment_testkit import write_base_baseline  # noqa: E402

ANCHOR_SNIPPETS: dict[str, str] = {
    "append_window_trace": "pub(crate) async fn append_window_trace(&self) {}\n",
    "trace_mirror_digest": 'pub fn trace_mirror_digest(v: &Value) -> Value { json!({"_trace_digest": true}) }\n',
    "_trace_digest": "",
    "approx_value_bytes": "pub fn approx_value_bytes(v: &Value) -> usize { 0 }\n",
    "MAX_KEY_BYTES_PER_PROCESS": "pub const MAX_KEY_BYTES_PER_PROCESS: usize = 1;\n",
    "MAX_ACCUM_BYTES_PER_PROCESS": "pub const MAX_ACCUM_BYTES_PER_PROCESS: usize = 1;\n",
    "evict_accum_over_budget": "fn evict_accum_over_budget(&self) {}\n",
    "INVARIANT_SUPPRESS_MIN_BYTES": "pub(super) const INVARIANT_SUPPRESS_MIN_BYTES: usize = 4096;\n",
    "inc_step_hit": "pub fn inc_step_hit(&self) {}\n",
}


def _engine_tree(missing: set[str] | None = None) -> str:
    """拼一个带全部锚点的 engine 源文件文本（missing 集合内的锚点抠掉）。"""
    missing = missing or set()
    parts = []
    for name, snippet in ANCHOR_SNIPPETS.items():
        if name in missing:
            continue
        if snippet:
            parts.append(snippet)
    return "\n".join(parts)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = jg.init_temp_repo(tmp_path)
    src = root / "kernel" / "crates" / "engine" / "src"
    src.mkdir(parents=True, exist_ok=True)
    (src / "pipeline_loop.rs").write_text(_engine_tree(), encoding="utf-8")
    jg.commit_all(root, "engine anchors")
    return root


def _rewrite(root: Path, missing: set[str]) -> None:
    src = root / "kernel" / "crates" / "engine" / "src"
    text = _engine_tree(missing)
    if "_trace_digest" in missing:
        text = text.replace('"_trace_digest"', '"_x"')
    (src / "pipeline_loop.rs").write_text(text, encoding="utf-8")
    jg.commit_all(root, "rewrite")


def test_full_anchor_surface_green(repo: Path) -> None:
    """全部锚点在位 → 绿。"""
    result = sdv.scan(repo)
    assert result.violations == []
    assert result.extra.get("pending_surface")


def test_missing_digest_anchor_red(repo: Path) -> None:
    """trace 记录数/字节数记账缺席（trace_mirror_digest）→ block。"""
    _rewrite(repo, {"trace_mirror_digest", "_trace_digest"})
    result = sdv.scan(repo)
    miss = [v for v in result.violations if v.kind == "volume_surface_missing"]
    assert len(miss) >= 1
    assert any("trace_mirror_digest" in v.message for v in miss)


def test_missing_budget_anchor_red(repo: Path) -> None:
    """字节阈值/超阈执法缺席（MAX_KEY_BYTES_PER_PROCESS）→ block。"""
    _rewrite(repo, {"MAX_KEY_BYTES_PER_PROCESS"})
    result = sdv.scan(repo)
    miss = [v for v in result.violations if v.kind == "volume_surface_missing"]
    assert any("MAX_KEY_BYTES_PER_PROCESS" in v.message for v in miss)
    assert not any("MAX_ACCUM_BYTES_PER_PROCESS" in v.message for v in miss)


def test_missing_step_primitive_red(repo: Path) -> None:
    """步骤命中原语缺席（inc_step_hit）→ block（AC-3 行 1 已有基础退化）。"""
    _rewrite(repo, {"inc_step_hit"})
    result = sdv.scan(repo)
    miss = [v for v in result.violations if v.kind == "volume_surface_missing"]
    assert any("inc_step_hit" in v.message for v in miss)


def test_gate_missing_baseline_fail_closed(repo: Path) -> None:
    """基线缺位 = fail-closed 退出 2。"""
    assert sdv.main([], root=repo) == 2


def test_gate_green_with_zero_baseline(repo: Path) -> None:
    """零基线（观测面完好）→ 门禁绿。"""
    write_base_baseline(repo, "step-data-volume-baseline.txt", {"volume_surface_missing": 0})
    assert sdv.main([], root=repo) == 0


def test_gate_red_when_anchor_missing(repo: Path) -> None:
    """观测面退化（锚点被删）→ 零基线下红。"""
    _rewrite(repo, {"evict_accum_over_budget"})
    write_base_baseline(repo, "step-data-volume-baseline.txt", {"volume_surface_missing": 0})
    assert sdv.main([], root=repo) == 1
