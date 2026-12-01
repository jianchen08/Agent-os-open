# @feature: FP-0.2.〇 管道引擎 | @ci: python-coverage
"""state 聚合行 TTL 缓存行为测试（f2b45128296d R1）。

背景：文件打开/树浏览的坐标解析（resolve_workspace_from_state）与死路径
重定位（resolve_merged_worktree_target）每次调用 reader() 全量聚合读，
装机库 1.7GB 实测单次 6~13s——用户点击后长时间无反馈的直接放大器。
R1 引入 TTL 窗口复用，本文件验证缓存行为契约：

- 窗内复用：同 TTL 窗内第二次解析不再触发 reader（不变量：reader 恰好 1 次）
- 过期重读：TTL 窗口外必须重新读取（不得永久缓存）
- 换 reader 失效：set_state_reader 换注入即清缓存（TTL 窗内行是旧 reader
  的派生物，测试/热换注入后不得复用旧行）
- 未注入/非 list 不缓存：reader None 或返回非 list 时恒 None，不落缓存

时序确定性：用极值 TTL（1e9 恒缓存 / -1 恒过期）代替 fake clock——
被测不变量是「reader 调用次数与缓存命中关系」，真实墙钟的 5s 窗口在
测试进程内不受控，极值 TTL 让同一不变量可确定性断言。
"""

from __future__ import annotations

import asyncio
import importlib.util
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))


def _load_flat(name: str) -> Any:
    """以裸名加载本目录模块（与运行时平铺 import 同构，防跨插件同名串扰）。"""
    target = (_PLUGIN_DIR / f"{name}.py").resolve()
    cached = sys.modules.get(name)
    if cached is not None and Path(getattr(cached, "__file__", "")).resolve() == target:
        return cached
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, _PLUGIN_DIR / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_WS = _load_flat("workspace_service")


def _run(coro: Any) -> Any:
    """同步驱动协程（插件测试无 pytest-asyncio 依赖，与既有车道同模式）。"""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _CountingReader:
    """计数 reader：返回固定行集合，记录调用次数。"""

    def __init__(self, rows: list[dict[str, Any]] | Any) -> None:
        self.rows = rows
        self.calls = 0

    def __call__(self) -> Any:
        self.calls += 1
        return self.rows


@pytest.fixture(autouse=True)
def _reset_cache_and_reader() -> Any:
    """每用例重置缓存、TTL 与 reader 注入（防用例间串扰——S2 语义的测试面自证）。"""
    orig_ttl = _WS._STATE_ROWS_TTL_SECS
    orig_resolve_ttl = _WS._RESOLVE_TTL_SECS
    _WS.clear_resolve_cache()
    _WS.set_state_reader(None)
    _WS.set_state_point_reader(None)
    yield
    _WS._STATE_ROWS_TTL_SECS = orig_ttl
    _WS._RESOLVE_TTL_SECS = orig_resolve_ttl
    _WS.clear_resolve_cache()
    _WS.set_state_reader(None)
    _WS.set_state_point_reader(None)


def _task_row(pipeline_id: str, path: str) -> dict[str, Any]:
    return {
        "pipeline_id": pipeline_id,
        "task.id": pipeline_id,
        "task.submitted_by": "user-a",
        "task.ws_meta": {"mode": "plain", "path": path},
    }


def test_cache_hit_within_window_second_parse_does_not_re_read() -> None:
    """TTL 窗内第二次解析复用缓存：reader 恰好调用 1 次（读放大消除的核心不变量）。"""
    _WS._STATE_ROWS_TTL_SECS = 1e9  # 恒缓存极值：窗内语义可确定性断言
    reader = _CountingReader([_task_row("t1", "D:/proj")])
    _WS.set_state_reader(reader)

    r1 = _run(_WS.get_workspace_service().resolve_workspace_from_state("t1"))
    r2 = _run(_WS.get_workspace_service().resolve_workspace_from_state("t1"))

    assert r1[0] == "D:/proj"
    assert r2[0] == "D:/proj"
    # 性质断言：窗内 N 次解析，reader 恰好 1 次（两次读取同源，无二次扫描）
    assert reader.calls == 1, f"expected 1 reader call, got {reader.calls}"
    assert r1 == r2, "缓存命中必须返回同值"


