# @feature: FP-GATE 管道步骤插件存储读取守卫 | @ci: python-coverage
"""管道步骤插件存储读取机械闸自测（`scripts/check_pipeline_step_io.py` + 分析核）。

行为契约（断输入 → 输出，不钉实现）：

- **调用点连通**：直接 capability 读取 / 经 setter-getter 注入链 / 经共享库读取器参数 /
  调 SDK 包装函数 / for 元组解包 + 闭包默认值，五种形态同权；包内中转调用点不重复报。
- **每轮可达**：读取器定义在 on_load 里、却由步骤入口沿调用图调用 → 判每轮；只有工具
  handler / HTTP handler 能到达 → 判非每轮并给出可达入口。
- **收紧口径**：带 pipeline_id 的点查同样是被报告的调用点（豁免另议）；写面、投喂 state、
  非存储能力不算。
- **fail-closed**：命名空间/方法名无法归约、句柄来源不明、方法名多义、动态访问、每轮根
  定位不到 → 报错；外部对象（sqlite3 连接等）与 Protocol 存根不制造假错。
- **门禁逻辑**：豁免字段可判定（类一须指到能到达的已注册非每轮入口；类二须外部数据 +
  实参里真有的 id 键，且不是全量聚合）；基线双向棘轮；无法判定时拒绝重建基线。
- **负控制（防恒绿）**：真实仓当前状态与基线 + 豁免一致，检查器子进程实跑退出 0。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
for _path in (str(REPO_ROOT / "scripts"),):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import check_pipeline_step_io as gate  # noqa: E402
import check_test_traceability as ctt  # noqa: E402
import pipeline_step_io_analysis as psa  # noqa: E402

pytestmark = pytest.mark.unit

KERNEL: dict[str, set[str]] = {
    "pipeline-executor": {"suspend", "resume", "get_run_status"},
    "event-bus": {"emit"},
    "tool-executor": {"invoke"},
    "pipeline-state": {"list", "update"},
    "pipeline-runs": {"list"},
    "messages": {"list"},
    "pipeline-summaries": {"get", "list", "save", "update"},
    "traces": {"list"},
    "service-registry": {
        "messages.list",
        "traces.list",
        "traces.list_by_pipeline",
        "pipeline-runs.list",
        "pipeline-runs.list_by_pipeline",
    },
    "db-read": {"query", "faces"},
    "db-admin": {
        "list_tables",
        "table_query",
        "table_get_row",
        "table_insert",
        "table_update_row",
        "table_delete_row",
        "execute",
        "clear_execution_data",
    },
    "user-admin": {"list_users", "update_role", "update_tenant", "delete_user"},
    "execution-records": {"append", "count", "delete_by_session", "list"},
    "transient": {"set", "get", "list", "clear"},
    "memory": {"create", "delete", "get", "list", "search"},
    "metrics-admin": {"query", "list", "prometheus"},
}
SDK_STUB = {
    "plugins/sdk/src/agentos_plugin_sdk/__init__.py": "from agentos_plugin_sdk.db_read import db_read_query\n",
    "plugins/sdk/src/agentos_plugin_sdk/db_read.py": dedent(
        """
        async def db_read_query(plugin, face, sql, params=None):
            handle = plugin.get_capability("db-read")
            return await handle.call("query", {"face": face, "sql": sql})
        """
    ).lstrip(),
}
LIBS_ACTIVE_CHILDREN = {
    "plugins/shared/_libs/pipeline_base/active_children.py": dedent(
        """
        async def read_state_rows(state_reader):
            if state_reader is None:
                return None
            return state_reader()


        async def find_active_children(pipeline_id, *, state_reader=None):
            rows = await read_state_rows(state_reader)
            return [r for r in (rows or []) if r.get("lineage.parent_pipeline_id") == pipeline_id]
        """
    ).lstrip(),
}


def manifest(
    plugin_id: str,
    *,
    plugin_type: str = "pipeline",
    entry: str | None = None,
    steps: list[dict[str, str]] | None = None,
    language: str = "python",
) -> str:
    body: dict[str, object] = {
        "id": plugin_id,
        "plugin_type": plugin_type,
        "language": language,
        "host_type": "sidecar",
        "entry": "python server.py",
        "invoke_entry": entry,
        "capabilities": {"tools": [], "steps": steps},
    }
    return json.dumps(body)


def package(name: str, server: str, *, plugin: str = "", plugin_json: str | None = None) -> dict[str, str]:
    files = {
        f"plugins/shared/{name}/plugin.json"
        : plugin_json or manifest(f"pipeline_{name}", entry=f"{name}.execute", steps=[{"name": f"pipeline_{name}"}]),
        f"plugins/shared/{name}/server.py": dedent(server).lstrip(),
    }
    if plugin:
        files[f"plugins/shared/{name}/plugin.py"] = dedent(plugin).lstrip()
    return files


def step_server(name: str, body: str) -> str:
    """标准步骤入口骨架：``execute`` 工具即每轮根，``body`` 是其函数体（已去缩进）。"""
    lines = [f"    {line}" if line else "" for line in dedent(body).strip("\n").splitlines()]
    return "\n".join(
        [
            "from agentos_plugin_sdk import AgentOSPlugin",
            "",
            f'plugin = AgentOSPlugin("{name}")',
            "",
            "",
            f'@plugin.tool(name="{name}.execute", schema={{"type": "object"}})',
            "async def execute(state, config=None):",
            *lines,
            "",
        ]
    )


def analyze(files: dict[str, str], kernel: dict[str, set[str]] | None = None) -> psa.AnalysisResult:
    return psa.analyze(psa.MemorySourceProvider({**SDK_STUB, **files}), kernel or KERNEL)


def keys(result: psa.AnalysisResult) -> set[str]:
    return {finding.key for finding in result.findings}


def one(result: psa.AnalysisResult) -> psa.Finding:
    """断言恰好一个调用点并返回它（多报/漏报都直接失败）。"""
    assert result.errors == []
    (finding,) = result.findings
    return finding


# ── 分析核：调用点连通与每轮可达 ─────────────────────────────────────
class TestStorageReadSites:
    def test_direct_full_scan_in_step_is_reported_per_round(self) -> None:
        server = step_server("alpha", 'rows = await plugin.get_capability("pipeline-state").call("list", {})')
        finding = one(analyze(package("alpha", server)))
        assert finding.key == "alpha:server.py:execute#1"
        assert finding.per_round is True
        assert finding.kind == "direct"
        assert finding.faces == ("pipeline-state.list",)
        assert finding.roots == ("server.py:execute",)

    def test_local_handle_alias_is_connected(self) -> None:
        server = step_server(
            "alpha",
            """
            handle = plugin.get_capability("pipeline-state")
            rows = await handle.call("list", {})
            return {"rows": rows}
            """,
        )
        assert one(analyze(package("alpha", server))).key == "alpha:server.py:execute#1"

    def test_write_face_is_not_a_read(self) -> None:
        server = step_server(
            "alpha",
            """
            handle = plugin.get_capability("pipeline-state")
            await handle.call("update", {"pipeline_id": state["pipeline_id"], "fields": {"task.ws_meta": {}}})
            return {}
            """,
        )
        result = analyze(package("alpha", server))
        assert result.findings == []
        assert result.errors == []

    def test_fed_state_reads_are_not_storage_reads(self) -> None:
        server = step_server(
            "alpha",
            """
            task_id = state.get("task.id", "")
            tail = state["messages"]
            cfg = state.get("plugin_configs", {})
            return {"task": task_id, "n": len(tail), "cfg": cfg}
            """,
        )
        result = analyze(package("alpha", server))
        assert result.findings == []
        assert result.errors == []  # 读投喂 state 是唯一合法路径：state["messages"] 不得被当成读面字面量

    @pytest.mark.parametrize(
        ("namespace", "method", "params"),
        [
            ("service-registry", "pipeline-runs.list_by_pipeline", '{"pipeline_id": pid}'),
            ("service-registry", "messages.list", '{"pipeline_id": pid}'),
            ("db-admin", "table_get_row", '{"table": "pipeline_state", "pipeline_id": pid}'),
        ],
    )
    def test_id_keyed_point_read_is_still_a_site(self, namespace: str, method: str, params: str) -> None:
        """收紧口径：带 pipeline_id 的点查同样是存储读取调用点（本管道数据只许走投喂）。"""
        server = step_server(
            "alpha",
            f"""
            pid = state.get("pipeline_id", "")
            rows = await plugin.get_capability("{namespace}").call("{method}", {params})
            return {{"rows": rows}}
            """,
        )
        result = analyze(package("alpha", server))
        (finding,) = result.findings
        assert finding.faces == (f"{namespace}.{method}",)
        assert finding.id_keys == ("pipeline_id",)
        assert finding.per_round is True

    @pytest.mark.parametrize(
        ("namespace", "method"),
        [
            ("tool-executor", "invoke"),
            ("event-bus", "emit"),
            ("transient", "list"),
            ("memory", "search"),
            ("metrics-admin", "query"),
            ("pipeline-executor", "get_run_status"),
        ],
    )
    def test_non_storage_capabilities_are_not_sites(self, namespace: str, method: str) -> None:
        server = step_server("alpha", f'out = await plugin.get_capability("{namespace}").call("{method}", {{}})')
        result = analyze(package("alpha", server))
        assert result.findings == []
        assert result.errors == []


# 注入链骨架（stop_check / workspace_lifecycle 形态）：读取器定义在 on_load 的 try 块里，
# 经实例方法 → 模块 setter → 模块全局，再由 plugin.py 的步骤路径经 getter 取出调用。
CHAIN_SERVER = """
import asyncio
from agentos_plugin_sdk import AgentOSPlugin

