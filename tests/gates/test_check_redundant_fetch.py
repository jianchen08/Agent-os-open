# @feature: FP-JUDGMENT 统一判断与验证体系
"""check_redundant_fetch 回归（D20 冗余取用可辨闸）。

设计真值：docs/req/M-ENGINE/M-ENGINE.md AC-3「无冗余取用」（active，warn）——
「同一数据不在同一轮被多次全量取用（点查/缓存命中应可辨）」。

锁定判定（点查/缓存命中可辨的机制面在位，fail-closed）：

- 切片投喂 vs 全量克隆回退可辨（engine iteration_share_keys /
  split_iteration_state）；按 id 点查形态可辨（invoker assemble_state_slice
  / 任务域 set_state_point_reader）；缓存命中面在位（tool_cache_writer）——
  任一缺席 → fetch_distinction_missing（可辨机制退化即红）。

同轮多次全量取用的调用点级行为执法由 check_pipeline_step_io（block 棘轮）
承载（相邻闸边界，docstring 同口径）；design.md §三 待建的运行时冗余检测
如实上报 extra.pending_surface，不在本闸执法。

防拟合：临时仓 ≥2 组区分度输入（锚点齐绿 / 缺切片锚红 / 缺缓存锚红），
性质断言（违例逐锚点独立报告）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import check_redundant_fetch as rfz  # noqa: E402
import judgment_gate as jg  # noqa: E402
from tests.gates.judgment_testkit import write_base_baseline  # noqa: E402

ANCHOR_SNIPPETS: dict[str, str] = {
    "iteration_share_keys": "fn iteration_share_keys(&self, state: &Value) -> Vec<String> { vec![] }\n",
    "split_iteration_state": "pub(crate) fn split_iteration_state(state: &Value, keys: &[String]) -> (Map, Value) { todo!() }\n",
    "assemble_state_slice": "pub(crate) fn assemble_state_slice(state: &Value, keys: &[String]) -> Value { todo!() }\n",
    "set_state_point_reader": "def set_state_point_reader(reader):\n    return None\n",
    "tool_cache_writer": "pub async fn tool_cache_writer() {}\n",
}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = jg.init_temp_repo(tmp_path)
    # 同文件多锚点按内容聚合（后写覆盖前写会丢锚点）
    by_file: dict[Path, str] = {}
    for rel, snippet in ANCHOR_SNIPPETS.items():
        p = root / rel_dir(rel)
        by_file[p] = by_file.get(p, "") + snippet
    for p, text in by_file.items():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    jg.commit_all(root, "anchors")
    return root


def rel_dir(rel: str) -> Path:
    """锚点 → 文件路径（engine/invoker/tasks 分布，镜像真实布局）。"""
    mapping = {
        "iteration_share_keys": "kernel/crates/engine/src/steps.rs",
        "split_iteration_state": "kernel/crates/engine/src/steps.rs",
        "assemble_state_slice": "kernel/crates/invoker/src/shared.rs",
        "set_state_point_reader": "plugins/shared/tasks/task_reminder_impl.py",
        "tool_cache_writer": "kernel/crates/engine/src/journal.rs",
    }
    return Path(mapping[rel])


def _rewrite(root: Path, missing: set[str]) -> None:
    by_file: dict[Path, str] = {}
    for name, snippet in ANCHOR_SNIPPETS.items():
        p = root / rel_dir(name)
        by_file[p] = by_file.get(p, "") + ("" if name in missing else snippet)
    for p, text in by_file.items():
        if not text:
            text = "// anchor removed\n"
        p.write_text(text, encoding="utf-8")
    jg.commit_all(root, "rewrite")


def test_full_anchor_surface_green(repo: Path) -> None:
    """全部锚点在位 → 绿，且待建半边上报。"""
    result = rfz.scan(repo)
    assert result.violations == []
    assert result.extra.get("pending_surface")


def test_missing_slice_anchor_red(repo: Path) -> None:
    """切片/全量回退可辨锚缺席（iteration_share_keys）→ block。"""
    _rewrite(repo, {"iteration_share_keys"})
    result = rfz.scan(repo)
    miss = [v for v in result.violations if v.kind == "fetch_distinction_missing"]
    assert any("iteration_share_keys" in v.message for v in miss)
    assert not any("tool_cache_writer" in v.message for v in miss)


def test_missing_point_query_anchor_red(repo: Path) -> None:
    """点查形态锚缺席（assemble_state_slice）→ block。"""
    _rewrite(repo, {"assemble_state_slice"})
    result = rfz.scan(repo)
    miss = [v for v in result.violations if v.kind == "fetch_distinction_missing"]
    assert any("assemble_state_slice" in v.message for v in miss)


def test_missing_cache_anchor_red(repo: Path) -> None:
    """缓存命中面缺席（tool_cache_writer）→ block。"""
    _rewrite(repo, {"tool_cache_writer"})
    result = rfz.scan(repo)
    miss = [v for v in result.violations if v.kind == "fetch_distinction_missing"]
    assert any("tool_cache_writer" in v.message for v in miss)


def test_gate_missing_baseline_fail_closed(repo: Path) -> None:
    """基线缺位 = fail-closed 退出 2。"""
    assert rfz.main([], root=repo) == 2


def test_gate_green_with_zero_baseline(repo: Path) -> None:
    """零基线（可辨机制完好）→ 门禁绿。"""
    write_base_baseline(repo, "redundant-fetch-baseline.txt", {"fetch_distinction_missing": 0})
    assert rfz.main([], root=repo) == 0


def test_gate_red_when_anchor_missing(repo: Path) -> None:
    """可辨机制退化（split_iteration_state 被删）→ 零基线下红。"""
    _rewrite(repo, {"split_iteration_state"})
    write_base_baseline(repo, "redundant-fetch-baseline.txt", {"fetch_distinction_missing": 0})
    assert rfz.main([], root=repo) == 1