def test_expired_window_re_reads() -> None:
    """TTL 过期必须重读：缓存不得变永久缓存（坐标新鲜度兜底）。"""
    _WS._STATE_ROWS_TTL_SECS = -1.0  # 恒过期极值
    reader = _CountingReader([_task_row("t1", "D:/proj")])
    _WS.set_state_reader(reader)

    _run(_WS.get_workspace_service().resolve_workspace_from_state("t1"))
    _run(_WS.get_workspace_service().resolve_workspace_from_state("t1"))
    _run(_WS.get_workspace_service().resolve_workspace_from_state("t1"))

    assert reader.calls == 3, f"expected re-read each call, got {reader.calls}"


def test_reader_swap_invalidates_cached_rows() -> None:
    """换 reader 即失效缓存：窗内旧行是旧 reader 的派生物，不得复用。"""
    _WS._STATE_ROWS_TTL_SECS = 1e9  # 恒缓存：若不失效，换 reader 后仍会命中旧行
    old_reader = _CountingReader([_task_row("t1", "D:/old-path")])
    _WS.set_state_reader(old_reader)
    first = _run(_WS.get_workspace_service().resolve_workspace_from_state("t1"))
    assert first[0] == "D:/old-path"
    assert old_reader.calls == 1

    new_reader = _CountingReader([_task_row("t1", "D:/new-path")])
    _WS.set_state_reader(new_reader)  # 换注入必须清缓存
    second = _run(_WS.get_workspace_service().resolve_workspace_from_state("t1"))

    assert second[0] == "D:/new-path", "换 reader 后不得复用旧 reader 的缓存行"
    assert new_reader.calls == 1
    assert old_reader.calls == 1


def test_none_reader_and_non_list_result_not_cached() -> None:
    """未注入 / reader 返回非 list：恒 None 且不落缓存（后续注入正常生效）。"""
    _WS._STATE_ROWS_TTL_SECS = 1e9
    _WS.set_state_reader(None)
    assert _run(_WS.get_workspace_service().resolve_workspace_from_state("t1")) == ("", "", False)

    bad_reader = _CountingReader({"not": "a list"})
    _WS.set_state_reader(bad_reader)
    assert _run(_WS.get_workspace_service().resolve_workspace_from_state("t1")) == ("", "", False)
    assert bad_reader.calls == 1

    good_reader = _CountingReader([_task_row("t1", "D:/proj")])
    _WS.set_state_reader(good_reader)
    assert _run(_WS.get_workspace_service().resolve_workspace_from_state("t1"))[0] == "D:/proj"
    assert good_reader.calls == 1, "此前 None/非 list 不得污染缓存"


def test_worktree_relocation_does_not_touch_full_rows_cache(tmp_path: Path) -> None:
    """重定位已删全量兜底（2026-12-01 用户裁定）：只走点查，全量聚合读面零触达。

    使用 tmp_path 构造本平台合法绝对路径，跨 Windows/POSIX 均满足 is_absolute()。
    """
    proj = str(tmp_path / "proj")
    wt = str(tmp_path / "proj__wt_t2")
    target = str(Path(wt) / "docs" / "x.md")
    reader = _CountingReader(
        [
            _task_row("t1", proj),
            {
                "pipeline_id": "t2",
                "task.id": "t2",
                "task.submitted_by": "user-a",
                "task.ws_meta": {
                    "mode": "worktree",
                    "path": wt,
                    "project_root": proj,
                },
            },
        ]
    )
    _WS.set_state_reader(reader)  # 全量读面在场（守卫：被触达即 calls > 0）

    async def _point(pid: str, keys: list[str]) -> list[dict[str, Any]]:
        return [
            {
                "pipeline_id": "t2",
                "task.ws_meta": {
                    "mode": "worktree",
                    "path": wt,
                    "project_root": proj,
                },
            }
        ]

    _WS.set_state_point_reader(_point)
    svc = _WS.get_workspace_service()

    relocated = _run(svc.resolve_merged_worktree_target(target, hint_pipeline_id="t2"))
    # 性质断言：重定位产物 = project_root + 相对后缀（路径分隔符随平台，比对尾部）
    assert relocated is not None
    assert relocated.replace("\\", "/").endswith("proj/docs/x.md")
    assert reader.calls == 0, f"重定位不得触全量聚合读面（兜底已删），got {reader.calls} 次"


class _FakeTime:
    """受控单调时钟：手动推进（时序不变量确定性断言，禁真实墙钟绝对值）。"""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


