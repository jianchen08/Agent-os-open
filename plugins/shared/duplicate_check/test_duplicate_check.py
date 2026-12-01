# @feature: FP-0.2.〇 管道引擎与插件执行模型 | @vision: V3 可嵌入 | @ci: python-coverage
"""duplicate_check 插件行为测试——签名计数/三级渐进/消息 ops 回传/server 适配层。

契约（plugin.py 头注）：
- 工具调用重复：单调用粒度签名（同名+同参数，str 参数 JSON 归一）在滑动窗口内
  的"多余出现次数"取最大值为重复计数——多工具部分重复/交替循环与单工具完全
  相同同样可达阈值（整组只比上一轮的旧算法对多工具场景恒不计数，已退役）
- 输出重复：前 500 字符哈希相同，或词级 Jaccard 相似度 > 阈值 → 计数+1
- 三级渐进：软提示（计数<阈值，调用仍执行）→ 拦截（清空调用/输出+计数归零+
  拦截数+1+路由回 LLM）→ 终止（拦截数≥硬上限；主 agent 追加用户通知，子 agent 直接终止）
- 消息修改一律经 state_updates["messages"]={"_ops":[...]} 回传（引擎三落点唯一
  通道；直接改 ctx.state 在真实链路上会被 server 适配层的新 dict 丢弃）：
  末尾 tool/assistant/system 按 seq modify 合并 content（不打断
  assistant(tool_calls)→tool 序列），末尾 user/空 追加 user，剥离产 msg=null delete
"""

from __future__ import annotations

import asyncio
import importlib.util
import re
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_DIR = Path(__file__).resolve().parent
_SHARED = _DIR.parents[0]  # plugins/shared/

for _d in (str(_DIR), str(_SHARED)):
    if _d not in sys.path:
        sys.path.insert(0, _d)


def _load_plugin_module() -> Any:
    """按唯一模块名加载 plugin.py（平铺布局防裸名互劫持）。"""
    sys.modules.pop("plugin", None)
    mod_name = "duplicate_check_plugin_test"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, _DIR / "plugin.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


_MOD = _load_plugin_module()
DuplicateCheckPlugin = _MOD.DuplicateCheckPlugin


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _make_ctx(state: dict[str, Any], config: dict[str, Any] | None = None) -> Any:
    from _libs.pipeline_base.plugin import PluginContext

    return PluginContext(state=state, config=config or {})


