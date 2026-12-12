# @feature: FP-0.2.一 上下文窗口守卫 | @ci: pytest-plugins
"""压缩输出解析：按标签分块、逐块独立解析。

压缩模型把五段产物各放在一个同名标签里（<l1>…</l1> 等），段内是 JSON。
解析器只按标签切块、逐块独立解析：一块坏了不拖垮其它块。过程块与快照块
是必需块——缺失 / 截断 / 解析失败即本批压缩失败，并给出具体原因（前端据此
弹错）；其余三块是附加产物，坏了只丢该产物。

测试不依赖真实 LLM。
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

_SDK_SRC = _PLUGIN_DIR.parents[1] / "sdk" / "src"
if _SDK_SRC.exists() and str(_SDK_SRC) not in sys.path:
    sys.path.insert(0, str(_SDK_SRC))

_SHARED_DIR = str(_PLUGIN_DIR.parents[0])  # plugins/shared/
if _SHARED_DIR not in sys.path:
    sys.path.insert(0, _SHARED_DIR)

_L1 = (
    '{"session_title": "登录修复", "workflow": "改了 auth.py", '
    '"errors_and_corrections": null, "decisions": null, "key_results": "auth.py"}'
)
_L2 = '{"intent": "修登录", "process": "改一处", "results": "已修 | 无"}'
_SNAPSHOT = (
    '{"current_state": "已完成登录修复", "task_specification": "修登录", '
    '"pending": "跑回归", "key_entities": "auth.py", "domain_knowledge": "无", '
    '"user_feedback": "无", "attention_hints": "无"}'
)
_MEMORY = (
    '{"user_profile_updates": null, "project_knowledge_updates": "登录走 auth.py", '
    '"experience_updates": null}'
)
_MEMORY_OBJ = {
    "user_profile_updates": None,
    "project_knowledge_updates": "登录走 auth.py",
    "experience_updates": None,
}


def _tagged(**blocks: str) -> str:
    """按给定顺序拼出标签分块的压缩输出。"""
    return "\n".join(f"<{name}>\n{body}\n</{name}>" for name, body in blocks.items())


def _load_plugin_module() -> Any:
    mod_name = "cwg_output_parse_test"
    sys.modules.pop(mod_name, None)
    spec = importlib.util.spec_from_file_location(mod_name, _PLUGIN_DIR / "plugin.py")
    assert spec is not None, "Cannot load plugin.py"
    assert spec.loader is not None, "Cannot load plugin.py"
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def mod() -> Any:
    return _load_plugin_module()


class TestTaggedBlocksParse:
    """五个标签块各自解析成值；标签外的内容不参与。"""

    @pytest.mark.parametrize(
        ("keywords_body", "expected_keywords"),
        [('["登录", "auth"]', ["登录", "auth"]), ("[]", [])],
        ids=["two-words", "empty"],
    )
    def test_five_blocks_parse_into_values(
        self, mod: Any, keywords_body: str, expected_keywords: list[str]
    ) -> None:
        parsed, dropped = mod.parse_compression_output(
            _tagged(
                l1=_L1,
                l2=_L2,
                keywords=keywords_body,
                state_snapshot=_SNAPSHOT,
                memory_items=_MEMORY,
            )
        )
        assert dropped == {}
        assert parsed["l1"]["session_title"] == "登录修复"
        assert parsed["l2"]["intent"] == "修登录"
        assert parsed["keywords"] == expected_keywords
        assert parsed["state_snapshot"]["pending"] == "跑回归"
        assert parsed["memory_items"]["project_knowledge_updates"] == "登录走 auth.py"

    def test_optional_blocks_absent_default_to_empty(self, mod: Any) -> None:
        """模型只给了两个必需块：其余按空产物处理，不算失败。"""
        parsed, dropped = mod.parse_compression_output(
            _tagged(l1=_L1, state_snapshot=_SNAPSHOT)
        )
        assert dropped == {}
        assert set(parsed) == {"l1", "state_snapshot"}

    @pytest.mark.parametrize(
        "wrapper",
        [
            "```xml\n{body}\n```",
            "这是压缩结果：\n{body}\n以上。",
        ],
        ids=["one-fence-around-all", "prose-around"],
    )
    def test_wrappers_around_tags_are_ignored(self, mod: Any, wrapper: str) -> None:
        body = _tagged(l1=_L1, state_snapshot=_SNAPSHOT)
        parsed, _ = mod.parse_compression_output(wrapper.format(body=body))
        assert parsed["state_snapshot"]["current_state"] == "已完成登录修复"

    def test_fence_inside_block_is_stripped_only_at_edges(self, mod: Any) -> None:
        """块内文的代码围栏剥掉；值里的 ``` 原样保留。"""
        parsed, dropped = mod.parse_compression_output(
            _tagged(
                l1='```json\n{"workflow": "用 ```python 包裹", "decisions": null}\n```',
                state_snapshot=_SNAPSHOT,
            )
        )
        assert dropped == {}
        assert parsed["l1"]["workflow"] == "用 ```python 包裹"

    def test_think_block_with_fake_tags_is_discarded(self, mod: Any) -> None:
        """思考块里出现的同名标签不算数（reasoning 模型把草稿写进 think）。"""
        text = (
            '<think>草稿 <state_snapshot>{"current_state": "思考里的假快照"}</state_snapshot></think>\n'
            + _tagged(l1=_L1, state_snapshot=_SNAPSHOT)
        )
        parsed, _ = mod.parse_compression_output(text)
        assert parsed["state_snapshot"]["current_state"] == "已完成登录修复"

    def test_duplicate_block_takes_first_closed_one(self, mod: Any) -> None:
        text = _tagged(l1=_L1, state_snapshot=_SNAPSHOT) + "\n" + _tagged(
            state_snapshot='{"current_state": "退化复读的第二份"}'
        )
        parsed, _ = mod.parse_compression_output(text)
        assert parsed["state_snapshot"]["current_state"] == "已完成登录修复"


