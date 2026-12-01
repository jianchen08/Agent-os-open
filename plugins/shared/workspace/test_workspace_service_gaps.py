# @feature: FP-0.2.〇 管道引擎 | @ci: none-local
"""workspace_service.py 分支补测（state 行形状兜底 / 读面降级 / 扫描守卫）。

行为契约（断输入→输出/副作用，不钉实现）：
- resolve_workspace_from_state：读面返回非列表 → ("", "", False)；行非字典跳过，
  命中行照常解析（坐标 + task.submitted_by 归属 + 行域标记同源返回）
- resolve_merged_worktree_target（点查单源，全量兜底已删 2026-12-01）：点查行
  非列表 → 显式失败；脏行跳过后命中行照常重定位；worktree 元数据缺坐标的
  行不可判定 → 显式失败；点查抛错原样传播（调用方翻译业务信封）
- _read_state_rows：sync/async 读面均消费；非列表 → None；读面异常 →
  None + warning（经 list_artifacts_by_workspace 公开面观察聚合结果）
- _list_layer 子路径词法归一：``..`` 段/盘符/根绝对路径拒绝（error 信封）；
  空串/点/空段归一为根层；posix 反斜杠混写归一

外部依赖（artifacts 服务）沿用 sys.modules 注入伪模块；state 读面走
set_state_reader 正门注入（生产 on_load 同通道），不触内核。
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
import types
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))


def _load_flat_module(name: str) -> Any:
    """以裸名加载本目录模块（与运行时平铺 import 同构，见 test_workspace_service.py）。"""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _PLUGIN_DIR / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_MODELS = _load_flat_module("models")
_WS = _load_flat_module("workspace_service")
WorkspaceService = _WS.WorkspaceService
WorktreeRelocateHintMissingError = _WS.WorktreeRelocateHintMissingError


@pytest.fixture(autouse=True)
def _clean_state_reader():
    """每个测试前后清空模块级 state 读面（聚合 + 点查，防跨测试串扰）。"""
    _WS.set_state_reader(None)
    _WS.set_state_point_reader(None)
    yield
    _WS.set_state_reader(None)
    _WS.set_state_point_reader(None)


class _FakeArtifactService:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def list_artifacts_by_task(self, task_id: str, limit: int = 100) -> dict:
        self.calls.append(task_id)
        return {"items": [{"task_id": task_id}], "total": 1}


def _inject_artifact_service(fake: _FakeArtifactService) -> None:
    mod = types.ModuleType("artifacts.artifact_service")
    mod.get_artifact_service = lambda: fake
    sys.modules["artifacts.artifact_service"] = mod


# ═══════════════════════════════════════════════════════════
# resolve_workspace_from_state：读面行形状兜底
# ═══════════════════════════════════════════════════════════


class TestResolveWorkspaceDegenerateRows:
    @pytest.mark.parametrize("bad_rows", ["not-a-list", 3.14, {"pipeline_id": "p1"}])
    def test_non_list_rows_fail_closed(self, bad_rows: Any) -> None:
        _WS.set_state_reader(lambda: bad_rows)
        assert asyncio.run(WorkspaceService().resolve_workspace_from_state("p1")) == ("", "", False)

    @pytest.mark.parametrize("non_dict_rows", [["junk"], [1337], [None, ["nested"]]])
    def test_non_dict_rows_yield_no_hit(self, non_dict_rows: list[Any]) -> None:
        _WS.set_state_reader(lambda: non_dict_rows)
        assert asyncio.run(WorkspaceService().resolve_workspace_from_state("p1")) == ("", "", False)

    def test_non_dict_rows_skipped_and_valid_row_still_resolved(self) -> None:
        """脏行跳过不阻断：后续命中行照常解析（含同行归属字段与行域标记）。"""
        rows = [
            "junk",
            {"pipeline_id": "p2", "workspace": "D:/ws/other"},
            {"pipeline_id": "p1", "workspace": "D:/ws/hit", "task.submitted_by": "user-a"},
        ]
        _WS.set_state_reader(lambda: rows)
        result = asyncio.run(WorkspaceService().resolve_workspace_from_state("p1"))
        assert result == ("D:/ws/hit", "user-a", True)

    def test_session_row_without_task_identity_is_not_task_row(self) -> None:
        """会话投影行（ws_meta 带 session_id，无任务身份键）→ is_task_row=False。"""
        rows = [
            {
                "pipeline_id": "p1",
                "ws_meta": {"mode": "plain", "path": "D:/ws/sessions/thread-x", "session_id": "thread-x"},
            }
        ]
        _WS.set_state_reader(lambda: rows)
        result = asyncio.run(WorkspaceService().resolve_workspace_from_state("p1"))
        assert result == ("D:/ws/sessions/thread-x", "", False)


# ═══════════════════════════════════════════════════════════
# resolve_merged_worktree_target：读面行形状兜底与元数据守卫
# ═══════════════════════════════════════════════════════════


class TestResolveMergedWorktreeDegenerateRows:
    def _wt_target(self, tmp_path: Path) -> str:
        return str(tmp_path / "proj__wt_deadbeef" / "out.txt")

    @pytest.mark.parametrize("bad_rows", ["not-a-list", 42])
    def test_non_list_point_rows_raise(self, tmp_path: Path, bad_rows: Any) -> None:
        """点查返回非列表（形状异常）→ 显式失败，拒绝猜测。"""

        async def _point(pid: str, keys: list[str]) -> Any:
            return bad_rows

        _WS.set_state_point_reader(_point)
        with pytest.raises(WorktreeRelocateHintMissingError):
            asyncio.run(
                WorkspaceService().resolve_merged_worktree_target(
                    self._wt_target(tmp_path), hint_pipeline_id="p1"
                )
            )

    def test_dirty_rows_skipped_and_valid_row_redirects(self, tmp_path: Path) -> None:
        """点查行内脏行跳过不阻断：后续命中行照常重定位。"""
        project = tmp_path / "proj"
        rows: list[Any] = [
            "junk",
            None,
            {
                "pipeline_id": "p1",
                "task.ws_meta": {
                    "mode": "worktree",
                    "path": str(tmp_path / "proj__wt_deadbeef"),
                    "project_root": str(project),
                },
            },
        ]

        async def _point(pid: str, keys: list[str]) -> list[Any]:
            return rows

        _WS.set_state_point_reader(_point)
        result = asyncio.run(
            WorkspaceService().resolve_merged_worktree_target(
                self._wt_target(tmp_path), hint_pipeline_id="p1"
            )
        )
        assert result == str(project / "out.txt")

    @pytest.mark.parametrize(
        "meta",
        [
            {"mode": "worktree", "path": "", "project_root": "D:/proj"},
            {"mode": "worktree", "path": "D:/ws/proj__wt_x"},
        ],
        ids=["缺副本 path", "缺 project_root"],
    )
    def test_incomplete_worktree_meta_raises(self, tmp_path: Path, meta: dict) -> None:
        """缺坐标的 worktree 行不可判定 → 显式失败（不产出悬空映射，也不猜别行）。"""

        async def _point(pid: str, keys: list[str]) -> list[dict]:
            return [{"pipeline_id": "p1", "task.ws_meta": meta}]

        _WS.set_state_point_reader(_point)
        with pytest.raises(WorktreeRelocateHintMissingError, match="p1"):
            asyncio.run(
                WorkspaceService().resolve_merged_worktree_target(
                    self._wt_target(tmp_path), hint_pipeline_id="p1"
                )
            )

    def test_point_reader_exception_propagates(self, tmp_path: Path) -> None:
        """点查抛错 → 原样传播（调用方翻译业务信封，不静默按无命中处理）。"""

        async def _boom(pid: str, keys: list[str]) -> list[dict]:
            raise RuntimeError("bridge down")

        _WS.set_state_point_reader(_boom)
        with pytest.raises(RuntimeError, match="bridge down"):
            asyncio.run(
                WorkspaceService().resolve_merged_worktree_target(
                    self._wt_target(tmp_path), hint_pipeline_id="p1"
                )
            )


# ═══════════════════════════════════════════════════════════
# _read_state_rows：读面消费四形态（经 list_artifacts_by_workspace 公开面）
# ═══════════════════════════════════════════════════════════


class TestReadStateRowsShapes:
    def _setup(self) -> tuple[Any, _FakeArtifactService]:
        """容器工作区 + 伪制品服务（聚合结果经制品调用集合观察）。"""
        art = _FakeArtifactService()
        _inject_artifact_service(art)
        svc = WorkspaceService()
        asyncio.run(svc.get_or_create_workspace("proj"))
        return svc, art

    def test_sync_reader_rows_aggregated(self) -> None:
        svc, art = self._setup()
        _WS.set_state_reader(
            lambda: [
                {"pipeline_id": "proj"},
                {"pipeline_id": "child-1", "task.parent_project_id": "proj"},
                "junk",  # 非字典行在读面出口即被过滤
            ]
        )
        result = asyncio.run(svc.list_artifacts_by_workspace("proj"))
        assert result["total"] == 2
        assert set(art.calls) == {"proj", "child-1"}

    def test_async_reader_rows_aggregated(self) -> None:
        svc, art = self._setup()

        async def _read() -> list[dict]:
            return [{"pipeline_id": "child-a", "task.parent_project_id": "proj"}]

        _WS.set_state_reader(_read)
        asyncio.run(svc.list_artifacts_by_workspace("proj"))
        assert set(art.calls) == {"proj", "child-a"}

    def test_non_list_reader_rows_fail_closed(self) -> None:
        """读面返回非列表 → 视为桥未就绪：仅容器任务自身，制品列表留痕不完整。"""
        svc, art = self._setup()
        _WS.set_state_reader(lambda: "corrupted")
        asyncio.run(svc.list_artifacts_by_workspace("proj"))
        assert set(art.calls) == {"proj"}

    def test_reader_exception_degrades_to_container_only(self, caplog) -> None:
        svc, art = self._setup()

        def _boom() -> list[dict]:
            raise RuntimeError("state bridge broke")

        _WS.set_state_reader(_boom)
        with caplog.at_level(logging.WARNING):
            asyncio.run(svc.list_artifacts_by_workspace("proj"))
        assert set(art.calls) == {"proj"}
        assert any("state 聚合读取失败" in r.getMessage() for r in caplog.records)


# ═══════════════════════════════════════════════════════════
# _list_layer：子路径词法归一守卫
# ═══════════════════════════════════════════════════════════


class TestSubPathNormalization:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("", ""),
            (".", ""),
            ("  ", ""),
            ("src", "src"),
            ("src/inner", "src/inner"),
            ("src\\inner", "src/inner"),
            ("src/./inner", "src/inner"),
            ("src//inner", "src/inner"),
            ("src/", "src"),
            ("./src", "src"),
        ],
    )
    def test_normalization_table(self, raw: str, expected: str) -> None:
        """词法归一表：点段/空段/反斜杠归一为 posix 相对路径，空值归一根层。"""
        assert WorkspaceService._normalize_sub_path(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "../escape",
            "a/../../b",
            "src/../..",
            "..",
            "C:/outside",
            "c:\\outside",
            "/absolute",
            "\\absolute",
        ],
    )
    def test_escaping_inputs_rejected(self, raw: str) -> None:
        """上跳段/盘符/绝对路径一律拒绝（None），不产出越界坐标。"""
        assert WorkspaceService._normalize_sub_path(raw) is None

    def test_list_layer_invalid_path_returns_error_envelope(self, tmp_path: Path) -> None:
        """非法子路径经公开面 → 空 entries + error 信封（错误是值，不抛出）。"""
        (tmp_path / "keep.txt").write_text("k", encoding="utf-8")
        svc = WorkspaceService()
        result = svc._list_layer(str(tmp_path), "../outside")
        assert result["entries"] == []
        assert "error" in result

    def test_list_layer_deep_sub_path_targets_nested_dir(self, tmp_path: Path) -> None:
        """多段子路径定位嵌套目录：只列目标层，path 自根起全链路 posix。"""
        deep = tmp_path / "a" / "b" / "c"
        deep.mkdir(parents=True)
        (deep / "leaf.txt").write_text("l", encoding="utf-8")
        svc = WorkspaceService()
        result = svc._list_layer(str(tmp_path), "a/b/c")
        assert [(n["name"], n["path"]) for n in result["entries"]] == [
            ("leaf.txt", "a/b/c/leaf.txt")
        ]