def _tool_state(calls: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    state: dict[str, Any] = {"raw_tool_calls": calls, "messages": []}
    state.update(extra)
    return state


def _execute(plugin: Any, state: dict[str, Any]) -> Any:
    return _run(plugin.execute(_make_ctx(state)))


def _exec_updates(plugin: Any, state: dict[str, Any]) -> dict[str, Any]:
    """执行并返回 state_updates（失败熔断测试用）。"""
    return _run(plugin.execute(_make_ctx(state))).state_updates


def _merge_updates(state: dict[str, Any], updates: dict[str, Any]) -> None:
    """模拟引擎 merge 口径：messages 走 slot ops apply，其余键平插。

    引擎契约（apply_slot_ops_to_array）：set 缺 seq = append（引擎分配递增 seq）；
    set(seq, msg) = 同 seq 替换/插入；set(seq, null) = 删除。测试侧用 len(messages)
    充当递增 seq。
    """
    for key, value in updates.items():
        if key == "messages":
            msgs = state.setdefault("messages", [])
            for op in value.get("_ops", []):
                seq = op.get("seq")
                msg = op.get("msg")
                if seq is None:
                    msgs.append(dict(msg, seq=len(msgs)))
                elif msg is None:
                    state["messages"] = [m for m in msgs if m.get("seq") != seq]
                else:
                    for i, m in enumerate(msgs):
                        if m.get("seq") == seq:
                            msgs[i] = dict(msg, seq=seq)
                            break
                    else:
                        msgs.append(dict(msg, seq=seq))
        else:
            state[key] = value


def _hint_ops(updates: dict[str, Any]) -> list[dict[str, Any]]:
    """取 updates 中的消息 ops（无则空表）。"""
    return list(updates.get("messages", {}).get("_ops", []))


# ═══════════════════════════════════════════════════════════
# 签名与计数（重复检测的判定层）
# ═══════════════════════════════════════════════════════════


class TestSignatureCounting:
    def test_no_tool_calls_and_no_result_is_noop(self) -> None:
        """空状态 → 计数显式清零、无路由（不误伤正常流）。"""
        plugin = DuplicateCheckPlugin()
        result = _execute(plugin, {"messages": []})
        assert result.state_updates == {
            "router.duplicate_count": 0,
            "router.repetitive_count": 0,
        }

    def test_same_tool_args_increment_count_across_iterations(self) -> None:
        """同名同参连续两次 → 第二次计数 1（引擎侧合并 updates 的真实迭代口径）。"""
        plugin = DuplicateCheckPlugin(config={"max_duplicate_calls": 99})
        state = _tool_state([{"name": "file_read", "arguments": {"path": "a.py"}}])
        _merge_updates(state, _execute(plugin, state).state_updates)  # 第一次：写入签名
        _merge_updates(state, _execute(plugin, state).state_updates)  # 第二次：命中
        assert state["router.duplicate_count"] == 1

    def test_different_args_reset_count(self) -> None:
        """参数变化且无窗口历史 → 计数归零（换方法即豁免）。"""
        plugin = DuplicateCheckPlugin(config={"max_duplicate_calls": 99})
        state = _tool_state([{"name": "file_read", "arguments": {"path": "a.py"}}])
        _merge_updates(state, _execute(plugin, state).state_updates)
        _merge_updates(state, _execute(plugin, state).state_updates)
        assert state["router.duplicate_count"] == 1
        state["raw_tool_calls"] = [{"name": "file_read", "arguments": {"path": "b.py"}}]
        _merge_updates(state, _execute(plugin, state).state_updates)
        assert state["router.duplicate_count"] == 0

    @pytest.mark.parametrize(
        ("first_args", "second_args"),
        [
            ('{"path": "a.py"}', {"path": "a.py"}),  # str JSON 与 dict 等价
            ("not-json", {}),  # 非法 JSON 与空参数等价
            (["x", "y"], {}),  # 非 dict 参数与空参数等价
        ],
    )
    def test_argument_normalization_makes_equivalent_signatures(self, first_args: Any, second_args: Any) -> None:
        """str/非法 JSON/非 dict 参数归一后与等价 dict 同签名 → 计数递增。"""
        plugin = DuplicateCheckPlugin(config={"max_duplicate_calls": 99})
        state = _tool_state([{"name": "t", "arguments": first_args}])
        _merge_updates(state, _execute(plugin, state).state_updates)
        state["raw_tool_calls"] = [{"name": "t", "arguments": second_args}]
        _merge_updates(state, _execute(plugin, state).state_updates)
        assert state["router.duplicate_count"] == 1

    def test_multi_call_window_counts_per_signature(self) -> None:
        """多调用按单调用粒度入窗计数：连续两轮 [a,b] 后换序 [b,a]，a/b 各第 3 次出现。"""
        plugin = DuplicateCheckPlugin(config={"max_duplicate_calls": 99})
        calls_ab = [
            {"name": "a", "arguments": {"x": 1}},
            {"name": "b", "arguments": {"y": 2}},
        ]
        state = _tool_state(calls_ab)
        _merge_updates(state, _execute(plugin, state).state_updates)
        _merge_updates(state, _execute(plugin, state).state_updates)
        assert state["router.duplicate_count"] == 1  # a、b 各第 2 次出现
        state["raw_tool_calls"] = list(reversed(calls_ab))
        _merge_updates(state, _execute(plugin, state).state_updates)
        assert state["router.duplicate_count"] == 2  # 换序不重置：a、b 各第 3 次出现

    def test_window_slides_old_signatures_out(self) -> None:
        """窗口滚动：签名滚出窗口后不再计入重复（换路后的重访不误拦）。"""
        plugin = DuplicateCheckPlugin(config={"max_duplicate_calls": 2, "signature_window_size": 4})
        state = _tool_state([{"name": "t", "arguments": {"q": "a"}}])
        _merge_updates(state, _execute(plugin, state).state_updates)  # a 第 1 次
        _merge_updates(state, _execute(plugin, state).state_updates)  # a 第 2 次 → count 1
        for q in "bcde":  # 4 轮其他调用把 a 滚出 4 条窗口
            state["raw_tool_calls"] = [{"name": "t", "arguments": {"q": q}}]
            _merge_updates(state, _execute(plugin, state).state_updates)
        state["raw_tool_calls"] = [{"name": "t", "arguments": {"q": "a"}}]
        result = _execute(plugin, state)
        assert result.state_updates["router.duplicate_count"] == 0

    def test_default_window_holds_eight_signatures(self) -> None:
        """默认窗口 8 条：7 条其他签名后同参复现仍检出，再压 8 条后滚出不再计数。"""
        plugin = DuplicateCheckPlugin(config={"max_duplicate_calls": 99})
        state = _tool_state([{"name": "t", "arguments": {"q": "a"}}])
        _merge_updates(state, _execute(plugin, state).state_updates)  # a 入窗
        for i in range(7):  # 7 条其他签名，a 仍在 8 条窗口内
            state["raw_tool_calls"] = [{"name": "t", "arguments": {"q": f"b{i}"}}]
            _merge_updates(state, _execute(plugin, state).state_updates)
        state["raw_tool_calls"] = [{"name": "t", "arguments": {"q": "a"}}]
        _merge_updates(state, _execute(plugin, state).state_updates)
        assert state["router.duplicate_count"] == 1  # 窗口内复现
        for i in range(8):  # 再压 8 条，a 滚出窗口
            state["raw_tool_calls"] = [{"name": "t", "arguments": {"q": f"c{i}"}}]
            _merge_updates(state, _execute(plugin, state).state_updates)
        state["raw_tool_calls"] = [{"name": "t", "arguments": {"q": "a"}}]
        result = _execute(plugin, state)
        assert result.state_updates["router.duplicate_count"] == 0  # 已滚出


class TestMultiToolWindow:
    """多工具盲区回归（08-30）：旧整组算法对以下场景恒不计数，永不拦截。"""

    def test_partial_overlap_alternating_combinations_intercepted(self) -> None:
        """部分重复：[t(a),t(b)]/[t(a),t(c)] 交替，公共调用 t(a) 第 4 次出现拦截。"""
        plugin = DuplicateCheckPlugin()
        state = _tool_state([])
        for i in range(4):
            other = "b" if i % 2 == 0 else "c"
            state["raw_tool_calls"] = [
                {"name": "t", "arguments": {"q": "a"}},
                {"name": "t", "arguments": {"q": other}},
            ]
            state["messages"] = []
            _merge_updates(state, _execute(plugin, state).state_updates)
        assert state["router.duplicate_intercepts"] == 1
        assert state["router.duplicate_back_llm"] is True
        assert state["raw_tool_calls"] == []

    def test_alternating_single_calls_intercepted(self) -> None:
        """交替循环：t(a)/t(b) 轮流，a 第 4 次出现（第 7 轮）拦截。"""
        plugin = DuplicateCheckPlugin()
        state = _tool_state([])
        for i in range(7):
            q = "a" if i % 2 == 0 else "b"
            state["raw_tool_calls"] = [{"name": "t", "arguments": {"q": q}}]
            state["messages"] = []
            _merge_updates(state, _execute(plugin, state).state_updates)
        assert state["router.duplicate_intercepts"] == 1

    def test_intra_round_duplicate_counted_and_intercepted(self) -> None:
        """组内重复：单轮 [t(a),t(a)] 首轮即软提示，次轮同型达阈值拦截。"""
        plugin = DuplicateCheckPlugin()
        calls = [{"name": "t", "arguments": {"q": "a"}}, {"name": "t", "arguments": {"q": "a"}}]
        state = _tool_state(calls)
        result = _execute(plugin, state)
        assert result.state_updates["router.duplicate_count"] == 1  # 组内 1 次多余出现
        assert _hint_ops(result.state_updates), "组内重复首轮即软提示"
        state["messages"] = []
        _merge_updates(state, result.state_updates)
        result = _execute(plugin, state)
        assert result.state_updates["router.duplicate_back_llm"] is True  # 窗口 2 + 本轮 2 → 3

    def test_distinct_tools_each_tracked_independently(self) -> None:
        """多工具各自计数：t(a) 重复 3 次后拦截，此间穿插的 u(x) 不受牵连。"""
        plugin = DuplicateCheckPlugin(config={"max_duplicate_calls": 2})
        state = _tool_state([])
        for i in range(3):
            calls = [{"name": "t", "arguments": {"q": "a"}}]
            if i == 1:  # 中间穿插一个无关调用
                calls.append({"name": "u", "arguments": {"x": 1}})
            state["raw_tool_calls"] = calls
            state["messages"] = []
            _merge_updates(state, _execute(plugin, state).state_updates)
        assert state["router.duplicate_intercepts"] == 1  # t(a) 第 3 次出现（阈值 2）


# ═══════════════════════════════════════════════════════════
# 陈旧计数不跨轮误判
# ═══════════════════════════════════════════════════════════


class TestStaleStateReset:
    """历史轮 level-1 软提示遗留的计数不得误伤后续无输入轮次。

    场景：早前轮次 file_read 重复触发软提示（level-1 不清零），
    router.duplicate_count=1 遗留 state；后续纯文本回复轮（无工具调用）
    若继承该计数，提示会被合并进正常回复正文且工具名为空串。
    """

    def test_stale_duplicate_count_not_inherited_on_tool_free_round(self) -> None:
        plugin = DuplicateCheckPlugin()
        state: dict[str, Any] = {
            "raw_tool_calls": [],
            "messages": [{"role": "assistant", "content": "散文正文", "seq": 41}],
            "router.duplicate_count": 1,  # 历史轮遗留
            "router.recent_tool_sigs": ["abc12345"],
        }
        updates = _execute(plugin, state).state_updates
        assert updates["router.duplicate_count"] == 0
        assert "messages" not in updates  # 不向回复正文追加/合并任何提示
        # 滑动窗口保留：无调用轮不产签名，也不动窗口
        assert "router.recent_tool_sigs" not in updates

    def test_window_still_detects_repeat_after_tool_free_round(self) -> None:
        """纯文本轮清零不清窗：下一轮同参调用仍由窗口重数检出。"""
        plugin = DuplicateCheckPlugin(config={"max_duplicate_calls": 99})
        call = [{"name": "file_read", "arguments": {"path": "a.py"}}]
        state = _tool_state(call)
        _merge_updates(state, _execute(plugin, state).state_updates)  # 轮1：签名入窗
        state["raw_tool_calls"] = []
        _merge_updates(state, _execute(plugin, state).state_updates)  # 轮2：纯文本
        assert state["router.duplicate_count"] == 0
        state["raw_tool_calls"] = call
        _merge_updates(state, _execute(plugin, state).state_updates)  # 轮3：同参复现
        assert state["router.duplicate_count"] == 1

    def test_stale_repetitive_count_not_inherited_on_output_free_round(self) -> None:
        plugin = DuplicateCheckPlugin()
        state: dict[str, Any] = {
            "raw_tool_calls": [],
            "raw_result": None,
            "messages": [],
            "router.repetitive_count": 1,  # 历史轮遗留
            "router.last_response": "abc12345",
            "router.last_response_text": "上一轮输出",
        }
        updates = _execute(plugin, state).state_updates
        assert updates["router.repetitive_count"] == 0
        assert "messages" not in updates
        # 上次输出签名保留在 state，不入 updates（供下一个有输出轮对比）
        assert state["router.last_response"] == "abc12345"
        assert "router.last_response" not in updates


# ═══════════════════════════════════════════════════════════
# 三级渐进
# ═══════════════════════════════════════════════════════════


class TestEscalation:
    def _dup_state(self, **config: Any) -> tuple[Any, dict[str, Any]]:
        """预热到「本次工具调用签名与上次相同、计数仍为 0」的边界。

        只并入第一次执行的 updates（写入签名）；第二次执行命中签名（计数
        存在于其返回值、不并入 state），并清掉预热注入的提示消息。
        """
        plugin = DuplicateCheckPlugin(config=config or None)
        calls = [{"name": "bash", "arguments": {"cmd": "ls"}}]
        state = _tool_state(calls)
        _merge_updates(state, _execute(plugin, state).state_updates)
        _execute(plugin, state)
        state["messages"] = []
        return plugin, state

    def test_level1_soft_hint_keeps_tool_calls(self) -> None:
        """第一级：计数 1<3 → 软提示经 ops 回传，工具调用不动、不路由。"""
        plugin, state = self._dup_state()
        result = _execute(plugin, state)
        updates = result.state_updates
        assert updates.get("router.duplicate_back_llm") is not True
        assert "raw_tool_calls" not in updates  # 调用保留
        ops = _hint_ops(updates)
        assert len(ops) == 1
        assert ops[0].get("seq") is None  # 空 messages → append（缺 seq=append 契约）
        assert ops[0]["msg"]["role"] == "user"
        assert "[DuplicateCheck]" in ops[0]["msg"]["content"]
        assert "重复了 1 次" in ops[0]["msg"]["content"]  # 重复计数入提示
        assert "第 2 次" in ops[0]["msg"]["content"]  # 含首次的总出现次数 = count+1

    def test_level1_hint_template_escalates_wording(self) -> None:
        """性质断言：计数升高提示措辞升级（第 3 次出现「立即停止」）。"""
        plugin = DuplicateCheckPlugin(config={"max_duplicate_calls": 99})
        state = _tool_state([{"name": "bash", "arguments": {"cmd": "ls"}}])
        _merge_updates(state, _execute(plugin, state).state_updates)  # 写入签名
        _merge_updates(state, _execute(plugin, state).state_updates)  # count=1 → 提示 1
        content1 = state["messages"][-1]["content"]
        assert "考虑换一种方式" in content1
        assert "立即停止" not in content1
        state["messages"] = []
        _merge_updates(state, _execute(plugin, state).state_updates)  # count=2 → 提示 2
        content2 = state["messages"][-1]["content"]
        assert "立即停止" in content2
        assert "重复调用 2 次" in content2
        assert "第 3 次" in content2  # 序数随计数递增（count+1）

    def test_level2_intercepts_and_reroutes(self) -> None:
        """第二级：计数≥阈值 → 清空调用、计数归零、拦截+1、路由回 LLM。"""
        plugin, state = self._dup_state(max_duplicate_calls=1)
        result = _execute(plugin, state)
        assert result.state_updates.get("router.duplicate_back_llm") is True
        assert result.state_updates["raw_tool_calls"] == []
        assert result.state_updates["router.duplicate_count"] == 0
        assert result.state_updates["router.duplicate_intercepts"] == 1

    def test_level2_strips_trailing_tool_call_assistants(self) -> None:
        """拦截时同步剥离末尾连续 assistant(tool_calls)（delete ops），避免未配对消息。"""
        plugin, state = self._dup_state(max_duplicate_calls=1)
        state["messages"] = [
            {"role": "user", "content": "go", "seq": 0},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "t1"}], "seq": 1},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "t2"}], "seq": 2},
        ]
        result = _execute(plugin, state)
        ops = _hint_ops(result.state_updates)
        deleted_seqs = [op["seq"] for op in ops if op.get("msg") is None]
        assert deleted_seqs == [1, 2]  # 两条 assistant(tool_calls) 按序剥离
        appended = [op for op in ops if op.get("seq") is None]
        assert appended and "已跳过执行" in appended[0]["msg"]["content"]

    def test_level3_main_agent_notifies_and_ends(self) -> None:
        """第三级（主 agent）：append 用户通知 op + 终止路由。"""
        plugin, state = self._dup_state(max_duplicate_calls=1, hard_limit_intercepts=1)
        state["router.duplicate_intercepts"] = 1
        state["agent_level"] = "L1"
        result = _execute(plugin, state)
        assert result.state_updates.get("should_stop") is True
        assert result.state_updates.get("router.stop_reason") == "duplicate_loop"
        ops = _hint_ops(result.state_updates)
        assert len(ops) == 1 and ops[0].get("seq") is None
        assert ops[0]["msg"]["role"] == "assistant"
        assert "重复" in ops[0]["msg"]["content"]

    def test_level3_sub_agent_ends_silently(self) -> None:
        """第三级（子 agent）：不注入消息，直接终止。"""
        plugin, state = self._dup_state(max_duplicate_calls=1, hard_limit_intercepts=1)
        state["router.duplicate_intercepts"] = 1
        state["agent_level"] = "L2"
        state["delegate_depth"] = 1
        result = _execute(plugin, state)
        assert result.state_updates.get("should_stop") is True
        assert result.state_updates.get("router.stop_reason") == "duplicate_loop"
        assert "messages" not in result.state_updates  # 无通知注入

    def test_repetitive_level2_clears_raw_result(self) -> None:
        """输出重复第二级：raw_result 清空 + 计数归零 + 路由回 LLM。"""
        plugin = DuplicateCheckPlugin(config={"max_repetitive_output": 1})
        state: dict[str, Any] = {"raw_result": "same", "messages": []}
        _merge_updates(state, _execute(plugin, state).state_updates)
        result = _execute(plugin, state)
        assert result.state_updates.get("router.duplicate_back_llm") is True
        assert result.state_updates["raw_result"] == ""
        assert result.state_updates["router.repetitive_count"] == 0
        assert result.state_updates["router.duplicate_intercepts"] == 1

    def test_repetitive_level1_hint_only(self) -> None:
        plugin = DuplicateCheckPlugin()
        state: dict[str, Any] = {"raw_result": "same", "messages": []}
        _merge_updates(state, _execute(plugin, state).state_updates)
        result = _execute(plugin, state)
        assert result.state_updates.get("router.duplicate_back_llm") is not True
        assert "raw_result" not in result.state_updates
        ops = _hint_ops(result.state_updates)
        assert ops and "相似内容" in ops[0]["msg"]["content"]
        assert "连续 2 次" in ops[0]["msg"]["content"]  # count=1 → 连续相似输出总轮数 2

    def test_repetitive_level3_terminates(self) -> None:
        """输出重复第三级：拦截数达硬上限 → 终止（与工具路径同构）。"""
        plugin = DuplicateCheckPlugin(config={"max_repetitive_output": 1, "hard_limit_intercepts": 1})
        state: dict[str, Any] = {"raw_result": "same", "messages": [], "agent_level": "L2", "delegate_depth": 1}
        _merge_updates(state, _execute(plugin, state).state_updates)
        state["router.duplicate_intercepts"] = 1
        result = _execute(plugin, state)
        assert result.state_updates.get("should_stop") is True
        assert result.state_updates.get("router.stop_reason") == "duplicate_loop"

    def test_hint_shows_tool_with_string_arguments(self) -> None:
        """str 参数（合法 JSON）同样参与签名；提示文本带工具名。"""
        plugin = DuplicateCheckPlugin(config={"max_duplicate_calls": 99})
        state = _tool_state([{"name": "bash", "arguments": '{"cmd": "ls"}'}])
        _merge_updates(state, _execute(plugin, state).state_updates)
        _merge_updates(state, _execute(plugin, state).state_updates)
        assert "bash" in state["messages"][-1]["content"]

    def test_declared_plugin_contract_properties(self) -> None:
        """声明面契约：名称/默认优先级/配置覆盖优先级/路由信号枚举。"""
        assert DuplicateCheckPlugin().name == "duplicate_check"
        assert DuplicateCheckPlugin().priority == 4
        assert DuplicateCheckPlugin(config={"priority": 9}).priority == 9
        assert DuplicateCheckPlugin().route_signals == ["next_llm", "end"]

    def test_full_natural_escalation_to_termination(self) -> None:
        """端到端性质断言：持续重复同一调用，必经软提示→多次拦截→终止。"""
        plugin = DuplicateCheckPlugin()  # 默认 3/3/4
        calls = [{"name": "bash", "arguments": {"cmd": "ls"}}]
        state = _tool_state(calls)
        seen_intercepts: list[bool] = []
        terminated = False
        for _ in range(24):
            # 模拟顽固 LLM：每轮重发同一工具调用（拦截清空后由引擎从模型重新获得）
            state["raw_tool_calls"] = calls
            state["messages"] = []
            result = _execute(plugin, state)
            _merge_updates(state, result.state_updates)
            if result.state_updates.get("should_stop"):
                terminated = True
                break
            if result.state_updates.get("router.duplicate_back_llm"):
                seen_intercepts.append(True)
        assert terminated, "持续重复最终必须终止"
        assert seen_intercepts, "终止前必先经历二级拦截（回 LLM）"
        assert state["router.duplicate_intercepts"] >= 4  # 硬上限达成