class TestBlockIsolation:
    """附加产物块坏了只丢该产物，必需块照常解析。"""

    @pytest.mark.parametrize(
        ("tag", "body", "reason_fragment"),
        [
            ("memory_items", '{"user_profile_updates": "未闭合', "不是合法 JSON"),
            ("memory_items", "[1, 2]", "不是 JSON 对象"),
            ("l2", '"只是一段话"', "不是 JSON 对象"),
            ("keywords", '{"a": 1}', "不是 JSON 数组"),
            ("memory_items", '{"user_profile_updates": "写到一半', "截断"),
        ],
        ids=[
            "memory-invalid-json",
            "memory-not-object",
            "l2-not-object",
            "keywords-not-array",
            "memory-unclosed",
        ],
    )
    def test_broken_optional_block_is_dropped(
        self, mod: Any, tag: str, body: str, reason_fragment: str
    ) -> None:
        text = _tagged(l1=_L1, state_snapshot=_SNAPSHOT)
        if reason_fragment == "截断":
            # 有开标签、没有闭标签 = 输出在这一块中途被截断
            text += f"\n<{tag}>\n{body}"
        else:
            text += "\n" + _tagged(**{tag: body})
        parsed, dropped = mod.parse_compression_output(text)
        assert tag not in parsed
        assert set(dropped) == {tag}
        assert reason_fragment in dropped[tag]
        assert parsed["l1"]["session_title"] == "登录修复"
        assert parsed["state_snapshot"]["pending"] == "跑回归"