plugin = AgentOSPlugin("alpha")

try:
    from plugin import Alpha, set_state_reader
except ImportError:
    from plugin import Alpha, set_state_reader


def instance():
    return Alpha()


@plugin.on_load
async def _on_load(params):
    try:
        async def _read_state_rows():
            handle = plugin.get_capability("pipeline-state")
            return await handle.call("list", {})

        instance().set_state_reader(_read_state_rows)
    except Exception as exc:
        print("inject failed", exc)


@plugin.tool(name="alpha.execute", schema={"type": "object"})
async def execute(state, config=None):
    return await instance().execute(state)
"""
CHAIN_PLUGIN = """
import asyncio

_state_reader = None


def set_state_reader(reader):
    global _state_reader
    _state_reader = reader


def _get_state_reader():
    return _state_reader


class Alpha:
    def set_state_reader(self, reader):
        set_state_reader(reader)

    async def execute(self, state):
        return await self._work(state)

    async def lookup(self):
        reader = _get_state_reader()
        return reader() if reader is not None else None

    async def _work(self, state):
        reader = _get_state_reader()
        if reader is None:
            return {}
        rows = reader()
        if asyncio.iscoroutine(rows):
            rows = await rows
        return {"rows": rows}
"""


class TestInjectionChain:
    def test_reader_defined_in_on_load_but_called_per_round_is_per_round(self) -> None:
        result = analyze(package("alpha", CHAIN_SERVER, plugin=CHAIN_PLUGIN))
        assert result.errors == []
        assert keys(result) == {"alpha:server.py:_on_load.<locals>._read_state_rows#1"}
        (finding,) = result.findings
        assert finding.per_round is True
        assert finding.roots == ("server.py:execute",)
        assert finding.entries == ("server.py:_on_load",)

    def test_same_reader_reached_only_from_http_handler_is_not_per_round(self) -> None:
        server = CHAIN_SERVER.replace(
            'return await instance().execute(state)',
            'return {}',
        ).replace(
            '@plugin.tool(name="alpha.execute"',
            '@plugin.tool(name="http.handle", schema={"type": "object"})\n'
            'async def http_handle(path, method, raw_body=""):\n'
            '    return await instance().lookup()\n\n\n'
            '@plugin.tool(name="alpha.execute"',
        )
        result = analyze(package("alpha", server, plugin=CHAIN_PLUGIN))
        assert result.errors == []
        (finding,) = result.findings
        assert finding.per_round is False
        assert finding.roots == ()
        # _on_load 定义并注入读取器（能到达）；http_handle 经 lookup 调用（能到达）
        assert finding.entries == ("server.py:_on_load", "server.py:http_handle")

    def test_global_slot_read_directly_in_step_path(self) -> None:
        """workspace_lifecycle 形态：步骤路径直接读模块全局读取器（不经 getter）。"""
        server = CHAIN_SERVER.replace(
            'return await instance().execute(state)',
            'from plugin import refresh\n    return await refresh()',
        )
        plugin = CHAIN_PLUGIN + dedent(
            """

            async def refresh():
                reader = _state_reader
                return reader() if reader is not None else []
            """
        )
        result = analyze(package("alpha", server, plugin=plugin))
        assert keys(result) == {"alpha:server.py:_on_load.<locals>._read_state_rows#1"}
        assert result.findings[0].per_round is True

    def test_in_package_relay_calls_are_not_double_reported(self) -> None:
        result = analyze(package("alpha", CHAIN_SERVER, plugin=CHAIN_PLUGIN))
        assert len(result.findings) == 1  # plugin.py 的 reader() 是包内中转，事实落在链尾直接调用点


class TestSharedLibAndSdkReaders:
    @staticmethod
    def _libs_package(passed: str) -> dict[str, str]:
        server = CHAIN_SERVER.replace("return await instance().execute(state)", "return {}").replace(
            '@plugin.tool(name="alpha.execute"',
            '@plugin.tool(name="http.handle", schema={"type": "object"})\n'
            'async def http_handle(path, method, raw_body=""):\n'
            '    return await instance().lookup()\n\n\n'
            '@plugin.tool(name="alpha.execute"',
        )
        plugin = CHAIN_PLUGIN.replace(
            'reader = _get_state_reader()\n        return reader() if reader is not None else None',
            f'return await find_active_children("p1", state_reader={passed})',
        ).replace(
            "import asyncio\n",
            "import asyncio\n\nfrom _libs.pipeline_base.active_children import find_active_children\n",
        )
        return package("alpha", server, plugin=plugin)

    def test_calling_shared_reader_with_injected_reader_is_a_site(self) -> None:
        result = analyze({**LIBS_ACTIVE_CHILDREN, **self._libs_package("_get_state_reader()")})
        assert result.errors == []
        assert keys(result) == {
            "alpha:server.py:_on_load.<locals>._read_state_rows#1",
            "alpha:plugin.py:Alpha.lookup#1",
        }
        relay = result.finding("alpha:plugin.py:Alpha.lookup#1")
        assert relay is not None and relay.kind == "arg"  # 读取器作为实参送进共享库读取器形参
        assert "active_children.py:find_active_children" in relay.readers
        assert relay.per_round is False

    def test_calling_shared_reader_without_reader_is_not_a_site(self) -> None:
        result = analyze({**LIBS_ACTIVE_CHILDREN, **self._libs_package("None")})
        assert result.errors == []
        assert keys(result) == {"alpha:server.py:_on_load.<locals>._read_state_rows#1"}

    def test_sdk_wrapper_call_is_a_site(self) -> None:
        server = step_server(
            "alpha",
            """
            from agentos_plugin_sdk import db_read_query

            rows = await db_read_query(plugin, "tasks", "select task_id from pipeline_state", {"pipeline_id": "p1"})
            return {"rows": rows}
            """,
        )
        finding = one(analyze(package("alpha", server)))
        assert finding.key == "alpha:server.py:execute#1"
        assert finding.kind == "call"
        assert finding.readers == ("db_read.py:db_read_query",)
        assert finding.per_round is True


class TestClosureDefaultsAndLoopConstants:
    SERVER = """
from agentos_plugin_sdk import AgentOSPlugin

plugin = AgentOSPlugin("alpha")

PRIMARY_CAPABILITY = "service-registry"
PRIMARY_METHOD = "pipeline-runs.list_by_pipeline"
FALLBACK_CAPABILITY = "pipeline-state"
FALLBACK_METHOD = "list"


def build_reader(pipeline_id):
    for capability_name, method in (
        (PRIMARY_CAPABILITY, PRIMARY_METHOD),
        (FALLBACK_CAPABILITY, FALLBACK_METHOD),
    ):
        handle = plugin.get_capability(capability_name)

        async def _read(handle=handle, method=method):
            return await handle.call(method, {"pipeline_id": pipeline_id}, 5.0)

        return _read
    return None


@plugin.tool(name="alpha.wait", schema={"type": "object"})
async def wait(state, config=None):
    reader = build_reader(state.get("pipeline_id", ""))
    return await reader()


@plugin.tool(name="alpha.execute", schema={"type": "object"})
async def execute(state, config=None):
    return {}
