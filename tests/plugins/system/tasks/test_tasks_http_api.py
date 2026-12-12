# @feature: FP-0.2.〇 管道引擎与插件执行模型 | @ci: python-coverage
"""tasks 插件自持 HTTP 面测试（http_api.handle_http 分发 + projects 接真生命周期）。

测试置于 tests/plugins/system/（插桩车道）：tasks 插件整体在 plugins-heavy
免插桩豁免名单内（scripts/coverage_exempt.py EXEMPT_SUITES），插件目录内
test_*.py 不产生 coverage.xml 度量；本套件迁入此目录后 http_api.py 才进入
改动行覆盖率门禁（check_diff_coverage.py）可度量面，与 workspace/artifacts
拆迁批次测试同构。

覆盖（2026-08-29 面板创建工具化 + 读面 state 单一真值后的契约）：

1. manifest：plugin.json http_endpoints 27 条声明（命名空间/枚举/auth/timeout）。
2. 分发：handle_http 全部路径→handler 接线（27 端点形状走通，含 404/400 语义）。
3. tasks 域：创建（= task_submit 工具的表单提交，经 tool-executor.invoke，
   人类注入 parent_agent_level=1）/列表（state 聚合行，status/session 筛选）/
   详情/删除（delete_pipeline）/提交（state 状态门 + 注入重跑）/评估（退役 410）/
   暂停/恢复/取消（管道 fake + 级联）/根任务（字段透传）/update 读 state 聚合。
   任务域唯一数据源 = 管道 state，无 YAML 兜底面。
4. phase/ac 域：state 行状态→阶段映射 + 占位语义。
5. projects 域接真：创建项目 = 文件夹 + project_registry 登记（非任务实体），
   list/get/pause/resume/auto-execute/delete 项目生命周期；响应形状对齐
   frontend/src/types/task.ts Project。
"""
from __future__ import annotations

import base64
import json
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parents[4] / "plugins" / "shared" / "tasks"


@pytest.fixture(autouse=True)
def _isolate_tasks_plugin_modules():
    """逐出同名裸模块，强制按本插件目录解析（与 test_tasks_plugin.py 同款）。

    http_api 模块级 import pydantic/服务模块；server 仅在懒路径被触达，
    仍一并逐出防跨插件污染。

    teardown 还原逐出前的模块代际（与 test_tasks_plugin.py 同款）：本插件
    运行期 import 的 http_api/server 等模块若不还原，会以本插件版本残留
    sys.modules，污染后续测试文件的运行期惰性导入（triggers_ext/server.py
    的 ``from http_api import handle_http_dispatch`` 曾命中 tasks 版
    http_api 而 ImportError）。
    """
    d = str(_PLUGIN_DIR)
    # 共享根（plugins/shared 平铺模块：state_fields/task_birth 等）——对齐生产
    # sidecar sys.path 形态（自身目录 + shared 根），单文件可跑。project_registry
    # 平铺迁移后属主目录 = plugins/shared/project_manager（registry fixture 裸名
    # 导入需要）。
    shared_root = str(_PLUGIN_DIR.parents[0])  # plugins/shared（平铺共享根）
    pm_dir = str(_PLUGIN_DIR.parents[0] / "project_manager")
    _was_present = d in sys.path
    _added_shared_root = False
    _added_pm_dir = False
    if d in sys.path:
        sys.path.remove(d)
    sys.path.insert(0, d)
    if shared_root not in sys.path:
        sys.path.insert(1, shared_root)
        _added_shared_root = True
    if pm_dir not in sys.path:
        sys.path.insert(2, pm_dir)
        _added_pm_dir = True
    _evict_names = (
        "task_types",
        "state_machine",
        "storage",
        "service",
        "timer_manager",
        "agents_types",
        "enum_utils",
        "workspace",
        "service_access",
        "project_registry",
        "_task_cleanup",
        "_task_crud",
        "_task_state",
        "http_api",
        "server",
    )
    _evicted: dict[str, object] = {}
    for m in _evict_names:
        if m in sys.modules:
            _evicted[m] = sys.modules.pop(m)
    yield
    if d in sys.path:
        sys.path.remove(d)
    if _was_present:
        sys.path.insert(0, d)
    if _added_shared_root:
        sys.path.remove(shared_root)
    if _added_pm_dir and pm_dir in sys.path:
        sys.path.remove(pm_dir)
    for m in _evict_names:
        if m in _evicted:
            sys.modules[m] = _evicted[m]
        else:
            sys.modules.pop(m, None)


# ═══════════════════════════════════════════════════════════
# 测试脚手架
# ═══════════════════════════════════════════════════════════


class _FakeCapability:
    """fake 内核能力句柄：按 method 返回预置响应（未预置 → KeyError 语义）。"""

    def __init__(self, responses: dict[str, Any]) -> None:
        self._responses = responses
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(
        self, method: str, params: dict[str, Any], timeout: float | None = None
    ) -> Any:
        self.calls.append((method, params))
        if method not in self._responses:
            raise KeyError(f"unexpected capability method: {method}")
        return self._responses[method]


class _FakeCapabilityHub:
    """fake http_api._capability 入口：按能力名返回 fake 句柄。"""

    def __init__(self, responses: dict[str, dict[str, Any]]) -> None:
        self._responses = responses
        self.handles: dict[str, _FakeCapability] = {}

    def get(self, name: str) -> _FakeCapability:
        if name not in self.handles:
            self.handles[name] = _FakeCapability(self._responses.get(name, {}))
        return self.handles[name]


@pytest.fixture
def hub() -> _FakeCapabilityHub:
    return _FakeCapabilityHub({})


def _install(monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub) -> None:
    """注入能力句柄（http_api 内部引用点；任务域无 YAML 服务引用）。"""
    import http_api

    monkeypatch.setattr(http_api._caps, "get_capability", hub.get)


def _seed_state(hub: _FakeCapabilityHub, rows: list[dict[str, Any]]) -> None:
    """播种 state 聚合原始行（pipeline-state.list 响应）。"""
    hub._responses["pipeline-state"] = {"list": rows}


def _tool_ok(task_id: str, **extra: Any) -> dict[str, Any]:
    """task_submit 工具成功信封（SDK ToolExecutionResult to_dict 形状）。"""
    return {
        "success": True,
        "output": {"task_id": task_id, "pipeline_id": task_id, **extra},
    }


async def _http(monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub,
                path: str, method: str = "GET", body: dict[str, Any] | None = None,
                query: dict[str, str] | None = None, headers: dict[str, str] | None = None) -> dict[str, Any]:
    """走完整 handle_http 分发，返回解码后的 HTTP 响应（{status, payload}）。"""
    import http_api

    _install(monkeypatch, hub)
    raw_body = json.dumps(body) if body is not None else ""
    result = await http_api.handle_http(path, method, raw_body, query, headers)
    assert result.get("success") is True, f"handle_http 失败: {result}"
    data = result["data"]
    payload = json.loads(base64.b64decode(data["body"]).decode("utf-8"))
    return {"status": data["status"], "payload": payload}


def _make_token(user_id: str, username: str = "tester") -> str:
    """构造内核 0.2 开发期 token（base64_nopad("access:{uid}:{name}:{exp}")）。"""
    raw = f"access:{user_id}:{username}:{2**31 - 1}"
    return base64.b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def _state_row(pid: str, title: str, status: str, **extra: Any) -> dict[str, Any]:
    """构造一条任务执行管道 state 聚合原始行（task.* 扁平键）。"""
    row = {
        "pipeline_id": pid,
        "task.goal": title,
        "task.status": status,
        "task.submitted_by": "u-1",
        "lineage.origin_session_id": extra.pop("session", f"sess-{pid}"),
        "thread_id": pid,
    }
    row.update(extra)
    return row


# ═══════════════════════════════════════════════════════════
# 1. manifest 声明
# ═══════════════════════════════════════════════════════════

