# @feature: FP-0.2.〇 管道引擎 | @vision: V2 全能闭环 | @ci: plugins-coverage
"""approval.fold 只读引擎投喂 state（本管道审批票经 `state.reads` 声明切片投喂）。

用户裁定（2026-11-25）：当前管道的数据只有一个合法读取路径——内存；运行时引擎
按 manifest `state.reads` 把字段传给插件，插件不自己读库。此前本步每个 LLM 轮
经 `pipeline-state.list` 做一次全库聚合、再按本管道过滤，只为读自己这一行的
`approval.tickets.*`：成本随库内管道总数增长，在单连接存储上与其它管道排队
（会话管道也不例外）。

审批票是动态键族（`approval.tickets.<id>` 与兄弟标记键 `approval.tickets.<id>.consumed_at`），
manifest 以 `state.reads` 的前缀通配条目 `approval.tickets.*` 声明。票的写者只有
本插件的交互服务，写入经 `pipeline-state.update`——内核落库后投递托盘，引擎在步
边界并入运行中工作态，本步按声明即可读到。

断言面：
- 声明在位，且按声明切片后票 / 标记键 / `prompt.dynamic_vars` 可见、其余键不进；
- 折叠行为逐条对照（待决聚合、已决注入、两阶段清理、G7 不重复注入、降级契约）；
- 跨轮：清理写入经步边界并回工作态后下一轮零动作；删除失败下一轮只补删；
- 替身被问 `list` 即判违规——用例全绿反证本步零聚合读。
"""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[3]
_HUMAN_DIR = _REPO_ROOT / "plugins" / "shared" / "human"
_SHARED_ROOT = _REPO_ROOT / "plugins" / "shared"
_SDK_DIR = _REPO_ROOT / "plugins" / "sdk" / "src"

for _p in (_HUMAN_DIR, _SHARED_ROOT, _SDK_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from _libs.testing.state_slice import CONTROL_KEYS, manifest_reads, slice_feed  # noqa: E402

_READS = manifest_reads(_HUMAN_DIR)
_PID = "p1"
_PREFIX = "approval.tickets."


def _load_server(name: str = "human_server_fold_feed") -> Any:
    """按显式路径装载 server.py（真实 SDK 装配，唯一模块名互不污染）。"""
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, _HUMAN_DIR / "server.py")
    assert spec is not None, f"Cannot load {_HUMAN_DIR / 'server.py'}"
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class KernelLikeStateCap:
    """pipeline-state capability 替身：镜像内核 update 写面的可观察行为。

    run 在飞时（approval.fold 的真实运行形态）一次 update 落库后原样投递托盘，
    引擎在步边界并入工作态。这里把投递暂存在 ``pending``，由用例在「步边界」
    显式并入（:meth:`merge_into`，与内核同序：先 upsert 后键删，并入后取空）。
    被问 ``list`` 即判违规——本步没有任何理由做全库聚合读。
    """

    def __init__(self, *, fail_delete: bool = False) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.pending: list[dict[str, Any]] = []
        self.fail_delete = fail_delete

    async def call(self, method: str, params: dict[str, Any], timeout: float | None = None) -> Any:
        self.calls.append((method, params))
        assert method == "update", f"approval.fold 不得调用 pipeline-state.{method}（只许写）"
        delete_keys = params.get("delete_keys") or []
        if self.fail_delete and delete_keys:
            raise RuntimeError("db busy (fake)")
        self.pending.append(params)
        return {"status": "updated", "pipeline_id": params["pipeline_id"]}

    def merge_into(self, working: dict[str, Any]) -> None:
        """步边界：按投递序把托盘写入并入工作态。"""
        for params in self.pending:
            for key, value in (params.get("fields") or {}).items():
                working[key] = value
            for key in params.get("delete_keys") or []:
                working.pop(key, None)
        self.pending.clear()

    def updates(self) -> list[dict[str, Any]]:
        return [params for method, params in self.calls if method == "update"]


