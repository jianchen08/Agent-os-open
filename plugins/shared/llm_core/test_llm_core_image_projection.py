# @feature: FP-T07 llm api | @ci: python-coverage
"""llm_core 历史图片就地投影测试（2026-12-04 ADR image-inplace-projection）。

契约：带图标记的 user 消息在**原位置**转为 content blocks（文本按标记 span
拆分、标记原位换 image 块），取代旧"合并进最后一条 user 消息 + seen 只发
一次"的尾部注入；视觉闸门（不支持 → 不投影）与**永不降级**（投影判定 =
消息内容纯函数，跨轮逐字节同形，保前缀缓存命中）收口在
_project_history_images；检测/解析走进程内 memo（每轮装配不重扫正则、
不重读盘）；state.messages 恒不改写（copy-on-write）。

加载：importlib 唯一模块名装载 plugin.py（同 test_llm_core_execute_paths）。
"""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[3]
_LLM_CORE_DIR = _REPO_ROOT / "plugins" / "shared" / "llm_core"
_SHARED_DIR = _REPO_ROOT / "plugins" / "shared"
_SYSTEM_LLM_DIR = _REPO_ROOT / "plugins" / "shared" / "llm"

for _d in (_SYSTEM_LLM_DIR, _SHARED_DIR, _LLM_CORE_DIR):
    if str(_d) in sys.path:
        sys.path.remove(str(_d))
    sys.path.insert(0, str(_d))

_MOD_NAME = "llm_core_image_projection_under_test"


def _load_plugin() -> Any:
    if _MOD_NAME in sys.modules:
        return sys.modules[_MOD_NAME]
    spec = importlib.util.spec_from_file_location(_MOD_NAME, _LLM_CORE_DIR / "plugin.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_MOD_NAME] = mod
    spec.loader.exec_module(mod)
    return mod


_mod = _load_plugin()
LLMCore = _mod.LLMCore

_PNG = b"\x89PNG\r\n\x1a\n" + b"payload"


def _pre() -> Any:
    return LLMCore.__new__(LLMCore)


def _types(content: Any) -> list[str]:
    return [b["type"] for b in content]


def _texts(content: list[dict[str, Any]]) -> list[str]:
    return [b["text"] for b in content if b["type"] == "text"]


def _image_urls(content: list[dict[str, Any]]) -> list[str]:
    return [b["image_url"]["url"] for b in content if b["type"] == "image_url"]


@pytest.fixture(autouse=True)
def _clear_spans_cache() -> None:
    """span memo 按内容字符串缓存——用例间清一次防键串扰。"""
    _mod._extract_image_spans.cache_clear()


# ── 位置正确性：标记原位替换 ──────────────────────────────────


def test_projection_replaces_marker_in_place(tmp_path: Path) -> None:
    """单图消息：标记 token 原位换 image 块，文本段保留在标记原位两侧。"""
    f = tmp_path / "shot.png"
    f.write_bytes(_PNG)
    msgs: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": f"看 {f} 这张图"},
    ]
    _pre()._project_history_images(msgs, supports_vision=True)  # noqa: SLF001

    content = msgs[1]["content"]
    assert _types(content) == ["text", "image_url", "text"]
    assert _texts(content) == ["看 ", " 这张图"], "文本段按 span 原位拆分"
    url = _image_urls(content)[0]
    assert url.startswith("data:image/png;base64,"), "本地引用解析成 data URL"
    assert f.name not in _texts(content)[0] + _texts(content)[1], "标记 token 不再以文字残留"


def test_projection_keeps_message_positions_across_history(tmp_path: Path) -> None:
    """多图多轮：各消息在各自原位投影，消息顺序与非 user 消息不动。"""
    f1 = tmp_path / "a.png"
    f2 = tmp_path / "b.png"
    f1.write_bytes(_PNG)
    f2.write_bytes(_PNG)
    msgs: list[dict[str, Any]] = [
        {"role": "user", "content": f"第一张 {f1}"},
        {"role": "assistant", "content": "收到"},
        {"role": "user", "content": f"第二张 {f2} 对比"},
    ]
    _pre()._project_history_images(msgs, supports_vision=True)  # noqa: SLF001

    assert isinstance(msgs[0]["content"], list), "第 1 条原位投影"
    assert len(_image_urls(msgs[0]["content"])) == 1
    assert msgs[1]["content"] == "收到", "assistant 消息不动"
    assert _types(msgs[2]["content"]) == ["text", "image_url", "text"], "第 2 条原位投影"