class TestManifestHttpEndpoints:
    """plugin.json http_endpoints 声明与分发语义一致。"""

    def test_declares_30_endpoints(self) -> None:
        manifest = json.loads((_PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        eps = manifest["http_endpoints"]
        assert len(eps) == 30, f"tasks(20)+projects(7)+pipelines(3)=30，实际 {len(eps)}"

    def test_namespace_auth_timeout(self) -> None:
        manifest = json.loads((_PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        for e in manifest["http_endpoints"]:
            assert e["path"].startswith("/ext/task_service/"), e["path"]
            assert e["auth"] == "user", e["path"]
            assert e["handler_capability"] == "http.handle", e["path"]
            assert e["timeout_ms"] == 60000, e["path"]

    def test_routes_cover_tasks_and_projects_domains(self) -> None:
        manifest = json.loads((_PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        paths = {(e["method"], e["path"]) for e in manifest["http_endpoints"]}
        assert ("GET", "/ext/task_service/tasks") in paths
        assert ("POST", "/ext/task_service/tasks/root") in paths
        assert ("GET", "/ext/task_service/tasks/containers") not in paths  # 容器端点已退役
        assert ("PATCH", "/ext/task_service/tasks/{task_id}") in paths
        assert ("DELETE", "/ext/task_service/tasks/{task_id}") in paths
        assert ("POST", "/ext/task_service/tasks/{task_id}/cancel") in paths
        assert ("GET", "/ext/task_service/tasks/{task_id}/phase") in paths
        assert ("GET", "/ext/task_service/tasks/{task_id}/ac") in paths
        assert ("POST", "/ext/task_service/projects") in paths
        assert ("POST", "/ext/task_service/projects/{project_id}/auto-execute") in paths
        assert ("DELETE", "/ext/task_service/projects/{project_id}") in paths
        # pipelines 域（2026-11-22 面板删除/暂停/恢复全形态行：session 行无任务面）
        assert ("DELETE", "/ext/task_service/pipelines/{pipeline_id}") in paths
        assert ("POST", "/ext/task_service/pipelines/{pipeline_id}/pause") in paths
        assert ("POST", "/ext/task_service/pipelines/{pipeline_id}/resume") in paths


# ═══════════════════════════════════════════════════════════
# 2. 分发层（404 / 未匹配）
# ═══════════════════════════════════════════════════════════

class TestDispatch:
    async def test_unknown_path_404(self, monkeypatch: pytest.MonkeyPatch,
                                    hub: _FakeCapabilityHub) -> None:
        resp = await _http(monkeypatch, hub, "/ext/task_service/nope")
        assert resp["status"] == 404

    async def test_outside_namespace_404(self, monkeypatch: pytest.MonkeyPatch,
                                         hub: _FakeCapabilityHub) -> None:
        resp = await _http(monkeypatch, hub, "/ext/other/tasks")
        assert resp["status"] == 404

    async def test_invalid_json_body_400(self, monkeypatch: pytest.MonkeyPatch,
                                         hub: _FakeCapabilityHub) -> None:
        import http_api

        _install(monkeypatch, hub)
        result = await http_api.handle_http(
            "/ext/task_service/tasks", "POST", "not-json-at-all", {}, None,
        )
        assert result["data"]["status"] == 400


# ═══════════════════════════════════════════════════════════
# 3. tasks 域端点
# ═══════════════════════════════════════════════════════════

class TestTasksEndpoints:
    async def test_create_task_maps_and_returns_tool_result(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub) -> None:
        """面板创建无本地预检：必填闸门在 task_submit 工具侧（LLM 提交同律），
        本端点只做映射与结果转写（映射断言见 test_create_task_via_task_submit_tool，
        拒绝信封映射见 test_create_task_tool_rejection_maps_error_code）。"""
        hub._responses["tool-executor"] = {"invoke": _tool_ok("p-created-1", status="running")}
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks", "POST",
                           body={"title": "测试任务", "description": "做一件事", "agent_id": "main"})
        assert resp["status"] == 200
        assert resp["payload"]["id"] == "p-created-1"

    async def test_create_task_via_task_submit_tool(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub) -> None:
        """面板创建 = 工具表单提交：映射工具入参 + 人类注入参数，回写响应。"""
        hub._responses["tool-executor"] = {"invoke": _tool_ok("p-created-1", status="running")}
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks", "POST",
                           body={"title": "测试任务", "description": "做一件事", "agent_id": "main"})
        assert resp["status"] == 200
        t = resp["payload"]
        assert t["id"] == "p-created-1"
        assert t["title"] == "测试任务"
        invoke_method, invoke_params = hub.handles["tool-executor"].calls[0]
        assert invoke_method == "invoke"
        assert invoke_params["tool_name"] == "task_submit"
        args = invoke_params["args"]
        assert args["goal_title"] == "测试任务"
        assert args["goal_description"] == "做一件事"
        assert args["target_type"] == "agent"
        assert args["target_id"] == "main"
        assert args["parent_agent_level"] == 1  # 人类 = L1 之上

    async def test_create_task_tool_rejection_maps_error_code(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub) -> None:
        """工具拒绝信封 → error_code 透传 + detail 为工具错误消息。"""
        hub._responses["tool-executor"] = {"invoke": {
            "success": False, "error": "目标 Agent 不存在", "error_code": "TARGET_AGENT_NOT_FOUND",
        }}
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks", "POST",
                           body={"title": "x", "description": "d", "agent_id": "ghost"})
        assert resp["status"] == 400
        assert "目标 Agent 不存在" in resp["payload"]["detail"]

    async def test_list_tasks_state_rows(self, monkeypatch: pytest.MonkeyPatch,
                                         hub: _FakeCapabilityHub) -> None:
        """列表 = state 聚合任务行（无 task.* 键的会话管道不是任务）。"""
        _seed_state(hub, [
            _state_row("pipe-0-2-task", "0.2 提交的任务", "running"),
            # 无 task.* 字段的普通会话管道 → 不是任务，跳过
            {"pipeline_id": "pipe-session", "status": "active", "ended": False},
        ])
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks")
        assert resp["status"] == 200
        items = resp["payload"]["items"]
        assert resp["payload"]["total"] == 1
        t = items[0]
        assert t["id"] == "pipe-0-2-task"
        assert t["title"] == "0.2 提交的任务"
        assert t["status"] == "running"
        assert t["pipeline_run_id"] == "pipe-0-2-task"
        # 会话锚点：lineage.origin_session_id 为真 thread id（非自身 pipeline_id）
        assert t["thread_id"] == "sess-pipe-0-2-task"

    async def test_list_tasks_ws_meta_prefers_task_mirror(self, monkeypatch: pytest.MonkeyPatch,
                                                          hub: _FakeCapabilityHub) -> None:
        """任务域镜像 task.ws_meta 优先于裸 ws_meta：任务管道的裸键会被会话
        工作区投影污染成会话目录，打开工作空间不能落到会话默认文件夹。"""
        _seed_state(hub, [
            _state_row(
                "pipe-ws", "带污染键的任务", "running",
                ws_meta={"mode": "plain", "path": "D:/ws/sessions/thread-x",
                         "session_id": "thread-x"},
                **{"task.ws_meta": {"mode": "worktree", "path": "D:/ws/proj__wt_1",
                                    "project_root": "D:/ws/proj"}},
            ),
        ])
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks")
        t = resp["payload"]["items"][0]
        assert t["metadata"]["ws_meta"]["path"] == "D:/ws/proj__wt_1"

    async def test_list_tasks_ws_meta_bare_key_no_fallback(self, monkeypatch: pytest.MonkeyPatch,
                                                           hub: _FakeCapabilityHub) -> None:
        """单键单通道（W2 F3 收敛）：仅有裸 ws_meta 键（无 task.ws_meta 镜像）
        → 不回退裸键，metadata.ws_meta = None。"""
        _seed_state(hub, [
            _state_row(
                "pipe-plain", "仅有裸键的任务", "running",
                ws_meta={"mode": "plain", "path": "D:/ws/plain-dir"},
            ),
        ])
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks")
        t = resp["payload"]["items"][0]
        assert t["metadata"]["ws_meta"] is None

    async def test_list_tasks_state_unavailable_empty(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub) -> None:
        """pipeline-state 能力不可用 → 空列表 200（state 是唯一数据源，无兜底面）。"""
        # hub 无 pipeline-state 预置 → fake call KeyError → 读面降级空
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks")
        assert resp["status"] == 200
        assert resp["payload"] == {"items": [], "total": 0}

    async def test_list_tasks_state_status_filter(self, monkeypatch: pytest.MonkeyPatch,
                                                  hub: _FakeCapabilityHub) -> None:
        """state 行参与 status 筛选（evaluating 等细态原样透传）。"""
        _seed_state(hub, [
            _state_row("pipe-eval", "评估中任务", "evaluating"),
            _state_row("pipe-run", "执行中", "running"),
        ])
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks",
                           query={"status": "evaluating"})
        assert resp["payload"]["total"] == 1
        assert resp["payload"]["items"][0]["status"] == "evaluating"

    async def test_list_tasks_session_filter(self, monkeypatch: pytest.MonkeyPatch,
                                             hub: _FakeCapabilityHub) -> None:
        """session_id 筛选基于会话锚点（metadata.session_id）。"""
        _seed_state(hub, [
            _state_row("pipe-a", "S", "pending", session="sess-a"),
            _state_row("pipe-b", "O", "pending", session="sess-b"),
        ])
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks",
                           query={"session_id": "sess-a"})
        assert resp["payload"]["total"] == 1
        assert resp["payload"]["items"][0]["title"] == "S"

    # ── 登记型任务：容器任务 = 提交者管道自持（task.owned.*）──

    async def test_list_tasks_merges_owned_registered_tasks(self, monkeypatch: pytest.MonkeyPatch,
                                                           hub: _FakeCapabilityHub) -> None:
        """登记型任务（task.owned.<id>.* 键，如 review 复盘管道）从提交者管道聚合行组装。

        登记键瘦身为 {title, created_at, submitted_by} 纯声明（owned.status
        镜像退役，ADR 2026-11-02-state-key-governance）——登记型出口恒
        active（登记不是运行态，有行任务状态 join 第一趟行真值）。
        """
        _seed_state(hub, [
            {
                "pipeline_id": "owner-pipe-1",
                "task.owned.c1d2e3f4a5b6.title": "复盘 task-9",
                "task.owned.c1d2e3f4a5b6.created_at": "2026-11-02T10:00:00+00:00",
                "task.owned.c1d2e3f4a5b6.submitted_by": "review_system",
                "lineage.origin_session_id": "sess-owner",
                "thread_id": "owner-pipe-1",
            }
        ])
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks")
        assert resp["status"] == 200
        items = resp["payload"]["items"]
        assert resp["payload"]["total"] == 1
        t = items[0]
        assert t["id"] == "c1d2e3f4a5b6"
        assert t["title"] == "复盘 task-9"
        # 登记声明无 status 键（镜像退役）：出口恒 active
        assert t["status"] == "active"
        assert t["created_at"] == "2026-11-02T10:00:00+00:00"
        assert t["metadata"]["submitted_by"] == "review_system"
        # 登记型任务无执行管道：登记不是管道运行，pipeline_run_id 置空不指回
        # 提交者管道（a151658d2——否则前端按 run_id 建映射把主管道误判成任务行）
        assert t["pipeline_run_id"] == ""
        assert t["thread_id"] == "sess-owner"

    async def test_get_task_ok_and_404(self, monkeypatch: pytest.MonkeyPatch,
                                       hub: _FakeCapabilityHub) -> None:
        """详情与列表同源：state 行命中 200，未命中 404（无 YAML 兜底）。"""
        _seed_state(hub, [_state_row("pipe-detail-1", "详情", "completed")])
        headers = {"Authorization": f"Bearer {_make_token('u-1')}"}
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/pipe-detail-1",
                           headers=headers)
        assert resp["status"] == 200
        assert resp["payload"]["title"] == "详情"
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/missing-1",
                           headers=headers)
        assert resp["status"] == 404

    async def test_delete_task(self, monkeypatch: pytest.MonkeyPatch,
                               hub: _FakeCapabilityHub) -> None:
        """删除 = state 存在性判定 + delete_pipeline 级联清数据。"""
        _seed_state(hub, [_state_row("pipe-del-1", "删", "failed")])
        hub._responses["pipeline-executor"] = {"delete_pipeline": {"deleted": True}}
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/pipe-del-1", "DELETE")
        assert resp["status"] == 200
        assert resp["payload"]["message"] == "任务已删除"
        calls = hub.handles["pipeline-executor"].calls
        assert calls[0][0] == "delete_pipeline"
        assert calls[0][1]["pipeline_id"] == "pipe-del-1"
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/missing-1", "DELETE")
        assert resp["status"] == 404

    async def test_submit_task_state_gate(self, monkeypatch: pytest.MonkeyPatch,
                                          hub: _FakeCapabilityHub) -> None:
        """重跑状态门读 state 行：pending 可提交（注入模式），running 拒绝。"""
        _seed_state(hub, [
            _state_row("pipe-retry-1", "提交", "pending"),
            _state_row("pipe-run-1", "运行中", "running"),
        ])
        hub._responses["chat"] = {"send_message": {"pipeline_id": "pipe-retry-1"}}
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/pipe-retry-1/submit",
                           "POST")
        assert resp["status"] == 200
        assert resp["payload"]["task_id"] == "pipe-retry-1"
        # 注入派发走 chat.send_message 注入分支
        chat_call = hub.handles["chat"].calls[0]
        assert chat_call[0] == "send_message"
        assert chat_call[1]["pipeline_id"] == "pipe-retry-1"
        assert chat_call[1]["background"] is True

        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/pipe-run-1/submit",
                           "POST")
        assert resp["status"] == 400

    async def test_submit_rejects_session_row_404(self, monkeypatch: pytest.MonkeyPatch,
                                                  hub: _FakeCapabilityHub) -> None:
        """submit 注入身份门（ADR 2026-11-06 D5 N7）：会话主管道行（无 task.id
        无 lineage.*，仅记账键/幽灵残留）不是任务 → 404 拒绝，不向会话注入
        task.status=running 重跑 overlay。"""
        _seed_state(hub, [{
            "pipeline_id": "pipe_chat",
            "thread_id": "pipe_chat",
            "task.status": "failed",
            "task.owned.t-child.title": "子任务",
            "task.subtasks_pending.t-child": "2026-11-06T08:00:00+00:00",
        }])
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/pipe_chat/submit",
                           "POST")
        assert resp["status"] == 404
        assert not hub.handles.get("chat"), "会话行不得注入重跑 overlay"

    @pytest.mark.parametrize(
        "task_exists",
        [True, False],
        ids=["existing-task", "missing-task"],
    )
    async def test_evaluate_endpoint_retired_410(self, monkeypatch: pytest.MonkeyPatch,
                                                 hub: _FakeCapabilityHub,
                                                 task_exists: bool) -> None:
        """评估端点退役契约：任何 POST /tasks/{id}/evaluate 恒 410 并指引 task_evaluate 工具。

        0.2 评估闸门已插件化（task_evaluate 工具承载），HTTP 面不再提供评估，
        也不允许"引擎不可用"式降级假成功；任务存在与否不改变 410 响应。
        """
        tid = "pipe-eval-1" if task_exists else "no-such-task"
        resp = await _http(monkeypatch, hub,
                           f"/ext/task_service/tasks/{tid}/evaluate", "POST", body={})
        assert resp["status"] == 410
        assert "task_evaluate" in resp["payload"]["detail"]

    async def test_evaluate_with_metric_ids_still_410_no_fake_payload(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub) -> None:
        """带指标体的评估请求同样 410，且响应不再携带伪造的评估结果字段。"""
        resp = await _http(monkeypatch, hub,
                           "/ext/task_service/tasks/pipe-eval-1/evaluate", "POST",
                           body={"metric_ids": ["m1"]})
        assert resp["status"] == 410
        # 防降级假成功回归：旧死分支会返回 overall_passed/summary/results 信封
        assert "overall_passed" not in resp["payload"]
        assert "summary" not in resp["payload"]
        assert "results" not in resp["payload"]

    async def test_pause_resume_task(self, monkeypatch: pytest.MonkeyPatch,
                                     hub: _FakeCapabilityHub) -> None:
        hub._responses["pipeline-executor"] = {
            "suspend_pipeline": {"run_id": "r-1"},
            "resume_pipeline": {"run_id": "r-2"},
        }
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/t-1/pause", "POST")
        assert resp["status"] == 200
        assert resp["payload"]["success"] is True
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/t-1/resume", "POST")
        assert resp["status"] == 200
        assert resp["payload"]["resumed_count"] == 1

    async def test_resume_task_rejects_completed_projection(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub) -> None:
        """U13 恢复链前置仲裁：投影 completed → 409 拒绝。

        幽灵 running（收尾写失败后 runs 残留 running）会让 resume_pipeline
        幂等空转（dispatched=false）却返回 run_id——假成功。任务域按投影终态
        证据识破（谁持证据谁裁决，域界定 §二.5），给用户明确报错而非静默空转。
        """
        hub._responses["pipeline-executor"] = {"resume_pipeline": {"run_id": "r-ghost"}}
        _seed_state(hub, [{"pipeline_id": "t-1", "task.id": "t-1", "task.status": "completed"}])
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/t-1/resume", "POST")
        assert resp["status"] == 409
        # 拒绝即不派发（runs 侧幽灵 running 不被触碰；句柄懒创建，零调用时不存在）
        executor_calls = getattr(hub.handles.get("pipeline-executor"), "calls", [])
        assert not any(m == "resume_pipeline" for m, _ in executor_calls)

    async def test_resume_task_ignores_arbitration_when_state_unreadable(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub) -> None:
        # 防过度修复：投影读面故障（能力缺席/读失败）不拦恢复链——降级放行原语义
        hub._responses["pipeline-executor"] = {"resume_pipeline": {"run_id": "r-2"}}
        hub._responses["pipeline-state"] = {}
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/t-1/resume", "POST")
        assert resp["status"] == 200
        assert resp["payload"]["resumed_count"] == 1

    async def test_resume_task_does_not_hand_carry_user_identity(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub) -> None:
        # params.user_id 已退役（内核刀3，commit 9e99313a2）：反调面身份由
        # 内核执行上下文注入，插件手传不可指派身份——resume_pipeline 调用
        # 不得携带 user_id 键（携带徒增伪造面，内核对该键已不读）。
        hub._responses["pipeline-executor"] = {"resume_pipeline": {"run_id": "r-9"}}
        headers = {"Authorization": f"Bearer {_make_token('u-9')}"}
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/t-1/resume", "POST",
                           headers=headers)
        assert resp["status"] == 200
        calls = [(m, pr) for m, pr in hub.handles["pipeline-executor"].calls
                 if m == "resume_pipeline"]
        assert "user_id" not in calls[0][1], (
            f"params.user_id 已退役（身份走内核执行上下文注入）：{calls[0][1]!r}"
        )
        assert calls[0][1]["pipeline_id"] == "t-1"

    async def test_resume_task_carries_terminal_state_reset_overlay(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub) -> None:
        """B13①：resume 续跑派发必须携带终态键复位 overlay。

        恢复投影（registry 快照/checkpoint/pipeline_state 表）残留上一 run 的
        task.status=failed 时，stop_check 缓存路径第一轮即收束（任务无法重提）。
        复位语义归任务域（defd5b555 恢复重置同族）——resume_pipeline 调用带
        state_overlay，内核装配在恢复合并之后应用（overlay 优先于恢复基线）。
        """
        hub._responses["pipeline-executor"] = {"resume_pipeline": {"run_id": "r-10"}}
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/t-1/resume", "POST")
        assert resp["status"] == 200
        calls = [(m, pr) for m, pr in hub.handles["pipeline-executor"].calls
                 if m == "resume_pipeline"]
        overlay = calls[0][1]["state_overlay"]
        assert overlay["task.status"] == "running"
        assert overlay["task_status"] == "running"

    async def test_pause_task_no_run_404(self, monkeypatch: pytest.MonkeyPatch,
                                         hub: _FakeCapabilityHub) -> None:
        hub._responses["pipeline-executor"] = {"suspend_pipeline": {}}
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/t-1/pause", "POST")
        assert resp["status"] == 404

    async def test_cancel_task_cascade(self, monkeypatch: pytest.MonkeyPatch,
                                       hub: _FakeCapabilityHub) -> None:
        hub._responses["pipeline-executor"] = {"suspend_pipeline": {"run_id": "r-1"}}
        _seed_state(hub, [
            _state_row("pipe-parent", "父", "running"),
            {"pipeline_id": "pipe-child", "lineage.parent_pipeline_id": "pipe-parent",
             "task.goal": "子", "task.status": "running"},
        ])
        hub._responses["pipeline-state"]["update"] = {"status": "updated"}
        resp = await _http(monkeypatch, hub,
                           "/ext/task_service/tasks/pipe-parent/cancel", "POST")
        assert resp["status"] == 200
        # 取消语义：success + 级联计数（状态真值在 state，响应不回拼任务 dict）
        assert resp["payload"]["cancelled"] is True
        assert resp["payload"]["cascaded_subtasks"] == 1
        # 级联挂起：父管道 + lineage 子管道都在 suspend_pipeline 调用里
        suspend_ids = [p["pipeline_id"] for m, p in hub.handles["pipeline-executor"].calls
                       if m == "suspend_pipeline"]
        assert "pipe-parent" in suspend_ids
        assert "pipe-child" in suspend_ids
        # 谁终态谁随写：父与被级联子任务都要落 task.status 终态（僵尸投影修复；
        # 词汇 = stopped（ADR 2026-10-30-task-status-authority-vocabulary-
        # convergence：cancelled 退役，用户停止与暂停同词，可重入由恢复守卫
        # 接管）。owned 镜像已退役（ADR 2026-11-02-state-key-governance）：
        # 父会话面板 join 子行真值——全部 update 都只落自身终态，零父镜像写。
        updates = [(m, p) for m, p in hub.handles["pipeline-state"].calls if m == "update"]
        wrote = {
            p["pipeline_id"]: p["fields"]["task.status"]
            for _, p in updates
            if "task.status" in p["fields"]
        }
        assert wrote == {"pipe-parent": "stopped", "pipe-child": "stopped"}
        assert all("task.status" in p["fields"] for _, p in updates), (
            f"父镜像写面已退役，不得有非终态写：{updates!r}"
        )

    async def test_create_root_task_maps_fields_to_tool(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub,
            registry: Any, tmp_path: Path) -> None:
        """根任务表单字段机械透传工具入参（project/workspace/workspace_mode/thread）。"""
        import project_registry as projects_mod

        folder = tmp_path / "proj"
        folder.mkdir()
        p = registry.save(projects_mod.ProjectModel(title="挂靠项目", path=str(folder)))
        hub._responses["tool-executor"] = {"invoke": _tool_ok("p-root-1")}
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/root", "POST",
                           body={"title": "项目任务", "description": "d", "thread_id": "th-1",
                                 "project_id": p.id, "target_id": "main",
                                 "workspace_mode": "plain", "isolation_level": "isolated"})
        assert resp["status"] == 200
        assert resp["payload"]["id"] == "p-root-1"
        _, invoke_params = hub.handles["tool-executor"].calls[0]
        args = invoke_params["args"]
        assert args["project_id"] == p.id
        assert args["workspace_mode"] == "plain"  # 前端契约字段（此前被静默丢弃）
        assert args["isolation_level"] == "isolated"
        assert args["thread_id"] == "th-1"  # 会话归属锚点透传
        assert args["parent_agent_level"] == 1

    async def test_update_task_reads_state_rows(self, monkeypatch: pytest.MonkeyPatch,
                                                hub: _FakeCapabilityHub) -> None:
        _seed_state(hub, [_state_row("p-9", "目标九", "running")])
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/p-9", "PATCH",
                           body={"title": "ignored"})
        assert resp["status"] == 200
        assert resp["payload"]["id"] == "p-9"
        assert resp["payload"]["title"] == "目标九"
        assert resp["payload"]["status"] == "running"

    async def test_get_tasks_debug(self, monkeypatch: pytest.MonkeyPatch,
                                   hub: _FakeCapabilityHub) -> None:
        """调试面同源 state：status/session_id 筛选 + created_at 排序。"""
        _seed_state(hub, [
            _state_row("pipe-d1", "d1", "pending", session="s"),
            _state_row("pipe-d2", "d2", "running", session="s"),
        ])
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/debug/all",
                           query={"status": "running"})
        assert resp["status"] == 200
        assert resp["payload"]["total"] == 1
        assert resp["payload"]["items"][0]["title"] == "d2"
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/debug/all",
                           query={"session_id": "s"})
        assert resp["payload"]["total"] == 2