"""

    def test_loop_tuple_unpack_with_closure_default_resolves_both_faces(self) -> None:
        result = analyze(package("alpha", self.SERVER))
        assert result.errors == []
        (finding,) = result.findings
        assert finding.key == "alpha:server.py:build_reader.<locals>._read#1"
        assert finding.faces == ("pipeline-state.list", "service-registry.pipeline-runs.list_by_pipeline")
        assert finding.id_keys == ("pipeline_id",)
        assert finding.per_round is False
        assert finding.entries == ("server.py:wait",)  # 入口标签 = 处理函数 qualname（注册名是 alpha.wait）

    def test_explicit_argument_defeats_closure_default(self) -> None:
        """同一读取器若被显式传参调用，默认值不再成立——方法名无法归约即报错（fail-closed）。"""
        server = self.SERVER.replace("    return await reader()", '    return await reader("x", "list")')
        result = analyze(package("alpha", server))
        assert any(error.startswith("E2") for error in result.errors)


class TestScanFace:
    def test_tool_typed_step_provider_is_scanned(self) -> None:
        """步骤提供方不限于 plugin_type=pipeline：声明了步骤入口的 tool/system 型插件同受管辖。"""
        server = dedent(
            """
            from agentos_plugin_sdk import AgentOSPlugin

            plugin = AgentOSPlugin("fold")


            @plugin.step("approval.fold")
            async def approval_fold(state, config=None):
                rows = await plugin.get_capability("pipeline-state").call("list", {})
                return {"state_updates": {"rows": rows}}


            @plugin.tool(name="fold.tool", schema={"type": "object"})
            async def tool_entry(state, config=None):
                return await plugin.get_capability("pipeline-state").call("list", {})
            """
        )
        plugin_json = manifest("fold_tool", plugin_type="tool", entry="fold.tool", steps=[{"name": "approval.fold"}])
        result = analyze(package("fold", server, plugin_json=plugin_json))
        assert result.errors == []
        assert result.scanned == ["fold"]
        assert result.roots == {"fold": ["server.py:approval_fold"]}
        by_key = {finding.key: finding for finding in result.findings}
        assert by_key["fold:server.py:approval_fold#1"].per_round is True
        assert by_key["fold:server.py:approval_fold#1"].entries == ()
        assert by_key["fold:server.py:tool_entry#1"].per_round is False
        assert by_key["fold:server.py:tool_entry#1"].entries == ("server.py:tool_entry",)

    def test_native_step_provider_is_reported_uncovered(self) -> None:
        files = package("native", step_server("native", 'return await plugin.get_capability("pipeline-state").call("list", {})'))
        files["plugins/shared/native/plugin.json"] = manifest("pipeline_native", entry="plugin_execute", language="rust")
        result = analyze(files)
        assert result.findings == []
        assert result.uncovered == {"native": "language=rust（native 源不在 AST 扫描面）"}

    def test_plugin_that_is_not_a_step_provider_is_not_scanned(self) -> None:
        plugin_json = manifest("plain", plugin_type="system", entry=None, steps=[])
        result = analyze(package("plain", step_server("plain", "return {}"), plugin_json=plugin_json))
        assert result.scanned == []
        assert result.findings == []


class TestBlindSpotLedger:
    def test_in_process_service_calls_and_foreign_imports_are_disclosed_not_judged(self) -> None:
        server = step_server(
            "alpha",
            """
            task_service = ctx.get_service("task_service")
            task = task_service.get_task(state.get("task.id"))
            return {"task": task}
            """,
        ).replace("async def execute(state, config=None):", "async def execute(state, config=None, ctx=None):")
        plugin = "from tasks.service_access import get_task_service\n\n\ndef svc():\n    return get_task_service()\n"
        tasks_plugin = {
            "plugins/shared/tasks/plugin.json": manifest("tasks", plugin_type="system", entry=None, steps=[]),
            "plugins/shared/tasks/service_access.py": "def get_task_service():\n    return None\n",
        }
        result = analyze({**package("alpha", server, plugin=plugin), **tasks_plugin})
        assert result.errors == []
        assert result.findings == []
        assert [call.split(" @ ")[0] for call in result.service_calls["alpha"]] == ["task_service.get_task"]
        assert result.external_imports == {"alpha": ["plugins/shared/tasks/service_access.py"]}


# ── 分析核：fail-closed 与假错防护 ────────────────────────────────────
class TestFailClosed:
    def test_e1_namespace_cannot_be_reduced(self) -> None:
        server = step_server(
            "alpha",
            """
            namespace = config.get("capability")
            return await plugin.get_capability(namespace).call("list", {})
            """,
        )
        codes = [error.split(" ")[0] for error in analyze(package("alpha", server)).errors]
        assert codes[0] == "E1"  # 其后连带报出的句柄来源不明（E3）同属 fail-closed
        assert set(codes) <= {"E1", "E3"}

    @pytest.mark.parametrize("call", ['handle.call("nope", {})', "handle.call(method)"])
    def test_e2_method_on_storage_face_cannot_be_reduced(self, call: str) -> None:
        server = step_server(
            "alpha",
            f"""
            handle = plugin.get_capability("pipeline-state")
            method = config.get("method")
            return await {call}
            """,
        )
        result = analyze(package("alpha", server))
        assert [error.split(" ")[0] for error in result.errors] == ["E2"]

    def test_e3_handle_of_unknown_origin_called_with_read_method(self) -> None:
        server = step_server("alpha", "return {}").replace(
            "@plugin.tool", 'async def helper(handle):\n    return await handle.call("list", {})\n\n\n@plugin.tool'
        )
        result = analyze(package("alpha", server))
        assert [error.split(" ")[0] for error in result.errors] == ["E3"]

    def test_unknown_handle_with_non_read_method_is_not_an_error(self) -> None:
        server = step_server("alpha", "return {}").replace(
            "@plugin.tool", 'async def helper(handle):\n    return await handle.call("create_choice", {})\n\n\n@plugin.tool'
        )
        result = analyze(package("alpha", server))
        assert result.errors == []

    @pytest.mark.parametrize(
        "body",
        [
            """
            caps = {}
            return caps["pipeline-state"]
            """,
            "return eval('pipeline-state.list')",
        ],
    )
    def test_e4_dynamic_access_of_storage_face(self, body: str) -> None:
        server = step_server("alpha", body)
        assert [error.split(" ")[0] for error in analyze(package("alpha", server)).errors] == ["E4"]

    def test_capability_acquired_through_getattr_is_refused_not_guessed(self) -> None:
        """动态取能力句柄后调读方法：解析不了就报错（E3），不猜它读没读。"""
        server = step_server("alpha", 'return await getattr(plugin, "get_capability")("pipeline-state").call("list", {})')
        codes = [error.split(" ")[0] for error in analyze(package("alpha", server)).errors]
        assert "E3" in codes

    def test_e5_site_exists_but_step_root_cannot_be_located(self) -> None:
        server = step_server("ghost", "return {}").replace('name="ghost.execute"', 'name="other.execute"').replace(
            "@plugin.tool",
            'async def helper():\n    return await plugin.get_capability("pipeline-state").call("list", {})\n\n\n@plugin.tool',
        )
        result = analyze(package("ghost", server))
        assert keys(result) == {"ghost:server.py:helper#1"}
        assert any(error.startswith("E5") for error in result.errors)

    def test_e8_analysis_universe_exceeds_module_cap(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """E8 实跑：模块宇宙超过上限 → 报错而非静默截断（fail-closed 面的实跑用例）。"""
        import pipeline_step_io_index as psi

        files = {
            "plugins/shared/e8/plugin.json": manifest("pipeline_e8", entry="e8.execute"),
            "plugins/shared/e8/server.py": "import m1\nimport m2\nimport m3\nimport m4\n",
            "plugins/shared/m1.py": "x = 1\n",
            "plugins/shared/m2.py": "x = 1\n",
            "plugins/shared/m3.py": "x = 1\n",
            "plugins/shared/m4.py": "x = 1\n",
        }
        monkeypatch.setattr(psi, "MAX_MODULES", 3)
        result = analyze(files)
        assert any(error.startswith("E8") and "上限" in error for error in result.errors)
        assert gate.evaluate(result, exemptions(), baseline()).exit_code == 2

    def test_e9_second_order_reader_param_pass_is_refused(self) -> None:
        """E9 实跑：把带读取器形参的函数对象（经参数链拿到读取器）再传给同形参 → 拒判。"""
        server = dedent(
            """
            async def read_direct(reader=None):
                handle = plugin.get_capability("pipeline-state")
                return await handle.call("list", {})


            async def pump(r=None):
                return await r()


            @plugin.tool(name="e9.execute", schema={"type": "object"})
            async def execute(state, config=None):
                await pump(read_direct)
                return await pump(pump)
            """
        ).lstrip()
        result = analyze(package("e9", server))
        assert [error.split(" ")[0] for error in result.errors] == ["E9"]
        assert gate.evaluate(result, exemptions(), baseline()).exit_code == 2

    AMBIGUOUS = """