def test_projection_multi_image_order_within_message(tmp_path: Path) -> None:
    """同消息多图：text/image 交替，顺序与出现序一致。"""
    f1 = tmp_path / "x.png"
    f2 = tmp_path / "y.png"
    f1.write_bytes(_PNG)
    f2.write_bytes(_PNG)
    msgs: list[dict[str, Any]] = [{"role": "user", "content": f"{f1} 然后 {f2} 完"}]
    _pre()._project_history_images(msgs, supports_vision=True)  # noqa: SLF001

    content = msgs[0]["content"]
    assert _types(content) == ["image_url", "text", "image_url", "text"], (
        "空首段不产空 text 块，交替序与出现序一致"
    )
    assert _texts(content) == [" 然后 ", " 完"]


# ── 引用形态：透传 / 占位 ────────────────────────────────────


def test_projection_http_url_passthrough() -> None:
    """http(s) 引用原样透传（不读盘不转 data URL）。"""
    msgs: list[dict[str, Any]] = [{"role": "user", "content": "看 https://cdn.example.com/a.png?q=1 图"}]
    _pre()._project_history_images(msgs, supports_vision=True)  # noqa: SLF001

    assert _image_urls(msgs[0]["content"]) == ["https://cdn.example.com/a.png?q=1"]


def test_projection_skips_non_string_content_and_md_inner_url(tmp_path: Path) -> None:
    """list content 消息跳过；markdown token 内嵌 http URL 被整 token span
    消费——内嵌 URL 不重复建块（span 去重分支）。"""
    f = tmp_path / "o.png"
    f.write_bytes(_PNG)
    msgs: list[dict[str, Any]] = [
        {"role": "user", "content": [{"type": "text", "text": f"块消息 {f}"}]},
        {
            "role": "user",
            "content": f"![https://cdn.example.com/i.png](/uploads/outer.png) 与 {f}",
        },
    ]
    _pre()._project_history_images(msgs, supports_vision=True)  # noqa: SLF001

    assert isinstance(msgs[0]["content"], list), "list content 消息不投影（保持原样）"
    content = msgs[1]["content"]
    assert not any("cdn.example.com" in u for u in _image_urls(content)), (
        "markdown 内嵌 URL 不得重复建 image 块"
    )
    assert not any("cdn.example.com" in t for t in _texts(content)), (
        "内嵌 URL 随整 token 被替换，不以文字残留"
    )
    assert _types(content).count("image_url") == 1, "仅真文件引用产一块（内嵌 URL 不重复）"
    assert all(u.startswith("data:") for u in _image_urls(content))
    assert any("outer.png" in t and "解析失败" in t for t in _texts(content)), (
        "md 引用解析失败走占位块（无 uploads 目录常态）"
    )


def test_projection_md_token_consumes_bare_path_span() -> None:
    """markdown 图 token 内的 /uploads 路径被整 token 消费——LOCAL 分支 span
    交叠去重，不因裸路径重复建块。"""
    msgs: list[dict[str, Any]] = [{"role": "user", "content": "![图](/uploads/miss.png) 前后文字"}]
    _pre()._project_history_images(msgs, supports_vision=True)  # noqa: SLF001

    content = msgs[0]["content"]
    assert sum("miss.png" in b.get("text", "") for b in content) == 1, (
        "同引用只产一个占位块（LOCAL 交叠 span 不重复消费）"
    )
    assert not any(b["type"] == "image_url" for b in content), (
        "无 uploads 目录：md 引用走占位，不产解析成功的 image 块"
    )


def test_projection_missing_file_emits_placeholder_block() -> None:
    """本地引用解析失败 → 占位 text 块（禁静默丢内容，2026-09-08 裁定）。"""
    missing = "Z:\\definitely\\missing_xyz.png"
    msgs: list[dict[str, Any]] = [{"role": "user", "content": f"看 {missing}"}]
    _pre()._project_history_images(msgs, supports_vision=True)  # noqa: SLF001

    content = msgs[0]["content"]
    assert not any(t == "image_url" for t in _types(content)), "失败引用不得进 image_url"
    assert any(
        b["type"] == "text" and "解析失败" in b["text"] and missing in b["text"]
        for b in content
    )


# ── 闸门与预算 ───────────────────────────────────────────────


def test_projection_off_when_vision_unsupported(tmp_path: Path) -> None:
    """视觉闸门：模型不支持 → 不投影，标记保持文字。"""
    f = tmp_path / "a.png"
    f.write_bytes(_PNG)
    msgs: list[dict[str, Any]] = [{"role": "user", "content": f"看 {f}"}]
    _pre()._project_history_images(msgs, supports_vision=False)  # noqa: SLF001

    assert msgs[0]["content"] == f"看 {f}"