# ═══════════════════════════════════════════════════════════
# 3.5 任务归属闸（U6：get_task 真消费 caller）
# ═══════════════════════════════════════════════════════════

class TestTaskOwnershipGate:
    """get_task 归属闸：请求方与任务归属（task.submitted_by，出生契约写全）
    不一致 → 404 且与"任务不存在"同响应形状（防存在性探测）；
    任务侧缺归属元数据 fail-closed 拒绝并说明原因（存量回填属运行时操作）。"""

    @pytest.mark.parametrize(("owner_uid", "task_id"), [
        ("u-1", "pipe-detail-1"),
        ("u-7", "pipe-of-u7"),
    ], ids=["owner-u1", "owner-u7"])
    async def test_get_task_owner_allowed(self, monkeypatch: pytest.MonkeyPatch,
                                          hub: _FakeCapabilityHub,
                                          owner_uid: str, task_id: str) -> None:
        """归属一致放行：提交者本人读自己的任务 → 200。"""
        _seed_state(hub, [
            _state_row("pipe-detail-1", "u1的任务", "completed"),
            _state_row("pipe-of-u7", "u7的任务", "running",
                       **{"task.submitted_by": "u-7"}),
        ])
        headers = {"Authorization": f"Bearer {_make_token(owner_uid)}"}
        resp = await _http(monkeypatch, hub, f"/ext/task_service/tasks/{task_id}",
                           headers=headers)
        assert resp["status"] == 200
        assert resp["payload"]["id"] == task_id

    @pytest.mark.parametrize("reader_uid", ["u-2", "someone-else"],
                             ids=["other-registered-user", "other-uid-shape"])
    async def test_get_task_cross_user_denied_404(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub,
            reader_uid: str) -> None:
        """用户 A 建任务、用户 B 上下文读 → 404，且响应与"任务不存在"完全同形
        （防存在性探测：状态码/错误码/消息均不可区分）。"""
        _seed_state(hub, [_state_row("pipe-a-task", "A的任务", "running")])
        not_found = await _http(monkeypatch, hub, "/ext/task_service/tasks/missing-x",
                                headers={"Authorization": f"Bearer {_make_token(reader_uid)}"})
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/pipe-a-task",
                           headers={"Authorization": f"Bearer {_make_token(reader_uid)}"})
        assert resp["status"] == 404
        assert resp["payload"] == not_found["payload"]

    async def test_get_task_anonymous_denied(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub) -> None:
        """无/无效 token 的匿名请求 → 404（无法确立归属一致性，fail-closed）。"""
        _seed_state(hub, [_state_row("pipe-a-task", "A的任务", "running")])
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/pipe-a-task")
        assert resp["status"] == 404
        expired = base64.b64encode(b"access:u-1:x:1").decode("ascii").rstrip("=")
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/pipe-a-task",
                           headers={"Authorization": f"Bearer {expired}"})
        assert resp["status"] == 404

    @pytest.mark.parametrize("caller_uid", ["u-1", "u-2"],
                             ids=["self-named-caller", "other-caller"])
    async def test_get_task_missing_ownership_fail_closed(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub,
            caller_uid: str) -> None:
        """存量任务缺归属元数据 → 一律 404 fail-closed，错误信息说明原因
        （不做"匿名放行"式降级；回填属运行时操作）。"""
        row = _state_row("pipe-legacy", "无归属存量任务", "completed")
        del row["task.submitted_by"]
        _seed_state(hub, [row])
        headers = {"Authorization": f"Bearer {_make_token(caller_uid)}"} if caller_uid else None
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/pipe-legacy",
                           headers=headers)
        assert resp["status"] == 404
        assert "归属" in resp["payload"]["detail"]

    async def test_get_task_owned_task_inherits_host_owner(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub) -> None:
        """登记型任务（task.owned.*，宿主管道自持）用户归属继承宿主行
        task.submitted_by：宿主提交者可读，其他用户 404（owned.submitted_by
        是系统登记标记如 review_system，不参与归属比对）。"""
        _seed_state(hub, [{
            "pipeline_id": "host-pipe-1",
            "task.goal": "宿主任务",
            "task.status": "running",
            "task.submitted_by": "u-1",
            "task.owned.c1d2e3f4a5b6.title": "复盘 task-9",
            "task.owned.c1d2e3f4a5b6.status": "running",
            "task.owned.c1d2e3f4a5b6.submitted_by": "review_system",
            "thread_id": "host-pipe-1",
        }])
        owner_headers = {"Authorization": f"Bearer {_make_token('u-1')}"}
        resp = await _http(monkeypatch, hub,
                           "/ext/task_service/tasks/c1d2e3f4a5b6", headers=owner_headers)
        assert resp["status"] == 200
        assert resp["payload"]["id"] == "c1d2e3f4a5b6"
        other_headers = {"Authorization": f"Bearer {_make_token('u-2')}"}
        resp = await _http(monkeypatch, hub,
                           "/ext/task_service/tasks/c1d2e3f4a5b6", headers=other_headers)
        assert resp["status"] == 404