def _ticket(tid: str, title: str = "合并分支", **over: Any) -> dict[str, Any]:
    ticket: dict[str, Any] = {
        "ticket_id": tid,
        "category": "decision",
        "blocking": False,
        "title": title,
        "status": "pending",
        "pipeline_id": _PID,
        "decision": None,
        "consumed_at": None,
    }
    ticket.update(over)
    return ticket


def _decided(tid: str, title: str, status: str = "approved", option: str = "approve") -> dict[str, Any]:
    return _ticket(
        tid,
        title,
        status=status,
        decision={"response_type": "answered", "selected_option": option},
    )


def _working(*tickets: dict[str, Any], content: str = "本轮上下文") -> dict[str, Any]:
    """一轮管道的工作态：票 + 与本步无关的键（未声明键、兄弟标记键）。"""
    working: dict[str, Any] = {
        "pipeline_id": _PID,
        "prompt.dynamic_vars": {"content": content},
        "messages": [{"role": "user", "content": "做任务"}],
        "task.status": "running",
        "approval.inbox_rev": 3,
    }
    for ticket in tickets:
        working[f"{_PREFIX}{ticket['ticket_id']}"] = ticket
    return working


def _fed(working: dict[str, Any]) -> dict[str, Any]:
    """按 manifest 声明切片（与引擎投喂同形）。"""
    return slice_feed(working, _READS)


async def _fold(server: Any, cap: KernelLikeStateCap | None, working: dict[str, Any]) -> dict[str, Any]:
    if cap is not None:
        server.plugin._capabilities["pipeline-state"] = cap  # type: ignore[attr-defined]
    result = await server.approval_fold(_fed(working), None)
    assert isinstance(result, dict), f"approval_fold 返回形态异常: {result!r}"
    return dict(result["state_updates"])


def _injected(updates: dict[str, Any]) -> str:
    return str(updates["prompt.dynamic_vars"]["content"])


# ══ 声明与切片 ════════════════════════════════════════════════════════


class TestDeclaration:
    def test_manifest_declares_the_ticket_family_and_dynamic_vars(self) -> None:
        assert f"{_PREFIX}*" in _READS, "审批票是动态键族，须经 state.reads 前缀通配声明"
        assert "prompt.dynamic_vars" in _READS, "折叠注入点是 prompt.dynamic_vars，须声明"

    def test_slice_carries_tickets_markers_and_dynamic_vars_only(self) -> None:
        working = _working(_ticket("ap-1", "合并 12 个文件"))
        working[f"{_PREFIX}ap-1.consumed_at"] = "2026-11-25T00:00:00Z"
        working["approval.tickets_extra"] = "边界外"

        fed = _fed(working)

        assert fed == {
            "pipeline_id": _PID,
            "prompt.dynamic_vars": {"content": "本轮上下文"},
            "approval.tickets.ap-1": _ticket("ap-1", "合并 12 个文件"),
            "approval.tickets.ap-1.consumed_at": "2026-11-25T00:00:00Z",
        }, "切片恰为控制键 + 声明键 + 前缀下的票与标记键；消息与未声明键不进"

    def test_slice_without_tickets_fabricates_nothing(self) -> None:
        fed = _fed(_working())

        assert fed == {"pipeline_id": _PID, "prompt.dynamic_vars": {"content": "本轮上下文"}}
        assert f"{_PREFIX}*" not in fed, "通配条目自身的字面键名不得被造出来"

    @pytest.mark.parametrize("entry", [".*", "a..*", ".a.*", "a*b.*", "a.*.b", "task.*.status"])
    def test_slice_malformed_star_forms_are_exact_keys_not_wildcards(self, entry: str) -> None:
        """与内核同判定（输入表同 invoker 单测）：畸形条目不是通配，按精确键解析。"""
        fed = slice_feed({"pipeline_id": _PID, "task.status": "running"}, [entry])

        assert fed == {"pipeline_id": _PID}, f"{entry} 按精确键解析（无此键 → 省略）"

    @pytest.mark.parametrize(
        ("entry", "head"),
        [
            ("approval.tickets.*", "approval.tickets"),
            ("task.owned.*", "task.owned"),
            ("lineage.*", "lineage"),
            ("a-b_c.d1.*", "a-b_c.d1"),
        ],
    )
    def test_slice_wildcard_head_matches_kernel_table(self, entry: str, head: str) -> None:
        """合法通配给出前缀头（输入表同 core 单测 state_reads_wildcard_head_accepts_only_literal_namespace_prefix）。"""
        from _libs.testing.state_slice import wildcard_head

        assert wildcard_head(entry) == head

    def test_fold_reads_only_declared_keys(self) -> None:
        """本步的字面读点 ∈ 声明 ∪ 控制键（server.py 不在声明闸的扫描面，这里补上）。"""
        tree = ast.parse((_HUMAN_DIR / "server.py").read_text(encoding="utf-8"))
        funcs = [
            node
            for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name in ("approval_fold", "_approval_fold_impl")
        ]
        assert len(funcs) == 2, "折叠入口与实现两个函数都应在位"
        reads = {
            node.args[0].value
            for func in funcs
            for node in ast.walk(func)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "state"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        }
        assert reads, "字面读点扫描失效"
        undeclared = sorted(reads - set(_READS) - set(CONTROL_KEYS))
        assert not undeclared, f"读了未声明的键（切片后恒读不到）：{undeclared}"