def test_projection_prefix_stable_across_turns(tmp_path: Path) -> None:
    """前缀缓存铁律（never-demote）：下一轮追加新消息后，旧消息的投影渲染
    必须逐字节同形——不存在"渲染过图块又翻回文字"的窗口滑动（历史前部
    翻转 = provider 前缀缓存从该位置起全灭，长任务致命）。"""
    f1 = tmp_path / "a.png"
    f2 = tmp_path / "b.png"
    f1.write_bytes(_PNG)
    f2.write_bytes(_PNG)
    history = [
        {"role": "user", "content": f"第一张 {f1}"},
        {"role": "assistant", "content": "收到"},
        {"role": "user", "content": f"第二张 {f2} 对比一下"},
    ]

    msgs_k = _pre()._build_messages(copy.deepcopy({"messages": history}), True)  # noqa: SLF001

    # 下一轮：追加新消息（含新图与纯文本），旧历史不动
    history_next = [
        *history,
        {"role": "user", "content": f"第三张 {tmp_path / 'c.png'}"},
        {"role": "user", "content": "纯文本消息"},
    ]
    msgs_k1 = _pre()._build_messages(  # noqa: SLF001
        copy.deepcopy({"messages": history_next}), True
    )

    assert len(msgs_k1) == len(msgs_k) + 2
    for a, b in zip(msgs_k, msgs_k1):
        assert json.dumps(a, sort_keys=True, ensure_ascii=False) == json.dumps(
            b, sort_keys=True, ensure_ascii=False
        ), "旧消息跨轮渲染必须逐字节一致（前缀缓存命中前提）"
    # 旧消息确实已按图块渲染（断言的不是"都没投影"的假绿）
    assert isinstance(msgs_k[0]["content"], list)
    assert isinstance(msgs_k[2]["content"], list)


def test_projection_repeated_render_is_byte_identical(tmp_path: Path) -> None:
    """同会话重复装配：纯函数判定 + 文件身份缓存 ⇒ 渲染逐字节可复现。"""
    f = tmp_path / "stable.png"
    f.write_bytes(_PNG)
    state = {"messages": [{"role": "user", "content": f"看 {f} 这张图"}]}
    pre = _pre()

    r1 = pre._build_messages(copy.deepcopy(state), True)  # noqa: SLF001
    r2 = pre._build_messages(copy.deepcopy(state), True)  # noqa: SLF001

    assert json.dumps(r1, sort_keys=True, ensure_ascii=False) == json.dumps(
        r2, sort_keys=True, ensure_ascii=False
    )


# ── memo：不重复扫描/解析 ────────────────────────────────────


def test_projection_memo_hits_on_second_build(tmp_path: Path) -> None:
    """二次装配零重扫零重读：span memo 与 data URL memo 均命中缓存。"""
    f = tmp_path / "memo.png"
    f.write_bytes(_PNG)
    state = {"messages": [{"role": "user", "content": f"看 {f}"}]}
    pre = _pre()

    spans_before = _mod._extract_image_spans.cache_info().hits
    urls_before = _mod._read_image_data_url.cache_info().hits
    pre._build_messages(state, True)  # noqa: SLF001
    pre._build_messages(state, True)  # noqa: SLF001

    spans_after = _mod._extract_image_spans.cache_info().hits
    urls_after = _mod._read_image_data_url.cache_info().hits
    assert spans_after >= spans_before + 1, "同消息二次装配 span 走缓存"
    assert urls_after >= urls_before + 1, "同文件二次装配 data URL 走缓存"


# ── 纯净面：state 与既有合并链路 ─────────────────────────────


def test_projection_does_not_mutate_state_messages(tmp_path: Path) -> None:
    """copy-on-write：投影只改请求装配列表，state.messages 恒为原文。"""
    f = tmp_path / "state.png"
    f.write_bytes(_PNG)
    original = f"看 {f}"
    state = {"messages": [{"role": "user", "content": original}]}
    snapshot = copy.deepcopy(state)

    msgs = _pre()._build_messages(state, True)  # noqa: SLF001

    assert state == snapshot, "state.messages 不被改写"
    assert isinstance(msgs[-1]["content"], list), "请求面已投影"


def test_projection_coexists_with_text_attachment_merge(tmp_path: Path) -> None:
    """就地投影先于末条 text 块合并：末条消息图原位投影，text 块仍追加在尾。"""
    f = tmp_path / "mix.png"
    f.write_bytes(_PNG)
    state = {
        "messages": [{"role": "user", "content": f"看 {f}"}],
        "multimodal_content": [{"type": "text", "text": "[附件内容]"}],
    }
    msgs = _pre()._build_messages(state, True)  # noqa: SLF001

    content = msgs[-1]["content"]
    assert _types(content)[:3] == ["text", "image_url", "text"]
    assert content[-1] == {"type": "text", "text": "[附件内容]"}, "text 附件块在消息尾"