# ═══════════════════════════════════════════════════════════
# 4. task_phase / ac 域端点
# ═══════════════════════════════════════════════════════════

class TestPhaseAndAceEndpoints:
    async def test_get_task_phase_mapping(self, monkeypatch: pytest.MonkeyPatch,
                                          hub: _FakeCapabilityHub) -> None:
        _seed_state(hub, [_state_row("pipe-phase-1", "阶段", "running")])
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/pipe-phase-1/phase")
        assert resp["payload"]["currentPhase"] == "execute"
        assert resp["payload"]["phaseStatus"] == "running"

    async def test_get_task_phase_missing_task_default(self, monkeypatch: pytest.MonkeyPatch,
                                                       hub: _FakeCapabilityHub) -> None:
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/missing/phase")
        assert resp["payload"]["currentPhase"] == "prepare"
        assert resp["payload"]["phaseStatus"] == "pending"

    async def test_complete_phases(self, monkeypatch: pytest.MonkeyPatch,
                                   hub: _FakeCapabilityHub) -> None:
        resp = await _http(monkeypatch, hub,
                           "/ext/task_service/tasks/t-1/phase/prepare/complete", "POST")
        assert resp["payload"]["current_phase"] == "execute"
        resp = await _http(monkeypatch, hub,
                           "/ext/task_service/tasks/t-1/phase/execute/complete", "POST")
        assert resp["payload"]["current_phase"] == "review"

    async def test_phase_output(self, monkeypatch: pytest.MonkeyPatch,
                                hub: _FakeCapabilityHub) -> None:
        resp = await _http(monkeypatch, hub,
                           "/ext/task_service/tasks/t-1/phase/execute/output")
        assert resp["payload"] == {"output": None, "error": None}

    async def test_ac_endpoints_shapes(self, monkeypatch: pytest.MonkeyPatch,
                                       hub: _FakeCapabilityHub) -> None:
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/t-1/ac")
        assert resp["payload"] == {"taskId": "t-1", "acceptanceCriteria": []}
        resp = await _http(monkeypatch, hub,
                           "/ext/task_service/tasks/t-1/ac/evaluate-all", "POST")
        assert resp["payload"] == {"taskId": "t-1", "acceptanceCriteria": []}
        resp = await _http(monkeypatch, hub,
                           "/ext/task_service/tasks/t-1/ac/ac-1/evaluate", "POST")
        assert resp["payload"]["acceptance_criterion"]["status"] == "not_evaluated"
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/t-1/ac/ac-1/result")
        assert resp["payload"]["acceptance_criterion"]["passed"] is None

    async def test_phase_unknown_subroute_404(self, monkeypatch: pytest.MonkeyPatch,
                                              hub: _FakeCapabilityHub) -> None:
        resp = await _http(monkeypatch, hub,
                           "/ext/task_service/tasks/t-1/phase/unknown/action", "POST")
        assert resp["status"] == 404


# ═══════════════════════════════════════════════════════════
# 5. projects 域（project = 文件夹 + 登记行，非任务实体）
# ═══════════════════════════════════════════════════════════


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """临时目录 ProjectRegistry + 注入 http_api（避免触碰真实数据目录）。

    同时 patch 共享层 load_project_paths（task_submit 工具的登记解析通道）。
    T6a 后 http_api 经 project.* 服务取登记簿——以真登记簿背书的
    _project_call 桥注入（与 project_manager/server.py 载荷形态一致）。
    """
    from dataclasses import asdict

    import project_registry as projects_mod

    # 数据根重定向到 tmp（project_manager reg_env 夹具同款）：桥内
    # ensure_project_registered 走生产同路径（不传 registry 实例），内部裸
    # ProjectRegistry() 经此 env 落 tmp——缺省解析 = 用户空间 default 租户
    # 登记簿（装机版 admin 账户名下），测试写面会漏进真实应用
    monkeypatch.setenv("TASKS_STORAGE_DIR", str(tmp_path / "tasks"))
    # 登记白名单缺省成员（工作空间根）一并隔离到 tmp：显式路径建在 tmp 下
    # 即在缺省成员范围内（ADR 2026-09-17 登记白名单闸）
    monkeypatch.setattr(projects_mod, "workspace_base_dir", lambda: tmp_path)
    reg = projects_mod.ProjectRegistry(data_dir=tmp_path / "tasks")
    monkeypatch.setattr(
        projects_mod,
        "load_project_paths",
        lambda: {p.id: p.path for p in reg.list()},
    )
    import http_api

    async def _registry_project_call(method: str, args: dict[str, Any]) -> dict[str, Any]:
        if method == "create":
            try:
                proj, created = projects_mod.ensure_project_registered(
                    title=str(args.get("title") or ""),
                    explicit_path=str(args.get("path") or ""),
                    session_id=str(args.get("session_id") or ""),
                    submitted_by=str(args.get("submitted_by") or ""),
                    auto_execute=bool(args.get("auto_execute", False)),
                )
            except (ValueError, RuntimeError) as exc:
                raise http_api.APIError(
                    status_code=400, error_code="API_REQ_4002", message=str(exc)
                ) from exc
            reg.save(proj)
            return {"project": asdict(proj), "created": created}
        if method == "get":
            p = reg.get(str(args.get("project_id") or "").strip())
            return {"found": p is not None, **({"project": asdict(p)} if p else {})}
        if method == "list":
            rows = [asdict(p) for p in reg.list()]
            return {"items": rows, "total": len(rows)}
        if method == "save":
            row = args.get("project")
            if not isinstance(row, dict):
                return {"error": "project row required"}
            try:
                saved = reg.save(projects_mod.ProjectModel(**row))
            except (TypeError, ValueError) as exc:
                return {"error": str(exc)}
            return {"project": asdict(saved)}
        if method == "delete":
            return {"deleted": reg.delete(str(args.get("project_id") or "").strip())}
        if method == "remove_folder":
            import shutil

            path = str(args.get("path") or "")
            removed = bool(path) and Path(path).is_dir()
            if removed:
                shutil.rmtree(path)
            return {"removed": removed}
        raise KeyError(f"project.{method}")

    monkeypatch.setattr(http_api, "_project_call", _registry_project_call)
    yield reg
    # 测完即删：tmp 登记簿整体清除，不留任何账户名下残留
    shutil.rmtree(tmp_path / "tasks", ignore_errors=True)