from agentos_plugin_sdk import AgentOSPlugin

plugin = AgentOSPlugin("alpha")


class Reader:
    async def fetch(self):
        return await plugin.get_capability("pipeline-state").call("list", {})


class Plain:
    async def fetch(self):
        return []


async def unused(obj):
    return await obj.fetch()


async def orphan(obj):
    return await obj.fetch()


@plugin.tool(name="alpha.execute", schema={"type": "object"})
async def execute(state, config=None):
    return await unused(Plain())
"""

    def test_e6_ambiguous_method_name_with_mixed_readers(self) -> None:
        """``orphan`` 没有任何调用点：接收者类型未知、同名方法读属性不一致 → 报错而非猜。"""
        result = analyze(package("alpha", self.AMBIGUOUS))
        assert keys(result) == {"alpha:server.py:Reader.fetch#1"}
        assert [error.split(" ")[0] for error in result.errors] == ["E6"]
        assert "orphan" in result.errors[0]

    def test_call_site_argument_type_disambiguates_receiver(self) -> None:
        """``unused(Plain())`` 的实参类型能定住接收者 → 不多义、不报错、不误报读取。"""
        result = analyze(package("alpha", self.AMBIGUOUS.replace("async def orphan(obj):", "async def orphan(obj: Plain):")))
        assert result.errors == []

    def test_annotation_disambiguates_receiver(self) -> None:
        result = analyze(package("alpha", self.AMBIGUOUS.replace("async def unused(obj):", "async def unused(obj: Plain):")))
        assert "E6" in " ".join(result.errors)  # orphan 仍然无类型
        assert all("unused" not in error for error in result.errors if error.startswith("E6"))

    def test_external_object_methods_do_not_raise_ambiguity(self) -> None:
        server = step_server("alpha", "return {}").replace(
            "@plugin.tool",
            dedent(
                """

                class Keeper:
                    def __init__(self):
                        self._reader = open("data.txt")

                    def head(self):
                        return self._reader.fetch()


                class Fetcher:
                    def fetch(self):
                        return 1


                @plugin.tool"""
            ).lstrip(),
        )
        result = analyze(package("alpha", server))
        assert result.errors == []
        assert result.findings == []

    def test_super_init_does_not_raise_ambiguity(self) -> None:
        server = step_server("alpha", "return {}").replace(
            "@plugin.tool",
            dedent(
                """

                class Base:
                    def __init__(self):
                        self.x = 1


                class Derived(Base):
                    def __init__(self):
                        super().__init__()


                @plugin.tool"""
            ).lstrip(),
        )
        assert analyze(package("alpha", server)).errors == []

    def test_protocol_stub_param_resolves_to_unique_implementer(self) -> None:
        """sync_agent 形态：Protocol 形参 + 唯一实现类——存根不构成多义，中转调用不重复报。"""
        server = dedent(
            """
            from typing import Protocol

            from agentos_plugin_sdk import AgentOSPlugin

            plugin = AgentOSPlugin("alpha")


            class KernelReads(Protocol):
                async def list_table_rows(self, table: str): ...


            class BackupKernelReads:
                async def list_table_rows(self, table):
                    return await plugin.get_capability("db-admin").call("table_query", {"table": table})


            async def export(reads: KernelReads):
                return await reads.list_table_rows("pipeline_state")


            @plugin.tool(name="http.handle", schema={"type": "object"})
            async def http_handle(path, method, raw_body=""):
                return await export(BackupKernelReads())


            @plugin.tool(name="alpha.execute", schema={"type": "object"})
            async def execute(state, config=None):
                return {}
            """
        )
        result = analyze(package("alpha", server))
        assert result.errors == []
        assert keys(result) == {"alpha:server.py:BackupKernelReads.list_table_rows#1"}
        assert result.findings[0].per_round is False
        assert result.findings[0].entries == ("server.py:http_handle",)


class TestKernelTruth:
    def test_missing_storage_face_in_kernel_table_is_a_truth_drift(self) -> None:
        kernel = {ns: set(methods) for ns, methods in KERNEL.items() if ns != "db-read"}
        with pytest.raises(psa.TruthDriftError, match="db-read"):
            analyze(package("alpha", step_server("alpha", "return {}")), kernel)

    def test_new_kernel_read_method_is_flagged_without_touching_the_checker(self) -> None:
        kernel = {**KERNEL, "pipeline-state": {"list", "update", "get"}}
        server = step_server(
            "alpha",
            """
            pid = state.get("pipeline_id", "")
            return await plugin.get_capability("pipeline-state").call("get", {"pipeline_id": pid})
            """,
        )
        (finding,) = analyze(package("alpha", server), kernel).findings
        assert finding.faces == ("pipeline-state.get",)


class TestSqlExecuteJudgement:
    """V-D-05：db-admin.execute 按 SQL 字面量判读写——select/with 计读，归约不了即拒判。"""

    def _execute(self, sql_expr: str) -> psa.AnalysisResult:
        server = step_server(
            "alpha",
            f"""
            handle = plugin.get_capability("db-admin")
            res = await handle.call("execute", {{"sql": {sql_expr}}})
            return res
            """,
        )
        return analyze(package("alpha", server))

    def test_select_literal_is_a_storage_read(self) -> None:
        (finding,) = self._execute('"SELECT status FROM pipeline_state"').findings
        assert finding.faces == ("db-admin.execute",)
        assert finding.per_round is True

    def test_with_cte_literal_is_a_storage_read(self) -> None:
        (finding,) = self._execute('"WITH x AS (SELECT 1) SELECT * FROM x"').findings
        assert finding.faces == ("db-admin.execute",)

    def test_write_literal_is_not_a_read(self) -> None:
        result = self._execute('"INSERT INTO audit_log VALUES (1)"')
        assert result.findings == []
        assert result.errors == []

    def test_dynamic_sql_fails_closed(self) -> None:
        result = self._execute('config.get("sql")')
        assert [error.split(" ")[0] for error in result.errors] == ["E2"]
        assert verdict_of(result).exit_code == 2

    def test_mixed_literal_kinds_fail_closed(self) -> None:
        server = step_server(
            "alpha",
            """
            sql = "SELECT 1" if state else "DELETE FROM t"
            handle = plugin.get_capability("db-admin")
            return await handle.call("execute", {"sql": sql})
            """,
        )
        result = analyze(package("alpha", server))
        assert [error.split(" ")[0] for error in result.errors] == ["E2"]

    def test_execute_without_sql_key_fails_closed(self) -> None:
        server = step_server(
            "alpha",
            """
            handle = plugin.get_capability("db-admin")
            return await handle.call("execute", {"statement": build()})
            """,
        )
        assert [error.split(" ")[0] for error in analyze(package("alpha", server)).errors] == ["E2"]


class TestBoundMethodAlias:
    """V-D-06：句柄 call 方法取引用后的别名调用与直接调用同权连通。"""

    def test_local_alias_is_connected(self) -> None:
        server = step_server(
            "alpha",
            """
            handle = plugin.get_capability("pipeline-state")
            f = handle.call
            rows = await f("list", {})
            return {"n": len(rows)}
            """,
        )
        result = analyze(package("alpha", server))
        (finding,) = result.findings
        assert finding.faces == ("pipeline-state.list",)
        assert verdict_of(result).exit_code == 1

    def test_alias_of_alias_is_connected(self) -> None:
        server = step_server(
            "alpha",
            """
            call = plugin.get_capability("pipeline-state").call
            bound = call
            return await bound("list", {})
            """,
        )
        assert keys(analyze(package("alpha", server))) == {"alpha:server.py:execute#1"}

    def test_alias_with_dynamic_method_fails_closed(self) -> None:
        server = step_server(
            "alpha",
            """
            f = plugin.get_capability("pipeline-state").call
            return await f(state.get("method"), {})
            """,
        )
        assert [error.split(" ")[0] for error in analyze(package("alpha", server)).errors] == ["E2"]

    def test_alias_to_a_write_is_not_a_read(self) -> None:
        server = step_server(
            "alpha",
            """
            f = plugin.get_capability("pipeline-state").call
            await f("update", {"pipeline_id": state["pipeline_id"], "fields": {}})
            return {}
            """,
        )
        result = analyze(package("alpha", server))
        assert result.findings == []
        assert result.errors == []


class TestManifestLanguageFailClosed:
    """V-D-04：步骤提供方 manifest 缺 language 归不了类即拒判，不再静默归入未覆盖。"""

    def test_missing_language_is_an_error_not_an_uncovered_entry(self) -> None:
        files = package("alpha", step_server("alpha", "return {}"))
        files["plugins/shared/alpha/plugin.json"] = json.dumps(
            {"id": "pipeline_alpha", "plugin_type": "pipeline", "entry": "python server.py", "invoke_entry": "alpha.execute"}
        )
        result = analyze(files)
        assert result.uncovered == {}
        assert any(error.startswith("E7") and "language" in error for error in result.errors)
        assert verdict_of(result).exit_code == 2


class TestListedNamespaceDisclosure:
    """V-D-07：存储读面清单外命名空间的调用进 --report 披露。"""

    def test_out_of_list_calls_are_disclosed_with_lines(self) -> None:
        server = step_server(
            "alpha",
            """
            ex = plugin.get_capability("pipeline-executor")
            status = await ex.call("get_run_status", {"run_id": state.get("run_id")})
            tr = plugin.get_capability("transient")
            val = await tr.call("get", {"key": "x"})
            return {"status": status, "val": val}
            """,
        )
        result = analyze(package("alpha", server))
        assert result.errors == []
        assert result.findings == []
        disclosed = sorted(result.ns_calls["alpha"])
        assert [entry.split(" @ ")[0] for entry in disclosed] == [
            "pipeline-executor.get_run_status",
            "transient.get",
        ]
        assert all(re.fullmatch(r".+ @ server\.py:\d+", entry) for entry in disclosed)
        report = "\n".join(gate.render_report(result))
        assert "pipeline-executor.get_run_status" in report
        assert "transient.get" in report

    def test_storage_face_calls_are_not_double_listed(self) -> None:
        server = step_server("alpha", 'return await plugin.get_capability("pipeline-state").call("list", {})')
        assert analyze(package("alpha", server)).ns_calls == {}


def verdict_of(result: psa.AnalysisResult) -> gate.Verdict:
    return gate.evaluate(result, exemptions(), baseline())


# ── 门禁逻辑：豁免可判定字段 + 基线双向棘轮 ──────────────────────────
def finding(
    key: str,
    *,
    per_round: bool = False,
    kind: str = "direct",
    faces: tuple[str, ...] = ("pipeline-state.list",),
    readers: tuple[str, ...] = (),
    entries: tuple[str, ...] = (),
    id_keys: tuple[str, ...] = (),
) -> psa.Finding:
    target, _, ordinal = key.rpartition("#")
    plugin, file, qualname = target.split(":", maxsplit=2)
    return psa.Finding(
        plugin=plugin,
        file=file,
        qualname=qualname,
        ordinal=int(ordinal),
        key=key,
        line=1,
        kind=kind,
        faces=faces,
        readers=readers,
        per_round=per_round,
        roots=(),
        entries=entries,
        id_keys=id_keys,
    )


def result_with(*findings: psa.Finding, errors: tuple[str, ...] = ()) -> psa.AnalysisResult:
    return psa.AnalysisResult(
        findings=list(findings),
        errors=list(errors),
        scanned=[finding.plugin for finding in findings],
        uncovered={},
        services_used={},
        service_calls={},
        ns_calls={},
        external_imports={},
        roots={},
        root_problems={},
    )


PER_ROUND = finding("stop:server.py:_on_load.<locals>._read_state_rows#1", per_round=True)
HTTP_ONLY = finding("sync:server.py:_BackupKernelReads.list_table_rows#1", entries=("server.py:http_handle",))
POINT_READ = finding(
    "sync:server.py:_BackupKernelReads.list_pipeline_messages#1",
    faces=("service-registry.messages.list",),
    entries=("server.py:http_handle",),
    id_keys=("pipeline_id",),
)


#: 账本行格式：豁免 = 键 | 类别 | 字段；基线 = 键 | owner= | remove_when=；末尾 entries=<条数> 摘要行。
def exemptions(*claims: str) -> str:
    return "\n".join([*claims, f"entries={len(claims)}", ""])


def baseline(*lines: str) -> str:
    return "\n".join([*lines, f"entries={len(lines)}", ""])


def debt(key: str, owner: str = "任务书 C（声明 + 投喂改写）") -> str:
    return f"{key} | owner={owner} | remove_when=该插件改写为「声明 + 投喂」入库的同刀"


NON_ROUND_CLAIM = f"{HTTP_ONLY.key} | non-round | entry=server.py:http_handle | note=备份导出按请求读"
CROSS_PIPELINE_CLAIM = (
    f"{POINT_READ.key} | cross-pipeline | external=指定管道 messages 表的全文行 | id=pipeline_id"
)


class TestBaselineRatchet:
    def test_exact_match_passes(self) -> None:
        verdict = gate.evaluate(result_with(PER_ROUND), exemptions(), baseline(debt(PER_ROUND.key)))
        assert verdict.exit_code == 0
        assert "闸通过" in verdict.lines[0]
        assert verdict.violations == [PER_ROUND]

    def test_empty_ledgers_pass_when_there_is_nothing_to_report(self) -> None:
        assert gate.evaluate(result_with(), exemptions(), baseline()).exit_code == 0

    @pytest.mark.parametrize("text", [baseline(), baseline(debt(HTTP_ONLY.key))])
    def test_finding_outside_baseline_is_red(self, text: str) -> None:
        verdict = gate.evaluate(result_with(PER_ROUND), exemptions(), text)
        assert verdict.exit_code == 1
        assert any(line.strip() == f"+ {PER_ROUND.key} [每轮可达] pipeline-state.list" for line in verdict.lines)

    def test_baseline_entry_whose_site_is_gone_is_red(self) -> None:
        verdict = gate.evaluate(result_with(), exemptions(), baseline(debt(PER_ROUND.key)))
        assert verdict.exit_code == 1
        assert verdict.lines[0].startswith("pipeline-step-io 闸：基线条目已失效")
        assert verdict.lines[1].strip() == f"- {PER_ROUND.key}"

    @pytest.mark.parametrize(
        "line",
        [
            PER_ROUND.key,  # 没有字段段
            f"{PER_ROUND.key} | owner=任务书 C",  # 缺摘除时机
            f"{PER_ROUND.key} | remove_when=改写入库的同刀",  # 缺归属修复线
            f"{PER_ROUND.key} | owner= | remove_when=x",  # 归属为空
            f"{PER_ROUND.key} | owner=历史原因 | remove_when=x",  # 空泛归属
            f"{PER_ROUND.key} | owner=任务书 C | remove_when=后续优化",  # 空泛摘除时机
            f"{PER_ROUND.key} | owner=任务书 C | remove_when=x | who=k",  # 未知字段
            f"{debt(PER_ROUND.key)}\n{debt(PER_ROUND.key)}",  # 重复条目
        ],
    )
    def test_malformed_or_vague_baseline_cannot_be_judged(self, line: str) -> None:
        assert gate.evaluate(result_with(PER_ROUND), exemptions(), line).exit_code == 2

    @pytest.mark.parametrize(
        "tail",
        ["", "entries=2\n", "entries=1\nentries=1\n"],
        ids=["missing-summary", "summary-mismatch", "duplicated-summary"],
    )
    def test_baseline_summary_must_match_entry_count(self, tail: str) -> None:
        verdict = gate.evaluate(result_with(PER_ROUND), exemptions(), f"{debt(PER_ROUND.key)}\n{tail}")
        assert verdict.exit_code == 2
        assert "entries" in verdict.lines[1]


class TestBaselineIdentity:
    """V-D-01：基线条目必须钉在被豁免的读取身份上——方法一变，旧条目失效、新读取判新增。"""

    def test_explicit_identity_entry_passes_on_the_same_read(self) -> None:
        line = f"{PER_ROUND.key} | faces=pipeline-state.list | owner=X | remove_when=Y"
        verdict = gate.evaluate(result_with(PER_ROUND), exemptions(), baseline(line))
        assert verdict.exit_code == 0

    def test_replacement_read_is_new_and_the_old_entry_is_stale(self) -> None:
        """把全量聚合换成 db-admin 整表读：旧条目身份不符判失效，新读取判新增（两侧都红）。"""
        replacement = finding(
            "stop:server.py:_on_load.<locals>._read_state_rows#1",
            per_round=True,
            faces=("db-admin.table_query",),
        )
        line = f"{PER_ROUND.key} | faces=pipeline-state.list | owner=X | remove_when=Y"
        verdict = gate.evaluate(result_with(replacement), exemptions(), baseline(line))
        assert verdict.exit_code == 1
        assert any("读取身份不符" in text for text in verdict.lines)
        assert any(text.strip() == f"- {PER_ROUND.key}" for text in verdict.lines)
        assert any(text.strip().startswith(f"+ {replacement.key}") for text in verdict.lines)

    def test_point_read_identity_includes_the_id_keys(self) -> None:
        entry = f"{POINT_READ.key} | faces=service-registry.messages.list | id=pipeline_id | owner=X | remove_when=Y"
        assert gate.evaluate(result_with(POINT_READ), exemptions(), baseline(entry)).exit_code == 0
        swapped = finding(POINT_READ.key, faces=POINT_READ.faces, entries=POINT_READ.entries, id_keys=("task_id",))
        assert gate.evaluate(result_with(swapped), exemptions(), baseline(entry)).exit_code == 1
        entry_no_id = f"{POINT_READ.key} | faces=service-registry.messages.list | owner=X | remove_when=Y"
        assert gate.evaluate(result_with(POINT_READ), exemptions(), baseline(entry_no_id)).exit_code == 1

    def test_reader_chain_identity_for_relay_sites(self) -> None:
        relay = finding("stop:plugin.py:Task._db_task_status#1", kind="call", faces=(), readers=("lib.py:read_rows",))
        good = f"{relay.key} | readers=lib.py:read_rows | owner=X | remove_when=Y"
        assert gate.evaluate(result_with(relay), exemptions(), baseline(good)).exit_code == 0
        other = finding("stop:plugin.py:Task._db_task_status#1", kind="call", faces=(), readers=("lib.py:read_all",))
        assert gate.evaluate(result_with(other), exemptions(), baseline(good)).exit_code == 1

    def test_legacy_entry_without_identity_only_covers_the_historical_full_scan_shape(self) -> None:
        """迁移语义：未写身份段的遗留条目只覆盖 pipeline-state.list 且无 id 键的形态。"""
        assert gate.evaluate(result_with(PER_ROUND), exemptions(), baseline(debt(PER_ROUND.key))).exit_code == 0
        swapped = finding(PER_ROUND.key, per_round=True, faces=("db-admin.table_query",))
        verdict = gate.evaluate(result_with(swapped), exemptions(), baseline(debt(PER_ROUND.key)))
        assert verdict.exit_code == 1
        assert any(text.strip().startswith(f"+ {swapped.key}") for text in verdict.lines)
        assert any("读取身份不符" in text for text in verdict.lines)
        point = finding(PER_ROUND.key, per_round=True, id_keys=("pipeline_id",))
        assert gate.evaluate(result_with(point), exemptions(), baseline(debt(PER_ROUND.key))).exit_code == 1

    @pytest.mark.parametrize(
        "line",
        [
            f"{PER_ROUND.key} | faces=pipeline-state.list | readers=lib.py:read_rows | owner=X | remove_when=Y",
            f"{PER_ROUND.key} | id=pipeline_id | owner=X | remove_when=Y",
        ],
        ids=["faces-and-readers", "id-without-identity"],
    )
    def test_inconsistent_identity_fields_cannot_be_judged(self, line: str) -> None:
        assert gate.evaluate(result_with(PER_ROUND), exemptions(), baseline(line)).exit_code == 2

    def test_identity_summary_in_baseline_output(self) -> None:
        """基线外的输出行带读面身份（人能看见条目钉的是哪次读取）。"""
        verdict = gate.evaluate(result_with(PER_ROUND), exemptions(), baseline())
        assert "[每轮可达] pipeline-state.list" in verdict.lines[1]


class TestExemptionClaims:
    def test_non_round_claim_with_reachable_entry_passes(self) -> None:
        verdict = gate.evaluate(result_with(HTTP_ONLY), exemptions(NON_ROUND_CLAIM), baseline())
        assert verdict.exit_code == 0
        assert verdict.exempted_keys == {HTTP_ONLY.key}

    def test_function_level_key_covers_every_site_of_that_function(self) -> None:
        sibling = finding("sync:server.py:_BackupKernelReads.list_pipeline_messages#2", entries=("server.py:http_handle",))
        claim = "sync:server.py:_BackupKernelReads.list_pipeline_messages | non-round | entry=server.py:http_handle"
        verdict = gate.evaluate(result_with(POINT_READ, sibling), exemptions(claim), baseline())
        assert verdict.exit_code == 0
        assert verdict.exempted_keys == {POINT_READ.key, sibling.key}

    def test_function_level_claim_must_hold_for_every_covered_site(self) -> None:
        unreachable = finding("sync:server.py:_BackupKernelReads.list_pipeline_messages#2")
        claim = "sync:server.py:_BackupKernelReads.list_pipeline_messages | non-round | entry=server.py:http_handle"
        assert gate.evaluate(result_with(POINT_READ, unreachable), exemptions(claim), baseline()).exit_code == 2

    @pytest.mark.parametrize(
        "claim",
        [
            f"{PER_ROUND.key} | non-round | entry=server.py:_on_load",  # 每轮可达
            f"{HTTP_ONLY.key} | non-round | entry=server.py:not_registered",  # 入口未注册
            f"{HTTP_ONLY.key} | non-round | entry=server.py:_other_handler",  # 入口注册了但到不了
            f"{HTTP_ONLY.key} | non-round | entry=server.py:http_handle | note=历史原因",  # 空泛理由
            f"{HTTP_ONLY.key} | maybe | entry=server.py:http_handle",  # 类别非法
            f"{HTTP_ONLY.key} | non-round",  # 缺必填字段
            f"{HTTP_ONLY.key} | non-round | entry=server.py:http_handle | id=pipeline_id",  # 类一不接受 id
            f"{HTTP_ONLY.key} | non-round | entry",  # 字段形态非法
        ],
    )
    def test_invalid_non_round_claim_cannot_be_judged(self, claim: str) -> None:
        assert gate.evaluate(result_with(PER_ROUND, HTTP_ONLY), exemptions(claim), baseline()).exit_code == 2

    def test_cross_pipeline_claim_on_id_keyed_point_read_passes(self) -> None:
        verdict = gate.evaluate(result_with(POINT_READ), exemptions(CROSS_PIPELINE_CLAIM), baseline())
        assert verdict.exit_code == 0
        assert verdict.exempted_keys == {POINT_READ.key}

    @pytest.mark.parametrize(
        "claim",
        [
            f"{POINT_READ.key} | cross-pipeline | id=pipeline_id",  # 缺外部数据
            f"{POINT_READ.key} | cross-pipeline | external=子任务列表",  # 缺 id
            f"{POINT_READ.key} | cross-pipeline | external=子任务列表 | id=task_id",  # 实参里没有该 id 键
            f"{POINT_READ.key} | cross-pipeline | external=存量数据 | id=pipeline_id",  # 空泛理由
            f"{POINT_READ.key} | cross-pipeline | external=父管道的运行快照 | id=pipeline_id",  # 无可判定锚点
            f"{HTTP_ONLY.key} | cross-pipeline | external=全表导出 | id=pipeline_id",  # 实参里没有 id 键
            f"{PER_ROUND.key} | cross-pipeline | external=本管道 task.status 行 | id=pipeline_id",  # 全量聚合拿不到类二
        ],
    )
    def test_invalid_cross_pipeline_claim_cannot_be_judged(self, claim: str) -> None:
        assert gate.evaluate(result_with(PER_ROUND, HTTP_ONLY, POINT_READ), exemptions(claim), baseline()).exit_code == 2


class TestCrossPipelineOwnData:
    """V-D-02：类二豁免不得用于本管道自身的数据。

    分析核把「id 取自投喂 state 同名键」追成事实（self_sourced，报告披露）；判定面拒
    external 自述本管道自身数据的豁免——自指文本即红，父链键（lineage.parent_*）放行。
    """

    def _claim(self, key: str, external: str = "父管道 pipeline_runs 表的 status 行") -> str:
        return f"{key} | cross-pipeline | external={external} | id=pipeline_id"

    @staticmethod
    def _point(server_body: str, kernel: dict[str, set[str]] | None = None) -> psa.Finding:
        server = step_server("alpha", server_body)
        result = analyze(package("alpha", server), kernel)
        assert result.errors == []
        (finding,) = result.findings
        return finding

    def test_self_describing_external_is_rejected(self) -> None:
        finding = self._point(
            'runs = await plugin.get_capability("service-registry").call("pipeline-runs.list_by_pipeline", '
            '{"pipeline_id": state["pipeline_id"]})\nreturn {"n": len(runs)}'
        )
        assert finding.self_sourced == ("pipeline_id",)  # 分析事实：id 取自本管道 state 同名键
        verdict = gate.evaluate(result_with(finding), exemptions(self._claim(finding.key, "本管道自己的运行快照")), baseline())
        assert verdict.exit_code == 2
        assert "本管道自身" in "\n".join(verdict.lines)

    def test_id_via_local_alias_of_state_same_key_is_tracked(self) -> None:
        finding = self._point(
            'pid = state.get("pipeline_id", "")\n'
            'runs = await plugin.get_capability("service-registry").call("pipeline-runs.list_by_pipeline", {"pipeline_id": pid})\n'
            'return {"n": len(runs)}'
        )
        assert finding.self_sourced == ("pipeline_id",)
        assert "取自本管道 state 同名键" in "\n".join(gate.render_report(result_with(finding)))

    def test_id_from_parent_lineage_key_passes(self) -> None:
        """workspace_lifecycle 形态：值来自 lineage.parent_pipeline_id（本管道以外的父链坐标）→ 可豁免。"""
        finding = self._point(
            'rows = await plugin.get_capability("pipeline-state").call("get", '
            '{"pipeline_id": state["lineage.parent_pipeline_id"]})\nreturn rows',
            kernel={**KERNEL, "pipeline-state": {"list", "update", "get"}},
        )
        assert finding.self_sourced == ()
        assert gate.evaluate(result_with(finding), exemptions(self._claim(finding.key)), baseline()).exit_code == 0

    def test_id_from_unknown_provenance_is_not_rejected(self) -> None:
        """id 值来自形参等无法证明自源的渠道：不做有罪推定（只拒自述性文本与可证明事实）。"""
        finding = self._point(
            'rows = await plugin.get_capability("service-registry").call("pipeline-runs.list_by_pipeline", '
            '{"pipeline_id": parent_id})\nreturn rows'
        )
        assert finding.self_sourced == ()
        assert gate.evaluate(result_with(finding), exemptions(self._claim(finding.key)), baseline()).exit_code == 0


class TestExternalAnchor:
    """V-D-03：external= 必须点名真实存在的符号/键名/表名（可判定锚点），纯描述性理由拒判。"""

    def _finding(self) -> psa.Finding:
        return finding(
            "sync:server.py:_BackupKernelReads.list_pipeline_messages#1",
            faces=("service-registry.messages.list",),
            entries=("server.py:http_handle",),
            id_keys=("pipeline_id",),
        )

    @pytest.mark.parametrize(
        ("external", "ok"),
        [
            ("父管道 pipeline_runs 表的 status 行", True),
            ("父管道行的 task.ws_meta / ws_meta（共享父工作空间的坐标）", True),
            ("pipeline-state.get 的单行", True),
            ("架构需要", False),
            ("父管道的运行快照", False),
            ("历史原因先这样", False),
        ],
    )
    def test_anchor_required(self, external: str, ok: bool) -> None:
        claim = f"sync:server.py:_BackupKernelReads.list_pipeline_messages#1 | cross-pipeline | external={external} | id=pipeline_id"
        verdict = gate.evaluate(result_with(self._finding()), exemptions(claim), baseline())
        assert (verdict.exit_code == 0) is ok
        if not ok:
            text = "\n".join(verdict.lines)
            assert "可判定的锚点" in text or "空泛理由" in text  # 命中空泛词黑名单的先在字段解析层被拒

    def test_cross_pipeline_claim_rejects_relay_sites(self) -> None:
        relay = finding("stop:plugin.py:Task._db_task_status#1", kind="call", faces=())
        claim = f"{relay.key} | cross-pipeline | external=本管道 task.status 行 | id=task_id"
        assert gate.evaluate(result_with(relay), exemptions(claim), baseline()).exit_code == 2

    def test_exempted_sites_do_not_need_baseline_entries(self) -> None:
        baseline_text = baseline(debt(PER_ROUND.key))
        assert gate.evaluate(result_with(PER_ROUND, HTTP_ONLY), exemptions(NON_ROUND_CLAIM), baseline_text).exit_code == 0

    def test_exemption_ledger_summary_must_match_entry_count(self) -> None:
        verdict = gate.evaluate(result_with(HTTP_ONLY), f"{NON_ROUND_CLAIM}\nentries=2\n", baseline())
        assert verdict.exit_code == 2
        assert "豁免名单" in verdict.lines[1] and "entries=2" in verdict.lines[1]

    def test_exemption_ledger_without_summary_cannot_be_judged(self) -> None:
        assert gate.evaluate(result_with(HTTP_ONLY), f"{NON_ROUND_CLAIM}\n", baseline()).exit_code == 2


class TestStaleLedgerEntries:
    def test_exemption_for_vanished_site_is_red(self) -> None:
        verdict = gate.evaluate(result_with(), exemptions(NON_ROUND_CLAIM), baseline())
        assert verdict.exit_code == 1
        assert verdict.lines[0].startswith("pipeline-step-io 闸：豁免条目已失效")

    def test_cannot_judge_outranks_stale_entries(self) -> None:
        """失效条目（红 1）与不成立的声明（红 2）并存时按无法判定处理——不拿半套账本出违规结论。"""
        claims = exemptions(NON_ROUND_CLAIM, f"{PER_ROUND.key} | non-round | entry=server.py:_on_load")
        assert gate.evaluate(result_with(PER_ROUND), claims, baseline()).exit_code == 2


class TestFailClosedVerdicts:
    def test_analysis_errors_win_over_everything(self) -> None:
        verdict = gate.evaluate(
            result_with(errors=("E1 plugins/shared/x/server.py:9 [execute] xx",)), "garbage", "garbage"
        )
        assert verdict.exit_code == 2
        assert verdict.lines[0].endswith("无法判定（fail-closed）：")

    def test_malformed_exemption_line_cannot_be_judged(self) -> None:
        assert gate.evaluate(result_with(), "just a note without pipes\n", baseline()).exit_code == 2


class TestBaselineInit:
    def test_init_round_trip_preserves_attribution_and_hand_written_notes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "baseline.txt"
        monkeypatch.setattr(gate, "BASELINE_PATH", path)
        notes = "# 摘除指引：任务书 C 入库时摘 stop_check 那行"
        previous = "\n".join([notes, debt(PER_ROUND.key), "entries=1", ""])
        assert gate._write_baseline(result_with(PER_ROUND), exemptions(), "") == 0  # 首次建立：没有旧基线
        assert gate._write_baseline(result_with(PER_ROUND, HTTP_ONLY), exemptions(), previous) == 0
        text = path.read_text(encoding="utf-8")
        assert notes in text  # 手写的摘除指引在重建后存活
        assert "owner=任务书 C（声明 + 投喂改写）" in text  # 已有归属原文保留（身份段按实测补齐）
        assert "faces=pipeline-state.list" in text  # 重建的条目带显式身份段
        assert f"{HTTP_ONLY.key} | faces=pipeline-state.list | {gate.UNASSIGNED}" in text  # 新条目记未指派
        assert "entries=2" in text
        assert gate.evaluate(result_with(PER_ROUND, HTTP_ONLY), exemptions(), text).exit_code == 0

    def test_rebuilding_an_up_to_date_baseline_changes_nothing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path = tmp_path / "baseline.txt"
        monkeypatch.setattr(gate, "BASELINE_PATH", path)
        assert gate._write_baseline(result_with(PER_ROUND), exemptions(), "") == 0
        text = path.read_text(encoding="utf-8")
        assert gate._write_baseline(result_with(PER_ROUND), exemptions(), text) == 0
        assert path.read_text(encoding="utf-8") == text

    @pytest.mark.parametrize(
        ("findings", "exemptions_text"),
        [
            (result_with(PER_ROUND), f"{HTTP_ONLY.key} | maybe\nentries=1\n"),  # 豁免类别非法
            (result_with(PER_ROUND), exemptions(f"{HTTP_ONLY.key} | non-round")),  # 豁免缺必填字段
            (result_with(errors=("E1 plugins/shared/x/server.py:9 [execute] xx",)), exemptions()),  # 解析失败
        ],
        ids=["bad-category", "missing-field", "analysis-error"],
    )
    def test_init_refuses_to_rebuild_when_nothing_can_be_judged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, findings: psa.AnalysisResult, exemptions_text: str
    ) -> None:
        monkeypatch.setattr(gate, "BASELINE_PATH", tmp_path / "baseline.txt")
        assert gate._write_baseline(findings, exemptions_text, "") == 2
        assert not (tmp_path / "baseline.txt").exists()

    def test_init_refuses_to_rebuild_on_a_malformed_previous_baseline(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(gate, "BASELINE_PATH", tmp_path / "baseline.txt")
        malformed = f"{PER_ROUND.key} | owner=历史原因\n"
        assert gate._write_baseline(result_with(PER_ROUND), exemptions(), malformed) == 2
        assert not (tmp_path / "baseline.txt").exists()


class TestCommitFaceProvider:
    def test_untracked_files_are_invisible_and_dirty_files_read_index_content(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tracked = "plugins/shared/x/a.py"
        for rel in (tracked, "plugins/shared/x/test_a.py", "plugins/shared/y/b.py"):
            path = tmp_path / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("DISK = 1\n", encoding="utf-8")
        monkeypatch.setattr(ctt, "git_index_files", lambda: {tracked})
        monkeypatch.setattr(ctt, "git_face_changes", lambda: (set(), {tracked}))
        monkeypatch.setattr(ctt, "read_commit_face_text", lambda _p, rel, changes: "INDEX = 1\n" if rel in changes[1] else "")

        provider = gate.CommitFaceProvider(tmp_path)

        assert provider.read(tracked) == "INDEX = 1\n"  # 磁盘 WIP 不计入
        assert provider.exists(tracked) is True
        assert provider.exists("plugins/shared/y/b.py") is False
        assert provider.is_dir("plugins/shared/x") is True
        assert provider.is_dir("plugins/shared/y") is False
        assert provider.list_files("plugins/shared", ".py") == [tracked]
        with pytest.raises(FileNotFoundError):
            provider.read("plugins/shared/y/b.py")


def test_report_lists_sites_and_blind_spots() -> None:
    result = result_with(HTTP_ONLY)
    result.service_calls["sync"] = ["task_service.get_task @ server.py:9"]
    result.external_imports["sync"] = ["plugins/shared/tasks/service_access.py"]
    report = "\n".join(gate.render_report(result))
    assert HTTP_ONLY.key in report and "[盲区·进程内服务] task_service.get_task" in report
    assert "[盲区·未分析 import] plugins/shared/tasks/service_access.py" in report


def test_real_repo_is_consistent_with_baseline_and_exemptions() -> None:
    """负控制（防恒绿）：真实仓当前状态 + 已入库基线/豁免，检查器实跑必须退出 0。"""
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "check_pipeline_step_io.py")],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert "pipeline-step-io 闸通过" in proc.stdout


class TestGateCliExits:
    """CLI 出口（fail-closed 面）：真源漂移 / E7 / --report / --init 的实跑用例。"""

    @staticmethod
    def _run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "check_pipeline_step_io.py"), *args],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    def test_cli_report_prints_the_audit_table(self) -> None:
        proc = self._run("--report")
        assert proc.returncode == 0
        assert "pipeline-step-io 闸通过" in proc.stdout
        assert "== pipeline-step-io 审计表 ==" in proc.stdout
        assert "[清单外命名空间]" in proc.stdout  # V-D-07 的披露出口

    def test_kernel_truth_drift_exits_2_at_the_cli(self, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
        monkeypatch.setattr(gate, "parse_kernel_table", lambda: {"pipeline-state": {"list"}})
        assert gate.main([]) == 2
        assert "漂移" in capsys.readouterr().err

    def test_cli_init_writes_identity_then_evaluates_green(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--init 在真实内核服务表下按实测重建（带身份段）；随后常规评估以账本文件收敛。"""
        repo = tmp_path / "repo"
        (repo / "plugins" / "shared" / "vio").mkdir(parents=True)
        (repo / ".github").mkdir(parents=True)
        (repo / "plugins" / "shared" / "vio" / "plugin.json").write_text(
            json.dumps(
                {
                    "id": "vio",
                    "plugin_type": "pipeline",
                    "language": "python",
                    "entry": "python server.py",
                    "invoke_entry": "vio.execute",
                    "capabilities": {"tools": []},
                }
            ),
            encoding="utf-8",
        )
        (repo / "plugins" / "shared" / "vio" / "server.py").write_text(
            "from agentos_plugin_sdk import AgentOSPlugin\n"
            "\n"
            'plugin = AgentOSPlugin("vio")\n'
            "\n"
            "\n"
            '@plugin.tool(name="vio.execute", schema={"type": "object"})\n'
            "async def execute(state, config=None):\n"
            '    return await plugin.get_capability("pipeline-state").call("list", {})\n',
            encoding="utf-8",
        )
        (repo / ".github" / "pipeline-step-io-baseline.txt").write_text("entries=0\n", encoding="utf-8")
        (repo / ".github" / "pipeline-step-io-exemptions.txt").write_text("entries=0\n", encoding="utf-8")
        monkeypatch.setattr(gate, "ROOT", repo)
        monkeypatch.setattr(gate, "BASELINE_PATH", repo / ".github" / "pipeline-step-io-baseline.txt")
        monkeypatch.setattr(gate, "EXEMPTIONS_PATH", repo / ".github" / "pipeline-step-io-exemptions.txt")
        monkeypatch.setattr(ctt, "git_index_files", lambda: None)  # 非 git 退化：临时树全量磁盘
        monkeypatch.setattr(ctt, "git_face_changes", lambda: None)
        assert gate.main(["--init"]) == 0
        text = gate.BASELINE_PATH.read_text(encoding="utf-8")
        assert "faces=pipeline-state.list" in text and "entries=1" in text
        assert gate.main([]) == 0

    def test_cli_unparseable_manifest_fails_closed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
        repo = tmp_path / "repo"
        (repo / "plugins" / "shared" / "bad").mkdir(parents=True)
        (repo / ".github").mkdir(parents=True)
        (repo / "plugins" / "shared" / "bad" / "plugin.json").write_text("{ not json", encoding="utf-8")
        (repo / ".github" / "b.txt").write_text("entries=0\n", encoding="utf-8")
        (repo / ".github" / "e.txt").write_text("entries=0\n", encoding="utf-8")
        monkeypatch.setattr(gate, "ROOT", repo)
        monkeypatch.setattr(gate, "BASELINE_PATH", repo / ".github" / "b.txt")
        monkeypatch.setattr(gate, "EXEMPTIONS_PATH", repo / ".github" / "e.txt")
        monkeypatch.setattr(ctt, "git_index_files", lambda: None)
        monkeypatch.setattr(ctt, "git_face_changes", lambda: None)
        assert gate.main([]) == 2
        assert "E7" in capsys.readouterr().err