class _SlowCountingReader(_CountingReader):
    """慢 reader：每次调用按固定时长推进 fake clock（模拟装机 3~6s 全量聚合）。"""

    def __init__(self, rows: list[dict[str, Any]] | Any, clock: _FakeTime, duration: float) -> None:
        super().__init__(rows)
        self.clock = clock
        self.duration = duration

    def __call__(self) -> Any:
        result = super().__call__()
        self.clock.now += self.duration
        return result


def test_cache_timestamp_taken_after_slow_aggregation() -> None:
    """缓存时间戳取聚合完成时点：聚合时长 > TTL 时缓存不得自我失效。

    装机实测（2026-12-01 任务 mc3b）：内核全量聚合 3.1~3.3s、单请求总耗时
    4.2~6.8s > 旧 TTL 5s——时间戳取函数入口 now 时缓存写入即已过期，连发
    5 次 4 次全量重聚合（burst4 距缓存写入仅 0.9s 仍 miss）。不变量：
    reader 慢聚合完成后，TTL 窗内后续解析必须命中缓存（reader 恰好 1 次）。
    """
    fake = _FakeTime()
    orig_time = _WS.time
    _WS.time = fake  # 打桩于模块命名空间，不改全局 time.monotonic（坑集口径）
    try:
        _WS._STATE_ROWS_TTL_SECS = 5.0
        reader = _SlowCountingReader([_task_row("t1", "D:/proj")], fake, 10.0)
        _WS.set_state_reader(reader)

        r1 = _run(_WS.get_workspace_service().resolve_workspace_from_state("t1"))
        assert r1[0] == "D:/proj"
        assert fake.now == 10.0, "慢聚合应推进时钟（聚合完成时点 = 10）"

        r2 = _run(_WS.get_workspace_service().resolve_workspace_from_state("t1"))
        assert r2[0] == "D:/proj"
        # 修复前：缓存 ts=0（入口），10-0=10 > 5 → miss 重聚合；修复后：ts=10（完成时点）→ 命中
        assert reader.calls == 1, f"慢聚合完成后窗内必须命中缓存，got {reader.calls} calls"
        assert fake.now == 10.0, "命中缓存不得再触发 reader（时钟不再推进）"
    finally:
        _WS.time = orig_time
        _WS._state_rows_cache = None


def test_ttl_300s_covers_user_operation_gap() -> None:
    """TTL 300s：用户操作间隔远超 5s，短 TTL 在慢聚合面形同虚设（装机实测裁定）。

    行为性质断言：聚合完成（fake=10）后 200s（fake=210，距缓存 200s < 300s）
    仍命中——若 TTL 仍是 5s 该场景必 miss。字面常量断言配性质断言。
    """
    assert _WS._STATE_ROWS_TTL_SECS == 300.0

    fake = _FakeTime()
    orig_time = _WS.time
    _WS.time = fake
    try:
        reader = _SlowCountingReader([_task_row("t1", "D:/proj")], fake, 10.0)
        _WS.set_state_reader(reader)

        _run(_WS.get_workspace_service().resolve_workspace_from_state("t1"))
        fake.now += 200.0  # 用户 200s 后再点（间隔远超旧 5s TTL）
        _run(_WS.get_workspace_service().resolve_workspace_from_state("t1"))
        assert reader.calls == 1, f"300s 窗内 200s 间隔必须命中，got {reader.calls} calls"
    finally:
        _WS.time = orig_time
        _WS._state_rows_cache = None


class _PointReader:
    """点查 reader（内核 pipeline-state.get 形态）：按 pipeline_id 取单行。"""

    def __init__(self, rows_by_pid: dict[str, list[dict[str, Any]]]) -> None:
        self.rows_by_pid = rows_by_pid
        self.calls = 0
        self.last_pid = ""
        self.last_keys: list[str] = []

    async def __call__(self, pipeline_id: str, keys: list[str]) -> list[dict[str, Any]]:
        self.calls += 1
        self.last_pid = pipeline_id
        self.last_keys = list(keys)
        return self.rows_by_pid.get(pipeline_id, [])