class TestProjectsLifecycle:
    async def test_create_project_folder_and_registration(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub,
            registry: Any, tmp_path: Path) -> None:
        headers = {"Authorization": f"Bearer {_make_token('u-1')}"}
        folder = tmp_path / "proj"
        resp = await _http(monkeypatch, hub, "/ext/task_service/projects", "POST",
                           body={"goal": "长期目标", "path": str(folder),
                                 "session_id": "sess-1", "auto_execute": True},
                           headers=headers)
        assert resp["status"] == 200
        proj = resp["payload"]["project"]
        assert proj["goal"] == "长期目标"
        assert proj["userId"] == "u-1"
        assert proj["sessionId"] == "sess-1"
        assert proj["autoExecute"] is True
        assert proj["status"] == "running"
        assert proj["timestamps"]["createdAt"]
        # 文件夹真实建成 + git 初始化（子任务 worktree 前提）
        assert folder.is_dir()
        assert (folder / ".git").exists()
        # 登记行持久化，path 回显
        assert registry.get(proj["id"]).path == str(folder)
        assert proj["metadata"]["path"] == str(folder)

    async def test_create_project_non_git_nonempty_folder_auto_inits(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub,
            registry: Any, tmp_path: Path) -> None:
        folder = tmp_path / "occupied"
        folder.mkdir()
        (folder / "keep.txt").write_text("x", encoding="utf-8")
        resp = await _http(monkeypatch, hub, "/ext/task_service/projects", "POST",
                           body={"goal": "目标", "path": str(folder)})
        # 非空非 git 目录不再拒绝：自动 git init 复用（幂等不删既有文件）
        assert resp["status"] == 200
        assert (folder / "keep.txt").read_text(encoding="utf-8") == "x"
        assert (folder / ".git").is_dir()

    async def test_create_project_requires_goal(self, monkeypatch: pytest.MonkeyPatch,
                                                hub: _FakeCapabilityHub,
                                                registry: Any) -> None:
        resp = await _http(monkeypatch, hub, "/ext/task_service/projects", "POST", body={})
        assert resp["status"] == 400
        assert "必须指定 goal" in resp["payload"]["detail"]

    async def test_list_projects(self, monkeypatch: pytest.MonkeyPatch,
                                 hub: _FakeCapabilityHub, registry: Any) -> None:
        import project_registry as projects_mod

        registry.save(projects_mod.ProjectModel(title="项目A", submitted_by="u-1"))
        registry.save(projects_mod.ProjectModel(title="项目B", auto_execute=True))
        resp = await _http(monkeypatch, hub, "/ext/task_service/projects",
                           query={"limit": "20"})
        assert resp["status"] == 200
        assert resp["payload"]["total"] == 2
        assert resp["payload"]["limit"] == 20
        assert {p["goal"] for p in resp["payload"]["items"]} == {"项目A", "项目B"}

    async def test_list_projects_status_filter(self, monkeypatch: pytest.MonkeyPatch,
                                               hub: _FakeCapabilityHub,
                                               registry: Any) -> None:
        import project_registry as projects_mod

        registry.save(projects_mod.ProjectModel(title="暂停的", status="paused"))
        registry.save(projects_mod.ProjectModel(title="运行中"))
        resp = await _http(monkeypatch, hub, "/ext/task_service/projects",
                           query={"status": "suspended"})
        assert resp["payload"]["total"] == 1
        assert resp["payload"]["items"][0]["goal"] == "暂停的"

    async def test_get_project_with_subtasks(self, monkeypatch: pytest.MonkeyPatch,
                                             hub: _FakeCapabilityHub,
                                             registry: Any) -> None:
        import project_registry as projects_mod

        p = registry.save(projects_mod.ProjectModel(title="项目C"))
        _seed_state(hub, [
            {"pipeline_id": "child-1", "task.parent_project_id": p.id,
             "task.goal": "子任务", "task.status": "running"},
            {"pipeline_id": "other", "task.parent_project_id": "别家"},
        ])
        resp = await _http(monkeypatch, hub, f"/ext/task_service/projects/{p.id}")
        assert resp["status"] == 200
        proj = resp["payload"]["project"]
        assert proj["id"] == p.id
        assert [t["id"] for t in proj["tasks"]] == ["child-1"]
        assert proj["tasks"][0]["title"] == "子任务"

    async def test_get_project_missing_404(self, monkeypatch: pytest.MonkeyPatch,
                                           hub: _FakeCapabilityHub,
                                           registry: Any) -> None:
        resp = await _http(monkeypatch, hub, "/ext/task_service/projects/no-such")
        assert resp["status"] == 404

    async def test_pause_resume_project_suspends_children(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub,
            registry: Any) -> None:
        import project_registry as projects_mod

        p = registry.save(projects_mod.ProjectModel(title="项目D"))
        _seed_state(hub, [
            {"pipeline_id": "child-1", "task.id": "child-1", "task.parent_project_id": p.id},
        ])
        hub._responses["pipeline-executor"] = {
            "suspend_pipeline": {"run_id": "r-1"},
            "resume_pipeline": {"run_id": "r-2"},
        }
        resp = await _http(monkeypatch, hub, f"/ext/task_service/projects/{p.id}/pause",
                           "POST")
        assert resp["status"] == 200
        assert resp["payload"]["project"]["status"] == "suspended"
        # 名下子任务管道被挂起（可观测副作用）
        susp_calls = [(m, pr) for m, pr in hub.handles["pipeline-executor"].calls
                      if m == "suspend_pipeline"]
        assert [pr["pipeline_id"] for _, pr in susp_calls] == ["child-1"]
        assert registry.get(p.id).status == "paused"

        resp = await _http(monkeypatch, hub, f"/ext/task_service/projects/{p.id}/resume",
                           "POST")
        assert resp["status"] == 200
        assert resp["payload"]["project"]["status"] == "running"
        res_calls = [(m, pr) for m, pr in hub.handles["pipeline-executor"].calls
                     if m == "resume_pipeline"]
        assert [pr["pipeline_id"] for _, pr in res_calls] == ["child-1"]
        assert registry.get(p.id).status == "active"

    async def test_pause_project_missing_404(self, monkeypatch: pytest.MonkeyPatch,
                                             hub: _FakeCapabilityHub,
                                             registry: Any) -> None:
        resp = await _http(monkeypatch, hub, "/ext/task_service/projects/no-such/pause",
                           "POST")
        assert resp["status"] == 404

    async def test_toggle_auto_execute(self, monkeypatch: pytest.MonkeyPatch,
                                       hub: _FakeCapabilityHub, registry: Any) -> None:
        import project_registry as projects_mod

        p = registry.save(projects_mod.ProjectModel(title="项目E"))  # auto_execute 默认 False
        resp = await _http(monkeypatch, hub,
                           f"/ext/task_service/projects/{p.id}/auto-execute", "POST",
                           body={"enabled": True})
        assert resp["status"] == 200
        assert resp["payload"]["project"]["autoExecute"] is True
        assert registry.get(p.id).auto_execute is True
        # 缺省 enabled → 翻转现值
        resp = await _http(monkeypatch, hub,
                           f"/ext/task_service/projects/{p.id}/auto-execute", "POST", body={})
        assert resp["payload"]["project"]["autoExecute"] is False

    async def test_delete_project_removes_registration_only(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub,
            registry: Any, tmp_path: Path) -> None:
        headers = {"Authorization": f"Bearer {_make_token('u-1')}"}
        folder = tmp_path / "delproj"
        resp = await _http(monkeypatch, hub, "/ext/task_service/projects", "POST",
                           body={"goal": "待删项目", "path": str(folder)}, headers=headers)
        pid = resp["payload"]["project"]["id"]

        resp = await _http(monkeypatch, hub, f"/ext/task_service/projects/{pid}",
                           "DELETE", headers=headers)
        assert resp["status"] == 200
        assert resp["payload"]["id"] == pid
        assert resp["payload"]["folder_removed"] is False
        assert registry.get(pid) is None
        assert folder.is_dir()  # 未显式 delete_files 时文件夹保留
        # 重删 404（登记已删）
        resp = await _http(monkeypatch, hub, f"/ext/task_service/projects/{pid}",
                           "DELETE", headers=headers)
        assert resp["status"] == 404

    async def test_delete_project_with_files(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub,
            registry: Any, tmp_path: Path) -> None:
        headers = {"Authorization": f"Bearer {_make_token('u-1')}"}
        folder = tmp_path / "delfiles"
        resp = await _http(monkeypatch, hub, "/ext/task_service/projects", "POST",
                           body={"goal": "连文件夹删", "path": str(folder)}, headers=headers)
        pid = resp["payload"]["project"]["id"]

        resp = await _http(monkeypatch, hub, f"/ext/task_service/projects/{pid}",
                           "DELETE", query={"delete_files": "true"}, headers=headers)
        assert resp["status"] == 200
        assert resp["payload"]["folder_removed"] is True
        assert not folder.exists()
        assert registry.get(pid) is None

    async def test_delete_project_default_suspends_children_only(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub,
            registry: Any) -> None:
        """缺省口径：子任务级联挂起保留，不触达删除。"""
        import project_registry as projects_mod

        p = registry.save(projects_mod.ProjectModel(title="项目F"))
        _seed_state(hub, [
            {"pipeline_id": "child-1", "task.parent_project_id": p.id},
            {"pipeline_id": "child-2", "task.parent_project_id": p.id},
        ])
        hub._responses["pipeline-executor"] = {
            "suspend_pipeline": {"run_id": "r-1"},
            "delete_pipeline": {"deleted": True},
        }
        headers = {"Authorization": f"Bearer {_make_token('u-1')}"}
        resp = await _http(monkeypatch, hub, f"/ext/task_service/projects/{p.id}",
                           "DELETE", headers=headers)
        assert resp["status"] == 200
        assert resp["payload"]["suspended_children"] == 2
        assert resp["payload"]["deleted_children"] == 0
        exec_calls = hub.handles["pipeline-executor"].calls
        assert [m for m, _ in exec_calls] == ["suspend_pipeline", "suspend_pipeline"]
        assert registry.get(p.id) is None

    async def test_delete_project_cascade_deletes_children(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub,
            registry: Any) -> None:
        """delete_children=true：逐个删除子任务管道，不挂起，登记行删除。"""
        import project_registry as projects_mod

        p = registry.save(projects_mod.ProjectModel(title="项目G"))
        _seed_state(hub, [
            {"pipeline_id": "child-1", "task.parent_project_id": p.id},
            {"pipeline_id": "child-2", "task.parent_project_id": p.id},
        ])
        hub._responses["pipeline-executor"] = {"delete_pipeline": {"deleted": True}}
        headers = {"Authorization": f"Bearer {_make_token('u-1')}"}
        resp = await _http(monkeypatch, hub, f"/ext/task_service/projects/{p.id}",
                           "DELETE", query={"delete_children": "true"}, headers=headers)
        assert resp["status"] == 200
        assert resp["payload"]["deleted_children"] == 2
        exec_calls = hub.handles["pipeline-executor"].calls
        assert sorted(pr["pipeline_id"] for m, pr in exec_calls
                      if m == "delete_pipeline") == ["child-1", "child-2"]
        assert not [m for m, _ in exec_calls if m == "suspend_pipeline"]
        assert registry.get(p.id) is None

    async def test_delete_project_cascade_failure_keeps_registration(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub,
            registry: Any) -> None:
        """级联删除中任一子任务失败 → 500 中止，登记行保留（项目未删除）。"""
        import project_registry as projects_mod

        p = registry.save(projects_mod.ProjectModel(title="项目H"))
        _seed_state(hub, [
            {"pipeline_id": "child-1", "task.parent_project_id": p.id},
            {"pipeline_id": "child-2", "task.parent_project_id": p.id},
        ])
        hub._responses["pipeline-executor"] = {"delete_pipeline": {"deleted": True}}
        exec_handle = hub.get("pipeline-executor")
        original_call = exec_handle.call

        async def flaky_call(method: str, params: dict[str, Any],
                             timeout: float | None = None) -> Any:
            if method == "delete_pipeline" and params.get("pipeline_id") == "child-2":
                raise RuntimeError("内核删除失败")
            return await original_call(method, params, timeout)

        monkeypatch.setattr(exec_handle, "call", flaky_call)
        headers = {"Authorization": f"Bearer {_make_token('u-1')}"}
        resp = await _http(monkeypatch, hub, f"/ext/task_service/projects/{p.id}",
                           "DELETE", query={"delete_children": "true"}, headers=headers)
        assert resp["status"] == 500
        assert "child-2" in resp["payload"]["detail"]
        assert registry.get(p.id) is not None

    async def test_delete_project_cascade_skips_already_gone_child(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub,
            registry: Any) -> None:
        """列举后被并发删除的子任务（存在性 404）不算失败，项目照常删除。"""
        import project_registry as projects_mod

        p = registry.save(projects_mod.ProjectModel(title="项目I"))
        hub._responses["pipeline-state"] = {"list": [
            {"pipeline_id": "child-1", "task.parent_project_id": p.id},
            {"pipeline_id": "child-2", "task.parent_project_id": p.id},
        ]}
        hub._responses["pipeline-executor"] = {"delete_pipeline": {"deleted": True}}
        state_handle = hub.get("pipeline-state")
        original_call = state_handle.call
        list_calls = {"n": 0}

        async def counting_call(method: str, params: dict[str, Any],
                                timeout: float | None = None) -> Any:
            result = await original_call(method, params, timeout)
            if method == "list":
                list_calls["n"] += 1
                # 首次 list = 项目子任务列举；其后为逐个 delete_task 的存在性检查，
                # child-2 在列举后被并发删除 → 视图缺行
                if list_calls["n"] > 1:
                    return [row for row in result if row["pipeline_id"] != "child-2"]
            return result

        monkeypatch.setattr(state_handle, "call", counting_call)
        headers = {"Authorization": f"Bearer {_make_token('u-1')}"}
        resp = await _http(monkeypatch, hub, f"/ext/task_service/projects/{p.id}",
                           "DELETE", query={"delete_children": "true"}, headers=headers)
        assert resp["status"] == 200
        assert resp["payload"]["deleted_children"] == 1
        assert registry.get(p.id) is None


# ═══════════════════════════════════════════════════════════
# 6. 边界与降级路径（http_api.py 剩余可及分支）
# ═══════════════════════════════════════════════════════════


