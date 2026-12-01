# @feature: FP-0.2.〇 管道引擎 | @vision: V2 全能闭环 | @ci: python-coverage
"""file-content 死路径重定位点查单源契约测试（2026-12-01 删全量兜底）。

背景（仓内实测记载 workspace_service.py）：从任务面板打开项目根文件，锚定路径
恒为 ``<项目名>__wt_<id8>`` 形态（isolation/_workspace_git_ops.py ``_safe_ws_name``
拼接），第一跳死路径必触发 ``resolve_merged_worktree_target``；该函数此前点查
miss/抛错/未注入时落全量聚合扫描（装机 1.7GB 库实测 3.1~5.4s/次）——兜底等于
给慢路径留活口，且"猜出来的结果"不可靠。

用户裁定（2026-12-01）：全量兜底没有意义，删掉。本文件锁定删后契约：

- 点查通道（hint_pipeline_id 单行点查，装机实测 ~30ms）是重定位唯一通道；
- 点查命中行含可映射 worktree 元数据 → project_root + 相对后缀；
- 点查 miss（行不存在 / 行无可映射 worktree 元数据）→ 显式失败
  （``WorktreeRelocateHintMissingError``），拒绝猜测映射；
- 无 hint / 点查读面未注入 → 同类显式失败；
- 点查抛错 → 原样传播（调用方翻译为业务失败信封，不静默降级）；
- 全量聚合读面（set_state_reader）不得再被重定位触达。

防拟合：每条行为 ≥2 组有区分度输入（task.ws_meta / ws_meta 两种元数据键形态；
miss 三形态——空列表 / plain 行 / 非字典行）；命中产物 = project_root + 相对
后缀的性质断言（多级子路径）。
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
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
WorkspaceService = _WS.WorkspaceService
WorktreeRelocateHintMissingError = _WS.WorktreeRelocateHintMissingError


def _load_server() -> Any:
    mod_name = "workspace_relocate_hint_probe"
    if mod_name in sys.modules:
        del sys.modules[mod_name]
    sdk_dir = Path(__file__).resolve().parents[2] / "sdk" / "src"
    if str(sdk_dir) not in sys.path:
        sys.path.insert(0, str(sdk_dir))
    spec = importlib.util.spec_from_file_location(mod_name, _PLUGIN_DIR / "server.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


_AUTH_HEADERS = {"Authorization": "Bearer test-token"}


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _rebind_flat_modules() -> None:
    """夹具期重绑裸名实例（车道共跑自防御，与 test_workspace_server_gaps 同款）。

    本文件在收集期经 _load_flat 绑定 _WS / WorkspaceService /
    WorktreeRelocateHintMissingError；车道共跑时其他文件（如
    tests/plugins/system/test_migration_batch3.py 的 _purge_modules）可能已把
    workspace_service 逐出 sys.modules，随后 _load_server 探针按 sys.path
    重载出第二个实例——测试往收集期旧实例设点查读面、被测代码读新实例
    （恒 None），单跑绿、共跑红的实例分叉串扰。重绑让所有捕获名共享同一
    实例（类对象随重载换新，pytest.raises 按身份匹配，必须同步刷新）。
    """
    global _WS, WorkspaceService, WorktreeRelocateHintMissingError  # noqa: PLW0603
    _WS = _load_flat("workspace_service")
    WorkspaceService = _WS.WorkspaceService
    WorktreeRelocateHintMissingError = _WS.WorktreeRelocateHintMissingError


@pytest.fixture(autouse=True)
def _reset_readers() -> Any:
    """每测前后重绑模块实例并清空读面与解析缓存（防跨测试串扰）。"""
    _rebind_flat_modules()
    _WS.set_state_reader(None)
    _WS.set_state_point_reader(None)
    _WS.clear_resolve_cache()
    yield
    _WS.set_state_reader(None)
    _WS.set_state_point_reader(None)
    _WS.clear_resolve_cache()


def _wt_row(pipeline_id: str, wt: Path, project: Path, key: str = "task.ws_meta") -> dict[str, Any]:
    """构造一条带 worktree 元数据的 state 行（key 切换两种元数据键形态）。"""
    return {
        "pipeline_id": pipeline_id,
        key: {"mode": "worktree", "path": str(wt), "project_root": str(project)},
    }


def _never_full_reader() -> list[dict[str, Any]]:
    """全量聚合读面守卫桩：被触达即炸（兜底已删，重定位不得再碰它）。"""
    raise AssertionError("全量聚合读面不得再被重定位触达（兜底已删）")


class TestHintChannel:
    """resolve_merged_worktree_target 点查单源契约（全量兜底已删）。"""

    def test_hint_hit_task_ws_meta_returns_relocation(self, tmp_path: Path) -> None:
        """点查命中（task.ws_meta 键）→ project_root + 相对后缀；全量读面不被触达。"""
        project = tmp_path / "proj"
        wt = tmp_path / "proj__wt_hint1"

        async def _point(pid: str, keys: list[str]) -> list[dict[str, Any]]:
            assert pid == "t1"
            assert set(keys) >= {"task.ws_meta", "ws_meta", "workspace"}
            return [_wt_row("t1", wt, project, key="task.ws_meta")]

        _WS.set_state_point_reader(_point)
        _WS.set_state_reader(_never_full_reader)
        svc = WorkspaceService()
        got = _run(
            svc.resolve_merged_worktree_target(str(wt / "sub" / "out.txt"), hint_pipeline_id="t1")
        )
        assert got == str(project / "sub" / "out.txt")

    def test_hint_hit_ws_meta_single_key(self, tmp_path: Path) -> None:
        """点查命中（ws_meta 单键形态，出生即写全的第二种形态）→ 同样直返。"""
        project = tmp_path / "proj2"
        wt = tmp_path / "proj2__wt_hint2"

        async def _point(pid: str, keys: list[str]) -> list[dict[str, Any]]:
            return [_wt_row("t2", wt, project, key="ws_meta")]

        _WS.set_state_point_reader(_point)
        _WS.set_state_reader(_never_full_reader)
        svc = WorkspaceService()
        got = _run(svc.resolve_merged_worktree_target(str(wt / "a.txt"), hint_pipeline_id="t2"))
        assert got == str(project / "a.txt")

    def test_hint_miss_empty_rows_raises(self, tmp_path: Path) -> None:
        """点查返回空行（行已不存在）→ 显式失败，message 携带 hint id。"""
        wt = tmp_path / "proj__wt_miss1"

        async def _point(pid: str, keys: list[str]) -> list[dict[str, Any]]:
            return []

        _WS.set_state_point_reader(_point)
        svc = WorkspaceService()
        with pytest.raises(WorktreeRelocateHintMissingError, match="t9"):
            _run(svc.resolve_merged_worktree_target(str(wt / "f.txt"), hint_pipeline_id="t9"))

    def test_hint_miss_plain_row_raises(self, tmp_path: Path) -> None:
        """点查返回 plain 行（无 worktree 元数据，无法判断归属）→ 显式失败。

        第二组 miss 形态：行存在但不可判断——拒绝猜测映射（不许落全量扫描猜
        其他任务的 worktree）。
        """
        project = tmp_path / "proj"
        wt = tmp_path / "proj__wt_miss2"

        async def _point(pid: str, keys: list[str]) -> list[dict[str, Any]]:
            return [{"pipeline_id": "t3", "workspace": str(project), "task.submitted_by": "u"}]

        _WS.set_state_point_reader(_point)
        svc = WorkspaceService()
        with pytest.raises(WorktreeRelocateHintMissingError, match="t3"):
            _run(svc.resolve_merged_worktree_target(str(wt / "f.txt"), hint_pipeline_id="t3"))

    def test_hint_miss_incomplete_worktree_meta_raises(self, tmp_path: Path) -> None:
        """点查返回缺坐标的 worktree 行（缺 project_root，悬空元数据）→ 显式失败。"""
        wt = tmp_path / "proj__wt_bare"

        async def _point(pid: str, keys: list[str]) -> list[dict[str, Any]]:
            return [
                {
                    "pipeline_id": "t-bare",
                    "task.ws_meta": {"mode": "worktree", "path": str(wt)},
                }
            ]

        _WS.set_state_point_reader(_point)
        svc = WorkspaceService()
        with pytest.raises(WorktreeRelocateHintMissingError, match="t-bare"):
            _run(svc.resolve_merged_worktree_target(str(wt / "f.txt"), hint_pipeline_id="t-bare"))

    def test_hint_miss_non_dict_rows_raises(self, tmp_path: Path) -> None:
        """点查返回非字典行（形状异常）→ 无判断依据 → 显式失败。"""
        wt = tmp_path / "proj__wt_junk"

        async def _point(pid: str, keys: list[str]) -> list[Any]:
            return ["junk", None]

        _WS.set_state_point_reader(_point)
        svc = WorkspaceService()
        with pytest.raises(WorktreeRelocateHintMissingError, match="t-junk"):
            _run(svc.resolve_merged_worktree_target(str(wt / "f.txt"), hint_pipeline_id="t-junk"))

    def test_hint_error_propagates(self, tmp_path: Path) -> None:
        """点查抛错（内核瞬时故障）→ 原样传播，不静默降级（调用方翻译为信封）。"""
        wt = tmp_path / "proj__wt_err1"

        async def _point(pid: str, keys: list[str]) -> list[dict[str, Any]]:
            raise RuntimeError("kernel busy")

        _WS.set_state_point_reader(_point)
        svc = WorkspaceService()
        with pytest.raises(RuntimeError, match="kernel busy"):
            _run(svc.resolve_merged_worktree_target(str(wt / "f.txt"), hint_pipeline_id="t7"))

    def test_point_reader_absent_raises(self, tmp_path: Path) -> None:
        """点查读面未注入（旧内核/单测环境）→ 显式失败，不再落全量兜底。"""
        wt = tmp_path / "proj__wt_old1"
        _WS.set_state_reader(_never_full_reader)
        svc = WorkspaceService()
        with pytest.raises(WorktreeRelocateHintMissingError, match="点查"):
            _run(svc.resolve_merged_worktree_target(str(wt / "f.txt"), hint_pipeline_id="t6"))

    def test_no_hint_raises_without_touching_readers(self, tmp_path: Path) -> None:
        """未传 hint → 显式失败，点查/全量读面都不许触（调用方契约缺口直报）。"""
        wt = tmp_path / "proj__wt_nohint"
        calls: list[str] = []

        async def _point(pid: str, keys: list[str]) -> list[dict[str, Any]]:
            calls.append(pid)
            return []

        _WS.set_state_point_reader(_point)
        _WS.set_state_reader(_never_full_reader)
        svc = WorkspaceService()
        with pytest.raises(WorktreeRelocateHintMissingError):
            _run(svc.resolve_merged_worktree_target(str(wt / "f.txt")))
        assert calls == [], "无 hint 不得触发点查（异常应先于读面）"

    def test_worktree_meta_present_target_outside_returns_none(self, tmp_path: Path) -> None:
        """行含可映射 worktree 元数据但 target 不在副本内 → 确定性 None（能判断，
        不属 miss）→ 调用方如实报文件不存在。"""
        project = tmp_path / "proj"
        wt = tmp_path / "proj__wt_out1"

        async def _point(pid: str, keys: list[str]) -> list[dict[str, Any]]:
            return [_wt_row("t-out", wt, project)]

        _WS.set_state_point_reader(_point)
        svc = WorkspaceService()
        stranger = tmp_path / "other__wt_x" / "f.txt"
        got = _run(svc.resolve_merged_worktree_target(str(stranger), hint_pipeline_id="t-out"))
        assert got is None

    def test_target_equal_to_worktree_root_returns_none(self, tmp_path: Path) -> None:
        """target 恰为 worktree 根本身（目录，非文件产物）→ None（同上：能判断）。"""
        project = tmp_path / "proj"
        wt = tmp_path / "proj__wt_equal1"

        async def _point(pid: str, keys: list[str]) -> list[dict[str, Any]]:
            return [_wt_row("t-eq", wt, project)]

        _WS.set_state_point_reader(_point)
        svc = WorkspaceService()
        got = _run(svc.resolve_merged_worktree_target(str(wt), hint_pipeline_id="t-eq"))
        assert got is None

    def test_relocation_is_project_root_plus_relative_suffix(self, tmp_path: Path) -> None:
        """性质断言：多级子路径映射 = project_root + 相对后缀（同 helper 单源）。"""
        project = tmp_path / "proj"
        wt = tmp_path / "proj__wt_prop1"

        async def _point(pid: str, keys: list[str]) -> list[dict[str, Any]]:
            return [_wt_row("t4", wt, project)]

        _WS.set_state_point_reader(_point)
        svc = WorkspaceService()
        got = _run(
            svc.resolve_merged_worktree_target(
                str(wt / "deep" / "nested" / "note.md"), hint_pipeline_id="t4"
            )
        )
        assert got is not None
        assert got.replace("\\", "/").endswith("proj/deep/nested/note.md")

    def test_non_worktree_shape_short_circuits_before_hint(self, tmp_path: Path) -> None:
        """非 worktree 形态（不含 __wt_ / 相对路径）→ 短路 None，不触读面不触 hint。"""
        calls: list[str] = []

        async def _point(pid: str, keys: list[str]) -> list[dict[str, Any]]:
            calls.append(pid)
            return []

        _WS.set_state_point_reader(_point)
        svc = WorkspaceService()
        assert _run(svc.resolve_merged_worktree_target(str(tmp_path / "note.txt"), hint_pipeline_id="t-x")) is None
        assert _run(svc.resolve_merged_worktree_target("rel/a__wt_b/f.txt", hint_pipeline_id="t-x")) is None
        assert calls == []


class TestServerRelayWiring:
    """file-content 端点把 container_task_id 作为 hint 传给重定位（接线契约）。"""

    @staticmethod
    def _http_payload(result: Any) -> dict[str, Any]:
        """解包 HttpHandleResponse（body base64 → JSON dict）。"""
        data = result["data"]
        assert data["body_encoding"] == "base64"
        return json.loads(base64.b64decode(data["body"]).decode("utf-8"))

    def test_file_content_passes_cid_as_hint(self, tmp_path: Path) -> None:
        """死路径 file-content 请求 → 点查收到请求的 cid（hint 接线生效）。"""
        srv = _load_server()
        srv._decode_kernel_token = lambda _token: ("user-hint", "tester", 4102444800)
        ws = tmp_path / "ws"
        ws.mkdir()
        calls: list[str] = []

        async def _point(pid: str, keys: list[str]) -> list[dict[str, Any]]:
            calls.append(pid)
            return []

        _WS.set_state_point_reader(_point)
        _WS.set_state_reader(
            lambda: [{"pipeline_id": "t-hint", "workspace": str(ws), "task.submitted_by": "user-hint"}]
        )

        target = tmp_path / "proj__wt_abc" / "missing.md"
        result = _run(
            srv.http_handle(
                path="/ext/workspace_service/workspaces/t-hint/file-content",
                method="GET",
                headers=_AUTH_HEADERS,
                query={"path": str(target)},
            )
        )
        # 死路径 + 点查 miss → 业务级失败信封（显式失败，不是 HTTP 异常）
        payload = self._http_payload(result)
        assert payload["success"] is False
        # 核心断言：点查通道被触发且全部带请求 cid（坐标解析与重定位提示两处）
        assert calls, "点查通道未被触发（hint 接线缺失）"
        assert all(pid == "t-hint" for pid in calls)
        # miss 信封 message 必须语义明确（含重定位失败原因，非裸"文件不存在"）
        assert "重定位" in str(payload.get("message", "")) or "worktree" in str(
            payload.get("message", "")
        ), "显式失败信封未说明重定位失败原因"

    def test_file_content_point_reader_error_yields_envelope(self, tmp_path: Path) -> None:
        """点查抛错 → 文本面翻译为业务失败信封（不冒 500，不静默报文件不存在）。"""
        srv = _load_server()
        srv._decode_kernel_token = lambda _token: ("user-hint", "tester", 4102444800)

        async def _boom(pid: str, keys: list[str]) -> list[dict[str, Any]]:
            raise RuntimeError("kernel busy")

        _WS.set_state_point_reader(_boom)

        target = tmp_path / "proj__wt_err" / "missing.md"
        result = _run(
            srv.http_handle(
                path="/ext/workspace_service/workspaces/t-err/file-content",
                method="GET",
                headers=_AUTH_HEADERS,
                query={"path": str(target)},
            )
        )
        payload = self._http_payload(result)
        assert payload["success"] is False
        assert "kernel busy" in str(payload.get("message", "")), (
            "信封 message 必须携带底层失败原因（错误是值，须可诊断）"
        )