def test_point_reader_primary_path_skips_full_scan() -> None:
    """点查 reader 在场时坐标解析走点查：全量 reader 不得被触发（O(1) 主路径）。

    装机实测（2026-12-01）：全量聚合 3.1~3.3s/次、单管道点查 ~30ms——
    展开文件树每层一次的全量扫描是加载慢的直接放大器。不变量：点查
    reader 在场时全量 reader 零调用；keys 必须携带工作区坐标键集合。
    """
    _WS._STATE_ROWS_TTL_SECS = 1e9
    full = _CountingReader([_task_row("t1", "D:/full-scan")])
    _WS.set_state_reader(full)
    point = _PointReader({"t1": [_task_row("t1", "D:/point-proj")]})
    _WS.set_state_point_reader(point)

    r = _run(_WS.get_workspace_service().resolve_workspace_from_state("t1"))

    assert r[0] == "D:/point-proj"
    assert point.calls == 1
    assert point.last_pid == "t1"
    assert "task.ws_meta" in point.last_keys, "点查 keys 必须携带坐标解析所需键集合"
    assert full.calls == 0, "点查在场时不得回退全量扫描"


def test_point_reader_miss_and_errors_follow_no_coords_contract() -> None:
    """点查查无 / 异常：与全量通道同契约（("", "", False)，不崩不兜底）。"""
    _WS._STATE_ROWS_TTL_SECS = 1e9
    point = _PointReader({})  # 空：查无此 pid
    _WS.set_state_point_reader(point)
    assert _run(_WS.get_workspace_service().resolve_workspace_from_state("t1")) == ("", "", False)
    assert point.calls == 1

    class _BoomReader:
        async def __call__(self, pipeline_id: str, keys: list[str]) -> list[dict[str, Any]]:
            raise RuntimeError("kernel unavailable")

    _WS.set_state_point_reader(_BoomReader())
    assert _run(_WS.get_workspace_service().resolve_workspace_from_state("t1")) == ("", "", False)


def test_point_reader_absent_falls_back_to_full_scan_cache() -> None:
    """点查 reader 未注入（缺省/旧内核）：回退全量缓存行，既有行为不变。"""
    _WS._STATE_ROWS_TTL_SECS = 1e9
    _WS.set_state_point_reader(None)
    full = _CountingReader([_task_row("t1", "D:/proj")])
    _WS.set_state_reader(full)

    r = _run(_WS.get_workspace_service().resolve_workspace_from_state("t1"))

    assert r[0] == "D:/proj"
    assert full.calls == 1


# ── d8c9c65ca636：坐标解析结果缓存（按需失效）──
# 契约：命中（TTL 窗内 + 坐标仍指活目录）零点查；死路径按需失效重解析；
# 重解析仍死不回填（防负缓存）；TTL 过期重查；换点查 reader 清缓存。
# 路径一律 tmp_path 真实目录——命中校验含 is_dir 活性检查，虚构路径不入缓存。


def test_resolve_cache_hit_skips_point_query(tmp_path: Path) -> None:
    """缓存命中后重复解析零点查：state 点查只在首次发生（稳态 ~0ms 的机制）。"""
    _WS._RESOLVE_TTL_SECS = 1e9
    live = tmp_path / "proj"
    live.mkdir()
    point = _PointReader({"t1": [_task_row("t1", str(live))]})
    _WS.set_state_point_reader(point)
    svc = _WS.get_workspace_service()

    r1 = _run(svc.resolve_workspace_from_state("t1"))
    r2 = _run(svc.resolve_workspace_from_state("t1"))
    r3 = _run(svc.resolve_workspace_from_state("t1"))

    assert r1[0] == str(live)
    assert r2 == r1
    assert r3 == r1
    assert point.calls == 1, f"缓存命中不得再点查，got {point.calls} calls"


def test_resolve_cache_per_pid_isolation(tmp_path: Path) -> None:
    """多 pid 各自缓存：任一 pid 命中不影响其他 pid 各自首次点查。"""
    _WS._RESOLVE_TTL_SECS = 1e9
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    point = _PointReader({"ta": [_task_row("ta", str(dir_a))], "tb": [_task_row("tb", str(dir_b))]})
    _WS.set_state_point_reader(point)
    svc = _WS.get_workspace_service()

    assert _run(svc.resolve_workspace_from_state("ta"))[0] == str(dir_a)
    assert _run(svc.resolve_workspace_from_state("tb"))[0] == str(dir_b)
    assert _run(svc.resolve_workspace_from_state("ta"))[0] == str(dir_a)
    assert _run(svc.resolve_workspace_from_state("tb"))[0] == str(dir_b)
    assert point.calls == 2, f"两 pid 各点查一次，got {point.calls} calls"