class TestLedgerFieldValidation:
    """账本字段级的格式问题分支（重复字段 / 键形态 / id 落单 / 身份段渲染）。"""

    def test_duplicate_and_bad_key_fields_are_reported(self) -> None:
        text = "a:b:c#1 | non-round | entry=x | entry=y | note=n\nentries=1\n"
        _exemptions, problems = gate.parse_exemptions(text)
        assert any("重复" in p for p in problems)
        text2 = "键没有冒号 | non-round | entry=x\nentries=1\n"
        _exemptions2, problems2 = gate.parse_exemptions(text2)
        assert any("须为 <插件>:<文件>:<函数>" in p for p in problems2)

    def test_id_field_without_identity_is_a_format_problem(self) -> None:
        _entries, problems = gate.parse_baseline("a:b:c#1 | id=pipeline_id | owner=X | remove_when=Y\nentries=1\n")
        assert any("id=" in p and "身份段" in p for p in problems)

    def test_identity_fields_render_faces_readers_and_ids(self) -> None:
        direct = finding("p:a.py:f#1", faces=("pipeline-state.list", "db-read.query"), id_keys=("pipeline_id",))
        assert gate._identity_fields(direct) == [
            "faces=db-read.query,pipeline-state.list",
            "id=pipeline_id",
        ]
        relay = finding("p:a.py:g#1", kind="call", faces=(), readers=("lib.py:read_rows",))
        assert gate._identity_fields(relay) == ["readers=lib.py:read_rows"]