class TestRequiredBlockFailure:
    """过程块 / 快照块缺失、截断、解析失败 → 报错且点名是哪一块。"""

    def test_missing_snapshot_block(self, mod: Any) -> None:
        with pytest.raises(mod.CompressionOutputError) as exc_info:
            mod.parse_compression_output(_tagged(l1=_L1, l2=_L2))
        assert "快照块" in str(exc_info.value)
        assert "state_snapshot" in str(exc_info.value)

    def test_missing_process_block(self, mod: Any) -> None:
        with pytest.raises(mod.CompressionOutputError) as exc_info:
            mod.parse_compression_output(_tagged(state_snapshot=_SNAPSHOT))
        assert "过程块" in str(exc_info.value)
        assert "l1" in str(exc_info.value)

    @pytest.mark.parametrize("tag", ["l1", "state_snapshot"])
    def test_unclosed_required_block_reports_truncation(self, mod: Any, tag: str) -> None:
        """输出在必需块中途断掉：没有闭标签，原因写明截断与已收字符数。"""
        head = _tagged(l1=_L1) + "\n" if tag != "l1" else ""
        text = head + f"<{tag}>\n" + '{"current_state": "写到一半'
        with pytest.raises(mod.CompressionOutputError) as exc_info:
            mod.parse_compression_output(text)
        assert "截断" in str(exc_info.value)
        assert tag in str(exc_info.value)
        assert str(len(text)) in str(exc_info.value), "须带已收字符数"

    def test_unparseable_required_block_names_block_and_position(
        self, mod: Any
    ) -> None:
        garbage = '{"current_state": "缺右引号, "pending": "跑回归"}'
        with pytest.raises(mod.CompressionOutputError) as exc_info:
            mod.parse_compression_output(
                _tagged(l1=_L1, state_snapshot=garbage)
            )
        reason = str(exc_info.value)
        assert "快照块" in reason
        assert "不是合法 JSON" in reason
        assert "line 1" in reason, "须带解码器给出的出错位置"
        assert "缺右引号" in exc_info.value.excerpt, "出错位置附近原文进日志留证"

    @pytest.mark.parametrize(
        ("body", "reason_fragment"),
        [({}, "为空"), ([1, 2], "不是 JSON 对象"), ('"纯文本"', "不是 JSON 对象")],
        ids=["empty-object", "array", "string"],
    )
    def test_process_block_wrong_shape(
        self, mod: Any, body: Any, reason_fragment: str
    ) -> None:
        import json

        text = _tagged(l1=json.dumps(body, ensure_ascii=False), state_snapshot=_SNAPSHOT)
        with pytest.raises(mod.CompressionOutputError) as exc_info:
            mod.parse_compression_output(text)
        assert "过程块" in str(exc_info.value)
        assert reason_fragment in str(exc_info.value)

    def test_snapshot_not_an_object(self, mod: Any) -> None:
        with pytest.raises(mod.CompressionOutputError) as exc_info:
            mod.parse_compression_output(_tagged(l1=_L1, state_snapshot="null"))
        assert "快照块" in str(exc_info.value)
        assert "不是 JSON 对象" in str(exc_info.value)

    @pytest.mark.parametrize(
        "text",
        [
            '{"l1": {}, "state_snapshot": {}}',
            "直接是一段没有标签的回答",
            "",
        ],
        ids=["legacy-single-json", "plain-text", "empty"],
    )
    def test_no_tag_at_all(self, mod: Any, text: str) -> None:
        """整坨 JSON / 纯文本 / 空串：没有任何块标签。"""
        with pytest.raises(mod.CompressionOutputError) as exc_info:
            mod.parse_compression_output(text)
        assert "块标签" in str(exc_info.value)


