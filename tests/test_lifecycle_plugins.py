# @feature: FP-0.2.一 插件协议（生命周期插件） | @ci: python-coverage
"""workspace_lifecycle / environment_lifecycle 插件测试。

验证（多循环体 init/exit 分发）：
1. workspace_lifecycle init：消费 execution_context.workspace → 写 state.workspace/
   project_root/ws_meta；幂等（已有 workspace 跳过）；无声明零产出
2. workspace_lifecycle exit：收尾占位（workspace_finalized）
3. environment_lifecycle init：消费 execution_context.isolation → 写 environment_basis
4. environment_lifecycle exit：释放占位（environment_released）
5. main 循环体：两插件均零产出

[来源: 任务提交参数解耦设计（生命周期插件）]
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_SHARED_DIR = Path(__file__).resolve().parent.parent / "plugins" / "shared"
_WORKSPACE_DIR = _SHARED_DIR / "workspace_lifecycle"
_ENV_DIR = _SHARED_DIR / "environment_lifecycle"

# 插件目录随同入 path：plugin.py 惰性消费插件内模块（workspace_lifecycle/
# tree_anchor 等，按路径装载面契约不挑装载方 sys.path）
for _d in (_SHARED_DIR, _WORKSPACE_DIR, _ENV_DIR):
    if str(_d) not in sys.path:
        sys.path.insert(0, str(_d))


def _load_plugin(dirpath: Path, modname: str):
    spec = importlib.util.spec_from_file_location(modname, dirpath / "plugin.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def plugins():
    from _libs.pipeline_base.plugin import PluginContext  # noqa: PLC0415

    ws_mod = _load_plugin(_WORKSPACE_DIR, "ws_lc_test_mod")
    env_mod = _load_plugin(_ENV_DIR, "env_lc_test_mod")
    return {
        "ws": ws_mod.WorkspaceLifecyclePlugin(),
        "ws_mod": ws_mod,
        "env": env_mod.EnvironmentLifecyclePlugin(),
        "ctx_factory": lambda state: PluginContext(state=state),
    }


@pytest.mark.asyncio
async def test_workspace_init_resolves_from_execution_context(plugins):
    """init：从 execution_context.workspace 解析工作空间写入 state。"""
    result = await plugins["ws"].execute(
        plugins["ctx_factory"](
            {
                "current_phase": "init",
                "execution_context": {
                    "workspace": {"source_path": "D:/proj/x", "mode": "plain"}
                },
            }
        )
    )
    updates = result.state_updates
    assert updates["workspace"] == "D:/proj/x"
    assert updates["ws_meta"]["mode"] == "plain"
    assert updates["ws_meta"]["path"] == "D:/proj/x"
    # project_root 语义 = 实际项目目录，工作区路径不再伪装写它（工作区由
    # workspace/ws_meta.path 独立承载，tool_args_inject 工具锚点只认 workspace）
    assert "project_root" not in updates


@pytest.mark.asyncio
async def test_workspace_init_idempotent(plugins, tmp_path):
    """init：state 已有 workspace 且目录真实存在时跳过创建（恢复/复用幂等）。

    跳过创建仍会自愈补全主会话域坐标键 ws_meta（ebc6075d8：历史会话
    坐标未入投影时跨 run 冷恢复读不到；坐标已在 = 零产出）。
    目录缺失不跳过（落空即重建，598b4ad4 空壳防护）——见 rebuild 用例。
    """
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir(parents=True)
    result = await plugins["ws"].execute(
        plugins["ctx_factory"](
            {
                "current_phase": "init",
                "workspace": str(ws_dir),
                "execution_context": {
                    "workspace": {"source_path": "D:/proj/x", "mode": "worktree"}
                },
            }
        )
    )
    updates = result.state_updates
    assert set(updates) == {"ws_meta"}, "跳过创建只允许自愈坐标键，不重复解析 workspace"
    assert updates["ws_meta"]["mode"] == "worktree"
    assert updates["ws_meta"]["path"] == str(ws_dir)


@pytest.mark.asyncio
async def test_workspace_init_rebuilds_when_workspace_dir_missing(plugins):
    """init：state 有 workspace 键但目录不存在 → 不跳过，落空即重建（空壳防护）。

    续跑轮踩在被外部清理的空壳上曾致产出丢失——重建语义由本用例钉住。
    用全新插件实例（隔离 _get_manager 缓存等实例态，防污染同模块后续用例）。
    """
    ws_mod = plugins["ws_mod"]
    ws = ws_mod.WorkspaceLifecyclePlugin()

    class _OkManager:
        def on_task_start(
            self, task_id: str, workspace: str, task_data: dict, mode_packages: list | None = None
        ) -> dict:
            return {"mode": "plain", "path": workspace, "task_id": task_id}

    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(ws, "_get_manager", lambda base_path_hint=None: _OkManager())
        result = await ws.execute(
            plugins["ctx_factory"](
                {
                    "current_phase": "init",
                    "task.id": "task_rebuild_1",
                    "workspace": "D:/nonexistent/ghost-ws",
                    "execution_context": {
                        "workspace": {"source_path": "D:/nonexistent/ghost-ws", "mode": "plain"}
                    },
                }
            )
        )
    finally:
        monkeypatch.undo()
    assert result.error is None
    assert result.state_updates.get("workspace") == "D:/nonexistent/ghost-ws", (
        "目录缺失必须走重建路径重新落 workspace，而非静默跳过"
    )


@pytest.mark.asyncio
async def test_workspace_init_main_session_gets_workspace_root(plugins, monkeypatch, tmp_path):
    """init：主会话（无 task.id、无显式工作区）工作区 = 配置的工作空间根。

    仓库根不得作为会话工作区（agent 读写面不得触及项目源码树）；skills
    快照由 manager.on_session_start 同步到工作区根，skills/... 相对路径
    在工作区内解析（与任务管道同一复制例程）。
    """
    import tests._isolation_path  # noqa: F401  （system/isolation 目录入 sys.path）
    import isolation.workspace as ws_mod

    monkeypatch.setattr(ws_mod, "get_workspace_base_dir", lambda: tmp_path)
    monkeypatch.setattr(ws_mod, "find_project_root", lambda: tmp_path)

    result = await plugins["ws"].execute(
        plugins["ctx_factory"]({"current_phase": "init", "session_id": "thread-abc123"})
    )
    updates = result.state_updates
    expected = str(tmp_path / "sessions" / "abc123")
    assert updates["workspace"] == expected
    assert updates["ws_meta"]["mode"] == "plain"
    assert updates["ws_meta"]["session_id"] == "abc123"
    # 主会话不写 project_root（语义 = 实际项目目录，防会话目录伪装成项目目录）
    assert "project_root" not in updates


@pytest.mark.asyncio
async def test_workspace_init_main_session_key_fallback_and_sanitized(plugins, monkeypatch, tmp_path):
    """会话键：session_id 缺省回退 pipeline_id；不安全字符清洗；全空回退 default。"""
    import tests._isolation_path  # noqa: F401
    import isolation.workspace as ws_mod

    monkeypatch.setattr(ws_mod, "get_workspace_base_dir", lambda: tmp_path)
    monkeypatch.setattr(ws_mod, "find_project_root", lambda: tmp_path)

    r1 = await plugins["ws"].execute(
        plugins["ctx_factory"]({"current_phase": "init", "pipeline_id": "pipe-xyz"})
    )
    assert r1.state_updates["workspace"] == str(tmp_path / "sessions" / "pipexyz")

    r2 = await plugins["ws"].execute(
        plugins["ctx_factory"]({"current_phase": "init", "session_id": "../escape"})
    )
    assert r2.state_updates["workspace"] == str(tmp_path / "sessions" / "escape")

    r3 = await plugins["ws"].execute(plugins["ctx_factory"]({"current_phase": "init"}))
    assert r3.state_updates["workspace"] == str(tmp_path / "sessions" / "default")


async def test_workspace_init_main_session_syncs_skills_via_manager(
    plugins, monkeypatch, tmp_path,
) -> None:
    """init：manager 可用时 skills 同步到会话工作区根（复制源 = 项目根 skills/）。"""
    import tests._isolation_path  # noqa: F401
    import isolation.workspace as ws_mod
    from isolation.workspace_lifecycle import WorkspaceLifecycleManager

    monkeypatch.setattr(ws_mod, "get_workspace_base_dir", lambda: tmp_path)
    monkeypatch.setattr(ws_mod, "find_project_root", lambda: tmp_path)
    repo_skills = tmp_path / "_repo" / "skills"
    (repo_skills / "skill-demo").mkdir(parents=True)
    (repo_skills / "skill-demo" / "SKILL.md").write_text("demo", encoding="utf-8")
    manager = WorkspaceLifecycleManager(
        resource_merge=None,
        config={},
        task_tree=None,
        ws_meta_store={},
        base_path=str(tmp_path / "_repo"),
        mode_skill_sources=[],  # 钉空包源 = 仅仓根单源（本用例断言的就是仓根源同步）
    )
    monkeypatch.setattr(
        type(plugins["ws"]), "_get_manager", lambda self, base_path_hint=None: manager
    )

    result = await plugins["ws"].execute(
        plugins["ctx_factory"]({"current_phase": "init", "session_id": "thread-abc"})
    )
    ws_dir = tmp_path / "sessions" / "abc"
    assert result.state_updates["workspace"] == str(ws_dir)
    # 删值实验对照：manager 同步把源技能带进会话工作区
    synced = ws_dir / "skills" / "skill-demo" / "SKILL.md"
    assert synced.read_text(encoding="utf-8") == "demo"
    # 增量幂等：改源后重跑不同步已存在技能（已有技能保持原样）
    (repo_skills / "skill-demo" / "SKILL.md").write_text("changed", encoding="utf-8")
    await plugins["ws"].execute(
        plugins["ctx_factory"](
            {"current_phase": "init", "session_id": "thread-abc", "workspace": str(ws_dir)}
        )
    )
    assert synced.read_text(encoding="utf-8") == "demo"


async def test_workspace_init_main_session_degrades_without_manager(plugins, monkeypatch, tmp_path):
    """init：manager 不可用时降级为纯解析（工作区三件套仍写入，无 skills 同步）。"""
    import tests._isolation_path  # noqa: F401
    import isolation.workspace as ws_mod

    monkeypatch.setattr(ws_mod, "get_workspace_base_dir", lambda: tmp_path)
    monkeypatch.setattr(ws_mod, "find_project_root", lambda: tmp_path)
    monkeypatch.setattr(
        type(plugins["ws"]), "_get_manager", lambda self, base_path_hint=None: None
    )

    result = await plugins["ws"].execute(
        plugins["ctx_factory"]({"current_phase": "init", "session_id": "thread-abc"})
    )
    updates = result.state_updates
    ws_dir = tmp_path / "sessions" / "abc"
    assert updates["workspace"] == str(ws_dir)
    assert not (ws_dir / "skills").exists()


async def test_workspace_init_main_session_project_root_idempotent(plugins, tmp_path):
    """init：主会话 state 已有 workspace（目录真实存在）时不重复解析（顶部幂等短路）。

    短路仍自愈补全会话域坐标键（无 execution_context → mode 缺省 plain，ebc6075d8）。
    """
    ws_dir = tmp_path / "already" / "set"
    ws_dir.mkdir(parents=True)
    result = await plugins["ws"].execute(
        plugins["ctx_factory"]({"current_phase": "init", "workspace": str(ws_dir)})
    )
    updates = result.state_updates
    assert set(updates) == {"ws_meta"}, "短路只允许自愈坐标键"
    assert updates["ws_meta"]["mode"] == "plain"
    assert updates["ws_meta"]["path"] == str(ws_dir)


async def test_workspace_init_task_without_ws_declaration_unchanged(plugins):
    """init：有 task.id 但无 workspace 声明 → 走既有默认工作区创建
    （workspace 三件套），不得回落成主会话工作区根。"""
    result = await plugins["ws"].execute(
        plugins["ctx_factory"](
            {
                "current_phase": "init",
                "task.id": "t1",
                "execution_context": {"workspace": {"explicit": False, "mode": "", "source_path": ""}},
            }
        )
    )
    updates = result.state_updates
    assert "workspace" in updates, "任务管道必须创建任务工作区"
    assert updates.get("workspace") != ""


@pytest.mark.asyncio
async def test_workspace_init_task_mirrors_task_ws_meta(plugins, monkeypatch):
    """init：任务管道创建成功后经 task.* 写面镜像 task.ws_meta（运行中即时可见）。

    task_evaluate 合并门控等运行中读面依赖该镜像——state_updates 的 ws_meta 键
    随引擎回写快照有延迟，update 写直入注册表即时可见。
    """
    ws_mod = plugins["ws_mod"]
    ws = plugins["ws"]

    class _OkManager:
        def on_task_start(
            self, task_id: str, workspace: str, task_data: dict, mode_packages: list | None = None
        ) -> dict:
            return {"mode": "plain", "path": workspace, "task_id": task_id}

    monkeypatch.setattr(ws, "_get_manager", lambda base_path_hint=None: _OkManager())
    writes: list[tuple[str, dict[str, Any]]] = []

    async def _writer(pid: str, fields: dict) -> None:
        writes.append((pid, fields))

    monkeypatch.setattr(ws_mod, "_task_state_writer", _writer)
    try:
        result = await ws.execute(
            plugins["ctx_factory"](
                {
                    "current_phase": "init",
                    "task.id": "task_mirror_1",
                    "execution_context": {
                        "workspace": {"source_path": "D:/proj/x", "mode": "plain"}
                    },
                }
            )
        )
    finally:
        ws_mod._task_state_writer = None
    assert result.error is None
    assert writes == [("task_mirror_1", {"task.ws_meta": {"mode": "plain", "path": "D:/proj/x", "task_id": "task_mirror_1"}})]
    assert result.state_updates["task.ws_meta"]["path"] == "D:/proj/x"


@pytest.mark.asyncio
async def test_workspace_init_task_mirror_failure_not_blocking(plugins, monkeypatch, caplog):
    """init：task.ws_meta 镜像写失败 → ERROR 留痕但不阻断 init（主创建已成功）。"""
    ws_mod = plugins["ws_mod"]
    ws = plugins["ws"]

    class _OkManager:
        def on_task_start(
            self, task_id: str, workspace: str, task_data: dict, mode_packages: list | None = None
        ) -> dict:
            return {"mode": "plain", "path": workspace, "task_id": task_id}

    monkeypatch.setattr(ws, "_get_manager", lambda base_path_hint=None: _OkManager())

    async def _boom(pid: str, fields: dict) -> None:
        raise RuntimeError("写面故障")

    monkeypatch.setattr(ws_mod, "_task_state_writer", _boom)
    try:
        with caplog.at_level("ERROR"):
            result = await ws.execute(
                plugins["ctx_factory"](
                    {
                        "current_phase": "init",
                        "task.id": "task_mirror_2",
                        "execution_context": {
                            "workspace": {"source_path": "D:/proj/x", "mode": "plain"}
                        },
                    }
                )
            )
    finally:
        ws_mod._task_state_writer = None
    assert result.error is None, "镜像失败不阻断已成功的主创建"
    assert result.state_updates["task.ws_meta"]["path"] == "D:/proj/x"
    assert "task.ws_meta 创建写失败" in caplog.text


@pytest.mark.asyncio
async def test_workspace_skip_branch_mirrors_inherited_ws_meta(plugins, monkeypatch, tmp_path):
    """init 幂等短路（workspace 已就位）也必须补写 task.ws_meta 镜像。

    继承型子任务 workspace 由出生契约预置，短路绕过服务创建路径的镜像块；
    缺镜像时 task_evaluate 合并门控运行中三路读空，fail-closed 误杀评估。
    镜像内容与 _start_subtask 继承分支同形（mode=shared，不透传父模式）。
    """
    ws_mod = plugins["ws_mod"]
    ws = plugins["ws"]
    ws_dir = tmp_path / "sessions" / "thread-a"
    ws_dir.mkdir(parents=True)

    writes: list[tuple[str, dict[str, Any]]] = []

    async def _writer(pid: str, fields: dict) -> None:
        writes.append((pid, fields))

    monkeypatch.setattr(ws_mod, "_task_state_writer", _writer)
    try:
        result = await ws.execute(
            plugins["ctx_factory"](
                {
                    "current_phase": "init",
                    "task.id": "task_skip_1",
                    "workspace": str(ws_dir),
                    "lineage.parent_ws_meta": {
                        "mode": "plain",
                        "path": str(ws_dir),
                        "session_id": "thread-a",
                    },
                }
            )
        )
    finally:
        ws_mod._task_state_writer = None
    assert result.error is None
    assert result.state_updates == {}, "幂等短路不产生 state_updates"
    assert writes == [
        (
            "task_skip_1",
            {
                "task.ws_meta": {
                    "mode": "shared",
                    "path": str(ws_dir),
                    "parent_workspace": str(ws_dir),
                    "project_root": "",
                }
            },
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state_extra",
    [
        {},  # 主会话：无 task 身份，不镜像
        {"task.id": "task_skip_2"},  # 出生契约无父链坐标：不虚构 plain
    ],
)
async def test_workspace_skip_branch_without_coordinates_no_mirror(plugins, monkeypatch, tmp_path, state_extra):
    """无 task 身份或无出生契约坐标 → 不补写任务域镜像（虚构 plain 会误放行真 worktree）。

    主会话分支（无 task 身份）跳过创建时仍自愈会话域坐标键（ebc6075d8）；
    任务管道分支两域都不写。
    """
    ws_mod = plugins["ws_mod"]
    ws = plugins["ws"]
    ws_dir = tmp_path / "wsx"
    ws_dir.mkdir(parents=True)

    writes: list[tuple[str, dict[str, Any]]] = []

    async def _writer(pid: str, fields: dict) -> None:
        writes.append((pid, fields))

    monkeypatch.setattr(ws_mod, "_task_state_writer", _writer)
    try:
        result = await ws.execute(
            plugins["ctx_factory"](
                {"current_phase": "init", "workspace": str(ws_dir), **state_extra}
            )
        )
    finally:
        ws_mod._task_state_writer = None
    assert result.error is None
    if state_extra:
        # 任务管道：无父链坐标不虚构，也不写会话域键（两域互斥）
        assert result.state_updates == {}
    else:
        # 主会话：跳过创建仍自愈会话域坐标键
        assert set(result.state_updates) == {"ws_meta"}
        assert result.state_updates["ws_meta"]["path"] == str(ws_dir)
    assert writes == [], "无出生契约坐标不得补写任务域镜像"


@pytest.mark.asyncio
async def test_workspace_skip_branch_mirror_idempotent_when_present(
    plugins, monkeypatch, tmp_path
):
    """state 已有 task.ws_meta/ws_meta 且 workspace 目录真实在位（恢复场景）
    → 不重复补写。workspace 路径必须真实存在——指向不存在目录会被判为
    被外部清理的落空坐标而重建（598b4ad4 防静默跳过），非本用例面。"""
    ws_mod = plugins["ws_mod"]
    ws = plugins["ws"]

    real_ws = tmp_path / "ws" / "y"
    real_wt = tmp_path / "wt"
    real_ws.mkdir(parents=True)
    real_wt.mkdir()

    writes: list[tuple[str, dict[str, Any]]] = []

    async def _writer(pid: str, fields: dict) -> None:
        writes.append((pid, fields))

    monkeypatch.setattr(ws_mod, "_task_state_writer", _writer)
    try:
        result = await ws.execute(
            plugins["ctx_factory"](
                {
                    "current_phase": "init",
                    "task.id": "task_skip_3",
                    "workspace": str(real_ws),
                    "task.ws_meta": {"mode": "worktree", "path": str(real_wt)},
                }
            )
        )
    finally:
        ws_mod._task_state_writer = None
    assert result.error is None
    assert writes == []


@pytest.mark.asyncio
async def test_workspace_skip_branch_mirror_failure_not_blocking(plugins, monkeypatch, caplog, tmp_path):
    """短路分支镜像写失败 → ERROR 留痕不阻断（跳过创建本身已成功）。"""
    ws_mod = plugins["ws_mod"]
    ws = plugins["ws"]
    ws_dir = tmp_path / "wsz"
    ws_dir.mkdir(parents=True)

    async def _boom(pid: str, fields: dict) -> None:
        raise RuntimeError("写面故障")

    monkeypatch.setattr(ws_mod, "_task_state_writer", _boom)
    try:
        with caplog.at_level("ERROR"):
            result = await ws.execute(
                plugins["ctx_factory"](
                    {
                        "current_phase": "init",
                        "task.id": "task_skip_4",
                        "workspace": str(ws_dir),
                        "lineage.parent_ws_meta": {"mode": "plain", "path": str(ws_dir)},
                    }
                )
            )
    finally:
        ws_mod._task_state_writer = None
    assert result.error is None
    assert result.state_updates == {}
    assert "task.ws_meta 补全写失败" in caplog.text


@pytest.mark.asyncio
async def test_workspace_skip_branch_mirror_writer_unbound(plugins, monkeypatch, caplog, tmp_path):
    """task_state_writer 未绑定（sidecar 裸插件进程）→ WARNING 留痕，不崩不落键。"""
    ws_mod = plugins["ws_mod"]
    ws = plugins["ws"]
    ws_dir = tmp_path / "wsw"
    ws_dir.mkdir(parents=True)

    monkeypatch.setattr(ws_mod, "_task_state_writer", None)
    with caplog.at_level("WARNING"):
        result = await ws.execute(
            plugins["ctx_factory"](
                {
                    "current_phase": "init",
                    "task.id": "task_skip_5",
                    "workspace": str(ws_dir),
                    "lineage.parent_ws_meta": {"mode": "plain", "path": str(ws_dir)},
                }
            )
        )
    assert result.error is None
    assert result.state_updates == {}
    assert "task_state_writer 未绑定，task.ws_meta 补全跳过" in caplog.text


@pytest.mark.asyncio
async def test_workspace_init_task_service_down_errors_without_fallback(plugins, monkeypatch, tmp_path):
    """init（任务管道 + 服务不可用）→ 显式报错，无降级、不落占位目录。

    2026-08-28 去降级：原"服务不可用 → worktree 回退占位目录/plain 源路径"
    分支删除——假工作空间裸奔会让任务产出与合并门控全部失真，失败必须
    显式可见（PluginResult.error，引擎记入 _plugin_errors 可见面）。
    """
    import tests._isolation_path  # noqa: F401  （system/isolation 目录入 sys.path）
    import isolation.workspace as ws_mod

    ws = plugins["ws"]
    monkeypatch.setattr(ws, "_get_manager", lambda base_path_hint=None: None)
    # 确定性覆盖基目录解析（worktree 默认源 = 项目根；plain 默认源 = 基目录/task_id）
    frozen_base = tmp_path / "ws_base"
    monkeypatch.setattr(ws_mod, "get_workspace_base_dir", lambda: frozen_base)
    result = await ws.execute(
        plugins["ctx_factory"](
            {
                "current_phase": "init",
                "task.id": "task_degrade_1",
                "execution_context": {
                    "workspace": {"source_path": "", "mode": "worktree"}
                },
            }
        )
    )
    assert result.error is not None, "服务不可用必须显式报错，不得静默降级"
    assert "工作空间服务不可用" in str(result.error)
    assert result.state_updates == {}, "服务不可用不得落任何工作空间 state（无占位目录）"


@pytest.mark.asyncio
async def test_workspace_init_task_creation_exception_errors(plugins, monkeypatch):
    """init（任务管道 + on_task_start 异常）→ 显式报错，不再降级为源路径。"""
    ws = plugins["ws"]

    class _BoomManager:
        def on_task_start(
            self, task_id: str, workspace: str, task_data: dict, mode_packages: list | None = None
        ) -> dict:
            raise RuntimeError("git 崩了")

    monkeypatch.setattr(ws, "_get_manager", lambda base_path_hint=None: _BoomManager())
    result = await ws.execute(
        plugins["ctx_factory"](
            {
                "current_phase": "init",
                "task.id": "task_boom_1",
                "execution_context": {
                    "workspace": {"source_path": "D:/proj/x", "mode": "plain"}
                },
            }
        )
    )
    assert result.error is not None, "创建异常必须显式报错"
    assert "工作空间创建失败" in str(result.error) and "git 崩了" in str(result.error)
    assert result.state_updates == {}


@pytest.mark.asyncio
async def test_workspace_init_task_invalid_ws_meta_errors(plugins, monkeypatch):
    """init（任务管道 + 服务返回无 path 的 ws_meta）→ 显式报错。"""
    ws = plugins["ws"]

    class _BadManager:
        def on_task_start(
            self, task_id: str, workspace: str, task_data: dict, mode_packages: list | None = None
        ) -> dict:
            return {"mode": "plain"}  # 缺 path = 无效工作空间

    monkeypatch.setattr(ws, "_get_manager", lambda base_path_hint=None: _BadManager())
    result = await ws.execute(
        plugins["ctx_factory"](
            {
                "current_phase": "init",
                "task.id": "task_badmeta_1",
                "execution_context": {
                    "workspace": {"source_path": "D:/proj/x", "mode": "plain"}
                },
            }
        )
    )
    assert result.error is not None, "无效 ws_meta 必须显式报错"
    assert "未返回有效路径" in str(result.error)
    assert result.state_updates == {}


@pytest.mark.asyncio
async def test_workspace_init_task_default_root_resolution_failure_errors(plugins, monkeypatch):
    """init（任务管道 + 默认工作空间根解析失败）→ 显式报错，不再静默跳过创建。"""
    import tests._isolation_path  # noqa: F401
    import isolation.workspace as ws_mod

    ws = plugins["ws"]
    monkeypatch.setattr(ws, "_get_manager", lambda base_path_hint=None: None)

    def _boom() -> str:
        raise RuntimeError("配置读不到")

    monkeypatch.setattr(ws_mod, "get_workspace_base_dir", _boom)
    result = await ws.execute(
        plugins["ctx_factory"](
            {
                "current_phase": "init",
                "task.id": "task_rootfail_1",
                "execution_context": {
                    "workspace": {"source_path": "", "mode": "plain"}
                },
            }
        )
    )
    assert result.error is not None, "默认根解析失败必须显式报错"
    assert "默认工作空间根解析失败" in str(result.error)
    assert result.state_updates == {}


@pytest.mark.asyncio
async def test_workspace_init_explicit_ws_keeps_mode_on_degrade(plugins, monkeypatch):
    """init 降级（服务不可用）：有显式 workspace 时保留声明 mode。"""
    ws = plugins["ws"]
    monkeypatch.setattr(ws, "_get_manager", lambda base_path_hint=None: None)
    result = await ws.execute(
        plugins["ctx_factory"](
            {
                "current_phase": "init",
                "execution_context": {
                    "workspace": {
                        "source_path": "D:/proj/x",
                        "mode": "worktree",
                        "explicit": True,
                    }
                },
            }
        )
    )
    updates = result.state_updates
    assert updates["ws_meta"]["mode"] == "worktree", "显式 worktree 应保留声明"


@pytest.mark.asyncio
async def test_workspace_exit_finalizes(plugins):
    """exit：无任务/非 worktree 时 no-op（收尾仅对任务 worktree 生效）。"""
    result = await plugins["ws"].execute(
        plugins["ctx_factory"]({"current_phase": "exit", "workspace": "D:/proj/x"})
    )
    # 无 task_id + ws_meta.mode != worktree → 无产出（主会话/plain 空间不合并）
    assert result.state_updates == {}


def test_workspace_degrade_path_no_parents_derivation(plugins):
    """降级路径源码不含 parents[N] 硬编码推导（2026-08-24 收口）。

    项目根必须由配置驱动的 find_project_root/get_workspace_base_dir 提供——
    parents[5] 式推导在插件目录深度变化（部署布局迁移）时静默错位。
    只允许 _ensure_isolation_path 的 parents[2]（定位 isolation 插件目录，
    非项目根推导）。
    """
    src = Path(plugins["ws_mod"].__file__).read_text(encoding="utf-8")
    # parents[5]（旧项目根推导）与 parents[4]+ 的 Path(...).resolve().parents 用法禁止
    assert "parents[5]" not in src, "降级路径不得用 parents[5] 推导项目根"
    assert "parents[4]" not in src
    assert "parents[3]" not in src
    # 项目根只允许经 find_project_root（祖先查找）获得
    assert "find_project_root" in src


@pytest.mark.asyncio
async def test_environment_init_resolves_basis(plugins):
    """init：从 execution_context.isolation 解析环境基线（含服务可达性探测）。"""
    result = await plugins["env"].execute(
        plugins["ctx_factory"](
            {
                "current_phase": "init",
                "execution_context": {"isolation": {"level": "isolated"}},
            }
        )
    )
    basis = result.state_updates["environment_basis"]
    assert basis["level"] == "isolated"
    assert basis["resolved"] is True
    assert "service_ready" in basis


@pytest.mark.asyncio
async def test_environment_init_invalid_level_noop(plugins):
    """init：isolation level 非法/缺失时零产出。"""
    result = await plugins["env"].execute(
        plugins["ctx_factory"](
            {
                "current_phase": "init",
                "execution_context": {"isolation": {"level": "bogus"}},
            }
        )
    )
    assert result.state_updates == {}


@pytest.mark.asyncio
async def test_environment_exit_releases(plugins):
    """exit：释放占位，写 environment_released。"""
    result = await plugins["env"].execute(
        plugins["ctx_factory"](
            {"current_phase": "exit", "environment_basis": {"level": "isolated"}}
        )
    )
    assert result.state_updates == {"environment_released": True}


@pytest.mark.asyncio
async def test_main_phase_noop(plugins):
    """main 循环体：两个生命周期插件均零产出（不参与 agent 循环）。"""
    ws_result = await plugins["ws"].execute(plugins["ctx_factory"]({"current_phase": "main"}))
    env_result = await plugins["env"].execute(plugins["ctx_factory"]({"current_phase": "main"}))
    assert ws_result.state_updates == {}
    assert env_result.state_updates == {}


# ── state 聚合读取器缓存（2026-08-20 F7：sync 消费端只读缓存，不在 sync 上下文调 async reader）──


@pytest.mark.asyncio
async def test_prefetch_parent_row_populates_cache_for_sync_reader(plugins):
    """sync reader（返回 dict 的普通函数）：prefetch 直接消费并落缓存。

    契约随 1.1.5 演进（ADR 2026-11-26-cross-pipeline-state-read-by-id）：全量
    聚合快照退役，跨管道读取只允许按 id 单行点查——缓存形态从行列表改为
    (父管道 id, 行)，且 id 绑定（get_task 只认同坐标缓存，防串管道）。
    """
    ws_mod = plugins["ws_mod"]
    ws_mod.set_parent_row_reader(lambda pid: {"pipeline_id": pid, "task.scope": "container"})
    try:
        await ws_mod.prefetch_parent_row({"lineage.parent_pipeline_id": "p0"})
        cached = ws_mod._parent_row.get()
        assert cached == ("p0", {"pipeline_id": "p0", "task.scope": "container"})
        tree = ws_mod._ExecutionContextTaskTree(plugins["ws"])
        task = tree.get_task("p0")
        assert task is not None
        assert task.metadata["ws_meta"] is None, "父行无坐标键 → metadata.ws_meta 为 None"
    finally:
        ws_mod.set_parent_row_reader(None)
        ws_mod._parent_row.set(None)


@pytest.mark.asyncio
async def test_prefetch_parent_row_awaits_async_reader_no_warning(plugins):
    """async reader：prefetch await 后落缓存——sync 读路径不产生永不 await 的协程。"""
    import asyncio as _asyncio  # noqa: PLC0415
    import warnings  # noqa: PLC0415

    ws_mod = plugins["ws_mod"]

    async def _reader(pid: str) -> dict:
        await _asyncio.sleep(0)
        return {"pipeline_id": pid, "lineage.parent_pipeline_id": "p0"}

    ws_mod.set_parent_row_reader(_reader)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")  # RuntimeWarning（coroutine never awaited）即失败
            await ws_mod.prefetch_parent_row({"lineage.parent_pipeline_id": "p1"})
        assert ws_mod._parent_row.get() == (
            "p1",
            {"pipeline_id": "p1", "lineage.parent_pipeline_id": "p0"},
        )
    finally:
        ws_mod.set_parent_row_reader(None)
        ws_mod._parent_row.set(None)


@pytest.mark.asyncio
async def test_parent_lookup_without_prefetch_returns_none(plugins):
    """未预取（缓存空）→ 父 id 查找安全返回 None，且绝不调用 reader（零协程）。"""
    import warnings  # noqa: PLC0415

    ws_mod = plugins["ws_mod"]

    async def _never_called(pid: str) -> dict:
        raise AssertionError("sync 读路径不得调用 async reader")

    ws_mod._parent_row.set(None)  # 重置缓存（隔离前序用例污染）
    ws_mod.set_parent_row_reader(_never_called)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")  # 若产生协程必报 RuntimeWarning
            tree = ws_mod._ExecutionContextTaskTree(plugins["ws"])
            assert tree.get_task("p-any") is None
    finally:
        ws_mod.set_parent_row_reader(None)
        ws_mod._parent_row.set(None)


# ── 子任务父链工作空间坐标：出生契约继承（2026-08-29 时序窗口根治）──


@pytest.mark.asyncio
async def test_workspace_init_task_passes_inherited_parent_ws_meta(plugins, monkeypatch):
    """init（子任务）：state 的 lineage.parent_ws_meta 随 task_data 传服务。

    父管道运行中 registry 行尚未建立、聚合读不可见（时序窗口）曾致同会话
    子任务工作空间漂移——出生契约坐标由 _start_subtask 优先消费。
    """
    ws_mod = plugins["ws_mod"]
    ws = plugins["ws"]
    captured: dict[str, Any] = {}

    class _CaptureManager:
        def on_task_start(
            self, task_id: str, workspace: str, task_data: dict, mode_packages: list | None = None
        ) -> dict:
            captured["task_data"] = task_data
            return {"mode": "shared", "path": "D:/ws/parent"}

    monkeypatch.setattr(ws, "_get_manager", lambda base_path_hint=None: _CaptureManager())
    result = await ws.execute(
        plugins["ctx_factory"](
            {
                "current_phase": "init",
                "task.id": "task_inherit_1",
                "lineage.parent_pipeline_id": "parent_pipe",
                "lineage.parent_ws_meta": {
                    "mode": "plain",
                    "path": "D:/ws/parent",
                    "session_id": "thread-abc",
                },
                "execution_context": {"workspace": {"explicit": False, "mode": "", "source_path": ""}},
            }
        )
    )
    assert result.error is None
    inherited = captured["task_data"]["_inherited_parent_ws_meta"]
    assert inherited == {"mode": "plain", "path": "D:/ws/parent", "session_id": "thread-abc"}


@pytest.mark.asyncio
async def test_workspace_init_task_inherited_parent_ws_meta_json_string_restored(plugins, monkeypatch):
    """init（子任务）：lineage.parent_ws_meta 为 JSON 字符串（冷恢复形态）→ 还原后透传。"""
    ws_mod = plugins["ws_mod"]
    ws = plugins["ws"]
    captured: dict[str, Any] = {}

    class _CaptureManager:
        def on_task_start(
            self, task_id: str, workspace: str, task_data: dict, mode_packages: list | None = None
        ) -> dict:
            captured["task_data"] = task_data
            return {"mode": "shared", "path": "D:/ws/parent"}

    monkeypatch.setattr(ws, "_get_manager", lambda base_path_hint=None: _CaptureManager())
    result = await ws.execute(
        plugins["ctx_factory"](
            {
                "current_phase": "init",
                "task.id": "task_inherit_2",
                "lineage.parent_pipeline_id": "parent_pipe",
                "lineage.parent_ws_meta": '{"mode": "plain", "path": "D:/ws/parent"}',
                "execution_context": {"workspace": {"explicit": False, "mode": "", "source_path": ""}},
            }
        )
    )
    assert result.error is None
    assert captured["task_data"]["_inherited_parent_ws_meta"] == {"mode": "plain", "path": "D:/ws/parent"}


@pytest.mark.asyncio
async def test_prefetch_parent_row_failure_sets_none_and_warns(plugins, caplog):
    """点查失败：缓存置 None（缺失降级）且 WARN 留痕——失败必须可观测。

    行为随 1.1.5 演进（ADR 2026-11-26-cross-pipeline-state-read-by-id）：不再
    沿用旧快照——缓存按坐标绑定，旧管道的父行对本次是脏数据（可能给错工作
    空间坐标），比「无坐标 fail-closed」更危险，故显式置 None。
    """
    import logging as _logging  # noqa: PLC0415

    ws_mod = plugins["ws_mod"]
    ws_mod._parent_row.set(("stale", {"pipeline_id": "stale"}))  # 预置旧缓存

    def _boom(pid: str) -> dict:
        raise RuntimeError("点查故障")

    ws_mod.set_parent_row_reader(_boom)
    try:
        with caplog.at_level(_logging.WARNING):
            await ws_mod.prefetch_parent_row({"lineage.parent_pipeline_id": "p1"})
        assert ws_mod._parent_row.get() is None, "失败置 None（不保留旧管道的父行）"
        assert "父管道行点查失败" in caplog.text
    finally:
        ws_mod.set_parent_row_reader(None)
        ws_mod._parent_row.set(None)