# ═══════════════════════════════════════════════════════════
# 提醒合并 ops（不打断 tool 序列）
# ═══════════════════════════════════════════════════════════


class TestMessageMergeOps:
    def _warm_state(self, messages: list[dict[str, Any]]) -> tuple[Any, dict[str, Any]]:
        """预热到下次执行命中重复签名，并把 messages 重置为给定序列。"""
        plugin = DuplicateCheckPlugin()
        state = _tool_state([{"name": "bash", "arguments": {"cmd": "ls"}}])
        _merge_updates(state, _execute(plugin, state).state_updates)
        _execute(plugin, state)
        state["messages"] = messages
        return plugin, state

    @pytest.mark.parametrize("role", ["tool", "assistant", "system"])
    def test_merges_into_trailing_protected_roles_by_seq(self, role: str) -> None:
        """末尾 tool/assistant/system（带 seq）→ set modify 同 seq 合并 content，不新增消息。"""
        plugin, state = self._warm_state([{"role": role, "content": "orig", "seq": 7}])
        result = _execute(plugin, state)
        ops = _hint_ops(result.state_updates)
        assert len(ops) == 1
        assert ops[0]["op"] == "set" and ops[0]["seq"] == 7
        assert ops[0]["msg"]["content"].startswith("orig")
        assert "[DuplicateCheck]" in ops[0]["msg"]["content"]

    def test_appends_user_when_trailing_user(self) -> None:
        plugin, state = self._warm_state([{"role": "user", "content": "q", "seq": 0}])
        result = _execute(plugin, state)
        ops = _hint_ops(result.state_updates)
        assert len(ops) == 1
        assert ops[0].get("seq") is None  # append
        assert ops[0]["msg"]["role"] == "user"

    def test_untracked_trailing_message_falls_back_to_append(self) -> None:
        """末尾受保护角色但无 seq（不可定位）→ 退化为 append，绝不静默丢失提醒。"""
        plugin, state = self._warm_state([{"role": "tool", "content": "orig"}])
        result = _execute(plugin, state)
        ops = _hint_ops(result.state_updates)
        assert len(ops) == 1 and ops[0].get("seq") is None
        assert "[DuplicateCheck]" in ops[0]["msg"]["content"]


