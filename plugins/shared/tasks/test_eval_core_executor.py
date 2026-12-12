# @feature: FP-0.2.〇 管道引擎与插件执行模型(内核地基) | @vision: V3 可嵌入 | @ci: python-coverage
"""task_evaluate 评估核心（_eval_core.py）与评估执行器（_executor.py）补充单测。

与 tests/plugins/tools/shared/test_task_evaluate_executor.py 互补：既有测试覆盖
tool 型四种 check / R2 派发契约 / 结论回收主路径；本文件补齐未覆盖分支——

_eval_core：
- sanitize_eval_paths 的 win/posix 绝对路径脱敏、跨盘 relpath ValueError 降级、
  非字符串标量透传；
- EvaluationResult.compute_overall 空/全过/部分通过三种汇总语义。

_executor：
- 指标配置加载的缓存/坏文件/坏条目降级；
- run_evaluation 的空指标列表、单指标异常不连坐；
- tool 型本地执行的缺失 path/超小 not_empty/contains 读取失败/未知 check；
- agent 型派发的无工作区守卫、派发异常/无 pipeline_id、非 dict 响应、
  回收超时、state 行读取异常与非列表行。

执行器全部外部依赖（chat_send/state_rows）注入替身，指标配置用临时 yaml——
零真实内核。
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import re
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.unit

_TE_DIR = Path(__file__).resolve().parent
_TASKS_DIR = _TE_DIR.parents[0] / "tasks"

for _d in (_TE_DIR, _TASKS_DIR):
    if str(_d) not in sys.path:
        sys.path.insert(0, str(_d))


def _assert_no_abs_path_prefix(s: str) -> None:
    """脱敏后不得残留独立绝对路径（如 /tmp/、/home/、D:\\）。

    相对化结果形如 ../../tmp/leaked.txt：斜杠前已有路径成分，与"独立绝对路径"
    （斜杠前是空白/冒号/行首）可区分——用前向断言而不是字面量存在性。
    """
    assert re.search(r"(?<![./])\s/(?:tmp|home|var|root|opt|usr)/", s) is None, f"仍含绝对路径前缀: {s!r}"
    assert not re.search(r"^[A-Za-z]:[\\/]", s), f"仍含盘符绝对路径: {s!r}"


def _load_module(name: str, file_name: str) -> Any:
    """按唯一模块名加载（防与其它平铺测试互相污染 sys.modules）。"""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _TE_DIR / file_name)
    assert spec is not None and spec.loader is not None, f"cannot load {file_name}"
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def core() -> Any:
    """_eval_core 模块（评估核心类型面）。"""
    return _load_module("task_eval_core_extra_under_test", "_eval_core.py")


@pytest.fixture
def exec_mod() -> Any:
    """_executor 模块（时间常量已压短，避免无结论用例空转）。"""
    m = _load_module("task_eval_executor_extra_under_test", "_executor.py")
    m._POLL_INTERVAL_S = 0.01
    m._AGENT_RECOVER_TIMEOUT_S = 0.3
    return m


def _metrics_yaml(*names: str, extra: list[Any] | None = None) -> str:
    lines = ["metrics:"]
    for n in names:
        if n == "semantic_check":
            lines.append(f"  - name: {n}\n    evaluator_type: agent")
        else:
            lines.append(f"  - name: {n}\n    evaluator_type: tool")
    for item in extra or []:
        lines.append("  - " + str(item))
    return "\n".join(lines)


@pytest.fixture
def metrics_path(tmp_path: Path) -> str:
    p = tmp_path / "evaluation_metrics.yaml"
    p.write_text(_metrics_yaml("file_check", "semantic_check"), encoding="utf-8")
    return str(p)


def _make_executor(mod: Any, metrics: str | None = None, chat_send: Any = None, state_rows: Any = None) -> Any:
    return mod.PipelineEvaluationExecutor(
        chat_send=chat_send or AsyncMock(return_value={"pipeline_id": "evalPipe1"}),
        state_rows=state_rows or (lambda: []),
        metrics_config_path=metrics,
    )


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


# ── _eval_core：sanitize_eval_paths 脱敏语义 ─────────────────


class TestSanitizeEvalPaths:
    """递归脱敏：字典/列表/字符串，防服务器内部路径泄漏。"""

    def test_dict_list_scalars_passthrough(self, core: Any) -> None:
        data = {"a": ["x", 1, None], "b": {"c": 3.5, "d": True}}
        out = core.sanitize_eval_paths(data)
        # 原地修改并返回同一对象
        assert out is data
        assert out == {"a": ["x", 1, None], "b": {"c": 3.5, "d": True}}

    def test_cwd_abs_win_replaced(self, core: Any, monkeypatch: Any) -> None:
        monkeypatch.setattr(core, "_CWD_ABS_WIN", "D:\\proj\\")
        s = core.sanitize_eval_paths("base D:\\proj\\a\\b.txt tail")
        assert "D:\\proj\\" not in s
        assert s.startswith("base ") and s.endswith(" tail")

    def test_cwd_abs_posix_replaced(self, core: Any, monkeypatch: Any) -> None:
        monkeypatch.setattr(core, "_CWD_ABS", "D:/proj/")
        s = core.sanitize_eval_paths("base D:/proj/a/b.txt tail")
        assert "D:/proj/" not in s
        assert s.startswith("base ") and s.endswith(" tail")

    def test_posix_abs_paths_made_relative(self, core: Any) -> None:
        s = core.sanitize_eval_paths("log: /tmp/leaked.txt done")
        # 绝对路径前缀必须被替换为相对路径（防泄漏），保留文件名供定位
        _assert_no_abs_path_prefix(s)
        assert "leaked.txt" in s
        assert s.startswith("log: ") and s.endswith(" done")

    def test_home_and_var_abs_paths_made_relative(self, core: Any) -> None:
        s = core.sanitize_eval_paths("a /home/u/f.txt b /var/log/x c")
        _assert_no_abs_path_prefix(s)
        # 契约 = 绝对前缀被消除 + 文件名/路径段仍可定位。relpath 输出形状
        # 平台各异：Windows 把无盘符 POSIX 路径当相对路径（保留 home/u/ 前段），
        # POSIX 相对 cwd 产出 ../.. 前缀（home/u 被层级消化）——断言兼容两形
        assert ("home/u/f.txt" in s or "u/f.txt" in s) and "var/log/x" in s

    def test_cross_drive_win_path_valueerror_masked(self, core: Any) -> None:
        """跨盘符相对化抛 ValueError → 打掩码，不静默放行宿主绝对路径。

        ValueError 只在 Windows 主机（os.path=ntpath 跨盘符）抛出：掩码替代
        原路径；POSIX 上 relpath 对该串恒成功（反斜杠是文件名字符）走正常
        相对化——输出保留 `E:/` 形前缀（POSIX 语义下它是普通相对文件名，非
        宿主绝对路径）。平台无关契约 = 不抛异常不崩、原句结构保留；掩码
        （盘符不外泄）仅在 Windows 分支断言。
        """
        s = core.sanitize_eval_paths(r"x E:\tmp\leaked.txt y")
        assert s.startswith("x ")
        assert s.endswith(" y")
        if sys.platform == "win32":
            assert "E:" not in s, f"宿主盘符路径泄漏: {s!r}"
        else:
            assert "leaked.txt" in s, f"正常相对化应保留定位段: {s!r}"

    def test_relpath_failure_masks_instead_of_leak(self, core: Any, monkeypatch: Any) -> None:
        """relpath 故意失败 → 掩码替代，脱敏 fail-safe 不放行原绝对路径。"""

        def _boom(_p: Any) -> str:
            raise ValueError("relpath unavailable")

        monkeypatch.setattr(core.os.path, "relpath", _boom)
        s = core.sanitize_eval_paths("log: /tmp/leaked.txt done")
        assert "/tmp/leaked" not in s
        assert "<abs-path-masked>" in s

    def test_same_drive_win_path_relativized(self, core: Any, monkeypatch: Any) -> None:
        """同盘符 Windows 绝对路径成功相对化（relpath 成功分支）。"""
        # 用不存在的哨兵前缀绕过 cwd 脱敏分支，保证走盘符正则分支
        monkeypatch.setattr(core, "_CWD_ABS_WIN", "Z:\\no_such\\")
        monkeypatch.setattr(core, "_CWD_ABS", "Z:/no_such/")
        s = core.sanitize_eval_paths(r"x D:\proj\a\b.txt y")
        assert r"D:\proj\a\b.txt" not in s
        assert "b.txt" in s
        assert s.startswith("x ") and s.endswith(" y")

    def test_posix_relpath_valueerror_degrade(self, core: Any, monkeypatch: Any) -> None:
        """posix 相对化抛 ValueError → 掩码替代（脱敏 fail-safe，不放行原绝对路径）。"""

        def _boom(path: str, start: str | None = None) -> str:
            raise ValueError("cross device")

        monkeypatch.setattr(core.os.path, "relpath", _boom)
        s = core.sanitize_eval_paths("p /tmp/x.txt q")
        assert "/tmp/x.txt" not in s
        assert "<abs-path-masked>" in s

    def test_nested_structs_recursed(self, core: Any) -> None:
        out = core.sanitize_eval_paths({"p1": ["/tmp/leaked.txt", 42], "p2": {"k": "/home/u/f.txt"}})
        _assert_no_abs_path_prefix(str(out["p1"]))
        _assert_no_abs_path_prefix(str(out["p2"]))
        assert 42 in out["p1"]
        # 相对化结果仍含定位信息（不是被清空）
        assert "tmp/leaked.txt" in str(out["p1"])

    def test_scalar_values_returned_as_is(self, core: Any) -> None:
        assert core.sanitize_eval_paths(None) is None
        assert core.sanitize_eval_paths(42) == 42
        assert core.sanitize_eval_paths(3.14) == 3.14


# ── _eval_core：评估结果汇总语义 ─────────────────────────────


class TestEvaluationResultCompute:
    """compute_overall：无指标/全过/部分通过三种汇总。"""

    def test_empty_results_marks_failed(self, core: Any) -> None:
        r = core.EvaluationResult(task_id="t1")
        r.compute_overall()
        assert r.overall_passed is False
        assert r.summary == "无评估指标"

    def test_all_passed_summary(self, core: Any) -> None:
        r = core.EvaluationResult(
            task_id="t1",
            results=[core.MetricResult(metric_id="a", passed=True), core.MetricResult(metric_id="b", passed=True)],
        )
        r.compute_overall()
        assert r.overall_passed is True
        assert r.summary == "全部 2 项指标通过"

    def test_partial_passed_summary(self, core: Any) -> None:
        r = core.EvaluationResult(
            task_id="t1",
            results=[core.MetricResult(metric_id="a", passed=True), core.MetricResult(metric_id="b", passed=False)],
        )
        r.compute_overall()
        assert r.overall_passed is False
        assert r.summary == "1/2 项指标通过"

    def test_metric_result_defaults(self, core: Any) -> None:
        m = core.MetricResult(metric_id="m")
        assert m.passed is False
        assert m.score == -1.0
        assert m.details == {} and m.evaluator_input == {} and m.evaluator_output == {}
        assert m.error is None and m.pipeline_run_id is None and m.message == ""


# ── _executor：指标配置加载 ──────────────────────────────────


class TestMetricLoading:
    def test_default_metrics_path_points_to_config(self, exec_mod: Any) -> None:
        p = exec_mod.PipelineEvaluationExecutor._default_metrics_path()
        assert p.endswith("evaluation_metrics.yaml")

    def test_mtime_change_reloads_metrics(self, exec_mod: Any, tmp_path: Path) -> None:
        """mtime 读穿缓存（F5）：yaml 变更无需 respawn 即生效。

        评估执行器常驻 sidecar，旧「装载一次」缓存会让指标编辑永不生效；
        现契约 = mtime 变化即重载（os.utime 显式控时戳，规避文件系统时间
        粒度）。双向验证：删指标与加回指标两个方向都到站。
        """
        cfg = tmp_path / "m.yaml"
        cfg.write_text(_metrics_yaml("file_check"), encoding="utf-8")
        os.utime(cfg, (1000, 1000))
        ex = _make_executor(exec_mod, metrics=str(cfg))
        args = {"file_check": {"path": "x"}}
        r1 = _run(ex.run_evaluation("t1", ["file_check"], args))
        assert "未在 evaluation_metrics.yaml 定义" not in (r1.results[0].error or "")

        # 改 yaml（移除 file_check）+ mtime 前移 → 下次评估即见新表
        cfg.write_text(_metrics_yaml("semantic_check"), encoding="utf-8")
        os.utime(cfg, (2000, 2000))
        r2 = _run(ex.run_evaluation("t1", ["file_check"], args))
        assert "未在 evaluation_metrics.yaml 定义" in (r2.results[0].error or "")

        # 反向：加回 file_check + mtime 再前移 → 恢复可用
        cfg.write_text(_metrics_yaml("file_check"), encoding="utf-8")
        os.utime(cfg, (3000, 3000))
        r3 = _run(ex.run_evaluation("t1", ["file_check"], args))
        assert "未在 evaluation_metrics.yaml 定义" not in (r3.results[0].error or "")

    def test_same_mtime_keeps_cached_table(self, exec_mod: Any, tmp_path: Path) -> None:
        """mtime 未变 → 读缓存（读穿缓存的命中面；内容换而时戳未动不重读，
        mtime 缓存语义的已知粒度边界，与 config_cache 先例一致）。"""
        cfg = tmp_path / "m.yaml"
        cfg.write_text(_metrics_yaml("file_check"), encoding="utf-8")
        os.utime(cfg, (1000, 1000))
        ex = _make_executor(exec_mod, metrics=str(cfg))
        args = {"file_check": {"path": "x"}}
        r1 = _run(ex.run_evaluation("t1", ["file_check"], args))
        assert "未在 evaluation_metrics.yaml 定义" not in (r1.results[0].error or "")

        cfg.write_text(_metrics_yaml("semantic_check"), encoding="utf-8")
        os.utime(cfg, (1000, 1000))  # 内容已换、mtime 拨回原值
        r2 = _run(ex.run_evaluation("t1", ["file_check"], args))
        assert "未在 evaluation_metrics.yaml 定义" not in (r2.results[0].error or "")

    def test_deleted_config_invalidates_cache_to_empty_table(
        self, exec_mod: Any, tmp_path: Path
    ) -> None:
        """配置文件删除 = yaml 变更 → 缓存失效重读，空表诚实失败（fail-open）。"""
        cfg = tmp_path / "m.yaml"
        cfg.write_text(_metrics_yaml("file_check"), encoding="utf-8")
        ex = _make_executor(exec_mod, metrics=str(cfg))
        args = {"file_check": {"path": "x"}}
        r1 = _run(ex.run_evaluation("t1", ["file_check"], args))
        assert "未在 evaluation_metrics.yaml 定义" not in (r1.results[0].error or "")

        cfg.unlink()
        r2 = _run(ex.run_evaluation("t1", ["file_check"], args))
        assert r2.results[0].passed is False
        assert "未在 evaluation_metrics.yaml 定义" in (r2.results[0].error or "")

    def test_missing_config_degrades_to_empty_table(self, exec_mod: Any, tmp_path: Path) -> None:
        ex = _make_executor(exec_mod, metrics=str(tmp_path / "gone.yaml"))
        r = _run(ex.run_evaluation("t1", ["file_check"], {"file_check": {"path": "x"}}))
        assert r.results[0].passed is False
        assert "未在 evaluation_metrics.yaml 定义" in (r.results[0].error or "")

    def test_bad_yaml_degrades_to_empty_table(self, exec_mod: Any, tmp_path: Path) -> None:
        cfg = tmp_path / "m.yaml"
        cfg.write_text("::: not yaml :::", encoding="utf-8")
        ex = _make_executor(exec_mod, metrics=str(cfg))
        r = _run(ex.run_evaluation("t1", ["file_check"], {}))
        assert r.results[0].passed is False
        assert "未在 evaluation_metrics.yaml 定义" in (r.results[0].error or "")

    def test_invalid_metric_entries_skipped(self, exec_mod: Any, tmp_path: Path) -> None:
        cfg = tmp_path / "m.yaml"
        cfg.write_text(
            _metrics_yaml("file_check", extra=["plain_string", 42]),
            encoding="utf-8",
        )
        ex = _make_executor(exec_mod, metrics=str(cfg))
        # 合法条目正常评估
        r = _run(ex.run_evaluation("t1", ["file_check"], {"file_check": {"path": "x"}}))
        assert "未在 evaluation_metrics.yaml 定义" not in (r.results[0].error or "")
        # 非 dict 条目不进表 → 诚实失败
        r2 = _run(ex.run_evaluation("t1", ["plain_string"], {}))
        assert r2.results[0].passed is False
        assert "未在 evaluation_metrics.yaml 定义" in (r2.results[0].error or "")


# ── _executor：run_evaluation 编排 ───────────────────────────


class TestRunEvaluationOrchestration:
    def test_no_metric_ids_empty_result(self, exec_mod: Any, metrics_path: str) -> None:
        ex = _make_executor(exec_mod, metrics=metrics_path)
        r = _run(ex.run_evaluation("t1", None, None))
        assert r.results == []
        assert r.overall_passed is False
        assert r.summary == "无评估指标"

    def test_multiple_undefined_metrics_no_collateral(self, exec_mod: Any, metrics_path: str) -> None:
        ex = _make_executor(exec_mod, metrics=metrics_path)
        r = _run(ex.run_evaluation("t1", ["ghost_a", "ghost_b"], {}))
        assert len(r.results) == 2
        assert all(not m.passed for m in r.results)
        assert all("未在 evaluation_metrics.yaml 定义" in (m.error or "") for m in r.results)

    def test_metric_exception_does_not_collapse_run(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        """单指标评估炸（min_size 非数字 → int() ValueError）不连坐其它指标。"""
        f = tmp_path / "log.txt"
        f.write_text("hello", encoding="utf-8")
        ex = _make_executor(exec_mod, metrics=metrics_path)
        r = _run(
            ex.run_evaluation(
                "t1",
                ["file_check", "file_check"],
                {"file_check": {"path": str(f), "check": "not_empty", "min_size": "abc"}},
            )
        )
        assert len(r.results) == 2
        assert r.results[0].passed is False
        assert "评估异常" in (r.results[0].error or "")


class TestRunEvaluationParallel:
    """run_evaluation 多指标并行编排（单元无依赖 → gather；聚合按输入序归并）。

    单元读写键域隔离是并行前提：读面共享只读、写面按各自评估子管道 state
    隔离（_executor.run_evaluation docstring）；本组测试钉行为——输入序聚合、
    单元失败不连坐、并行时序收益、取消传播不留孤儿、agent 型并发派发。
    """

    def test_parallel_results_preserve_input_order(self, exec_mod: Any, tmp_path: Path) -> None:
        """3 个 tool 型指标并行执行，聚合序 = 输入声明序（确定性归并）。"""
        metrics = tmp_path / "m.yaml"
        metrics.write_text(_metrics_yaml("m_a", "m_b", "m_c"), encoding="utf-8")
        ex = _make_executor(exec_mod, metrics=str(metrics))
        files: dict[str, Path] = {}
        for name in ("m_a", "m_b", "m_c"):
            f = tmp_path / f"{name}.txt"
            f.write_text("x", encoding="utf-8")
            files[name] = f
        r = _run(
            ex.run_evaluation(
                "t1",
                ["m_a", "m_b", "m_c"],
                {name: {"path": str(f)} for name, f in files.items()},
            )
        )
        assert [m.metric_id for m in r.results] == ["m_a", "m_b", "m_c"]
        assert all(m.passed for m in r.results)
        assert r.overall_passed is True

    def test_parallel_unit_failure_isolated_and_ordered(self, exec_mod: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        """中间单元炸不连坐其余单元，失败结果落在输入序对应位置。"""
        ex = _make_executor(exec_mod, metrics="{}")

        async def fake_unit(task_id: str, mid: str, params: dict[str, Any]) -> Any:
            if mid == "m_b":
                raise ValueError("boom")
            await asyncio.sleep(0.05)
            return exec_mod.MetricResult(metric_id=mid, passed=True)

        monkeypatch.setattr(ex, "_evaluate_metric", fake_unit)
        r = _run(ex.run_evaluation("t1", ["m_a", "m_b", "m_c"], {}))
        assert [m.metric_id for m in r.results] == ["m_a", "m_b", "m_c"]
        assert r.results[0].passed is True
        assert r.results[1].passed is False
        assert "评估异常" in (r.results[1].error or "")
        assert "boom" in (r.results[1].error or "")
        assert r.results[2].passed is True
        assert r.overall_passed is False

    def test_parallel_wallclock_beats_serial(self, exec_mod: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        """3 个 0.15s 单元：并行 wall-clock 显著低于串行（量化断言，容忍 CI 抖动）。"""
        ex = _make_executor(exec_mod, metrics="{}")

        async def fake_unit(task_id: str, mid: str, params: dict[str, Any]) -> Any:
            await asyncio.sleep(0.15)
            return exec_mod.MetricResult(metric_id=mid, passed=True)

        monkeypatch.setattr(ex, "_evaluate_metric", fake_unit)
        ids = ["m_a", "m_b", "m_c"]

        async def scenario() -> tuple[float, float]:
            import time as _time

            t0 = _time.perf_counter()
            r = await ex.run_evaluation("t1", ids, {})
            parallel_elapsed = _time.perf_counter() - t0
            assert [m.metric_id for m in r.results] == ids
            t1 = _time.perf_counter()
            serial = exec_mod.EvaluationResult(task_id="t1")
            for mid in ids:
                serial.results.append(await ex._evaluate_metric("t1", mid, {}))
            serial_elapsed = _time.perf_counter() - t1
            assert [m.metric_id for m in serial.results] == ids
            return parallel_elapsed, serial_elapsed

        parallel_elapsed, serial_elapsed = _run(scenario())
        # 串行下界 = 3 × 0.15s（sleep 真实等待不可压缩）
        assert serial_elapsed >= 0.45
        # 并行必须 < 0.45s 才证明单元重叠执行（非时序碰运气：< 下界留余量）
        assert parallel_elapsed < 0.42

    def test_cancel_cancels_all_inflight_units(self, exec_mod: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        """外层取消（wait_for 超时同路径）→ 所有在飞单元收 CancelledError，不留孤儿。"""
        ex = _make_executor(exec_mod, metrics="{}")
        flags: dict[str, str] = {}

        async def fake_unit(task_id: str, mid: str, params: dict[str, Any]) -> Any:
            flags[mid] = "running"
            try:
                await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                flags[mid] = "cancelled"
                raise
            flags[mid] = "completed"
            return exec_mod.MetricResult(metric_id=mid, passed=True)

        monkeypatch.setattr(ex, "_evaluate_metric", fake_unit)

        async def scenario() -> dict[str, str]:
            task = asyncio.create_task(ex.run_evaluation("t1", ["m_a", "m_b", "m_c"], {}))
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.sleep(0.05)  # 等子单元取消收尾（finally 落旗）
            return flags

        flags_out = _run(scenario())
        assert flags_out == {"m_a": "cancelled", "m_b": "cancelled", "m_c": "cancelled"}

    def test_agent_metrics_dispatch_concurrently(self, exec_mod: Any, tmp_path: Path) -> None:
        """2 个 agent 型指标并发派发（串行会在第一个单元回收期卡死第二个派发）。

        回收闸：state_rows 在两个派发都发生之前恒返回空行——串行路径下
        单元 A 轮询到回收超时仍等不到第二个派发，必失败；并行路径下两派发
        先于首轮询完成，双双命中结论。
        """
        metrics = tmp_path / "m.yaml"
        metrics.write_text(
            "metrics:\n"
            "  - name: semantic_a\n    evaluator_type: agent\n"
            "  - name: semantic_b\n    evaluator_type: agent\n",
            encoding="utf-8",
        )
        dispatches: list[dict[str, Any]] = []
        pid_metric: dict[str, str] = {}
        ws = tmp_path / "ws"
        ws.mkdir()

        async def fake_chat_send(payload: dict[str, Any]) -> dict[str, Any]:
            dispatches.append(payload)
            pid = f"evalPipe{len(dispatches)}"
            pid_metric[pid] = str((payload.get("state") or {}).get("evaluation.metric_id") or "")
            return {"pipeline_id": pid}

        async def fake_state_rows() -> list[dict[str, Any]]:
            # 任务行（R2 守卫前置读，恒在位）+ 评估子管道结论行（双派发闸后才出现）
            rows: list[dict[str, Any]] = [{"pipeline_id": "t1", "task.ws_meta": {"path": str(ws)}}]
            if len(dispatches) >= 2:
                rows.extend(
                    {
                        "pipeline_id": pid,
                        "evaluation.detected_result": {"passed": True, "score": 90, "feedback": "ok"},
                    }
                    for pid in pid_metric
                )
            return rows

        ex = _make_executor(exec_mod, metrics=str(metrics), chat_send=fake_chat_send, state_rows=fake_state_rows)
        r = _run(ex.run_evaluation("t1", ["semantic_a", "semantic_b"], {}))
        assert len(dispatches) == 2
        assert [m.metric_id for m in r.results] == ["semantic_a", "semantic_b"]
        assert r.results[0].passed is True
        assert r.results[1].passed is True
        # metric ↔ pid 配对一致（并行下派发完成序不保证与输入序一致——
        # pid 是不透明句柄，聚合按输入序归并、配对随结果同行才是契约）
        assert len(set(pid_metric)) == 2
        assert pid_metric.get(r.results[0].pipeline_run_id) == "semantic_a"
        assert pid_metric.get(r.results[1].pipeline_run_id) == "semantic_b"


# ── _executor：tool 型本地执行 ───────────────────────────────


class TestToolMetricLocalExtra:
    def test_missing_path_param(self, exec_mod: Any, metrics_path: str) -> None:
        ex = _make_executor(exec_mod, metrics=metrics_path)
        r = _run(ex.run_evaluation("t1", ["file_check"], {"file_check": {}}))
        assert r.results[0].passed is False
        assert "path 参数缺失" in (r.results[0].error or "")

    def test_bash_check_exit_code_verdict(self, exec_mod: Any, tmp_path: Path) -> None:
        """bash_check 带 command：在 workspace cwd 真执行，退出码 0=通过（SWE
        种子实跑实证：执行器此前只有 file_check 实现，bash_check 一律
        "path 参数缺失" 秒败——验证器从未真正运行）。"""
        metrics = tmp_path / "m.yaml"
        metrics.write_text(_metrics_yaml("bash_check"), encoding="utf-8")
        ex = _make_executor(exec_mod, metrics=str(metrics))
        (tmp_path / "requests_models_marker.txt").write_text("x", encoding="utf-8")
        r1 = _run(ex.run_evaluation("t1", ["bash_check"], {
            "bash_check": {"command": "test -f requests_models_marker.txt",
                           "workspace": str(tmp_path)}}))
        r2 = _run(ex.run_evaluation("t1", ["bash_check"], {
            "bash_check": {"command": "exit 3", "workspace": str(tmp_path)}}))
        assert r1.results[0].passed is True
        assert r2.results[0].passed is False
        assert "exit=3" in (r2.results[0].message or "")

    def test_bash_check_missing_command_and_cwd(self, exec_mod: Any, tmp_path: Path) -> None:
        """无 command → 诚实失败；相对路径命令以 workspace 为 cwd。"""
        metrics = tmp_path / "m.yaml"
        metrics.write_text(_metrics_yaml("bash_check"), encoding="utf-8")
        ex = _make_executor(exec_mod, metrics=str(metrics))
        r0 = _run(ex.run_evaluation("t1", ["bash_check"], {"bash_check": {}}))
        assert r0.results[0].passed is False
        assert "command 参数缺失" in (r0.results[0].error or "")
        sub = tmp_path / "sub"; sub.mkdir()
        (sub / "marker.txt").write_text("x", encoding="utf-8")
        r1 = _run(ex.run_evaluation("t1", ["bash_check"], {
            "bash_check": {"command": "test -f marker.txt", "workspace": str(sub)}}))
        assert r1.results[0].passed is True  # cwd=workspace，相对路径命中

    def test_exists_ok_and_missing(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        f = tmp_path / "out.txt"
        f.write_text("hi", encoding="utf-8")
        ex = _make_executor(exec_mod, metrics=metrics_path)
        r1 = _run(ex.run_evaluation("t1", ["file_check"], {"file_check": {"path": str(f)}}))
        r2 = _run(ex.run_evaluation("t1", ["file_check"], {"file_check": {"path": str(tmp_path / "nope")}}))
        assert r1.results[0].passed is True
        assert "存在" in r1.results[0].message
        assert r2.results[0].passed is False
        assert "不存在" in r2.results[0].message

    def test_is_directory_ok_and_not(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        (tmp_path / "sub").mkdir()
        ex = _make_executor(exec_mod, metrics=metrics_path)
        r1 = _run(ex.run_evaluation("t1", ["file_check"], {"file_check": {"path": str(tmp_path / "sub"), "check": "is_directory"}}))
        r2 = _run(ex.run_evaluation("t1", ["file_check"], {"file_check": {"path": str(tmp_path / "out.txt"), "check": "is_directory"}}))
        assert r1.results[0].passed is True
        assert r2.results[0].passed is False

    def test_relative_path_resolved_by_workspace(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        (tmp_path / "sub").mkdir()
        ex = _make_executor(exec_mod, metrics=metrics_path)
        r = _run(
            ex.run_evaluation(
                "t1",
                ["file_check"],
                {"file_check": {"path": "sub", "check": "is_directory", "workspace": str(tmp_path)}},
            )
        )
        assert r.results[0].passed is True

    def test_not_empty_min_size_ok_and_too_small(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        f = tmp_path / "log.txt"
        f.write_text("hello world", encoding="utf-8")
        ex = _make_executor(exec_mod, metrics=metrics_path)
        r1 = _run(ex.run_evaluation("t1", ["file_check"], {"file_check": {"path": str(f), "check": "not_empty", "min_size": 5}}))
        r2 = _run(ex.run_evaluation("t1", ["file_check"], {"file_check": {"path": str(f), "check": "not_empty", "min_size": 999}}))
        assert r1.results[0].passed is True
        assert r2.results[0].passed is False

    def test_contains_hit_and_miss(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        f = tmp_path / "log.txt"
        f.write_text("hello world", encoding="utf-8")
        ex = _make_executor(exec_mod, metrics=metrics_path)
        r1 = _run(ex.run_evaluation("t1", ["file_check"], {"file_check": {"path": str(f), "check": "contains", "pattern": "world"}}))
        r2 = _run(ex.run_evaluation("t1", ["file_check"], {"file_check": {"path": str(f), "check": "contains", "pattern": "absent"}}))
        assert r1.results[0].passed is True
        assert r2.results[0].passed is False
        assert "未包含模式" in r2.results[0].message

    def test_contains_unreadable_fails_cleanly(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        """contains 目标为目录 → 读失败 → 诚实错误（不崩）。"""
        (tmp_path / "adir").mkdir()
        ex = _make_executor(exec_mod, metrics=metrics_path)
        r = _run(ex.run_evaluation("t1", ["file_check"], {"file_check": {"path": str(tmp_path / "adir"), "check": "contains", "pattern": "x"}}))
        assert r.results[0].passed is False
        assert "读取失败" in (r.results[0].error or "")

    def test_unknown_check_type(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        ex = _make_executor(exec_mod, metrics=metrics_path)
        r = _run(ex.run_evaluation("t1", ["file_check"], {"file_check": {"path": str(tmp_path), "check": "magic"}}))
        assert r.results[0].passed is False
        assert "未知检查类型" in (r.results[0].error or "")

    def test_default_check_is_exists(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        f = tmp_path / "a.txt"
        f.write_text("x", encoding="utf-8")
        ex = _make_executor(exec_mod, metrics=metrics_path)
        r = _run(ex.run_evaluation("t1", ["file_check"], {"file_check": {"path": str(f)}}))
        assert r.results[0].passed is True


# ── _executor：agent 型评估子管道 ────────────────────────────


class TestAgentMetricPipelineExtra:
    def _task_rows(self, ws_path: str | None) -> list[dict[str, Any]]:
        row: dict[str, Any] = {"pipeline_id": "taskP1"}
        if ws_path is not None:
            row["task.ws_meta"] = {"path": ws_path}
            row["lineage.origin_session_id"] = "sessRoot1"
        return [row]

    def test_no_ws_meta_fails_r2_guard(self, exec_mod: Any, metrics_path: str) -> None:
        ex = _make_executor(exec_mod, state_rows=(lambda: [{"pipeline_id": "taskP1"}]), metrics=metrics_path)
        r = _run(ex.run_evaluation("taskP1", ["semantic_check"], {}))
        assert r.results[0].passed is False
        assert "无工作区坐标" in (r.results[0].error or "")

    def test_non_dict_ws_meta_fails_r2_guard(self, exec_mod: Any, metrics_path: str) -> None:
        ex = _make_executor(exec_mod, state_rows=(lambda: [{"pipeline_id": "taskP1", "task.ws_meta": "flat"}]), metrics=metrics_path)
        r = _run(ex.run_evaluation("taskP1", ["semantic_check"], {}))
        assert r.results[0].passed is False
        assert "无工作区坐标" in (r.results[0].error or "")

    def test_dispatch_raise_fails_metric(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()

        async def boom(_params: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("chat down")

        ex = _make_executor(exec_mod, chat_send=boom, state_rows=(lambda: self._task_rows(str(ws))), metrics=metrics_path)
        r = _run(ex.run_evaluation("taskP1", ["semantic_check"], {}))
        assert r.results[0].passed is False
        assert "派发失败" in (r.results[0].error or "")

    def test_dispatch_non_dict_response_fails(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()

        async def non_dict(_params: dict[str, Any]) -> Any:
            return ["not", "dict"]

        ex = _make_executor(exec_mod, chat_send=non_dict, state_rows=(lambda: self._task_rows(str(ws))), metrics=metrics_path)
        r = _run(ex.run_evaluation("taskP1", ["semantic_check"], {}))
        assert r.results[0].passed is False
        assert "未返回 pipeline_id" in (r.results[0].error or "")

    def test_dispatch_empty_pipeline_id_fails(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        ex = _make_executor(exec_mod, chat_send=AsyncMock(return_value={}), state_rows=(lambda: self._task_rows(str(ws))), metrics=metrics_path)
        r = _run(ex.run_evaluation("taskP1", ["semantic_check"], {}))
        assert r.results[0].passed is False
        assert "未返回 pipeline_id" in (r.results[0].error or "")

    def test_task_ws_meta_mirror_dispatches(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        """坐标单键 task.ws_meta（workspace_lifecycle init 经 pipeline-state.update
        创建即写）派发评估子管道继承工作区，不得误报"无工作区坐标"使语义评估
        空转失败。"""
        ws = tmp_path / "ws"
        ws.mkdir()
        dispatch_calls: list[dict[str, Any]] = []

        async def chat_send(params: dict[str, Any]) -> dict[str, Any]:
            dispatch_calls.append(params)
            return {"pipeline_id": "evalPipe1"}

        async def state_rows() -> list[dict[str, Any]]:
            return [
                {
                    "pipeline_id": "taskP1",
                    "task.ws_meta": {"mode": "worktree", "path": str(ws)},
                    "lineage.origin_session_id": "sessRoot1",
                },
                {
                    "pipeline_id": "evalPipe1",
                    "evaluation.detected_result": {"passed": True, "score": 90, "feedback": "产出达标"},
                },
            ]

        ex = _make_executor(exec_mod, chat_send=chat_send, state_rows=state_rows, metrics=metrics_path)
        r = _run(ex.run_evaluation("taskP1", ["semantic_check"], {}))
        m = r.results[0]
        assert m.passed is True
        assert m.pipeline_run_id == "evalPipe1"
        # 派发继承被评估任务工作区坐标
        assert len(dispatch_calls) == 1
        st = dispatch_calls[0]["state"]
        assert st["workspace"] == str(ws)
        assert st["ws_meta"]["path"] == str(ws)

    def test_task_ws_meta_json_string_restored(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        """task.ws_meta 以 JSON 字符串形态出口（DB 冷路径投影）→ state_fields
        还原后仍应派发（跨边界序列化形态不阻断评估）。"""
        ws = tmp_path / "ws"
        ws.mkdir()
        dispatch_calls: list[dict[str, Any]] = []

        async def chat_send(params: dict[str, Any]) -> dict[str, Any]:
            dispatch_calls.append(params)
            return {"pipeline_id": "evalPipe1"}

        async def state_rows() -> list[dict[str, Any]]:
            import json as _json

            return [
                {
                    "pipeline_id": "taskP1",
                    "task.ws_meta": _json.dumps({"mode": "worktree", "path": str(ws)}),
                },
                {"pipeline_id": "evalPipe1", "evaluation.detected_result": {"passed": True, "score": 80, "feedback": "ok"}},
            ]

        ex = _make_executor(exec_mod, chat_send=chat_send, state_rows=state_rows, metrics=metrics_path)
        r = _run(ex.run_evaluation("taskP1", ["semantic_check"], {}))
        assert r.results[0].passed is True
        assert dispatch_calls[0]["state"]["workspace"] == str(ws)

    def test_lineage_parent_ws_meta_alone_fails_honest(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        """父链坐标键单独在场（历史行）不再是坐标来源——继承型任务的自身坐标
        单键 task.ws_meta 在创建段补全（_mirror_inherited_ws_meta）；两键皆缺
        = 诚实失败，不拿父链出生坐标顶替（单键单通道）。"""
        ws = tmp_path / "ws"
        ws.mkdir()

        async def chat_send(params: dict[str, Any]) -> dict[str, Any]:
            return {"pipeline_id": "evalPipe1"}

        async def state_rows() -> list[dict[str, Any]]:
            return [
                {
                    "pipeline_id": "taskP1",
                    "lineage.parent_ws_meta": {"mode": "plain", "path": str(ws)},
                },
            ]

        ex = _make_executor(exec_mod, chat_send=chat_send, state_rows=state_rows, metrics=metrics_path)
        r = _run(ex.run_evaluation("taskP1", ["semantic_check"], {}))
        assert r.results[0].passed is False
        assert "无工作区坐标" in (r.results[0].error or "")

    def test_dispatch_inherits_session_thread(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        """评估子管道与 task_submit 子任务同款：挂被评估任务的归属会话
        （thread_id 真会话映射，前端管道树可见可定位）+ execution_context
        共享执行环境（工作区 + 隔离声明）。"""
        ws = tmp_path / "ws"
        ws.mkdir()
        dispatch_calls: list[dict[str, Any]] = []

        async def chat_send(params: dict[str, Any]) -> dict[str, Any]:
            dispatch_calls.append(params)
            return {"pipeline_id": "evalPipe1"}

        async def state_rows() -> list[dict[str, Any]]:
            return [
                {
                    "pipeline_id": "taskP1",
                    "thread_id": "sessRoot1",
                    "task.ws_meta": {"mode": "worktree", "path": str(ws)},
                    "lineage.origin_session_id": "sessRoot1",
                },
                {"pipeline_id": "evalPipe1", "evaluation.detected_result": {"passed": True, "score": 85, "feedback": "ok"}},
            ]

        ex = _make_executor(exec_mod, chat_send=chat_send, state_rows=state_rows, metrics=metrics_path)
        r = _run(ex.run_evaluation("taskP1", ["semantic_check"], {}))
        assert r.results[0].passed is True
        assert len(dispatch_calls) == 1
        d = dispatch_calls[0]
        # 会话归属：真会话（非自环）——task_submit 出生契约同款
        assert d["thread_id"] == "sessRoot1"
        # 执行环境共享：工作区 + 隔离声明一次给全（environment_lifecycle 解析
        # environment_basis、isolation_guard 容器决策的消费键）
        ec = d.get("execution_context") or {}
        assert ec["workspace"] == {"source_path": str(ws), "mode": "worktree", "explicit": True}
        assert ec["isolation"] == {"level": "isolated"}

    def test_dispatch_without_thread_keeps_selfloop(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        """被评估任务无会话归属（行缺 thread_id，自环根任务）→ 不传 thread_id
        （保持自环，与 task_birth 缺省语义一致），execution_context 仍共享。"""
        ws = tmp_path / "ws"
        ws.mkdir()
        dispatch_calls: list[dict[str, Any]] = []

        async def chat_send(params: dict[str, Any]) -> dict[str, Any]:
            dispatch_calls.append(params)
            return {"pipeline_id": "evalPipe1"}

        async def state_rows() -> list[dict[str, Any]]:
            return [
                {"pipeline_id": "taskP1", "task.ws_meta": {"mode": "plain", "path": str(ws)}},
                {"pipeline_id": "evalPipe1", "evaluation.detected_result": {"passed": True, "score": 60, "feedback": "ok"}},
            ]

        ex = _make_executor(exec_mod, chat_send=chat_send, state_rows=state_rows, metrics=metrics_path)
        r = _run(ex.run_evaluation("taskP1", ["semantic_check"], {}))
        assert r.results[0].passed is True
        assert "thread_id" not in dispatch_calls[0]
        ec = dispatch_calls[0].get("execution_context") or {}
        assert ec["workspace"]["source_path"] == str(ws)

    def test_recover_detected_result_first_poll(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()

        async def state_rows() -> list[dict[str, Any]]:
            return [
                *self._task_rows(str(ws)),
                {
                    "pipeline_id": "evalPipe1",
                    "evaluation.detected_result": {"passed": True, "score": 75, "feedback": "产出完整"},
                },
            ]

        ex = _make_executor(exec_mod, chat_send=AsyncMock(return_value={"pipeline_id": "evalPipe1"}), state_rows=state_rows, metrics=metrics_path)
        r = _run(ex.run_evaluation("taskP1", ["semantic_check"], {}))
        m = r.results[0]
        assert m.passed is True
        assert m.score == 75.0
        assert m.message == "产出完整"
        assert m.pipeline_run_id == "evalPipe1"
        assert m.evaluator_output == {"passed": True, "score": 75, "feedback": "产出完整"}

    def test_recover_non_numeric_score_defaults_minus_one(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()

        async def state_rows() -> list[dict[str, Any]]:
            return [
                *self._task_rows(str(ws)),
                {"pipeline_id": "evalPipe1", "evaluation.detected_result": {"passed": False, "score": "high", "feedback": ""}},
            ]

        ex = _make_executor(exec_mod, chat_send=AsyncMock(return_value={"pipeline_id": "evalPipe1"}), state_rows=state_rows, metrics=metrics_path)
        r = _run(ex.run_evaluation("taskP1", ["semantic_check"], {}))
        assert r.results[0].passed is False
        assert r.results[0].score == -1.0

    def test_recover_stopped_terminal(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        """评估子管道 stopped（暂停放那里；词汇收敛 ADR 2026-10-30：旧
        cancelled 退役并入）→ 无结论产出 → 指标诚实失败，错误带真终态词。"""
        ws = tmp_path / "ws"
        ws.mkdir()

        async def state_rows() -> list[dict[str, Any]]:
            return [*self._task_rows(str(ws)), {"pipeline_id": "evalPipe1", "task.status": "stopped"}]

        ex = _make_executor(exec_mod, chat_send=AsyncMock(return_value={"pipeline_id": "evalPipe1"}), state_rows=state_rows, metrics=metrics_path)
        r = _run(ex.run_evaluation("taskP1", ["semantic_check"], {}))
        assert r.results[0].passed is False
        assert "stopped" in (r.results[0].error or "")

    def test_recover_timeout_honest_failure(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        # 无结论也无终态 → 轮询到内部回收上限 → 诚实失败
        ex = _make_executor(exec_mod, chat_send=AsyncMock(return_value={"pipeline_id": "evalPipe1"}), state_rows=(lambda: self._task_rows(str(ws))), metrics=metrics_path)
        r = _run(ex.run_evaluation("taskP1", ["semantic_check"], {}))
        assert r.results[0].passed is False
        assert "回收超时" in (r.results[0].error or "")
        assert r.results[0].pipeline_run_id == "evalPipe1"

    def test_state_rows_raise_and_non_list(self, exec_mod: Any, metrics_path: str, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()

        async def boom() -> Any:
            raise RuntimeError("state down")

        ex = _make_executor(exec_mod, chat_send=AsyncMock(return_value={"pipeline_id": "evalPipe1"}), state_rows=boom, metrics=metrics_path)
        r = _run(ex.run_evaluation("taskP1", ["semantic_check"], {}))
        assert r.results[0].passed is False
        assert "无工作区坐标" in (r.results[0].error or "")

        ex2 = _make_executor(exec_mod, chat_send=AsyncMock(return_value={"pipeline_id": "evalPipe1"}), state_rows=(lambda: "not-a-list"), metrics=metrics_path)
        r2 = _run(ex2.run_evaluation("taskP1", ["semantic_check"], {}))
        assert r2.results[0].passed is False
        assert "无工作区坐标" in (r2.results[0].error or "")