class TestEdgeAndDegradedBranches:
    # ── 分页/列表筛选边界 ──

    async def test_list_tasks_pagination_validation(self, monkeypatch: pytest.MonkeyPatch,
                                                    hub: _FakeCapabilityHub) -> None:
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks",
                           query={"limit": "0"})
        assert resp["status"] == 400
        # 上限 = 面板全量窗口（TASKS_LIST_MAX_LIMIT=1000），之上仍 400
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks",
                           query={"limit": "1001"})
        assert resp["status"] == 400
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks",
                           query={"offset": "-1"})
        assert resp["status"] == 400

    async def test_list_tasks_skip_override(self, monkeypatch: pytest.MonkeyPatch,
                                            hub: _FakeCapabilityHub) -> None:
        _seed_state(hub, [
            _state_row("pipe-a", "A", "pending"),
            _state_row("pipe-b", "B", "pending"),
        ])
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks",
                           query={"skip": "1", "limit": "1"})
        assert resp["status"] == 200
        assert resp["payload"]["total"] == 2
        assert len(resp["payload"]["items"]) == 1

    # ── 响应协议/身份解析辅助 ──

    async def test_http_exc_response_uses_detail_attr(self, monkeypatch: pytest.MonkeyPatch,
                                                      hub: _FakeCapabilityHub) -> None:
        """异常→响应信封经公开面断言：业务异常的 status/detail 原样成 body。"""
        _seed_state(hub, [_state_row("pipe-run", "运行中任务", "running")])
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/pipe-run/submit", "POST")
        assert resp["status"] == 400
        assert "不允许提交" in resp["payload"]["detail"]

    async def test_decode_kernel_token_malformed(self, monkeypatch: pytest.MonkeyPatch,
                                                 hub: _FakeCapabilityHub) -> None:
        """畸形 token（非 base64/缺段/非法时间戳）→ 公开面一律 fail-closed 404。"""
        _seed_state(hub, [_state_row("pipe-a-task", "A的任务", "running")])
        for token in (
            "!!!not-base64!!!",
            base64.b64encode(b"access:user:n").decode("ascii"),
            base64.b64encode(b"access:user:n:notnum").decode("ascii"),
        ):
            resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/pipe-a-task",
                               headers={"Authorization": f"Bearer {token}"})
            assert resp["status"] == 404, token

    async def test_resolve_caller_edge(self, monkeypatch: pytest.MonkeyPatch,
                                       hub: _FakeCapabilityHub) -> None:
        """无 Authorization / 非鉴权头 / 过期 token → 公开面 fail-closed 404。"""
        _seed_state(hub, [_state_row("pipe-a-task", "A的任务", "running")])
        path = "/ext/task_service/tasks/pipe-a-task"
        resp = await _http(monkeypatch, hub, path)
        assert resp["status"] == 404
        resp = await _http(monkeypatch, hub, path, headers={"X-Header": "1"})
        assert resp["status"] == 404
        expired = base64.b64encode(b"access:u:name:1").decode("ascii").rstrip("=")
        resp = await _http(monkeypatch, hub, path,
                           headers={"Authorization": f"Bearer {expired}"})
        assert resp["status"] == 404

    async def test_capability_not_injected_surfaces_error(self, monkeypatch: pytest.MonkeyPatch,
                                                          hub: _FakeCapabilityHub) -> None:
        """能力未注入（chat 缺失）→ 公开面不静默：submit 以 500 显式失败。"""
        _seed_state(hub, [_state_row("pipe-sub-x", "待提交任务", "pending")])
        hub.handles.pop("chat", None)
        headers = {"Authorization": f"Bearer {_make_token('u-1')}"}
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/pipe-sub-x/submit",
                           "POST", headers=headers)
        assert resp["status"] == 500

    # ── 能力缺失/下游故障降级 ──

    async def test_pause_resume_capability_failure_404(self, monkeypatch: pytest.MonkeyPatch,
                                                       hub: _FakeCapabilityHub) -> None:
        hub._responses["pipeline-executor"] = {}  # 方法缺失 → fake call KeyError
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/t-1/pause", "POST")
        assert resp["status"] == 404
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/t-1/resume", "POST")
        assert resp["status"] == 404

    async def test_cancel_cascade_rows_not_list(self, monkeypatch: pytest.MonkeyPatch,
                                                hub: _FakeCapabilityHub) -> None:
        """state 读面形状非法 → 存在性无法确权 404（终态随写面前置仲裁，
        不确定对象存在就落终态 = 盲写）。"""
        hub._responses["pipeline-executor"] = {"suspend_pipeline": {"run_id": "r-1"}}
        hub._responses["pipeline-state"] = {"list": {"not": "a list"}}
        resp = await _http(monkeypatch, hub,
                           "/ext/task_service/tasks/pipe-x/cancel", "POST")
        assert resp["status"] == 404
        # 存在性闸在引擎之前：不触达引擎（句柄懒创建，零调用时不存在）
        assert "pipeline-executor" not in hub.handles

    async def test_cancel_cascade_capability_missing(self, monkeypatch: pytest.MonkeyPatch,
                                                     hub: _FakeCapabilityHub) -> None:
        """state 能力缺席 → 存在性读面故障 404（删除端点同款语义），
        不触引擎不落终态。"""
        hub._responses["pipeline-executor"] = {"suspend_pipeline": {"run_id": "r-1"}}
        resp = await _http(monkeypatch, hub,
                           "/ext/task_service/tasks/pipe-x/cancel", "POST")
        assert resp["status"] == 404
        assert "pipeline-executor" not in hub.handles

    async def test_cancel_task_missing_404(self, monkeypatch: pytest.MonkeyPatch,
                                           hub: _FakeCapabilityHub) -> None:
        """取消不存在的任务 → 404（与 submit/delete 同款存在性语义；
        旧契约对缺失 id 也回 200 cancelled=true = 谎报）。"""
        hub._responses["pipeline-executor"] = {"suspend_pipeline": {"run_id": "r-1"}}
        resp = await _http(monkeypatch, hub,
                           "/ext/task_service/tasks/no-such/cancel", "POST")
        assert resp["status"] == 404

    async def test_submit_task_missing_404(self, monkeypatch: pytest.MonkeyPatch,
                                           hub: _FakeCapabilityHub) -> None:
        resp = await _http(monkeypatch, hub,
                           "/ext/task_service/tasks/no-such/submit", "POST")
        assert resp["status"] == 404

    async def test_evaluate_wrong_method_404(self, monkeypatch: pytest.MonkeyPatch,
                                             hub: _FakeCapabilityHub) -> None:
        """只有 POST /{task_id}/evaluate 映射为退役 410；其余方法仍走通用 no-route 404。"""
        resp = await _http(monkeypatch, hub,
                           "/ext/task_service/tasks/no-such/evaluate", "GET")
        assert resp["status"] == 404

    # ── 创建/提交失败路径 ──

    async def test_create_task_dispatch_failed_500(self, monkeypatch: pytest.MonkeyPatch,
                                                   hub: _FakeCapabilityHub) -> None:
        """工具派发失败信封（管道未出生）→ 500 fail-closed。"""
        hub._responses["tool-executor"] = {"invoke": {
            "success": False, "error": "执行管道未能创建（chat capability 未注入）",
            "error_code": "DISPATCH_FAILED",
        }}
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks", "POST",
                           body={"title": "x", "description": "d", "agent_id": "main"})
        assert resp["status"] == 500
        assert "未能创建" in resp["payload"]["detail"]

    async def test_submit_task_dispatch_empty_queued(self, monkeypatch: pytest.MonkeyPatch,
                                                     hub: _FakeCapabilityHub) -> None:
        """注入派发响应缺 pipeline_id → 提交未生效，响应 queued 如实表达。"""
        _seed_state(hub, [_state_row("pipe-sub-1", "注入失败", "pending")])
        hub._responses["chat"] = {"send_message": {}}
        resp = await _http(monkeypatch, hub,
                           "/ext/task_service/tasks/pipe-sub-1/submit", "POST")
        assert resp["status"] == 200
        assert resp["payload"]["status"] == "queued"

    async def test_create_root_dispatch_failed_500(self, monkeypatch: pytest.MonkeyPatch,
                                                   hub: _FakeCapabilityHub) -> None:
        hub._responses["tool-executor"] = {"invoke": {
            "success": False, "error": "执行管道未能创建", "error_code": "DISPATCH_FAILED",
        }}
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/root", "POST",
                           body={"title": "根", "description": "d", "thread_id": "th-1",
                                 "target_id": "main"})
        assert resp["status"] == 500

    # ── 服务不可用/能力缺失降级 ──

    async def test_service_unavailable_degradations(self, monkeypatch: pytest.MonkeyPatch,
                                                    hub: _FakeCapabilityHub) -> None:
        import http_api

        monkeypatch.setattr(http_api._caps, "get_capability", hub.get)

        async def _no_project_service(method: str, args: dict[str, Any]) -> dict[str, Any]:
            raise http_api.APIError(
                status_code=503, error_code="API_TIME_2005",
                message="project service unavailable",
            )

        monkeypatch.setattr(http_api, "_project_call", _no_project_service)

        # 读面：state 不可用 → 200 空降级
        r = await http_api.handle_http("/ext/task_service/tasks", "GET", "", {}, None)
        assert json.loads(base64.b64decode(r["data"]["body"])) == {"items": [], "total": 0}
        r = await http_api.handle_http("/ext/task_service/tasks/debug/all", "GET", "", {}, None)
        assert json.loads(base64.b64decode(r["data"]["body"])) == {"items": [], "total": 0}

        # 写面：tool-executor 能力缺失 → 503（fail-honest，不空降级）
        def _missing(name: str) -> Any:
            raise KeyError(name)

        monkeypatch.setattr(http_api._caps, "get_capability", _missing)
        r = await http_api.handle_http("/ext/task_service/tasks", "POST",
                                       json.dumps({"title": "x", "description": "d",
                                                   "agent_id": "main"}), {}, None)
        assert r["data"]["status"] == 503
        r = await http_api.handle_http("/ext/task_service/tasks/root", "POST",
                                       json.dumps({"title": "x", "description": "d",
                                                   "thread_id": "th", "target_id": "m"}),
                                       {}, None)
        assert r["data"]["status"] == 503

        # 删除/取消不再依赖 task_service：删除与取消都走 state 存在性闸
        # （缺失 404）——取消带终态随写面，对未知 id 落终态会 upsert 出幽灵行
        monkeypatch.setattr(http_api._caps, "get_capability", hub.get)
        r = await http_api.handle_http("/ext/task_service/tasks/x", "DELETE", "", {}, None)
        assert r["data"]["status"] == 404
        hub._responses["pipeline-executor"] = {"suspend_pipeline": {"run_id": "r-1"}}
        r = await http_api.handle_http("/ext/task_service/tasks/x/cancel", "POST", "", {}, None)
        assert r["data"]["status"] == 404

        # projects 域：登记簿不可用 → 读写面均 503（fail-honest，不空降级）
        monkeypatch.setattr(http_api._caps, "get_capability", lambda name: (_ for _ in ()).throw(KeyError(name)))
        r = await http_api.handle_http("/ext/task_service/projects", "GET", "", {}, None)
        assert r["data"]["status"] == 503
        r = await http_api.handle_http("/ext/task_service/projects", "POST",
                                       json.dumps({"goal": "g"}), {}, None)
        assert r["data"]["status"] == 503
        r = await http_api.handle_http("/ext/task_service/projects/x", "GET", "", {}, None)
        assert r["data"]["status"] == 503
        r = await http_api.handle_http("/ext/task_service/projects/x/auto-execute", "POST",
                                       "", {}, None)
        assert r["data"]["status"] == 503
        r = await http_api.handle_http("/ext/task_service/projects/x/pause", "POST", "", {}, None)
        assert r["data"]["status"] == 503
        r = await http_api.handle_http("/ext/task_service/projects/x/resume", "POST", "", {}, None)
        assert r["data"]["status"] == 503
        r = await http_api.handle_http("/ext/task_service/projects/x", "DELETE", "", {}, None)
        assert r["data"]["status"] == 503

    # ── update 读 state 聚合边界 ──

    async def test_update_task_503_when_state_unavailable(self, monkeypatch: pytest.MonkeyPatch,
                                                          hub: _FakeCapabilityHub) -> None:
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/p-9", "PATCH",
                           body={"title": "ignored"})
        assert resp["status"] == 503

    async def test_update_task_404_no_state_row(self, monkeypatch: pytest.MonkeyPatch,
                                                hub: _FakeCapabilityHub) -> None:
        hub._responses["pipeline-state"] = {"list": []}
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/p-9", "PATCH",
                           body={"title": "ignored"})
        assert resp["status"] == 404

    # ── phase 映射 default ──

    async def test_phase_status_stopped_default(self, monkeypatch: pytest.MonkeyPatch,
                                                hub: _FakeCapabilityHub) -> None:
        """状态不在映射表（如 stopped）→ 默认 prepare/pending。"""
        _seed_state(hub, [_state_row("pipe-stopped", "暂停态", "stopped")])
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/pipe-stopped/phase")
        assert resp["payload"] == {"taskId": "pipe-stopped", "currentPhase": "prepare",
                                   "phaseStatus": "pending"}

    # ── projects 边界 ──

    async def test_list_projects_bad_limit_fallback(self, monkeypatch: pytest.MonkeyPatch,
                                                    hub: _FakeCapabilityHub,
                                                    registry: Any) -> None:
        import project_registry as projects_mod

        registry.save(projects_mod.ProjectModel(title="A"))
        resp = await _http(monkeypatch, hub, "/ext/task_service/projects",
                           query={"limit": "abc"})
        assert resp["status"] == 200
        assert resp["payload"]["limit"] == 20
        assert resp["payload"]["total"] == 1

    async def test_list_projects_page_offset(self, monkeypatch: pytest.MonkeyPatch,
                                             hub: _FakeCapabilityHub,
                                             registry: Any) -> None:
        import project_registry as projects_mod

        registry.save(projects_mod.ProjectModel(title="P1", created_at="2026-01-01T00:00:00"))
        registry.save(projects_mod.ProjectModel(title="P2", created_at="2026-02-01T00:00:00"))
        resp = await _http(monkeypatch, hub, "/ext/task_service/projects",
                           query={"page": "2", "limit": "1"})
        assert resp["payload"]["total"] == 2
        assert len(resp["payload"]["items"]) == 1

    async def test_toggle_auto_execute_missing_404(self, monkeypatch: pytest.MonkeyPatch,
                                                   hub: _FakeCapabilityHub,
                                                   registry: Any) -> None:
        resp = await _http(monkeypatch, hub,
                           "/ext/task_service/projects/no-such/auto-execute", "POST", body={})
        assert resp["status"] == 404

    async def test_delete_project_missing_404(self, monkeypatch: pytest.MonkeyPatch,
                                              hub: _FakeCapabilityHub,
                                              registry: Any) -> None:
        resp = await _http(monkeypatch, hub, "/ext/task_service/projects/no-such",
                           "DELETE")
        assert resp["status"] == 404

    # ── 分发兜底 ──

    async def test_ac_unknown_subroute_404(self, monkeypatch: pytest.MonkeyPatch,
                                           hub: _FakeCapabilityHub) -> None:
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/t-1/ac/unknown")
        assert resp["status"] == 404

    async def test_handle_unexpected_error_500(self, monkeypatch: pytest.MonkeyPatch,
                                               hub: _FakeCapabilityHub) -> None:
        import http_api

        _install(monkeypatch, hub)

        async def _boom(task_id: str, _user: Any = None) -> Any:
            raise RuntimeError("unexpected")

        monkeypatch.setattr(http_api, "get_task", _boom)
        result = await http_api.handle_http("/ext/task_service/tasks/x", "GET", "", {}, None)
        assert result["data"]["status"] == 500
        payload = json.loads(base64.b64decode(result["data"]["body"]).decode("utf-8"))
        assert payload["error"] == "internal server error"