# ══ 单轮折叠行为 ════════════════════════════════════════════════════════


class TestFoldSingleRound:
    async def test_pending_tickets_folded_into_dynamic_vars_tail(self) -> None:
        cap = KernelLikeStateCap()
        server = _load_server()

        updates = await _fold(
            server,
            cap,
            _working(
                _ticket("ap-1", "合并 12 个文件"),
                _ticket("ap-2", "删除 build 目录", category="permission", blocking=True),
            ),
        )

        content = _injected(updates)
        assert content.startswith("本轮上下文\n\n"), "尾部追加，不覆盖原内容"
        assert content.index("合并 12 个文件") < content.index("删除 build 目录"), "按票键序"
        assert "- 合并 12 个文件（decision）" in content
        assert "- 【须当场处理】删除 build 目录（permission）" in content, "blocking 标记与分类"
        assert "已收敛的审批决定" not in content, "无已决票不出已决段"
        assert list(updates) == ["prompt.dynamic_vars"], "待决票不产生清理写"
        assert cap.calls == [], "待决轮零 capability 调用"

    @pytest.mark.parametrize(
        ("status", "word"),
        [("approved", "已批准"), ("denied", "已拒绝"), ("expired", "已过期"), ("withdrawn", "已撤回")],
    )
    async def test_decided_ticket_injected_with_decision_word_then_cleaned(self, status: str, word: str) -> None:
        cap = KernelLikeStateCap()
        server = _load_server()

        updates = await _fold(server, cap, _working(_decided("ap-9", "推送 release", status=status)))

        assert "已收敛的审批决定：" in _injected(updates)
        assert f"- 推送 release：{word}（选项：approve）" in _injected(updates)

        mark, delete = cap.updates()
        assert mark["pipeline_id"] == _PID
        assert delete["pipeline_id"] == _PID
        assert list(mark["fields"]) == [f"{_PREFIX}ap-9.consumed_at"], "第一段：兄弟标记键置位"
        assert not mark.get("delete_keys")
        assert delete["delete_keys"] == [f"{_PREFIX}ap-9", f"{_PREFIX}ap-9.consumed_at"], "第二段：票与标记键同批真删"
        assert delete["fields"] == {}

    async def test_decided_ticket_without_selected_option_has_no_option_clause(self) -> None:
        cap = KernelLikeStateCap()
        server = _load_server()
        ticket = _decided("ap-10", "推送 release")
        ticket["decision"] = {"response_type": "answered"}

        updates = await _fold(server, cap, _working(ticket))

        content = _injected(updates)
        assert content.endswith("- 推送 release：已批准"), content
        assert "（选项：" not in content, "无选中选项不出选项子句"

    async def test_pending_and_decided_sections_coexist_in_order(self) -> None:
        cap = KernelLikeStateCap()
        server = _load_server()

        updates = await _fold(
            server,
            cap,
            _working(
                _decided("ap-1", "旧请求"),
                _ticket("ap-2", "新请求"),
            ),
        )

        content = _injected(updates)
        assert content.index("待决策的审批项") < content.index("已收敛的审批决定")
        assert "- 新请求（decision）" in content
        assert "- 旧请求：已批准" in content
        assert len(cap.updates()) == 2, "只有已决票进清理写"

    @pytest.mark.parametrize(
        ("consume_form", "expected_deletes"),
        [
            ("ticket_dict", ["approval.tickets.ap-7"]),
            ("sibling_marker", ["approval.tickets.ap-7", "approval.tickets.ap-7.consumed_at"]),
            ("both", ["approval.tickets.ap-7", "approval.tickets.ap-7.consumed_at"]),
        ],
    )
    async def test_consumed_ticket_is_only_deleted_never_reinjected(
        self, consume_form: str, expected_deletes: list[str]
    ) -> None:
        """已消费双形态：只删在场的那一个（或两个）键，不置位、不注入。"""
        cap = KernelLikeStateCap()
        server = _load_server()
        working = _working(_decided("ap-7", "旧决定"))
        if consume_form in ("ticket_dict", "both"):
            working[f"{_PREFIX}ap-7"]["consumed_at"] = "2026-11-20T10:00:00+08:00"
        if consume_form in ("sibling_marker", "both"):
            working[f"{_PREFIX}ap-7.consumed_at"] = "2026-11-20T10:00:00+08:00"

        updates = await _fold(server, cap, working)

        assert "旧决定" not in _injected(updates), "已消费票不注入"
        assert _injected(updates) == "本轮上下文", "动态变量原样带回"
        (delete,) = cap.updates()
        assert delete["fields"] == {}, "已消费不再置位，只删"
        assert delete["delete_keys"] == expected_deletes

    async def test_missing_dynamic_vars_zero_action(self) -> None:
        """prompt.dynamic_vars 缺失：零动作直通（todo_fold 同款降级契约）。"""
        cap = KernelLikeStateCap()
        server = _load_server()
        working = _working(_decided("ap-9", "推送 release"))
        del working["prompt.dynamic_vars"]

        assert await _fold(server, cap, working) == {}
        assert cap.calls == []

    async def test_no_tickets_zero_writes(self) -> None:
        cap = KernelLikeStateCap()
        server = _load_server()

        assert await _fold(server, cap, _working()) == {}
        assert cap.calls == [], "无票轮零 capability 调用"

    async def test_capability_missing_fails_soft(self) -> None:
        """写面缺席：warning 直通零写入——注入而无从标记消费会破坏 G7。"""
        server = _load_server()
        server.plugin._capabilities.pop("pipeline-state", None)  # type: ignore[attr-defined]

        assert await _fold(server, None, _working(_decided("ap-9", "推送 release"))) == {}