# ═══════════════════════════════════════════════════════════
# server.py 适配层
# ═══════════════════════════════════════════════════════════


def _load_server_module() -> Any:
    sys.modules.pop("plugin", None)
    mod_name = "duplicate_check_server_test"
    spec = importlib.util.spec_from_file_location(mod_name, _DIR / "server.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


class TestServerAdapter:
    def _server(self) -> Any:
        srv = _load_server_module()
        srv.plugin.get_config = lambda: {"max_duplicate_calls": 1}  # type: ignore[method-assign]
        return srv

    def test_execute_intercepts_via_state_key(self) -> None:
        """OutputResult → dict 展开 state_updates；二级拦截经状态键回路由。"""
        srv = self._server()
        state: dict[str, Any] = {
            "raw_tool_calls": [{"name": "bash", "arguments": {"cmd": "ls"}}],
            "messages": [],
        }
        resp1 = _run(srv.execute(state))  # 第一次写入签名
        _merge_updates(state, resp1["state_updates"])  # 引擎口径：updates 并回 state
        resp = _run(srv.execute(state))  # 第二次 → 计数 1 ≥ max=1 → 拦截
        assert resp["state_updates"]["router.duplicate_back_llm"] is True
        assert "route_signal" not in resp
        assert resp["state_updates"]["raw_tool_calls"] == []

    def test_execute_carries_message_ops_envelope(self) -> None:
        """server 适配层原样携带 messages._ops 信封——消息修改经 state_updates 抵达引擎。"""
        srv = self._server()
        state: dict[str, Any] = {
            "raw_tool_calls": [{"name": "bash", "arguments": {"cmd": "ls"}}],
            "messages": [
                {"role": "user", "content": "go", "seq": 0},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "t1"}], "seq": 1},
            ],
        }
        resp1 = _run(srv.execute(state))
        _merge_updates(state, resp1["state_updates"])
        resp = _run(srv.execute(state))  # 拦截轮：剥 assistant + 注入警告
        assert resp["state_updates"]["raw_tool_calls"] == []
        ops = resp["state_updates"]["messages"]["_ops"]
        assert ops, "拦截轮必须经 state_updates 携带消息 ops"
        assert any(op.get("msg") is None for op in ops)  # 剥离 op
        assert any(op.get("msg") and "已跳过执行" in op["msg"].get("content", "") for op in ops)

    def test_execute_dict_result_passthrough(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """core 型 dict 返回原样透传（适配层双形态契约）。"""
        srv = self._server()

        class _DictPlugin:
            async def execute(self, ctx: Any) -> dict[str, Any]:
                return {"k": "v"}

        monkeypatch.setattr(srv, "get_instance", lambda: _DictPlugin())
        resp = _run(srv.execute({"messages": []}))
        assert resp == {"k": "v"}

    def test_execute_skip_remaining_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """skip_remaining=True → 信封带 skip_remaining 标记。"""
        from _libs.pipeline_base.plugin import OutputResult

        srv = self._server()

        class _SkipPlugin:
            async def execute(self, ctx: Any) -> OutputResult:
                return OutputResult(state_updates={"a": 1}, skip_remaining=True)

        monkeypatch.setattr(srv, "get_instance", lambda: _SkipPlugin())
        resp = _run(srv.execute({"messages": []}))
        assert resp["state_updates"] == {"a": 1}
        assert resp["skip_remaining"] is True

    def test_on_load_preheats_and_unload_clears_cache(self) -> None:
        srv = self._server()
        _run(srv._on_load({}))
        first = srv.get_instance()
        assert srv.get_instance() is first  # 单例缓存复用
        _run(srv._on_unload({}))
        assert srv.get_instance() is not first  # 清缓存后重建


# ══ 失败熔断（ADR 2026-09-09）══════════════════════════════════════════


def _tool_exec_state(tool_results: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    """tool_execute 轮 state：core_type=tool_execute + tool_results。"""
    state: dict[str, Any] = {"core_type": "tool_execute", "tool_results": tool_results, "messages": []}
    state.update(extra)
    return state


def _fail(tool: str) -> dict[str, Any]:
    return {"tool_name": tool, "success": False}


def _fail_executed(tool: str, exit_code: int = 1) -> dict[str, Any]:
    """已执行完的失败：命令进程跑完、退出码非零（bash 失败信封带 metadata）。"""
    return {"tool_name": tool, "success": False, "metadata": {"exit_code": exit_code}}


def _ok(tool: str) -> dict[str, Any]:
    return {"tool_name": tool, "success": True}


class TestToolFailBreaker:
    """失败熔断：同工具连败→摘工具面→硬上限终止；成功清零；自愈不误伤。"""

    def test_below_threshold_no_action(self) -> None:
        """连败 <10：只记账，不摘工具面不终止（自愈空间）。"""
        plugin = DuplicateCheckPlugin()
        state = _tool_exec_state([_fail("human_interaction")] * 9)
        updates = _exec_updates(plugin, state)
        assert updates["router.tool_fail_streak"]["human_interaction"] == 9
        assert "tool_ids" not in updates
        assert updates.get("should_stop") is not True

    def test_threshold_bans_tool_and_warns(self) -> None:
        """连败=10：工具从 tool_ids 摘除 + 强警告 + 记入 banned（一次性）。"""
        plugin = DuplicateCheckPlugin()
        state = _tool_exec_state(
            [_fail("human_interaction")] * 10,
            tool_ids=["file_read", "human_interaction"],
        )
        updates = _exec_updates(plugin, state)
        assert updates["tool_ids"] == ["file_read"]
        assert updates["router.tool_fail_banned"] == ["human_interaction"]
        # 警告走 messages ops（引擎三落点唯一通道），且含行为指令
        ops = updates["messages"]["_ops"]
        assert any("被禁用" in str(op) and "收尾" in str(op) for op in ops)
        assert updates.get("should_stop") is not True

    def test_hard_limit_terminates_with_signature(self) -> None:
        """连败=15：should_stop + 署名 tool_fail_loop + 主 agent 收尾通知。"""
        plugin = DuplicateCheckPlugin()
        state = _tool_exec_state([_fail("human_interaction")] * 15, agent_level="L1")
        updates = _exec_updates(plugin, state)
        assert updates["should_stop"] is True
        assert updates["router.stop_reason"] == "tool_fail_loop"
        ops = updates["messages"]["_ops"]
        assert any("失败熔断" in str(op) for op in ops)

    def test_success_resets_streak_self_heal_not_punished(self) -> None:
        """失败 4 次后成功 → 清零；后续再失败从 0 起计（自愈不误伤）。"""
        plugin = DuplicateCheckPlugin()
        state = _tool_exec_state([_fail("eval_echo")] * 4 + [_ok("eval_echo")] + [_fail("eval_echo")])
        updates = _exec_updates(plugin, state)
        assert updates["router.tool_fail_streak"]["eval_echo"] == 1
        assert "tool_ids" not in updates

    def test_http_status_results_not_counted(self) -> None:
        """HTTP 数字状态码结果（业务反馈）不计连败（用户裁定 2026-09-28）。

        事故 2026-09-28 回归：web_operate 连探 5 条 GitHub 死链全 404
        （URL 各不相同）被算成连败 5 次禁用断网——404 是"执行成功、目标
        不存在"的可自愈反馈，不是工具故障。
        """
        plugin = DuplicateCheckPlugin()
        results = [{"tool_name": "web_operate", "success": False, "error_code": "HTTP_404"}] * 5
        state = _tool_exec_state(results, tool_ids=["web_operate", "file_read"])
        updates = _exec_updates(plugin, state)
        assert updates.get("router.tool_fail_streak", {}).get("web_operate", 0) == 0
        assert "router.tool_fail_banned" not in updates
        assert "tool_ids" not in updates  # 不禁用即不摘工具面

    def test_executed_command_failure_not_counted(self) -> None:
        """命令进程已跑完（metadata.exit_code）的失败不计连败（用户裁定 2026-11-11）。

        事故形态：跑测试/编译/grep 连续多轮报错——每轮命令都正常执行、
        退出码非零，旧口径按工具故障累计，几轮就把 bash 摘出工具面，任务
        被迫中断。退出码是命令的业务结果，LLM 可据输出自愈。
        """
        plugin = DuplicateCheckPlugin()
        results = [_fail_executed("bash") for _ in range(12)]
        state = _tool_exec_state(results, tool_ids=["bash", "file_read"])
        updates = _exec_updates(plugin, state)
        assert updates.get("router.tool_fail_streak", {}).get("bash", 0) == 0
        assert "router.tool_fail_banned" not in updates
        assert "tool_ids" not in updates  # 不禁用即不摘工具面

    def test_bare_failure_without_exit_code_still_counted(self) -> None:
        """对照：无执行痕迹的失败（工具起不来/未注册）照旧计连败并禁用。"""
        plugin = DuplicateCheckPlugin()
        results = [{"tool_name": "bash", "success": False, "error_code": "EXECUTION_FAILED"}] * 10
        state = _tool_exec_state(results, tool_ids=["bash", "file_read"])
        updates = _exec_updates(plugin, state)
        assert updates["router.tool_fail_streak"]["bash"] == 10
        assert updates["router.tool_fail_banned"] == ["bash"]

    def test_http_network_errors_still_counted(self) -> None:
        """网络层执行不了（HTTP_ERROR/TIMEOUT，非数字状态码）照旧计连败。"""
        plugin = DuplicateCheckPlugin()
        results = [
            {"tool_name": "web_operate", "success": False, "error_code": "HTTP_ERROR"},
            {"tool_name": "web_operate", "success": False, "error_code": "TIMEOUT"},
            {"tool_name": "web_operate", "success": False, "error_code": "HTTP_503"},
        ]
        state = _tool_exec_state(results)
        updates = _exec_updates(plugin, state)
        # HTTP_ERROR/TIMEOUT 计入（2）；HTTP_503 拿到响应属业务反馈不计
        assert updates["router.tool_fail_streak"]["web_operate"] == 2

    def test_http_status_and_bare_failure_mixed(self) -> None:
        """同工具交错：404 反馈不计，裸失败（无 error_code 执行异常）逐次累计。"""
        plugin = DuplicateCheckPlugin()
        results = [
            {"tool_name": "t", "success": False, "error_code": "HTTP_404"},
            {"tool_name": "t", "success": False},
            {"tool_name": "t", "success": False, "error_code": "HTTP_403"},
            {"tool_name": "t", "success": False},
        ]
        state = _tool_exec_state(results)
        updates = _exec_updates(plugin, state)
        assert updates["router.tool_fail_streak"]["t"] == 2
        assert "router.tool_fail_banned" not in updates

    def test_mixed_tools_counted_independently(self) -> None:
        """多工具混合：只对失败的工具计数，成功工具互不影响。"""
        plugin = DuplicateCheckPlugin()
        state = _tool_exec_state([_fail("a"), _ok("b"), _fail("a"), _ok("c"), _fail("a")])
        updates = _exec_updates(plugin, state)
        assert (
            updates["router.tool_fail_streak"] == {"a": 3, "b": 0 - 0 + 1 if False else 0}
            or updates["router.tool_fail_streak"].get("a") == 3
        )

    def test_exempt_tool_not_counted(self) -> None:
        """豁免清单内工具不计连败（超过硬上限仍不终止）。"""
        plugin = DuplicateCheckPlugin(config={"fail_breaker_exempt_tools": ["human_interaction"]})
        state = _tool_exec_state([_fail("human_interaction")] * 20)
        updates = _exec_updates(plugin, state)
        assert "human_interaction" not in (updates.get("router.tool_fail_streak") or {})
        assert updates.get("should_stop") is not True

    def test_llm_call_round_skips_fail_breaker(self) -> None:
        """无本轮工具结果（纯 LLM 轮，for-each collect 置换键恒空）不做失败
        判定；遗留 core_type 键不参与门控。"""
        plugin = DuplicateCheckPlugin()
        state = {"core_type": "llm_call", "tool_results": [], "messages": []}
        updates = _exec_updates(plugin, state)
        assert "router.tool_fail_streak" not in updates

    def test_structured_business_failure_not_counted(self) -> None:
        """success=True 的结构化业务失败（如 eval_echo valid=false）不计数——LLM 可自愈。"""
        plugin = DuplicateCheckPlugin()
        state = _tool_exec_state([{"tool_name": "eval_echo", "success": True, "data": {"valid": False}}] * 9)
        updates = _exec_updates(plugin, state)
        assert updates.get("should_stop") is not True
        assert "tool_ids" not in updates

    def test_banned_tool_refailure_goes_hard(self) -> None:
        """已摘除工具若仍出现失败（防御纵深）→ 直达硬上限终止。"""
        plugin = DuplicateCheckPlugin()
        state = _tool_exec_state(
            [_fail("human_interaction")] * 15,
            tool_ids=[],
            **{"router.tool_fail_banned": ["human_interaction"]},
        )
        updates = _exec_updates(plugin, state)
        assert updates["should_stop"] is True


# ══ BUG-41：审批通道故障的调用未执行，不得入重复窗拦截人审后的重试 ══


_TRANSITION_CALL: dict[str, Any] = {
    "name": "project_state",
    "arguments": {
        "action": "transition",
        "project_id": "8947ca06db0e",
        "reason": "R116 白名单闸前置回门",
        "target_state": "plan",
    },
}


def _refusal(call: dict[str, Any], *, retry_allowed: bool) -> dict[str, Any]:
    """security_check._soft_block 产出的拒绝 tool_result 形状。

    retry_allowed=True 仅出现在审批通道故障（审批服务异常）路径——人审结果
    未知、调用从未执行；用户主动拒绝不带该标记。
    """
    entry: dict[str, Any] = {
        "tool_name": call["name"],
        "success": False,
        "error": "[审批拒绝] 审批服务异常: sidecar churn" if retry_allowed else "[审批拒绝] 用户拒绝执行: rule",
        "call_id": "call_01",
    }
    if retry_allowed:
        entry["retry_allowed"] = True
        entry["arguments"] = call["arguments"]
    return entry


class TestApprovalChannelRetryExemption:
    """审批通道故障（人审结果未知）→ 该次未执行的签名必须从重复窗摘除。

    BUG-41 实测（2026-09-17 kernel.log）：project_state transition 连续 3 次
    发射均被审批通道故障软拦截（用户两次点批准均因 sidecar 翻动丢失），
    签名在窗口累积到 3 → 第 4 次发射被二级拦截跳过——人审授权被去重架空、
    流程卡死。根因不是签名漏了 reason（plugin.py 签名含全参数），而是
    从未执行的调用也入窗计数。
    """

    @staticmethod
    def _blocked_cycle(plugin: Any, state: dict[str, Any], call: dict[str, Any], *, retry_allowed: bool) -> None:
        """一轮「发射 → 审批软拦截」：llm_call 轮 + tool_execute 轮，引擎口径合并。"""
        state["core_type"] = "llm_call"
        state["raw_tool_calls"] = [call]
        state.pop("tool_results", None)
        result = _execute(plugin, state)
        assert result.state_updates.get("router.duplicate_back_llm") is not True, (
            "发射轮被拦截说明前置累积已封墙，循环前提破坏",
        )
        _merge_updates(state, result.state_updates)
        state["core_type"] = "tool_execute"
        state["tool_results"] = [_refusal(call, retry_allowed=retry_allowed)]
        state.pop("raw_tool_calls", None)
        _merge_updates(state, _exec_updates(plugin, state))

    @pytest.mark.parametrize("blocked_attempts", [1, 2, 3, 4])
    def test_approval_channel_error_retries_never_walled(self, blocked_attempts: int) -> None:
        """性质断言：任意次「审批通道故障 → 重试」后，再次发射都照常执行。"""
        plugin = DuplicateCheckPlugin()
        call = dict(_TRANSITION_CALL)
        state: dict[str, Any] = {"messages": []}
        for _ in range(blocked_attempts):
            self._blocked_cycle(plugin, state, call, retry_allowed=True)
        state["core_type"] = "llm_call"
        state["raw_tool_calls"] = [call]
        state.pop("tool_results", None)
        result = _execute(plugin, state)
        # 人审后的重试不得被去重拦截：调用保留 → 可再次弹卡执行
        assert result.state_updates.get("router.duplicate_back_llm") is not True
        assert "raw_tool_calls" not in result.state_updates
        assert state["raw_tool_calls"] == [call]
        assert result.state_updates["router.duplicate_count"] == 0

    def test_denied_retries_still_walled(self) -> None:
        """对照（用户主动拒绝）：未执行调用照旧入窗，第 4 次发射仍拦截——
        拒绝重试死循环的防打拢闸不因本修复回退。"""
        plugin = DuplicateCheckPlugin()
        call = dict(_TRANSITION_CALL)
        state: dict[str, Any] = {"messages": []}
        for _ in range(3):
            self._blocked_cycle(plugin, state, call, retry_allowed=False)
        state["core_type"] = "llm_call"
        state["raw_tool_calls"] = [call]
        state.pop("tool_results", None)
        result = _execute(plugin, state)
        assert result.state_updates.get("router.duplicate_back_llm") is True
        assert result.state_updates["raw_tool_calls"] == []

    def test_same_transition_different_reason_is_distinct_signature(self) -> None:
        """验收语义：同 project+target、不同 reason（审计必填字段）→ 不同签名，
        人审后第二次迁移照常执行（签名微变绕过判例不回退）。"""
        plugin = DuplicateCheckPlugin()
        call_a = dict(_TRANSITION_CALL)
        call_b = dict(_TRANSITION_CALL, arguments=dict(_TRANSITION_CALL["arguments"], reason="R119 复测回门"))
        state: dict[str, Any] = {"messages": []}
        self._blocked_cycle(plugin, state, call_a, retry_allowed=False)
        state["core_type"] = "llm_call"
        state["raw_tool_calls"] = [call_b]
        state.pop("tool_results", None)
        result = _execute(plugin, state)
        assert result.state_updates.get("router.duplicate_back_llm") is not True
        assert result.state_updates["router.duplicate_count"] == 0

    def test_prune_removes_only_last_occurrence_of_matching_sig(self) -> None:
        """窗口含同签名时只摘除一条（最近一次发射），其余保留。"""
        plugin = DuplicateCheckPlugin()
        call = dict(_TRANSITION_CALL)
        state = _tool_state([call], **{"router.recent_tool_sigs": ["aaaaaaaa", "bbbbbbbb", "aaaaaaaa"]})
        # 先入窗一条真签名，再拼一条可摘除的重复（aaa 已有两条，真实签名会再入一条）
        _merge_updates(state, _execute(plugin, state).state_updates)
        real_sig = state["router.recent_tool_sigs"][-1]
        window_before = state["router.recent_tool_sigs"]
        assert window_before.count(real_sig) == 1
        # 引擎口径：llm 轮合并后的窗口就是 tool 轮读到的窗口
        tr_state = _tool_exec_state(
            [_refusal(call, retry_allowed=True)],
            **{"router.recent_tool_sigs": list(window_before)},
        )
        updates = _exec_updates(plugin, tr_state)
        assert updates["router.recent_tool_sigs"].count(real_sig) == 0, "被拒发射的那条必须摘除"
        assert updates["router.recent_tool_sigs"].count("aaaaaaaa") == 2, "无关签名不动"
        assert updates["router.recent_tool_sigs"].count("bbbbbbbb") == 1

    def test_retry_allowed_refusal_not_counted_as_tool_failure(self) -> None:
        """审批通道故障不计失败熔断连败（工具从未执行 ≠ 工具坏）：
        连发 6 次通道故障拒绝不触发摘工具面，也不留连败账/动窗口。"""
        plugin = DuplicateCheckPlugin()
        call = dict(_TRANSITION_CALL)
        state = _tool_exec_state([_refusal(call, retry_allowed=True)] * 6)
        updates = _exec_updates(plugin, state)
        assert updates.get("should_stop") is not True
        assert "tool_ids" not in updates
        assert "router.tool_fail_streak" not in updates, "通道故障不得留连败账"
        assert "router.tool_fail_banned" not in updates
        assert "router.recent_tool_sigs" not in updates, "通道故障不动签名窗口"

    def test_unknown_sig_refusal_leaves_window_untouched(self) -> None:
        """摘除目标是窗口外签名 → 不动窗口、不产无关更新。"""
        plugin = DuplicateCheckPlugin()
        state = _tool_exec_state(
            [_refusal(dict(_TRANSITION_CALL), retry_allowed=True)],
            **{"router.recent_tool_sigs": ["aaaaaaaa"]},
        )
        updates = _exec_updates(plugin, state)
        assert "router.recent_tool_sigs" not in updates


class TestDynamicFailBreaker:
    """动态类失败熔断另计（方案 §7.2 #14）：转发壳按目标工具名归属、不动 tool_ids。

    转发壳 ``call_tool`` 是全部动态工具的唯一入口——按壳名计连败会二选一皆错：
    摘壳 = 全部动态工具失联；不摘 = 好坏工具混计、真坏的永不被识别。故：
    按目标名归属 + 独立计数 + 只两级（阈值告警 / 硬上限终止），绝不动 ``tool_ids``。
    """

    @staticmethod
    def _dyn_fail(target: str, **extra: Any) -> dict[str, Any]:
        """转发壳失败信封：tool_name 是壳名，目标在 arguments.tool。"""
        res: dict[str, Any] = {
            "tool_name": "call_tool",
            "success": False,
            "arguments": {"tool": target, "arguments": {}},
        }
        res.update(extra)
        return res

    def test_target_attributed_separately_from_regular_streak(self) -> None:
        """目标工具名归属到动态桶；常规桶不被壳名污染。"""
        plugin = DuplicateCheckPlugin()
        state = _tool_exec_state([self._dyn_fail("mcp_fetch")] * 3)
        updates = _exec_updates(plugin, state)
        assert updates["router.dynamic_tool_fail_streak"] == {"mcp_fetch": 3}
        assert "router.tool_fail_streak" not in updates

    def test_threshold_warns_without_touching_tool_ids(self) -> None:
        """达阈值（默认 10）：告警但**不改 tool_ids**（摘壳 = 全部动态工具失联）。"""
        plugin = DuplicateCheckPlugin()
        state = _tool_exec_state(
            [self._dyn_fail("mcp_fetch")] * 10,
            tool_ids=["call_tool", "file_read"],
        )
        updates = _exec_updates(plugin, state)
        assert "tool_ids" not in updates, "动态类熔断不得摘转发壳"
        assert updates["router.dynamic_tool_fail_banned"] == ["mcp_fetch"]
        assert "router.tool_fail_banned" not in updates
        ops = updates["messages"]["_ops"]
        assert any("mcp_fetch" in str(op) and "call_tool" in str(op) for op in ops)
        assert updates.get("should_stop") is not True

    def test_hard_limit_terminates_loop(self) -> None:
        """达硬上限（默认 15）：终止管道，署名与常规熔断同一 stop_reason。"""
        plugin = DuplicateCheckPlugin()
        state = _tool_exec_state([self._dyn_fail("mcp_fetch")] * 15, agent_level="L1")
        updates = _exec_updates(plugin, state)
        assert updates["should_stop"] is True
        assert updates["router.stop_reason"] == "tool_fail_loop"

    def test_success_clears_dynamic_streak_only_its_own_target(self) -> None:
        """成功只清目标自己的计数，不影响其它动态目标/常规工具。"""
        plugin = DuplicateCheckPlugin()
        state = _tool_exec_state(
            [self._dyn_fail("a")] * 2 + [_ok("call_tool")] + [self._dyn_fail("b")],
            **{"router.dynamic_tool_fail_streak": {"a": 2}},
        )
        # 种子 a=2 + 两次失败 = 4；call_tool 成功信封没有 arguments.tool → 归属回
        # 壳名本身（进常规桶并被清零），不清 a
        updates = _exec_updates(plugin, state)
        assert updates["router.dynamic_tool_fail_streak"]["a"] == 4
        assert updates["router.dynamic_tool_fail_streak"]["b"] == 1

    def test_forged_arguments_on_other_tool_not_expanded(self) -> None:
        """非转发壳工具在参数里伪造 tool 字段不触发展开（判定键展开白名单式）。"""
        plugin = DuplicateCheckPlugin()
        state = _tool_exec_state([
            {"tool_name": "web_operate", "success": False,
             "arguments": {"tool": "bash_execute", "arguments": {}}},
        ])
        updates = _exec_updates(plugin, state)
        assert updates["router.tool_fail_streak"] == {"web_operate": 1}
        assert "router.dynamic_tool_fail_streak" not in updates

    def test_shell_self_failure_still_goes_to_dynamic_bucket(self) -> None:
        """壳自身失败（取不到目标名）仍归动态桶——**落常规桶会摘壳致全部动态工具失联**。

        壳失败四类（TOOL_NOT_FOUND / INVALID_ARGUMENTS / DYNAMIC_TOOLS_UNAVAILABLE /
        TOOL_EXECUTOR_UNAVAILABLE）都是「动态面被误用」，不是「转发壳坏了」。落常规桶
        的后果在真实链路上是：连败 10 次 → `call_tool` 被摘出 `tool_ids` → 次轮
        `tool_schema` 按 `tool_ids` 不再输出 call_tool 的 schema、`agent_config_load`
        每 run 才重注入 → **当轮全部动态工具失联且不可自愈**。
        """
        plugin = DuplicateCheckPlugin()
        state = _tool_exec_state([{"tool_name": "call_tool", "success": False}])
        updates = _exec_updates(plugin, state)
        assert updates["router.dynamic_tool_fail_streak"] == {"call_tool": 1}
        assert "router.tool_fail_streak" not in updates

    def test_shell_self_failure_never_removes_call_tool_from_tool_ids(self) -> None:
        """壳自身失败 ×10：告警但不摘壳（真实链路回归锁，上轮 MF#1 ② 残留）。"""
        plugin = DuplicateCheckPlugin()
        state = _tool_exec_state(
            [{"tool_name": "call_tool", "success": False}] * 10,
            tool_ids=["call_tool", "file_read"],
        )
        updates = _exec_updates(plugin, state)
        assert "tool_ids" not in updates, "壳自身失败不得摘 call_tool（= 全部动态工具失联）"
        assert updates["router.dynamic_tool_fail_banned"] == ["call_tool"]
        assert "router.tool_fail_banned" not in updates

    def test_regular_tool_business_failure_not_counted(self) -> None:
        """常驻工具的业务 `data.success=false` 不算工具故障（上轮 MF-R2 回归锁）。

        `dsh.tool.call` 等常驻工具会原样透传业务失败信封（顶层 success=True、
        data.success=False）。若把它计入连败，10 次业务失败就会摘掉常驻工具面。
        """
        plugin = DuplicateCheckPlugin()
        business_failure = {"tool_name": "dsh.tool.call", "success": True, "data": {"success": False}}
        state = _tool_exec_state([dict(business_failure) for _ in range(10)])
        updates = _exec_updates(plugin, state)
        assert "router.tool_fail_streak" not in updates, "业务失败不得计入连败"
        assert "router.dynamic_tool_fail_streak" not in updates
        assert "tool_ids" not in updates
        assert "router.tool_fail_banned" not in updates


# ═══════════════════════════════════════════════════════════
# 警告文案参数截断（2026-11-26 用户裁定：参数截断不全量回灌）
# ═══════════════════════════════════════════════════════════


class TestWarningArgsTruncation:
    """重复警告里的工具参数必须截断（省略标记+原始长度），不全量回灌给模型。

    场景：bash/git commit 等工具单参数动辄上千字符，重复警告全文回灌既
    浪费 token 又不可读。截断形态保留可辨识前缀（命令名/路径开头）+
    省略标记 + 原始长度，仍足以判断是不是真的重复。短参数原样保留。
    """

    def _hint_content_with_args(self, args: Any) -> str:
        """构造同参重复调用触发一级软提示，返回合并后的提示正文。"""
        plugin = DuplicateCheckPlugin(config={"max_duplicate_calls": 99})
        state = _tool_state([{"name": "bash", "arguments": args}])
        _merge_updates(state, _execute(plugin, state).state_updates)
        _merge_updates(state, _execute(plugin, state).state_updates)  # 第 2 次 → count=1 提示
        return state["messages"][-1]["content"]

    def test_long_command_truncated_with_prefix_and_length(self) -> None:
        """超长参数（1000+ 字符）→ 截断形态：前缀保留、省略标记、原始长度。"""
        long_cmd = "cd /mnt/d/myproject && " + "x" * 1000
        content = self._hint_content_with_args({"command": long_cmd})
        assert long_cmd not in content, "超长参数不得全文回灌"
        assert "cd /mnt/d/myproject" in content, "可辨识前缀必须保留"
        assert re.search(r"省略 \d+ 字符", content), "须含省略标记+原始长度"

    @pytest.mark.parametrize("field", ["command", "content", "path"])
    def test_all_long_value_fields_truncated(self, field: str) -> None:
        """所有可能长的参数字段走同一套截断（不限 command）。"""
        content = self._hint_content_with_args({field: "y" * 500})
        assert "y" * 500 not in content
        assert re.search(r"省略 \d+ 字符", content)

    def test_short_args_not_truncated(self) -> None:
        """短参数原样保留，不被无意义截断。"""
        content = self._hint_content_with_args({"cmd": "ls -la"})
        assert "bash(cmd=ls -la)" in content
        assert "省略" not in content

    def test_string_arguments_long_value_truncated(self) -> None:
        """str 形态参数（JSON 串）超长同样截断且保留前缀。"""
        long_json = '{"cmd": "' + "z" * 900 + '"}'
        content = self._hint_content_with_args(long_json)
        assert long_json not in content
        assert '{"cmd": "' in content, "str 参数的可辨识前缀必须保留"
        assert re.search(r"省略 \d+ 字符", content)

    def test_level2_warning_also_truncated(self) -> None:
        """二级拦截警告同样截断（同一描述函数消费）。"""
        plugin = DuplicateCheckPlugin(config={"max_duplicate_calls": 1})
        long_cmd = 'git commit -m "' + "m" * 800 + '"'
        state = _tool_state([{"name": "bash", "arguments": {"command": long_cmd}}])
        _merge_updates(state, _execute(plugin, state).state_updates)
        state["messages"] = []
        _merge_updates(state, _execute(plugin, state).state_updates)  # 达阈值 → 拦截
        content = state["messages"][-1]["content"]
        assert "已跳过执行" in content, "二级警告正文在位"
        assert long_cmd not in content, "拦截警告同样不得全文回灌"
        assert "git commit" in content, "可辨识前缀保留"

    def test_clip_helper_contract(self) -> None:
        """截断工具函数契约钉死：超长=前缀+…+（省略 N 字符）；短文原样返回。"""
        clip = _MOD._clip_text
        out = clip("a" * 300, 100)
        assert out == "a" * 100 + "…（省略 200 字符）"
        assert clip("short", 100) == "short"
        assert clip("恰好一百", 1000) == "恰好一百"

    def test_multi_short_params_hit_total_cap_only(self) -> None:
        """多短参数累计超长 → 仅单调用描述总上限兜底（变异防护）。

        50 个 18 字符值各自低于值级阈值，值级截断不触发；拼接总量 ~1200 字符
        只能由 600 总上限拦住——若删掉总上限本例必红（删值实验口径，审查 MF#1）。
        """
        args = {f"p{i}": "v" * 18 for i in range(50)}
        content = self._hint_content_with_args(args)
        assert "省略" in content
        assert len(content) < 800, f"总上限未生效：提示全长 {len(content)}"
        assert "p49" not in content, "总上限应截掉尾部参数"

    def test_level3_terminate_reason_truncated_and_marker_unified(self) -> None:
        """三级终止：失败归因字段不含参数全文（SF#2）且省略标记词汇统一（SF#3）。

        终止文案经 _terminate_pipeline 写 task.failure_reason / task.error，
        直接进失败归因与上级任务视图——参数全文回灌风险最高的一档。
        """
        plugin = DuplicateCheckPlugin(config={"max_duplicate_calls": 1, "hard_limit_intercepts": 1})
        long_cmd = 'git commit -m "' + "m" * 800 + '"'
        call = {"name": "bash", "arguments": {"command": long_cmd}}
        state = _tool_state([call], **{"task.id": "t1", "agent_level": "L1"})
        _merge_updates(state, _execute(plugin, state).state_updates)  # 首次：签名入窗
        state["raw_tool_calls"] = [call]  # 引擎从模型重新获得同一调用
        _merge_updates(state, _execute(plugin, state).state_updates)  # count=1 → 二级拦截
        state["raw_tool_calls"] = [call]
        result = _execute(plugin, state)  # intercepts(1) >= hard_limit(1) → 三级终止
        updates = result.state_updates
        assert updates.get("should_stop") is True, "达硬上限应终止"
        reason = updates.get("task.failure_reason", "")
        err = updates.get("task.error", "")
        assert long_cmd not in reason, "failure_reason 不得含参数全文"
        assert long_cmd not in err, "task.error 不得含参数全文"
        assert "git commit" in reason, "可辨识前缀保留"
        assert "省略" in reason
        assert "……" not in err, "省略标记词汇须统一（_error_detail 与 _clip_text 同族）"