# ═══════════════════════════════════════════════════════════
# 7. 覆盖收尾（http_api.py 剩余可及语句）
# ═══════════════════════════════════════════════════════════


class TestCoverageRemainingBranches:
    def test_pydantic_to_dict_non_model(self) -> None:
        import http_api

        assert http_api._pydantic_to_dict({"a": 1}) == {"a": 1}

    def test_resolve_caller_malformed_token(self) -> None:
        import http_api

        assert http_api._resolve_caller(
            {"Authorization": "Bearer !!!not-base64!!!"}
        ) == {}

    def test_task_to_response_agent_level_value(self) -> None:
        import types

        import http_api

        out = http_api._task_to_response({
            "id": "x",
            "title": "t",
            "status": "pending",
            "metadata": {"agent_level": types.SimpleNamespace(value="L9")},
        })
        assert out.agent_level == "L9"

    async def test_submit_event_inject_mode_branches(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub) -> None:
        """注入模式（重跑）分支经公开 submit 路由：
        kickoff 携带任务标识 / 响应缺 id 如实 queued。"""
        headers = {"Authorization": f"Bearer {_make_token('u-1')}"}
        # 注入模式：kickoff 消息携带标题与任务 ID，任务进入 pending（已生效）
        _seed_state(hub, [_state_row("t-1", "重跑任务", "pending")])
        hub._responses["chat"] = {"send_message": {"pipeline_id": "t-1"}}
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/t-1/submit",
                           "POST", headers=headers)
        assert resp["status"] == 200
        assert resp["payload"]["status"] == "pending"
        kickoff = hub.handles["chat"].calls[0][1]["message"]
        assert "重跑任务" in kickoff
        assert "t-1" in kickoff
        # chat 响应缺 pipeline_id → 提交未生效，响应如实 queued
        hub.handles.pop("chat", None)
        hub._responses["chat"] = {"send_message": {}}
        resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/t-1/submit",
                           "POST", headers=headers)
        assert resp["status"] == 200
        assert resp["payload"]["status"] == "queued"

    async def test_submit_event_description_kickoff_format(
            self, monkeypatch: pytest.MonkeyPatch, hub: _FakeCapabilityHub) -> None:
        """描述拼装分支保留直调：公开 submit 路由不传 description，
        该分支无公开输入可达——此处锁定内部编排器的 kickoff 拼装格式。"""
        import http_api

        _install(monkeypatch, hub)
        hub._responses["chat"] = {"send_message": {"pipeline_id": "t-1"}}
        pid = await http_api._submit_task_event(
            title="t", description="注入描述", task_id="t-1",
        )
        assert pid == "t-1"
        kickoff = hub.handles["chat"].calls[0][1]["message"]
        assert "注入描述" in kickoff

    async def test_direct_handler_dict_body_compat(self, monkeypatch: pytest.MonkeyPatch,
                                                   hub: _FakeCapabilityHub) -> None:
        """dict 直调兼容：SDK 按 dict 透传 body 时 handler 自行实例化模型。"""
        import http_api

        _install(monkeypatch, hub)
        hub._responses["tool-executor"] = {"invoke": _tool_ok("p-d1")}
        t = await http_api.create_task(
            {"title": "直调", "description": "d", "agent_id": "main"}, {}
        )
        assert t.id == "p-d1"
        r = await http_api.create_root_task(
            {"title": "直调根", "description": "d", "thread_id": "th", "target_id": "main"}, {},
        )
        assert r.id == "p-d1"
        _seed_state(hub, [_state_row("p-9", "G", "running")])
        u = await http_api.update_task("p-9", {"title": "ignored"}, {})
        assert u.id == "p-9"
        assert u.title == "G"

    async def test_handle_http_status_code_exception(self, monkeypatch: pytest.MonkeyPatch,
                                                     hub: _FakeCapabilityHub) -> None:
        """最终 except 的 status_code 分支（非 APIError 但带状态码的业务异常）。"""
        import http_api

        _install(monkeypatch, hub)

        class _HttpErr(Exception):
            status_code = 404
            detail = "gone-ish"

        async def _boom(task_id: str, _user: Any = None) -> Any:
            raise _HttpErr()

        monkeypatch.setattr(http_api, "get_task", _boom)
        result = await http_api.handle_http("/ext/task_service/tasks/x", "GET", "", {}, None)
        assert result["data"]["status"] == 404
        payload = json.loads(base64.b64decode(result["data"]["body"]).decode("utf-8"))
        assert payload == {"detail": "gone-ish"}


# ── 读路径运行期治愈挂账（丢事件对账，2026-11-22 审查立项）──────────────
#
# 盲区：事件随写（主路径）与启动对账（兜底）之间的运行期窗口——订阅处理器
# 能力句柄缺席丢事件/热重载窗口/总线故障。前端任务列表读取即对账（判据单源
# = reconcile.runtime_heal_plan），不等内核重启。


def _heal_diverged_row() -> dict[str, Any]:
    """投影未决 × 簿记 failed（llm_fail_loop 署名）的分歧行。"""
    return {
        "pipeline_id": "p-heal",
        "task.id": "p-heal",
        "task.goal": "写周报",
        "task.status": "running",
        "lineage.origin.kind": "root",
        "run_status": "failed",
        "run_stop_reason": "llm_fail_loop",
        "run_ended_at": "2026-11-21T18:33:17+00:00",
    }


async def test_list_tasks_state_heals_divergence_on_read(monkeypatch, hub):
    """list 读路径挂账：读取即补随写（死因引用透传）+ 本次响应直接反映治愈后
    状态（行内就地一致，无需二次拉取）。"""
    import http_api  # noqa: PLC0415 — 平铺模块懒导入（本文件既有口径）

    _install(monkeypatch, hub)
    _seed_state(hub, [_heal_diverged_row()])
    hub._responses["pipeline-state"]["update"] = {"status": "updated"}
    resp = await http_api.list_tasks()
    assert resp.total == 1
    assert resp.items[0].status == "failed", "本次拉取即见治愈后状态"
    updates = [p for m, p in hub.handles["pipeline-state"].calls if m == "update"]
    assert any(
        p.get("pipeline_id") == "p-heal"
        and p.get("fields", {}).get("task.failure_class") == "run_stopped"
        and p.get("fields", {}).get("task.status") == "failed"
        for p in updates
    ), "读取即对账：补随写带死因引用（llm_fail_loop 署名透传）"


async def test_list_tasks_state_heal_write_failure_degrades(monkeypatch, hub):
    """治愈写面故障（fake update 未预置 → KeyError）→ 执行器内部降级留痕，
    列表照常返回；写失败行本次按原投影返回，下次读取重试。"""
    import http_api  # noqa: PLC0415 — 平铺模块懒导入（本文件既有口径）

    _install(monkeypatch, hub)
    _seed_state(hub, [_heal_diverged_row()])
    resp = await http_api.list_tasks()
    assert resp.total == 1
    assert resp.items[0].status == "running", "写失败行本次按原投影返回"


async def test_list_tasks_state_heal_executor_crash_degrades(monkeypatch, hub):
    """治愈执行器自身异常（编程缺陷面）→ 外层降级跳过，列表不阻断。"""
    import http_api  # noqa: PLC0415 — 平铺模块懒导入（本文件既有口径）

    import http_api  # noqa: PLC0415 — 平铺模块懒导入（本文件既有口径）

    _install(monkeypatch, hub)
    _seed_state(hub, [_heal_diverged_row()])

    async def _boom(cap, rows):
        raise RuntimeError("executor down")

    import reconcile as _rec

    monkeypatch.setattr(_rec, "reconcile_runtime_rows", _boom)
    resp = await http_api.list_tasks()
    assert resp.total == 1, "外层降级兜住，列表照常返回"