def test_dead_path_invalidates_and_relocates_then_reports_dead(tmp_path: Path) -> None:
    """按需失效：缓存命中后目录被删，下次解析失效重查；worktree 合并闭环。

    首次解析：meta 指已删副本 → 重定位到 project_root（活）→ 缓存；副本/
    project_root 双死后重解析按兜底链如实返回死坐标（不虚构活目录）。
    """
    _WS._RESOLVE_TTL_SECS = 1e9
    proj = tmp_path / "proj"
    proj.mkdir()
    dead_wt = str(tmp_path / "proj" / "__wt_x")  # 从未存在：meta 指副本但副本已删
    point = _PointReader(
        {
            "t1": [
                {
                    "pipeline_id": "t1",
                    "task.id": "t1",
                    "task.submitted_by": "user-a",
                    "task.ws_meta": {
                        "mode": "worktree",
                        "path": dead_wt,
                        "project_root": str(proj),
                    },
                }
            ]
        }
    )
    _WS.set_state_point_reader(point)
    svc = _WS.get_workspace_service()

    r1 = _run(svc.resolve_workspace_from_state("t1"))
    assert r1[0] == str(proj), "副本已删应重定位到 project_root 并缓存"
    assert point.calls == 1

    shutil.rmtree(proj)  # 缓存中的活目录死亡 → 按需失效

    r2 = _run(svc.resolve_workspace_from_state("t1"))
    assert point.calls == 2, "死路径必须按需失效并重新点查"
    assert r2[0] == dead_wt, "重解析：副本与 project_root 双死，兜底链如实返回 meta 原路径"


def test_unresolvable_dead_coords_not_cached(tmp_path: Path) -> None:
    """重解析仍死不回填：反复解析退化为逐次点查（防负缓存污染）。"""
    _WS._RESOLVE_TTL_SECS = 1e9
    dead = str(tmp_path / "never-existed")
    point = _PointReader({"t1": [_task_row("t1", dead)]})
    _WS.set_state_point_reader(point)
    svc = _WS.get_workspace_service()

    for _ in range(3):
        _run(svc.resolve_workspace_from_state("t1"))

    assert point.calls == 3, f"死坐标不得入缓存（每次重查），got {point.calls}"


def test_resolve_cache_ttl_expiry_picks_up_changed_coords(tmp_path: Path) -> None:
    """TTL 过期重查：坐标被改且新目录也存在时最迟 TTL 窗口后生效（兜底语义）。"""
    fake = _FakeTime()
    orig_time = _WS.time
    _WS.time = fake
    try:
        _WS._RESOLVE_TTL_SECS = 300.0
        live1 = tmp_path / "proj1"
        live1.mkdir()
        point = _PointReader({"t1": [_task_row("t1", str(live1))]})
        _WS.set_state_point_reader(point)
        svc = _WS.get_workspace_service()

        r1 = _run(svc.resolve_workspace_from_state("t1"))
        assert r1[0] == str(live1)
        assert point.calls == 1

        live2 = tmp_path / "proj2"
        live2.mkdir()
        point.rows_by_pid = {"t1": [_task_row("t1", str(live2))]}  # 坐标被改（restore 类场景）
        fake.now += 301.0  # 超 TTL 窗

        r2 = _run(svc.resolve_workspace_from_state("t1"))
        assert r2[0] == str(live2), "TTL 过期后必须重查并拿到新坐标"
        assert point.calls == 2
    finally:
        _WS.time = orig_time


def test_point_reader_swap_clears_resolve_cache(tmp_path: Path) -> None:
    """换点查 reader 注入即清解析缓存：缓存是旧 reader 的派生物，不得复用。"""
    _WS._RESOLVE_TTL_SECS = 1e9
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    old = _PointReader({"t1": [_task_row("t1", str(dir_a))]})
    _WS.set_state_point_reader(old)
    svc = _WS.get_workspace_service()
    assert _run(svc.resolve_workspace_from_state("t1"))[0] == str(dir_a)
    assert old.calls == 1

    new = _PointReader({"t1": [_task_row("t1", str(dir_b))]})
    _WS.set_state_point_reader(new)  # 换注入必须清解析缓存
    r = _run(svc.resolve_workspace_from_state("t1"))

    assert r[0] == str(dir_b), "换 reader 后不得复用旧解析缓存"
    assert new.calls == 1
    assert old.calls == 1