class TestLosslessRepairs:
    """常见 JSON 毛病逐块修复——只做无损修复，一个字符都不丢。"""

    def test_unescaped_quotes_mid_line(self, mod: Any) -> None:
        """装机实证形态：值里引用了带英文双引号的词。"""
        snapshot = (
            '{"current_state": "把 "foo" 改成了 "bar"，其余不动",\n'
            ' "pending": "跑回归"}'
        )
        parsed, _ = mod.parse_compression_output(_tagged(l1=_L1, state_snapshot=snapshot))
        assert parsed["state_snapshot"]["current_state"] == '把 "foo" 改成了 "bar"，其余不动'
        assert parsed["state_snapshot"]["pending"] == "跑回归"

    def test_unescaped_quote_right_before_comma(self, mod: Any) -> None:
        """内部引号后面紧跟逗号——扫描法会误判成收尾引号，逐行法兜住。"""
        snapshot = (
            '{"decisions": "用户说 "不要 ADR", 改用需求文档",\n'
            ' "key_results": "docs/project/需求.md"}'
        )
        parsed, _ = mod.parse_compression_output(_tagged(l1=_L1, state_snapshot=snapshot))
        assert parsed["state_snapshot"]["decisions"] == '用户说 "不要 ADR", 改用需求文档'
        assert parsed["state_snapshot"]["key_results"] == "docs/project/需求.md"

    def test_unescaped_quotes_mixed_with_escaped_ones(self, mod: Any) -> None:
        """值里已转义的 \" 原样保留，只补没转义的那几个。"""
        snapshot = (
            '{"decisions": "保留 \\"旧\\" 再加 "新" 的说法",\n'
            ' "key_results": null}'
        )
        parsed, _ = mod.parse_compression_output(_tagged(l1=_L1, state_snapshot=snapshot))
        assert parsed["state_snapshot"]["decisions"] == '保留 "旧" 再加 "新" 的说法'
        assert parsed["state_snapshot"]["key_results"] is None

    def test_unescaped_quotes_on_single_line_object(self, mod: Any) -> None:
        """模型没换行、整块一行：逐行法无从下手，扫描法兜住。"""
        snapshot = '{"a": "x "y" z", "b": "w"}'
        parsed, _ = mod.parse_compression_output(_tagged(l1=_L1, state_snapshot=snapshot))
        assert parsed["state_snapshot"] == {"a": 'x "y" z', "b": "w"}

    def test_compact_line_never_merges_members(self, mod: Any) -> None:
        """修不好的整块：宁可报错，也不能把两个成员并成一个值蒙混过去。"""
        snapshot = '{"a": "x "y", z", "b": "w"}'
        with pytest.raises(mod.CompressionOutputError) as exc_info:
            mod.parse_compression_output(_tagged(l1=_L1, state_snapshot=snapshot))
        assert "快照块" in str(exc_info.value)

    def test_comma_inside_value_is_not_dropped(self, mod: Any) -> None:
        """去尾逗号只动结构位：值里的「, }」在引号修好之后必须原样在。"""
        snapshot = (
            '{"decisions": "调 f(x, } 之类, 再见 "ok" 吧",\n'
            ' "key_results": null}'
        )
        parsed, _ = mod.parse_compression_output(_tagged(l1=_L1, state_snapshot=snapshot))
        assert parsed["state_snapshot"]["decisions"] == '调 f(x, } 之类, 再见 "ok" 吧'

    def test_escaped_quotes_stay_escaped(self, mod: Any) -> None:
        snapshot = '{"current_state": "他说 \\"hi\\" 然后离开", "pending": "无"}'
        parsed, _ = mod.parse_compression_output(_tagged(l1=_L1, state_snapshot=snapshot))
        assert parsed["state_snapshot"]["current_state"] == '他说 "hi" 然后离开'

    def test_raw_newline_inside_value(self, mod: Any) -> None:
        """值里有裸换行（严格 JSON 不允许）：原样保留。"""
        snapshot = '{"current_state": "第一步\n第二步", "pending": "无"}'
        parsed, _ = mod.parse_compression_output(_tagged(l1=_L1, state_snapshot=snapshot))
        assert parsed["state_snapshot"]["current_state"] == "第一步\n第二步"

    @pytest.mark.parametrize(
        ("snapshot", "expected"),
        [
            (
                '{"current_state": "A 已完成"\n "pending": "跑回归"}',
                {"current_state": "A 已完成", "pending": "跑回归"},
            ),
            (
                '{"current_state": "A 已完成" "pending": "跑回归"}',
                {"current_state": "A 已完成", "pending": "跑回归"},
            ),
            (
                '{"a": {"x": "1" "y": "2"}, "b": "w"}',
                {"a": {"x": "1", "y": "2"}, "b": "w"},
            ),
        ],
        ids=["newline-between-members", "single-line", "nested-object"],
    )
    def test_missing_comma_between_members(
        self, mod: Any, snapshot: str, expected: dict[str, Any]
    ) -> None:
        """成员之间漏了逗号：补上结构逗号（装机实锤 "Expecting ',' delimiter"
        同族失败，2026-12-08 主会话 7fb38fe89e82 压缩作废 96s 的错误形态）。"""
        parsed, _ = mod.parse_compression_output(_tagged(l1=_L1, state_snapshot=snapshot))
        assert parsed["state_snapshot"] == expected

    def test_trailing_prose_with_braces_after_json(self, mod: Any) -> None:
        """完整 JSON 值之后跟着含花括号的说明文字：只取首个完整值。"""
        snapshot = f"{_SNAPSHOT}\n说明：以上格式 {{字段}} 为占位符。"
        parsed, _ = mod.parse_compression_output(_tagged(l1=_L1, state_snapshot=snapshot))
        assert parsed["state_snapshot"]["current_state"] == "已完成登录修复"
        assert parsed["state_snapshot"]["pending"] == "跑回归"

    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            ('{"current_state": "x",}', {"current_state": "x"}),
            ('{"a": ["x", "y",], "b": 1}', {"a": ["x", "y"], "b": 1}),
        ],
        ids=["object", "nested-array"],
    )
    def test_trailing_comma(
        self, mod: Any, body: str, expected: dict[str, Any]
    ) -> None:
        parsed, _ = mod.parse_compression_output(_tagged(l1=_L1, state_snapshot=body))
        assert parsed["state_snapshot"] == expected

    def test_prose_around_block_json(self, mod: Any) -> None:
        """块内 JSON 前后带说明文字：只取首尾括号之间的部分。"""
        parsed, _ = mod.parse_compression_output(
            _tagged(l1=_L1, state_snapshot=f"当前状态如下：\n{_SNAPSHOT}\n（完）")
        )
        assert parsed["state_snapshot"]["current_state"] == "已完成登录修复"

    def test_valid_block_is_parsed_verbatim(self, mod: Any) -> None:
        """本来合法的块：修复一律不介入（逗号、引号、围栏字符全保持原样）。"""
        snapshot = '{"decisions": "先做 a, } 再做 b", "workflow": "```", "pending": "无"}'
        parsed, _ = mod.parse_compression_output(_tagged(l1=_L1, state_snapshot=snapshot))
        assert parsed["state_snapshot"] == {
            "decisions": "先做 a, } 再做 b",
            "workflow": "```",
            "pending": "无",
        }