class TestPipelinesDomain:
    """pipelines 域（任意形态行含会话管道）：面板行级删除/暂停/恢复的 HTTP 面。

    主判据（2026-11-22 面板按钮一致性修复）：session 行（无任务面）此前全状态
    无管理入口——本域按 pipeline_id 直调内核能力，不做任务字段存在性要求。
    """

    async def test_delete_session_pipeline_without_task_face(self, monkeypatch, hub):
        """会话管道行（state 无任务字段）删除成功并落到内核 delete_pipeline。

        与 delete_task 的行为分野：delete_task 要求 state 行含任务字段（缺 →
        404），本域不要求——播种空 state（无任何行）仍删除成功，证明 session
        行（会话主管道/孤儿管道）可用。
        """
        _seed_state(hub, [])  # state 面为空 = 无任务管道行（纯会话管道形态）
        hub._responses["pipeline-executor"] = {"delete_pipeline": {"status": "deleted"}}
        resp = await _http(monkeypatch, hub, "/ext/task_service/pipelines/sess-pipe-1",
                           method="DELETE")
        assert resp["status"] == 200
        assert resp["payload"]["message"] == "管道已删除"
        calls = hub.handles["pipeline-executor"].calls
        assert ("delete_pipeline", {"pipeline_id": "sess-pipe-1"}) in calls

    async def test_delete_task_shaped_pipeline_same_domain(self, monkeypatch, hub):
        """任务形态管道 id 走同域同样成功（同一内核能力，两条链路一个出口）。"""
        hub._responses["pipeline-executor"] = {"delete_pipeline": {"status": "deleted"}}
        resp = await _http(monkeypatch, hub, "/ext/task_service/pipelines/task-pipe-9",
                           method="DELETE")
        assert resp["status"] == 200
        assert hub.handles["pipeline-executor"].calls == [
            ("delete_pipeline", {"pipeline_id": "task-pipe-9"}),
        ]

    async def test_pause_pipeline_calls_suspend(self, monkeypatch, hub):
        """暂停管道 = suspend_pipeline（running 与终态同参数面，内核幂等）。"""
        hub._responses["pipeline-executor"] = {
            "suspend_pipeline": {"status": "suspended", "pipeline_id": "p-1", "run_id": "r-1"},
        }
        resp = await _http(monkeypatch, hub, "/ext/task_service/pipelines/p-1/pause",
                           method="POST")
        assert resp["status"] == 200
        assert resp["payload"]["success"] is True
        assert hub.handles["pipeline-executor"].calls == [
            ("suspend_pipeline", {"pipeline_id": "p-1"}),
        ]

    async def test_resume_pipeline_calls_resume(self, monkeypatch, hub):
        """恢复管道 = resume_pipeline（续跑轮簿记由内核按 run 状态三分）。"""
        hub._responses["pipeline-executor"] = {
            "resume_pipeline": {"status": "resumed", "pipeline_id": "p-2", "run_id": "r-2",
                                 "dispatched": True},
        }
        resp = await _http(monkeypatch, hub, "/ext/task_service/pipelines/p-2/resume",
                           method="POST")
        assert resp["status"] == 200
        assert resp["payload"]["success"] is True
        assert hub.handles["pipeline-executor"].calls == [
            ("resume_pipeline", {"pipeline_id": "p-2"}),
        ]

    async def test_resume_orphan_pipeline_409_not_silent(self, monkeypatch, hub):
        """孤儿/伪造 id 被内核拒绝：如实转 409，不静默吞掉（降级提示语义）。"""
        import http_api as http_api_mod

        class _RejectingHandle:
            async def call(self, method, params, timeout=None):
                raise RuntimeError(
                    "resume_pipeline 的 pipeline_id 不属于任何会话：孤儿或伪造 id，拒绝派发"
                )

        monkeypatch.setattr(http_api_mod._caps, "get_capability", lambda _name: _RejectingHandle())
        result = await http_api_mod.handle_http(
            "/ext/task_service/pipelines/orphan-1/resume", "POST", "", {}, None,
        )
        assert result.get("success") is True
        payload = json.loads(base64.b64decode(result["data"]["body"]).decode("utf-8"))
        # HTTP 状态在响应信封（data.status），payload 体只含 {"detail": ...}
        assert result["data"]["status"] == 409
        # _http_exc_response 形状：APIError message 进 detail（str(exc) = message）
        assert "拒绝" in str(payload.get("detail"))

    async def test_unknown_pipeline_subroute_falls_through_404(self, monkeypatch, hub):
        """未声明的子路由（如 /{id}/other）不落入 pipelines 域 → 404。"""
        resp = await _http(monkeypatch, hub, "/ext/task_service/pipelines/p-1/other",
                           method="POST")
        assert resp["status"] == 404


# ── 任务列表读面：结束时刻出口 + 面板全量窗口（任务管理面板耗时/全量显示修复）──
#
# 耗时口径：面板任务行耗时 = 任务结束时刻 − 任务创建时刻（已结束定格，不随
# 拉取时刻增长）。此前任务行只出口 created_at——结束时刻在聚合行组装时丢失
# （updated_at 恒空串）→ 面板按「现在 − 创建」无限累加。
# 全量窗口：面板要持有服务端全部任务（任务行 = 面板任务面权威源），此前单次
# 上限 100 → 窗口外任务行整行丢失任务面。


def _listed_task_row(pid: str, status: str = "running", **extra: Any) -> dict[str, Any]:
    """任务管道 state 聚合行（task.* 自身声明；extra = run 簿记/终态注记键）。"""
    return {
        "pipeline_id": pid,
        "task.id": pid,
        "task.goal": f"任务 {pid}",
        "task.status": status,
        "task.created_at": "2026-10-14T21:50:00+00:00",
        **extra,
    }


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        # 任务域终态随写的结束时刻在场 → 原值（簿记时刻不抢）
        (
            _listed_task_row(
                "p-task-note",
                "completed",
                **{
                    "task.ended_at": "2026-10-14T21:59:32+00:00",
                    "run_status": "completed",
                    "run_ended_at": "2026-10-14T22:00:00+00:00",
                },
            ),
            "2026-10-14T21:59:32+00:00",
        ),
        # 用户停止 = 暂停放那里：停止时刻随写在场、运行簿记为挂起 → 仍取任务域注记
        # （挂起不是「在飞」，注记不作废）
        (
            _listed_task_row(
                "p-stopped-note",
                "stopped",
                **{"task.ended_at": "2026-10-14T21:55:00+00:00", "run_status": "suspended"},
            ),
            "2026-10-14T21:55:00+00:00",
        ),
        # 结束注记缺失（旧行空串）× 运行簿记终态 → 回退簿记终态时刻
        (
            _listed_task_row(
                "p-fallback-failed",
                "failed",
                **{
                    "task.ended_at": "",
                    "run_status": "failed",
                    "run_ended_at": "2026-10-14T22:00:00+00:00",
                },
            ),
            "2026-10-14T22:00:00+00:00",
        ),
        (
            _listed_task_row(
                "p-fallback-cancelled",
                "stopped",
                run_status="cancelled",
                run_ended_at="2026-10-14T22:00:00+00:00",
            ),
            "2026-10-14T22:00:00+00:00",
        ),
        # 运行在飞 → 未结束：上一轮注记（任务域/簿记）都不作数
        (
            _listed_task_row(
                "p-rerun",
                "stopped",
                **{
                    "task.ended_at": "2026-10-13T09:00:00+00:00",
                    "run_status": "running",
                    "run_ended_at": "2026-10-13T09:00:00+00:00",
                },
            ),
            "",
        ),
        # 未决投影 × 残留注记（复位丢写的分歧形态）→ 未决即未结束，注记不作终点
        (
            _listed_task_row(
                "p-undecided-note",
                "running",
                **{"task.ended_at": "2026-10-13T09:00:00+00:00"},
            ),
            "",
        ),
        # 任务域真终态 × run 在飞（僵尸续跑形态）：任务域裁决权威，在飞不推翻已结束
        (
            _listed_task_row(
                "p-zombie",
                "completed",
                **{"task.ended_at": "2026-10-14T21:59:32+00:00", "run_status": "running"},
            ),
            "2026-10-14T21:59:32+00:00",
        ),
        # 非终态运行（挂起）× 无任务域结束时刻 → 未结束（非终态行上的簿记残留不采信）
        (
            _listed_task_row(
                "p-drained",
                "stopped",
                run_status="suspended",
                run_ended_at="2026-10-13T09:00:00+00:00",
            ),
            "",
        ),
        (_listed_task_row("p-never-started", "running"), ""),
    ],
)
def test_task_end_time_prefers_task_note_then_terminal_run_bookkeeping(row, expected):
    """任务结束时刻：任务域注记优先 → 运行终态簿记时刻回退；运行在飞恒未结束。"""
    import http_api  # noqa: PLC0415 — 平铺模块懒导入（本文件既有口径）

    assert http_api.derive_task_ended_at(row) == expected


async def test_list_tasks_rows_carry_end_time_next_to_created(monkeypatch, hub):
    """列表行出口结束时刻（与创建时刻并列）：已结束行带值，在飞行为空串。"""
    import http_api  # noqa: PLC0415 — 平铺模块懒导入（本文件既有口径）

    _install(monkeypatch, hub)
    _seed_state(
        hub,
        [
            _listed_task_row(
                "p-done",
                "completed",
                **{"task.ended_at": "2026-10-14T21:59:32+00:00", "run_status": "completed"},
            ),
            _listed_task_row("p-live", "running", run_status="running"),
        ],
    )
    resp = await http_api.list_tasks()
    by_id = {t.id: t for t in resp.items}
    assert by_id["p-done"].created_at == "2026-10-14T21:50:00+00:00"
    assert by_id["p-done"].ended_at == "2026-10-14T21:59:32+00:00"
    assert by_id["p-live"].ended_at == ""


async def test_get_task_carries_same_end_time_as_list(monkeypatch, hub):
    """详情与列表同源：同一任务的结束时刻两读面一致。"""
    _install(monkeypatch, hub)
    _seed_state(
        hub,
        [
            _listed_task_row(
                "p-done",
                "failed",
                run_status="failed",
                run_ended_at="2026-10-14T22:00:00+00:00",
                **{"task.submitted_by": "u-1"},
            ),
        ],
    )
    headers = {"Authorization": f"Bearer {_make_token('u-1')}"}
    resp = await _http(monkeypatch, hub, "/ext/task_service/tasks/p-done", headers=headers)
    assert resp["status"] == 200
    assert resp["payload"]["ended_at"] == "2026-10-14T22:00:00+00:00"


async def test_list_tasks_serves_panel_window_in_one_call(monkeypatch, hub):
    """面板全量窗口：150 条任务单次调用取全（此前上限 100 → 第 101 条起 400）。"""
    import http_api  # noqa: PLC0415 — 平铺模块懒导入（本文件既有口径）

    _install(monkeypatch, hub)
    _seed_state(hub, [_listed_task_row(f"p-{i:04d}", "completed") for i in range(150)])
    resp = await http_api.list_tasks(limit=150)
    assert resp.total == 150
    assert len(resp.items) == 150
    assert {t.id for t in resp.items} == {f"p-{i:04d}" for i in range(150)}


async def test_list_tasks_pages_past_single_call_cap_without_gap_or_overlap(monkeypatch, hub):
    """超出单次上限：余页经 offset 取齐（total 恒为全量数，两页不重不漏）。"""
    import http_api  # noqa: PLC0415 — 平铺模块懒导入（本文件既有口径）

    cap = 1000
    total = cap + 5
    _install(monkeypatch, hub)
    _seed_state(hub, [_listed_task_row(f"p-{i:05d}", "completed") for i in range(total)])
    first = await http_api.list_tasks(limit=cap)
    rest = await http_api.list_tasks(limit=cap, skip=cap)
    assert first.total == total
    assert len(first.items) == cap
    assert rest.total == total
    assert len(rest.items) == total - cap
    ids = [t.id for t in first.items] + [t.id for t in rest.items]
    assert len(ids) == len(set(ids)), "两页不重"
    assert len(ids) == total, "两页不漏"


async def test_list_tasks_still_rejects_limit_above_cap(monkeypatch, hub):
    """窗口放大不废越界校验：上限之上仍 400。"""
    import http_api  # noqa: PLC0415 — 平铺模块懒导入（本文件既有口径）

    _install(monkeypatch, hub)
    with pytest.raises(http_api.APIError) as excinfo:
        await http_api.list_tasks(limit=1001)
    assert excinfo.value.status_code == 400


def test_manifest_exports_run_ended_at_for_end_time_fallback():
    """结束时刻回退读 ``run_ended_at``：该键不在内核摘要基线出口，须由本插件
    manifest 声明——未声明 = 摘要行恒缺该键，回退永不命中。"""
    manifest = json.loads((_PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
    assert "run_ended_at" in manifest["export_fields"]

class TestResumeErrorClassification:
    """resume 异常分级回归锁（审查问题 3）：内核显式拒绝→409 语义冲突；
    基础设施故障→500 可重试区间（与 delete/pause 口径一致）。"""

    async def test_resume_infra_failure_maps_500_not_409(self, monkeypatch, hub):
        """基础设施故障（非内核显式拒绝）转 500——可重试区间，与 delete/pause 口径一致。"""
        import http_api as http_api_mod

        class _InfraFailHandle:
            async def call(self, method, params, timeout=None):
                raise RuntimeError("resume_pipeline disabled: kernel store not injected")

        monkeypatch.setattr(http_api_mod._caps, "get_capability", lambda _name: _InfraFailHandle())
        result = await http_api_mod.handle_http(
            "/ext/task_service/pipelines/p-infra/resume", "POST", "", {}, None,
        )
        assert result.get("success") is True
        payload = json.loads(base64.b64decode(result["data"]["body"]).decode("utf-8"))
        assert result["data"]["status"] == 500
        assert "管道恢复失败" in str(payload.get("detail"))
