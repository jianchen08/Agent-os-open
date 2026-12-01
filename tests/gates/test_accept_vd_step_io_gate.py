# @feature: FP-GATE 管道步骤插件存储读取守卫 | @ci: python-coverage
"""验收 V-D（独立验收方签发）：pipeline-step-io 机械闸的行为契约锁。

与实现方自测（``test_check_pipeline_step_io.py``）相互独立——本文件不复用其夹具，
合成插件与内核服务桩表在此自建。断言分两类：

- **已独立验证的契约**（必须绿）：注入链连通、点查一律算、只读投喂不报、fail-closed
  退出码 2、豁免字段可判定、基线双向棘轮、真源漂移。
- **缺陷锁**（``xfail(strict=True)``）：断言的是**应当成立**而当前实现不成立的行为。
  实现修好后变 XPASS，strict 报错，届时摘掉标记。缺陷编号对应对应验收交回清单。
  V-D-01～07 已于 2026-11-26 修复复核通过摘标记（57a7e1168a / bf1a5d8c7b / a2e7670f52）；
  本文件已无遗留缺陷锁。

本文件对实现方只读：修实现使其通过，不改断言。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from textwrap import dedent

import pytest

pytestmark = pytest.mark.unit

_SCRIPTS = str(Path(__file__).resolve().parents[2] / "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import check_pipeline_step_io as gate  # noqa: E402
import pipeline_step_io_analysis as psa  # noqa: E402

#: 内核内建服务桩表：只列本文件用到的命名空间；须覆盖分析核读面清单的全部键（否则真源漂移）。
KERNEL: dict[str, set[str]] = {
    "pipeline-state": {"list", "update"},
    "pipeline-runs": {"list"},
    "pipeline-summaries": {"get", "list", "save", "update"},
    "traces": {"list"},
    "messages": {"list"},
    "service-registry": {
        "messages.list",
        "traces.list",
        "traces.list_by_pipeline",
        "pipeline-runs.list",
        "pipeline-runs.list_by_pipeline",
    },
    "execution-records": {"append", "count", "delete_by_session", "list"},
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
    "transient": {"set", "get", "list", "clear"},
    "pipeline-executor": {"get_run_status"},
}

SERVER = dedent(
    """
    from agentos_plugin_sdk import AgentOSPlugin

    plugin = AgentOSPlugin("{pid}")

    {body}


    @plugin.tool(name="{pid}.execute", schema={{"type": "object"}})
    async def execute(state, config=None):
    {ret}
    """
).lstrip()

READ_ALL = dedent(
    """
    async def read_all(plugin):
        handle = plugin.get_capability("pipeline-state")
        return await handle.call("list", {})
    """
).lstrip()

POINT_LOOKUP = (
    'handle = plugin.get_capability("service-registry")\n'
    '    runs = await handle.call("pipeline-runs.list_by_pipeline", {"pipeline_id": state["pipeline_id"]})\n'
    '    return {"n": len(runs)}'
)
FULL_SCAN = (
    'handle = plugin.get_capability("pipeline-state")\n'
    '    rows = await handle.call("list", {})\n'
    '    return {"n": len(rows)}'
)


def manifest(pid: str, *, language: str | None = "python", invoke_entry: str | None = None) -> str:
    body: dict[str, object] = {
        "id": pid,
        "plugin_type": "pipeline",
        "entry": "python server.py",
        "invoke_entry": invoke_entry or f"{pid}.execute",
        "capabilities": {"tools": [], "lifecycle_hooks": ["on_load"]},
        "state": {"reads": ["pipeline_id", "task.id"]},
    }
    if language is not None:
        body["language"] = language
    return json.dumps(body)


def package(
    pid: str,
    *,
    step: str | None = None,
    body: str = "",
    plugin_py: str | None = None,
    support: dict[str, str] | None = None,
    manifest_text: str | None = None,
    server_text: str | None = None,
    **manifest_kw: object,
) -> dict[str, str]:
    """步骤提供方合成包；``step`` 是每轮步骤函数体（已去缩进）。"""
    server = SERVER.format(
        pid=pid, body=dedent(body).strip("\n"), ret="    return {}" if step is None else "    return await step(state)"
    )
    if step is not None:
        body_lines = [("    " + line.strip()) if line.strip() else "" for line in dedent(step).splitlines()]
        server += "\n\n\nasync def step(state):\n" + "\n".join(body_lines) + "\n"
    base = f"plugins/shared/{pid}"
    files = {
        f"{base}/plugin.json": manifest_text or manifest(pid, **manifest_kw),
        f"{base}/server.py": server_text or server,
    }
    if plugin_py is not None:
        files[f"{base}/plugin.py"] = dedent(plugin_py).lstrip()
    files.update(support or {})
    return files


def analyze(files: dict[str, str], kernel: dict[str, set[str]] | None = None) -> psa.AnalysisResult:
    return psa.analyze(psa.MemorySourceProvider(files), kernel or KERNEL)


#: 空账本不是空串：检查器要求账本有且只有一行与条数一致的 ``entries=`` 摘要，空串 = 账本无效（退出码 2）。
EMPTY_LEDGER = "entries=0\n"


def verdict(result: psa.AnalysisResult, exemptions: str = EMPTY_LEDGER, baseline: str = EMPTY_LEDGER) -> gate.Verdict:
    return gate.evaluate(result, exemptions, baseline)


def ledger(lines: list[str], *, header: str = "") -> str:
    """合法账本文本：注释行 + 条目行 + 与条数一致的 entries 摘要行。"""
    return "\n".join([*(f"# {header}" if header else ""), *lines, f"entries={len(lines)}", ""])


def exit_code(files: dict[str, str], exemptions: str = EMPTY_LEDGER, baseline: str = EMPTY_LEDGER) -> int:
    return verdict(analyze(files), exemptions, baseline).exit_code


# ── 已验证的契约：调用点连通与每轮可达 ───────────────────────────────


def test_injection_chain_reader_defined_in_on_load_is_per_round() -> None:
    """任务书四-甲 a：读取器定义在 on_load、经 setter 注入、在步骤函数里被调用 → 每轮可达的存储读取。"""
    files = package(
        "vd_a",
        step="rows = await load_rows()\n    return {'n': len(rows)}",
        body=dedent(
            """
            @plugin.on_load
            async def _on_load(params):
                async def _read_state_rows():
                    handle = plugin.get_capability("pipeline-state")
                    rows = await handle.call("list", {})
                    return rows if isinstance(rows, list) else []

                set_state_reader(_read_state_rows)
            """
        ),
        plugin_py=dedent(
            """
            _state_reader = None


            def set_state_reader(reader):
                global _state_reader
                _state_reader = reader


            async def load_rows():
                reader = _state_reader
                return await reader() if reader else []
            """
        ),
    )
    files[f"plugins/shared/vd_a/server.py"] = files["plugins/shared/vd_a/server.py"].replace(
        "plugin = AgentOSPlugin(", "from plugin import load_rows, set_state_reader\n\nplugin = AgentOSPlugin(", 1
    )
    result = analyze(files)
    (finding,) = result.findings
    assert result.errors == []
    assert finding.key == "vd_a:server.py:_on_load.<locals>._read_state_rows#1"
    assert finding.per_round is True
    assert finding.faces == ("pipeline-state.list",)
    assert finding.roots == ("server.py:execute",)
    assert verdict(result).exit_code == 1


def test_fed_state_reads_only_is_clean() -> None:
    """任务书四-甲 b：只读投喂进来的 state，不触碰存储 → 不报。"""
    files = package(
        "vd_b",
        step='task_id = state.get("task.id")\n    pipeline_id = state["pipeline_id"]\n    return {"t": task_id, "p": pipeline_id}',
    )
    result = analyze(files)
    assert result.findings == []
    assert result.errors == []
    assert verdict(result).exit_code == 0


def test_point_lookup_with_pipeline_id_is_still_a_site() -> None:
    """带 pipeline_id 的点查一律算（用户裁定 3）。"""
    result = analyze(package("vd_c", step=POINT_LOOKUP))
    (finding,) = result.findings
    assert finding.faces == ("service-registry.pipeline-runs.list_by_pipeline",)
    assert finding.id_keys == ("pipeline_id",)
    assert finding.per_round is True
    assert verdict(result).exit_code == 1


@pytest.mark.parametrize(
    ("import_line", "support"),
    [
        ("from vd_reader import read_all", {"plugins/shared/vd_reader.py": READ_ALL}),
        (
            "from _libs.vd_pkg.mod import read_all",
            {"plugins/shared/_libs/vd_pkg/__init__.py": "", "plugins/shared/_libs/vd_pkg/mod.py": READ_ALL},
        ),
    ],
    ids=["shared-root-bare-module", "libs-package"],
)
def test_shared_library_reader_is_connected(import_line: str, support: dict[str, str]) -> None:
    """任务书 N1：调用 SDK / 共享库里的读取函数同样算（共享根裸模块与 _libs 包两种真实形态）。"""
    step = f"{import_line}\n    rows = await read_all(plugin)\n    return {{'n': len(rows)}}"
    result = analyze(package("vd_d", step=step, support=support))
    (finding,) = result.findings
    assert result.errors == []
    assert finding.per_round is True
    assert finding.kind == "call"
    assert verdict(result).exit_code == 1


def test_write_face_is_not_a_read() -> None:
    files = package("vd_e", step='await plugin.get_capability("pipeline-state").call("update", {"k": "v"})\n    return {}')
    result = analyze(files)
    assert result.findings == []
    assert result.errors == []


def test_non_round_reader_reachable_only_from_tool_handler() -> None:
    """读取器只挂在工具调用面：判非每轮，并给出能到达它的已注册入口。"""
    files = package(
        "vd_f",
        body=dedent(
            """
            async def _read_rows():
                handle = plugin.get_capability("pipeline-state")
                return await handle.call("list", {})


            @plugin.tool(name="vd_f.admin_dump", schema={"type": "object"})
            async def admin_dump():
                return await _read_rows()
            """
        ),
    )
    (finding,) = analyze(files).findings
    assert finding.key == "vd_f:server.py:_read_rows#1"
    assert finding.per_round is False
    assert finding.entries == ("server.py:admin_dump",)


# ── 已验证的契约：fail-closed（解析不了 = 退出码 2，不是 0）────────────

FAIL_CLOSED = {
    "E1-namespace-not-reducible": package(
        "vd_e1", step='ns = state.get("ns")\n    handle = plugin.get_capability(ns)\n    return await handle.call("log", {})'
    ),
    "E2-method-not-reducible": package(
        "vd_e2", step='handle = plugin.get_capability("pipeline-state")\n    m = state.get("m")\n    return await handle.call(m, {})'
    ),
    "E2-method-not-in-kernel-table": package(
        "vd_e2b",
        step='handle = plugin.get_capability("pipeline-state")\n    return await handle.call("get", {"pipeline_id": state["pipeline_id"]})',
    ),
    "E3-unknown-handle": package(
        "vd_e3",
        body="async def take(handle):\n    return await handle.call('list', {})",
        step="return await take(object())",
    ),
    "E4-eval-face-literal": package(
        "vd_e4",
        step='handle = plugin.get_capability("pipeline-state")\n    method = eval("pipeline-state.list")\n    return await handle.call(method, {})',
    ),
    "E4-subscript-face-literal": package(
        "vd_e4b",
        step='table = {"pipeline-state.list": "list"}\n    handle = plugin.get_capability("pipeline-state")\n'
        '    return await handle.call(table["pipeline-state.list"], {})',
    ),
    "E5-no-per-round-root": package(
        "vd_e5", step=FULL_SCAN, invoke_entry="vd_e5.nope"
    ),
    "E7-manifest-unparseable": package("vd_e7", manifest_text="{ not json"),
    "E7-syntax-error": package("vd_e7b", server_text="def broken(:\n    pass\n"),
}


@pytest.mark.parametrize("label", sorted(FAIL_CLOSED))
def test_unparseable_structures_fail_closed_with_exit_2(label: str) -> None:
    result = analyze(FAIL_CLOSED[label])
    assert result.errors, label
    assert verdict(result).exit_code == 2


def test_truth_drift_between_read_face_list_and_kernel_table_raises() -> None:
    with pytest.raises(psa.TruthDriftError):
        psa.analyze(psa.MemorySourceProvider(package("vd_t")), {"pipeline-runs": {"list"}})


# ── 已验证的契约：豁免可判定 ─────────────────────────────────────────


def test_cross_pipeline_exemption_needs_id_key() -> None:
    line = "vd_p:server.py:step#1 | cross-pipeline | external=父管道 pipeline_runs 表的 status 行"
    assert exit_code(package("vd_p", step=POINT_LOOKUP), ledger([line])) == 2


def test_cross_pipeline_exemption_rejects_vague_word_list() -> None:
    line = "vd_p:server.py:step#1 | cross-pipeline | external=历史原因先这样 | id=pipeline_id"
    assert exit_code(package("vd_p", step=POINT_LOOKUP), ledger([line])) == 2


def test_cross_pipeline_exemption_rejects_id_key_absent_from_arguments() -> None:
    line = "vd_p:server.py:step#1 | cross-pipeline | external=父管道的运行快照 | id=task_id"
    assert exit_code(package("vd_p", step=POINT_LOOKUP), ledger([line])) == 2


def test_full_scan_cannot_get_cross_pipeline_exemption() -> None:
    line = "vd_p:server.py:step#1 | cross-pipeline | external=全部管道状态 | id=pipeline_id"
    assert exit_code(package("vd_p", step=FULL_SCAN), ledger([line])) == 2


def test_per_round_site_cannot_get_non_round_exemption() -> None:
    line = "vd_p:server.py:step#1 | non-round | entry=server.py:execute"
    assert exit_code(package("vd_p", step=POINT_LOOKUP), ledger([line])) == 2


def test_well_formed_cross_pipeline_exemption_passes() -> None:
    line = "vd_p:server.py:step#1 | cross-pipeline | external=父管道 pipeline_runs 表的 status 行（父任务还在跑时裁决提醒） | id=pipeline_id"
    assert exit_code(package("vd_p", step=POINT_LOOKUP), ledger([line])) == 0


def test_non_round_exemption_needs_registered_reachable_entry() -> None:
    files = package(
        "vd_q",
        body=dedent(
            """
            async def _read_rows():
                handle = plugin.get_capability("pipeline-state")
                return await handle.call("list", {})


            @plugin.tool(name="vd_q.admin_dump", schema={"type": "object"})
            async def admin_dump():
                return await _read_rows()
            """
        ),
    )
    key = "vd_q:server.py:_read_rows#1"
    assert exit_code(files, ledger([f"{key} | non-round | entry=server.py:nope"])) == 2
    ok = f"{key} | non-round | entry=server.py:admin_dump"
    assert exit_code(files, ledger([ok])) == 0


# ── 已验证的契约：基线双向棘轮 ───────────────────────────────────────


def test_stale_baseline_entry_is_red() -> None:
    """任务书四-甲 d：基线里加一条实际并不违规的条目 → 红。"""
    line = "ghost:plugin.py:fn#1 | owner=修复线X | remove_when=ghost 改写入库的同刀"
    out = verdict(analyze(package("vd_g")), baseline=ledger([line]))
    assert out.exit_code == 1
    assert any("已失效" in text for text in out.lines)


def test_site_outside_baseline_is_red_and_passes_once_listed() -> None:
    """任务书四-甲 e：不在基线的违规 → 红；带 owner/remove_when 登记后 → 通过。"""
    files = package("vd_h", step=FULL_SCAN)
    key = "vd_h:server.py:step#1"
    assert verdict(analyze(files)).exit_code == 1
    line = f"{key} | owner=修复线X | remove_when=vd_h 改写入库的同刀"
    assert exit_code(files, baseline=ledger([line])) == 0


def test_baseline_entry_requires_owner_and_remove_when() -> None:
    line = "vd_h:server.py:step#1 | owner=修复线X"
    assert exit_code(package("vd_h", step=FULL_SCAN), baseline=ledger([line])) == 2


def test_ledger_summary_line_must_match_entry_count() -> None:
    files = package("vd_h", step=FULL_SCAN)
    good = ledger(["vd_h:server.py:step#1 | owner=X | remove_when=Y"])
    assert exit_code(files, baseline=good) == 0
    assert exit_code(files, baseline=good.replace("entries=1", "entries=4")) == 2
    assert exit_code(files, exemptions=ledger(["x:y:z#1 | non-round | entry=a.b"]).replace("entries=1", "entries=9")) == 2


def test_extra_call_site_in_baseline_function_is_reported_as_new() -> None:
    """基线一条，同函数变成两个调用点：多出的那个仍被报新增。"""
    step = (
        'handle = plugin.get_capability("db-admin")\n'
        '    rows = await handle.call("table_query", {"table": "tasks", "limit": 5000})\n'
        '    more = await plugin.get_capability("pipeline-state").call("list", {})\n'
        '    return {"n": len(rows) + len(more)}'
    )
    line = "vd_s:server.py:step#1 | owner=修复线X | remove_when=改写入库的同刀"
    out = verdict(analyze(package("vd_s", step=step)), baseline=ledger([line]))
    assert out.exit_code == 1
    assert "vd_s:server.py:step#2" in {f.key for f in out.violations}


# ── 缺陷锁：断言应当成立的行为（xfail strict，修好后须摘标记）──────────


# V-D-01 修复复核通过（57a7e1168a：基线身份段 faces=/readers=/id= + 键与身份双重匹配），2026-11-26 摘标记。
def test_baseline_entry_must_not_cover_a_replacement_call_site() -> None:
    """基线登记的是 ``pipeline-state.list``；同一函数换成整表读后，旧条目应失效、新读取应报新增。"""
    replacement = (
        'handle = plugin.get_capability("db-admin")\n'
        '    rows = await handle.call("table_query", {"table": "tasks", "limit": 5000})\n'
        '    return {"n": len(rows)}'
    )
    line = "vd_r:server.py:step#1 | owner=修复线X | remove_when=把 pipeline-state.list 改为投喂后入库的同刀"
    out = verdict(analyze(package("vd_r", step=replacement)), baseline=ledger([line]))
    assert out.exit_code == 1


# V-D-02 修复复核通过（bf1a5d8c7b：external 自指标记拒判 + 分析核 self_sourced 事实进 --report），2026-11-26 摘标记。
def test_cross_pipeline_exemption_must_not_cover_own_pipeline_lookup() -> None:
    """读的是本管道自己的行（pipeline_id 取自本管道 state），类二不应放行。"""
    line = "vd_o:server.py:step#1 | cross-pipeline | external=本管道自己的运行快照 | id=pipeline_id"
    assert exit_code(package("vd_o", step=POINT_LOOKUP), ledger([line])) != 0


# V-D-03 修复复核通过（bf1a5d8c7b：external 须含可判定锚点，纯描述性理由拒判），2026-11-26 摘标记。
def test_vague_reason_outside_the_word_list_is_rejected() -> None:
    line = "vd_v:server.py:step#1 | cross-pipeline | external=架构需要 | id=pipeline_id"
    assert exit_code(package("vd_v", step=POINT_LOOKUP), ledger([line])) == 2


# V-D-04 修复复核通过（a2e7670f52：缺 language 归不了类即 E7 拒判），2026-11-26 摘标记。
def test_step_provider_without_language_fails_closed() -> None:
    assert verdict(analyze(package("vd_l", step=FULL_SCAN, language=None))).exit_code == 2


# V-D-05 修复复核通过（a2e7670f52：db-admin.execute 按 sql 字面量判读写，归约不了拒判），2026-11-26 摘标记。
def test_db_admin_execute_select_is_a_storage_read() -> None:
    step = (
        'handle = plugin.get_capability("db-admin")\n'
        '    res = await handle.call("execute", {"sql": "SELECT status FROM pipeline_state"})\n'
        "    return res"
    )
    assert verdict(analyze(package("vd_x", step=step))).exit_code == 1


# V-D-06 修复复核通过（a2e7670f52：capcall 值形态使 call 别名与直调同权判定），2026-11-26 摘标记。
def test_bound_method_alias_of_capability_call_is_connected() -> None:
    step = 'handle = plugin.get_capability("pipeline-state")\n    f = handle.call\n    rows = await f("list", {})\n    return {"n": len(rows)}'
    assert verdict(analyze(package("vd_m", step=step))).exit_code == 1


# V-D-07 修复复核通过（a2e7670f52：清单外命名空间按插件记账进 --report 披露），2026-11-26 摘标记。
def test_out_of_list_namespace_calls_are_disclosed_in_report() -> None:
    step = (
        'ex = plugin.get_capability("pipeline-executor")\n'
        '    status = await ex.call("get_run_status", {"run_id": state.get("run_id")})\n'
        '    tr = plugin.get_capability("transient")\n'
        '    val = await tr.call("get", {"key": "x"})\n'
        "    return {\"status\": status, \"val\": val}"
    )
    report = "\n".join(gate.render_report(analyze(package("vd_n", step=step))))
    assert "pipeline-executor.get_run_status" in report
    assert "transient.get" in report