class TestParseJsonBlock:
    """单块解析的返回契约：成功给 (值, 空串)，失败给 (None, 解码器原因)。"""

    def test_success_returns_empty_error(self, mod: Any) -> None:
        value, error = mod.parse_json_block('\n{"a": 1}\n')
        assert value == {"a": 1}
        assert error == ""

    def test_failure_returns_decoder_message(self, mod: Any) -> None:
        value, error = mod.parse_json_block('{"a": 1')
        assert value is None
        assert "line 1" in error

    def test_truncated_block_is_not_repaired(self, mod: Any) -> None:
        """半截内容不可作压缩摘要：截断块不做闭合修补。"""
        value, error = mod.parse_json_block('{"a": "写到一半')
        assert value is None
        assert error


class TestExtractTaggedBlocks:
    def test_returns_inner_text_and_unclosed_tags(self, mod: Any) -> None:
        blocks, unclosed = mod.extract_tagged_blocks(
            "<l1>\n第一份\n</l1>\n<l2>\n{x}\n</l2>\n<memory_items>\n{写到一半"
        )
        assert blocks == {"l1": "\n第一份\n", "l2": "\n{x}\n"}
        assert unclosed == ["memory_items"]

    def test_no_tags(self, mod: Any) -> None:
        assert mod.extract_tagged_blocks("只有文字") == ({}, [])


class TestCompressAllCarriesFailureReason:
    """compress_all：输出不合格返回 None，并把具体原因留在 last_error。"""

    def _run(self, mod: Any, response: str) -> Any:
        async def _fake_llm(_messages: Any) -> str:
            return response

        compressor = mod.ContextCompressor(llm_call_fn=_fake_llm)
        loop = asyncio.new_event_loop()
        try:
            result = loop.run_until_complete(
                compressor.compress_all([{"role": "user", "content": "做了什么"}])
            )
        finally:
            loop.close()
        return result, compressor.last_error

    def test_success_clears_last_error(self, mod: Any) -> None:
        result, error = self._run(
            mod,
            _tagged(
                l1=_L1,
                l2=_L2,
                keywords='["登录"]',
                state_snapshot=_SNAPSHOT,
                memory_items=_MEMORY,
            ),
        )
        assert error is None
        assert set(result) == {"l1", "l2", "keywords", "state_snapshot", "memory_items"}
        assert "登录修复" in result["l1"]
        assert result["keywords"] == ["登录"]
        assert result["memory_items"] == _MEMORY_OBJ

    def test_missing_required_block_sets_reason(self, mod: Any) -> None:
        result, error = self._run(mod, _tagged(l1=_L1))
        assert result is None
        assert error is not None
        assert "快照块" in error

    def test_empty_response_sets_reason(self, mod: Any) -> None:
        result, error = self._run(mod, "   ")
        assert result is None
        assert error is not None
        assert "空响应" in error

    def test_broken_optional_block_dropped_with_warning(
        self, mod: Any, caplog: Any
    ) -> None:
        """附加产物块坏了：压缩照常产出，该产物按空处理并留一条告警。"""
        import logging

        response = _tagged(
            l1=_L1,
            state_snapshot=_SNAPSHOT,
            memory_items='{"user_profile_updates": "未闭合',
        )
        with caplog.at_level(logging.WARNING):
            result, error = self._run(mod, response)
        assert error is None
        assert result["memory_items"] == {}
        assert any("丢弃解析失败的产物块" in r.getMessage() for r in caplog.records)