# ══ 跨轮：清理写回工作态 ════════════════════════════════════════════════


class TestFoldAcrossRounds:
    async def test_cleaned_ticket_is_gone_next_round(self) -> None:
        cap = KernelLikeStateCap()
        server = _load_server()
        working = _working(_decided("ap-9", "推送 release"))

        first = await _fold(server, cap, working)
        assert "推送 release" in _injected(first)
        cap.merge_into(working)
        second = await _fold(server, cap, working)

        assert second == {}, "清理写入并入工作态后，下一轮既不注入也不再写"
        assert f"{_PREFIX}ap-9" not in working
        assert f"{_PREFIX}ap-9.consumed_at" not in working
        assert len(cap.updates()) == 2, "第二轮零新增写"

    async def test_delete_failure_next_round_only_retries_delete(self) -> None:
        cap = KernelLikeStateCap(fail_delete=True)
        server = _load_server()
        working = _working(_decided("ap-8", "失败重试"))

        first = await _fold(server, cap, working)
        assert "失败重试" in _injected(first)
        cap.merge_into(working)  # 只有置位写入到达工作态

        cap.fail_delete = False
        second = await _fold(server, cap, working)
        assert "失败重试" not in _injected(second), "已消费票不得重复注入（G7）"
        cap.merge_into(working)

        third = await _fold(server, cap, working)
        assert third == {}
        retried = cap.updates()[-1]
        assert retried["delete_keys"] == [f"{_PREFIX}ap-8", f"{_PREFIX}ap-8.consumed_at"], "只重试删除"

    async def test_decision_arriving_between_rounds_is_folded_next_round(self) -> None:
        """用户在审批页作答 = 交互服务经同一写面回写票；下一轮注入决定。"""
        cap = KernelLikeStateCap()
        server = _load_server()
        working = _working(_ticket("ap-5", "发布第 3 章"))

        first = await _fold(server, cap, working)
        assert "- 发布第 3 章（decision）" in _injected(first)

        decided = _decided("ap-5", "发布第 3 章", status="denied", option="deny")
        await cap.call("update", {"pipeline_id": _PID, "fields": {f"{_PREFIX}ap-5": decided}})
        cap.merge_into(working)
        calls_before = len(cap.calls)
        second = await _fold(server, cap, working)

        assert "- 发布第 3 章：已拒绝（选项：deny）" in _injected(second)
        assert "待决策的审批项" not in _injected(second)
        assert len(cap.calls) - calls_before == 2, "已决票两段清理写"


# ══ 零聚合读 ════════════════════════════════════════════════════════════


class TestNeverAggregates:
    async def test_other_pipeline_tickets_never_reach_this_fold(self) -> None:
        """投喂 state 只含本管道：他管道的票不串台，本步也不去全库找。"""
        cap = KernelLikeStateCap()
        server = _load_server()

        updates = await _fold(server, cap, _working())

        assert updates == {}
        assert cap.calls == [], "零 capability 调用——没有去聚合面找别管道的票"

    def test_fold_source_contains_no_aggregation_call(self) -> None:
        source = (_HUMAN_DIR / "server.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        funcs = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef) and node.name in ("approval_fold", "_approval_fold_impl")
        ]
        literals = {
            node.value
            for func in funcs
            for node in ast.walk(func)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
        assert "list" not in literals, "折叠实现不得出现聚合读方法名"
        assert not any(isinstance(node, ast.Name) and node.id == "rows" for func in funcs for node in ast.walk(func))


# ══ 线上入口链（清单 invoke_entry → 合宿聚合 → _step_method 分发）═══


class TestFoldWireEntry:
    async def _fold_via_wire(self, server: Any, cap: KernelLikeStateCap, working: dict[str, Any]) -> dict[str, Any]:
        """内核帧：入口名 + 按 manifest 切片的 state + 步骤级 config（_step_method）。"""
        server.plugin._capabilities["pipeline-state"] = cap  # type: ignore[attr-defined]
        manifest = json.loads((_HUMAN_DIR / "plugin.json").read_text(encoding="utf-8"))
        from agentos_plugin_sdk.cohost import CohostServer

        cohost: Any = CohostServer({manifest["id"]: server.plugin})
        result = await cohost._server._handle_tools_call(
            {
                "name": f"{manifest['id']}.{manifest['invoke_entry']}",
                "arguments": {"state": _fed(working), "config": {"_step_method": "approval.fold"}},
            }
        )
        return dict(json.loads(result.content[0].text)["state_updates"])

    @pytest.mark.parametrize("consume", [False, True])
    async def test_kernel_shaped_call_folds_own_ticket(self, consume: bool) -> None:
        """本管道票经线上调用链注入；已决票同时走两段清理写。"""
        cap = KernelLikeStateCap()
        ticket = _decided("ap-1", "推送 release") if consume else _ticket("ap-1", "合并 12 个文件")

        updates = await self._fold_via_wire(_load_server(), cap, _working(ticket))

        content = _injected(updates)
        assert content.startswith("本轮上下文")
        if consume:
            assert "- 推送 release：已批准（选项：approve）" in content
            assert len(cap.updates()) == 2
        else:
            assert "- 合并 12 个文件（decision）" in content
            assert cap.calls == []
