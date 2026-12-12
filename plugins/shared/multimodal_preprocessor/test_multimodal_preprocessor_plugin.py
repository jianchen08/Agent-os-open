# @feature: FP-0.2.〇 管道引擎 | @vision: V6 可即用 | @ci: python-coverage
"""multimodal_preprocessor plugin.py 单元测试（模块目录内自持，行覆盖 ≥90%）。

覆盖决策链（ADR 2026-08-21 + 2026-12-04 就地投影修订）：文本类附件经检出
登记转 text 块写入管道状态（图片标记不在本插件处理——归 llm_core 装配面
就地投影）；本地引用保持原样（不转 base64，state/trace 恒小），
llm_core 发送前解析。

用例分组：
- 构造/属性：priority 默认与覆盖、max_file_size、name；
- execute：附件+文本合并、仅附件、无多模态空结果、无 url 附件跳过；
- 附件图片：/uploads/ 相对路径转 base64 data URL、http URL 原样透传；
- 附件音频：ASR 可用转写为 text 块、ASR 未配置/转写异常/导入失败/文件缺失/
  来源不支持/非法 data URL 降级为用户可见提示块（U22 禁静默丢内容）、
  data URL 字节透传、读文件 OSError；
- 附件文本/文档/图片：纯文本 UTF-8 提取、json 按纯文本、octet-stream 走文档转换、
  文档转换未支持（真实代码路径）；任一环节解析失败（文件缺失/读错误/
  转换未支持）产出 `[附件 … 解析失败：原因]` 占位块——
  禁静默跳过（2026-09-08 用户裁定：后端要报错，LLM 与 trace 可见）；
  坏附件条目逐个隔离不拖垮其他附件；
- 附件视频：跳过；
- 文本附件注入：markdown 文本链接整 token 检出、图片 token 排除、
  检出即登记防重发、超限降级、登记集有界；
- 工具方法：_extract_remaining_text 排序/全消费、_is_plain_text_mime 枚举、
  _local_file_to_data_url 成功/非 uploads/缺失/读错误、_resolve_upload_path。

外部依赖 mock 边界：ASR 服务（multimodal 跨进程 capability）以 sys.modules 桩注入；
文件系统经真实 tmp 文件（读错误分支 mock Path.read_bytes / builtins.open）。
"""

from __future__ import annotations

import base64
import builtins
import importlib.util
import json
import sys
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

pytestmark = pytest.mark.unit

# plugins/shared（_libs 命名空间包根）：活性锁装配单源 LoopTicker 所在。
_SHARED_ROOT = str(Path(__file__).resolve().parents[1])
if _SHARED_ROOT not in sys.path:
    sys.path.insert(0, _SHARED_ROOT)

from _libs.testing.loop_liveness import LoopTicker as _Ticker  # noqa: E402


def _load_plugin_under_test() -> ModuleType:
    """唯一名动态加载 plugin.py（裸名 `import plugin` 会被兄弟插件目录串扰）。"""
    path = Path(__file__).resolve().parent / "plugin.py"
    name = "_mm_preprocessor_plugin_ut"
    sys.modules.pop(name, None)
    sys.modules.pop("plugin", None)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_mod = _load_plugin_under_test()

MultimodalPreprocessor = _mod.MultimodalPreprocessor


def _make_ctx(
    text: str = "",
    attachments: list | None = None,
    messages: list | None = None,
) -> SimpleNamespace:
    """构造最小 PluginContext 形状（execute 只读 state）。

    text 便捷参数按 0.2 输入面包装成单条 user 消息（引擎 route_user_input
    把用户输入 append 进 state["messages"]，无独立 user_input 键）。
    """
    if messages is None:
        messages = [{"role": "user", "content": text}] if text else []
    state: dict = {"messages": messages}
    if attachments is not None:
        state["attachments"] = attachments
    return SimpleNamespace(state=state)


# ── 构造与属性 ────────────────────────────────────────────────


def test_name():
    assert MultimodalPreprocessor().name == "multimodal_preprocessor"


@pytest.mark.parametrize(
    ("config", "expected"),
    [({}, 40), ({"priority": 10}, 10), ({"priority": 0}, 0)],
)
def test_priority_default_and_config_override(config: dict, expected: int):
    pre = MultimodalPreprocessor(config)
    assert pre.priority == expected


# ── execute 状态输出 ─────────────────────────────────────────


async def test_execute_no_multimodal_rebuilds_empty():
    """无多模态也要全量重建：显式写空列表清残留块（幂等契约）。"""
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("纯文本消息"))
    assert result.state_updates == {
        "multimodal_content": [],
        "has_multimodal": False,
        "multimodal_seen": [],
    }


async def test_execute_message_image_ref_no_longer_emits_block():
    """消息里的图片标记不再产块（2026-12-04 ADR 就地投影：图片归 llm_core
    装配面），附件块照常产出。"""
    pre = MultimodalPreprocessor()
    result = await pre.execute(
        _make_ctx("图 https://example.com/b.jpg", [{"url": "https://x.com/a.png", "mime_type": "image/png"}])
    )
    assert result.state_updates["has_multimodal"] is True
    blocks = result.state_updates["multimodal_content"]
    urls = [b["image_url"]["url"] for b in blocks if b.get("type") == "image_url"]
    assert urls == ["https://x.com/a.png"], "附件块保留，消息图片标记不产块"


async def test_execute_attachments_only():
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": "https://x.com/a.png", "mime_type": "image/png"}]))
    assert result.state_updates["has_multimodal"] is True
    assert len(result.state_updates["multimodal_content"]) == 1


async def test_execute_attachment_without_url_skipped():
    pre = MultimodalPreprocessor()
    result = await pre.execute(
        _make_ctx("", [{"type": "image/png"}, {"url": "https://x.com/a.png", "mime_type": "image/png"}])
    )
    assert len(result.state_updates["multimodal_content"]) == 1


# ── 附件图片 ──────────────────────────────────────────────────


async def test_attachment_image_relative_path_converted_to_data_url(tmp_path, monkeypatch):
    payload = b"\x89PNG\r\n\x1a\n"
    (tmp_path / "cat.png").write_bytes(payload)
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": "/uploads/cat.png", "mime_type": "image/png"}]))
    blocks = result.state_updates["multimodal_content"]
    assert len(blocks) == 1
    url = blocks[0]["image_url"]["url"]
    assert url.startswith("data:image/png;base64,")
    # 性质断言：data URL 载荷可逆回原字节
    assert base64.b64decode(url.split(",", 1)[1]) == payload


async def test_attachment_image_http_url_passthrough():
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": "https://x.com/a.png", "mime_type": "image/png"}]))
    assert result.state_updates["multimodal_content"] == [
        {"type": "image_url", "image_url": {"url": "https://x.com/a.png"}}
    ]


# ── 附件音频（ASR 为跨进程 capability，sys.modules 桩注入）──────


class _FakeASR:
    def __init__(self, available: bool = True, text: str = "", error: Exception | None = None) -> None:
        self._available = available
        self._text = text
        self._error = error

    def is_available(self) -> bool:
        return self._available

    async def transcribe(self, audio_bytes: bytes, mime_type: str) -> str:
        if self._error is not None:
            raise self._error
        return self._text


class _RecordingASR(_FakeASR):
    def __init__(self) -> None:
        super().__init__(text="转写文本")
        self.received: bytes | None = None

    async def transcribe(self, audio_bytes: bytes, mime_type: str) -> str:
        self.received = audio_bytes
        return await super().transcribe(audio_bytes, mime_type)


def _make_asr_module(service: Any) -> ModuleType:
    mod = ModuleType("multimodal")
    mod.get_asr_service = lambda: service
    return mod


async def test_attachment_audio_transcribed_to_text_block(tmp_path, monkeypatch):
    (tmp_path / "voice.wav").write_bytes(b"RIFF")
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    monkeypatch.setitem(sys.modules, "multimodal", _make_asr_module(_FakeASR(text="转写文本")))
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": "/uploads/voice.wav", "mime_type": "audio/wav"}]))
    assert result.state_updates["multimodal_content"] == [{"type": "text", "text": "转写文本"}]


async def test_attachment_audio_asr_unavailable_degrades_with_notice(tmp_path, monkeypatch):
    """ASR 未配置：降级提示必须作为用户可见 text 块进入消息（禁静默丢内容）。"""
    (tmp_path / "voice.wav").write_bytes(b"RIFF")
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    monkeypatch.setitem(sys.modules, "multimodal", _make_asr_module(_FakeASR(available=False)))
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": "/uploads/voice.wav", "mime_type": "audio/wav"}]))
    blocks = result.state_updates["multimodal_content"]
    assert len(blocks) == 1
    assert blocks[0]["type"] == "text"
    assert "voice.wav" in blocks[0]["text"]
    assert "未能转为文字" in blocks[0]["text"]
    assert "ASR 服务未配置" in blocks[0]["text"]


async def test_attachment_audio_transcribe_error_degrades_with_notice(tmp_path, monkeypatch):
    """转写异常：降级提示可见且区分于其他失败原因。"""
    (tmp_path / "voice.wav").write_bytes(b"RIFF")
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    monkeypatch.setitem(sys.modules, "multimodal", _make_asr_module(_FakeASR(error=RuntimeError("boom"))))
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": "/uploads/voice.wav", "mime_type": "audio/wav"}]))
    blocks = result.state_updates["multimodal_content"]
    assert len(blocks) == 1
    assert blocks[0]["type"] == "text"
    assert "未能转为文字" in blocks[0]["text"]
    assert "转写失败" in blocks[0]["text"]


async def test_attachment_audio_asr_import_error_degrades_with_notice(tmp_path, monkeypatch):
    """ASR 模块导入失败：同样降级为可见提示，不静默。"""
    (tmp_path / "voice.wav").write_bytes(b"RIFF")
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": "/uploads/voice.wav", "mime_type": "audio/wav"}]))
    blocks = result.state_updates["multimodal_content"]
    assert len(blocks) == 1
    assert blocks[0]["type"] == "text"
    assert "未能转为文字" in blocks[0]["text"]


async def test_attachment_audio_data_url_read(monkeypatch):
    payload = b"RIFFxxxxWAVE"
    url = "data:audio/wav;base64," + base64.b64encode(payload).decode("ascii")
    recorder = _RecordingASR()
    monkeypatch.setitem(sys.modules, "multimodal", _make_asr_module(recorder))
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": url, "mime_type": "audio/wav"}]))
    assert result.state_updates["multimodal_content"] == [{"type": "text", "text": "转写文本"}]
    # 性质断言：ASR 收到的是解码后的原始字节
    assert recorder.received == payload


async def test_attachment_audio_missing_file_degrades_with_notice(tmp_path, monkeypatch):
    """音频文件缺失：降级提示可见。"""
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": "/uploads/nope.wav", "mime_type": "audio/wav"}]))
    blocks = result.state_updates["multimodal_content"]
    assert len(blocks) == 1
    assert blocks[0]["type"] == "text"
    assert "nope.wav" in blocks[0]["text"]
    assert "未能转为文字" in blocks[0]["text"]


async def test_attachment_audio_unsupported_source_degrades_with_notice():
    """远程音频来源不支持：降级提示可见。"""
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": "https://x.com/a.wav", "mime_type": "audio/wav"}]))
    blocks = result.state_updates["multimodal_content"]
    assert len(blocks) == 1
    assert blocks[0]["type"] == "text"
    assert "a.wav" in blocks[0]["text"]
    assert "未能转为文字" in blocks[0]["text"]


async def test_attachment_audio_invalid_data_url_degrades_with_notice():
    # 载荷长度非 4 的倍数 → base64 解码抛 binascii.Error → 降级提示可见
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": "data:audio/wav;base64,abc", "mime_type": "audio/wav"}]))
    blocks = result.state_updates["multimodal_content"]
    assert len(blocks) == 1
    assert blocks[0]["type"] == "text"
    assert "未能转为文字" in blocks[0]["text"]


async def test_attachment_audio_data_url_without_base64_degrades_with_notice():
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": "data:audio/wav,raw", "mime_type": "audio/wav"}]))
    blocks = result.state_updates["multimodal_content"]
    assert len(blocks) == 1
    assert blocks[0]["type"] == "text"
    assert "未能转为文字" in blocks[0]["text"]


async def test_audio_to_text_degrade_returns_notice_not_empty(tmp_path, monkeypatch):
    """U22 契约：音频无法转写时返回非空降级提示，绝不返回静默空串。"""
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    pre = MultimodalPreprocessor()
    text = await pre._audio_to_text("/uploads/nope.wav", "audio/wav")
    assert text != ""
    assert "未能转为文字" in text


def test_read_audio_bytes_oserror_returns_empty(tmp_path, monkeypatch):
    (tmp_path / "voice.wav").write_bytes(b"RIFF")
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))

    def _raise(self: Path) -> bytes:
        raise OSError("io error")

    monkeypatch.setattr(Path, "read_bytes", _raise)
    pre = MultimodalPreprocessor()
    assert pre._read_audio_bytes("/uploads/voice.wav", "audio/wav") == b""


# ── 附件文本/文档 ────────────────────────────────────────────


async def test_attachment_plain_text_extracted(tmp_path, monkeypatch):
    (tmp_path / "note.txt").write_bytes("hello 世界".encode())
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": "/uploads/note.txt", "mime_type": "text/plain"}]))
    assert result.state_updates["multimodal_content"] == [{"type": "text", "text": "hello 世界"}]


async def test_attachment_json_treated_as_plain_text(tmp_path, monkeypatch):
    (tmp_path / "data.json").write_bytes(b'{"k": 1}')
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": "/uploads/data.json", "mime_type": "application/json"}]))
    assert result.state_updates["multimodal_content"] == [{"type": "text", "text": '{"k": 1}'}]


def _failure_notices(blocks: list[dict]) -> list[str]:
    """提取附件解析失败占位块文本（禁静默跳过契约的可观察面）。"""
    return [b["text"] for b in blocks if b.get("type") == "text" and "解析失败" in b.get("text", "")]


async def test_attachment_plain_text_missing_file_emits_failure_notice(tmp_path, monkeypatch):
    """文本附件文件不存在 → `[附件 … 解析失败：文件不存在]` 占位块（禁静默跳过）。"""
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": "/uploads/nope.txt", "mime_type": "text/plain"}]))
    blocks = result.state_updates["multimodal_content"]
    assert blocks == [{"type": "text", "text": "[附件 /uploads/nope.txt 解析失败：文件不存在]"}]


async def test_attachment_plain_text_read_error_emits_failure_notice(tmp_path, monkeypatch):
    """文本附件读取 OSError → 显式占位块（禁静默跳过）。"""
    (tmp_path / "note.txt").write_bytes(b"hello")
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))

    def _raise(*args: Any, **kwargs: Any) -> None:
        raise OSError("disk error")

    monkeypatch.setattr("builtins.open", _raise)
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": "/uploads/note.txt", "mime_type": "text/plain"}]))
    blocks = result.state_updates["multimodal_content"]
    assert blocks == [{"type": "text", "text": "[附件 /uploads/note.txt 解析失败：文件读取失败]"}]


async def test_attachment_octet_stream_routed_to_document_converter(tmp_path, monkeypatch):
    (tmp_path / "data.bin").write_bytes(b"\x00\x01")
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": "/uploads/data.bin", "mime_type": "application/octet-stream"}]))
    # 非纯文本 MIME → 走文档转换分支；转换未支持 → 显式占位（禁静默跳过）
    blocks = result.state_updates["multimodal_content"]
    notices = _failure_notices(blocks)
    assert len(notices) == 1
    assert "/uploads/data.bin" in notices[0]


@pytest.mark.parametrize("mime_type", ["application/pdf", "application/octet-stream"])
async def test_attachment_document_conversion_unsupported_emits_notice(tmp_path, monkeypatch, mime_type):
    """文档转换分支走真实代码路径 → 显式"文档转换未支持"占位块（禁静默跳过）。"""
    (tmp_path / "doc.pdf").write_bytes(b"%PDF-1.4")
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": "/uploads/doc.pdf", "mime_type": mime_type}]))
    notices = _failure_notices(result.state_updates["multimodal_content"])
    assert len(notices) == 1
    assert "/uploads/doc.pdf" in notices[0]
    assert "文档转换未支持" in notices[0]


# ── 附件图片（本地引用读取失败 → 显式占位，禁空 url 图块） ────


async def test_attachment_image_missing_file_emits_failure_notice(tmp_path, monkeypatch):
    """图片附件文件不存在 → 占位块替代空 url 的 image_url 块（禁静默丢图）。"""
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": "/uploads/nope.png", "mime_type": "image/png"}]))
    assert result.state_updates["multimodal_content"] == [
        {"type": "text", "text": "[附件 /uploads/nope.png 解析失败：文件读取失败或来源不支持]"}
    ]


async def test_attachment_image_read_error_emits_failure_notice(tmp_path, monkeypatch):
    """图片附件读取 OSError → 占位块（禁静默丢图）。"""
    (tmp_path / "cat.png").write_bytes(b"png")
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))

    def _raise(self: Path) -> bytes:
        raise OSError("io error")

    monkeypatch.setattr(Path, "read_bytes", _raise)
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": "/uploads/cat.png", "mime_type": "image/png"}]))
    blocks = result.state_updates["multimodal_content"]
    assert len(_failure_notices(blocks)) == 1
    assert "/uploads/cat.png" in _failure_notices(blocks)[0]


async def test_attachment_image_success_keeps_image_block(tmp_path, monkeypatch):
    """成功路径不变：图片附件读取成功 → 正常 image_url data URL 块。"""
    (tmp_path / "cat.png").write_bytes(b"png-bytes")
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": "/uploads/cat.png", "mime_type": "image/png"}]))
    blocks = result.state_updates["multimodal_content"]
    assert len(blocks) == 1
    assert blocks[0]["type"] == "image_url"
    assert blocks[0]["image_url"]["url"].startswith("data:image/png;base64,")


async def test_attachment_malformed_entry_isolated_with_notice():
    """坏附件条目（非 dict）逐个隔离 → 该附件显式占位，好附件照常处理
    （每附件独立 try，单附件失败不拖垮其他附件/文本）。"""
    pre = MultimodalPreprocessor()
    result = await pre.execute(
        _make_ctx("", ["not-a-dict", {"url": "https://x.com/a.png", "mime_type": "image/png"}])
    )
    blocks = result.state_updates["multimodal_content"]
    image_blocks = [b for b in blocks if b.get("type") == "image_url"]
    assert image_blocks == [{"type": "image_url", "image_url": {"url": "https://x.com/a.png"}}]
    notices = _failure_notices(blocks)
    assert len(notices) == 1
    assert "not-a-dict" in notices[0]


# ── 附件视频 ──────────────────────────────────────────────────


async def test_attachment_video_skipped():
    pre = MultimodalPreprocessor()
    result = await pre.execute(_make_ctx("", [{"url": "/uploads/v.mp4", "mime_type": "video/mp4"}]))
    # 视频附件跳过、无消息检出：全量重建为空（不再有旧"空结果不写键"分支）
    assert result.state_updates["multimodal_content"] == []
    assert result.state_updates["has_multimodal"] is False


def test_message_key_client_message_id_preferred_over_content_hash():
    """幂等键优先：同 id 不同内容同键；无 id 退化内容指纹。"""
    key_a = MultimodalPreprocessor._message_key(
        {"metadata": {"client_message_id": "mc-1"}, "content": "aaa"}
    )
    key_b = MultimodalPreprocessor._message_key(
        {"metadata": {"client_message_id": "mc-1"}, "content": "改写过的内容"}
    )
    assert key_a == key_b == "id:mc-1"

    no_id = MultimodalPreprocessor._message_key({"role": "user", "content": "触发器注入"})
    assert no_id.startswith("sha1:")
    assert (
        MultimodalPreprocessor._message_key({"role": "user", "content": "触发器注入"})
        == no_id
    )
    other = MultimodalPreprocessor._message_key({"role": "user", "content": "另一条"})
    assert other != no_id


def test_load_seen_accepts_state_shapes_and_skips_malformed():
    raw = [["id:a", "/uploads/a.png"], ("id:b", "/uploads/b.png"), "junk", ["only-one"], 42]
    seen = MultimodalPreprocessor._load_seen(raw)
    assert ("id:a", "/uploads/a.png") in seen
    assert ("id:b", "/uploads/b.png") in seen
    assert len(seen) == 2
    assert MultimodalPreprocessor._load_seen(None) == {}


# ── 工具方法 ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("mime", "expected"),
    [
        ("text/plain", True),
        ("text/markdown", True),
        ("application/json", True),
        ("application/xml", True),
        ("application/javascript", True),
        ("application/x-yaml", True),
        ("application/x-sh", True),
        ("application/pdf", False),
        ("image/png", False),
        ("application/octet-stream", False),
    ],
)
def test_is_plain_text_mime(mime: str, expected: bool):
    assert MultimodalPreprocessor._is_plain_text_mime(mime) is expected


def test_local_file_to_data_url_success(tmp_path, monkeypatch):
    payload = b"\x89PNG"
    (tmp_path / "cat.png").write_bytes(payload)
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    pre = MultimodalPreprocessor()
    url = pre._local_file_to_data_url("/uploads/cat.png", "image/png")
    assert url.startswith("data:image/png;base64,")
    assert base64.b64decode(url.split(",", 1)[1]) == payload


def test_local_file_to_data_url_non_uploads_returns_empty():
    pre = MultimodalPreprocessor()
    assert pre._local_file_to_data_url("C:/tmp/x.png", "image/png") == ""


def test_local_file_to_data_url_missing_file_returns_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    pre = MultimodalPreprocessor()
    assert pre._local_file_to_data_url("/uploads/nope.png", "image/png") == ""


def test_local_file_to_data_url_read_error_returns_empty(tmp_path, monkeypatch):
    (tmp_path / "cat.png").write_bytes(b"png")
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))

    def _raise(self: Path) -> bytes:
        raise OSError("io error")

    monkeypatch.setattr(Path, "read_bytes", _raise)
    pre = MultimodalPreprocessor()
    assert pre._local_file_to_data_url("/uploads/cat.png", "image/png") == ""


def test_resolve_upload_path_non_uploads_returns_empty():
    pre = MultimodalPreprocessor()
    assert pre._resolve_upload_path("C:/tmp/x.png") == ""


# ── 文本附件注入（BUG-52：聊天文本附件内容对 LLM 不可见）──────


async def test_text_attachment_content_injected_as_delimited_block(tmp_path, monkeypatch):
    """小文本附件：消息内 /uploads/ markdown 链接 → 内容以明确分隔文本块注入。"""
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    (tmp_path / "meeting_notes.txt").write_text(
        "会议定在周四14点，参会3人，团建地点千岛湖。", encoding="utf-8"
    )
    pre = MultimodalPreprocessor()

    result = await pre.execute(
        _make_ctx(text="会议定在什么时间？\n[meeting_notes.txt](/uploads/meeting_notes.txt)")
    )

    updates = result.state_updates
    assert updates["has_multimodal"] is True
    blocks = updates["multimodal_content"]
    assert len(blocks) == 1 and blocks[0]["type"] == "text"
    body = blocks[0]["text"]
    assert "meeting_notes.txt" in body and "/uploads/meeting_notes.txt" in body
    assert "周四14点" in body and "千岛湖" in body
    assert "内容结束]" in body, "附件内容边界分隔明确（LLM 可辨识起止）"


async def test_text_attachment_oversize_not_injected_degrades_to_notice(
    tmp_path, monkeypatch
):
    """超大文本附件：内容不注入，产出引导走知识库的显式降级提示（禁静默丢弃）。"""
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    payload = "事实甲乙丙丁\n" * (128 * 1024)  # 远超 256KB 上限
    (tmp_path / "big.log").write_text(payload, encoding="utf-8")
    pre = MultimodalPreprocessor()

    result = await pre.execute(_make_ctx(text="[big.log](/uploads/big.log)"))

    blocks = result.state_updates["multimodal_content"]
    assert len(blocks) == 1 and blocks[0]["type"] == "text"
    body = blocks[0]["text"]
    assert "事实甲乙丙丁" not in body, "超限内容不得注入"
    assert "知识库" in body, "降级提示须引导替代路径"


async def test_text_attachment_exactly_at_cap_boundary_injected(tmp_path, monkeypatch):
    """边界性质：恰好等于上限（256KB）仍在注入分支，与超限分支区分。"""
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    body_text = "a" * (256 * 1024)
    (tmp_path / "edge.txt").write_text(body_text, encoding="utf-8")
    pre = MultimodalPreprocessor()

    result = await pre.execute(_make_ctx(text="[edge.txt](/uploads/edge.txt)"))

    blocks = result.state_updates["multimodal_content"]
    assert len(blocks) == 1 and body_text in blocks[0]["text"]


async def test_text_attachment_seen_roundtrip_not_reinjected(tmp_path, monkeypatch):
    """检出即登记：seen 经 state 回灌后同附件不再重发（防工具循环重复注入）。"""
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    (tmp_path / "a.md").write_text("# 标题", encoding="utf-8")
    pre = MultimodalPreprocessor()
    messages = [{"role": "user", "content": "[a.md](/uploads/a.md)"}]

    async def run(state_extra: dict) -> dict:
        state: dict = {"messages": messages}
        state.update(state_extra)
        result = await pre.execute(SimpleNamespace(state=state))
        return result.state_updates

    first = await run({})
    assert [b["type"] for b in first["multimodal_content"]] == ["text"]
    second = await run({"multimodal_seen": first["multimodal_seen"]})
    assert second["multimodal_content"] == []
    assert second["multimodal_seen"] == first["multimodal_seen"]


async def test_text_attachment_missing_file_failure_notice(tmp_path, monkeypatch):
    """引用文件不存在：显式失败占位块（禁静默丢内容，同图片链路口径）。"""
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    pre = MultimodalPreprocessor()

    result = await pre.execute(_make_ctx(text="[gone.txt](/uploads/gone.txt)"))

    assert result.state_updates["multimodal_content"] == [
        {"type": "text", "text": "[附件 /uploads/gone.txt 解析失败：文件不存在]"}
    ]


async def test_text_attachment_read_error_failure_notice(tmp_path, monkeypatch):
    """读取 IO 错误：显式失败占位块，不拖垮管道。"""
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    (tmp_path / "r.txt").write_text("x", encoding="utf-8")

    def _raise(self: Path, *args: Any, **kwargs: Any) -> str:
        raise OSError("io error")

    monkeypatch.setattr(Path, "read_text", _raise)
    pre = MultimodalPreprocessor()

    result = await pre.execute(_make_ctx(text="[r.txt](/uploads/r.txt)"))

    assert result.state_updates["multimodal_content"] == [
        {"type": "text", "text": "[附件 /uploads/r.txt 解析失败：文件读取失败]"}
    ]


async def test_text_attachment_empty_file_explicit_notice(tmp_path, monkeypatch):
    """空内容文件：显式「内容为空」占位（LLM 可向用户说明，不静默跳过）。"""
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    (tmp_path / "empty.md").write_text("", encoding="utf-8")
    pre = MultimodalPreprocessor()

    result = await pre.execute(_make_ctx(text="[empty.md](/uploads/empty.md)"))

    blocks = result.state_updates["multimodal_content"]
    assert blocks == [{"type": "text", "text": "[附件 empty.md（/uploads/empty.md）内容为空]"}]


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        ("script.py", "print('hi')"),
        ("data.json", '{"k": 1}'),
        ("conf.yaml", "a: 1"),
        ("table.csv", "x,y\n1,2"),
        ("page.html", "<p>hi</p>"),
        ("notes.MD", "# 标题"),
    ],
)
async def test_text_code_extensions_injected(
    tmp_path, monkeypatch, filename: str, content: str
):
    """代码/结构化文本扩展名同走注入分支（与前端文本类白名单对齐，扩展名大小写不敏感）。"""
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    (tmp_path / filename).write_text(content, encoding="utf-8")
    pre = MultimodalPreprocessor()
    url = f"/uploads/{filename}"

    result = await pre.execute(_make_ctx(text=f"[{filename}]({url})"))

    blocks = result.state_updates["multimodal_content"]
    assert len(blocks) == 1 and blocks[0]["type"] == "text"
    assert content in blocks[0]["text"]


@pytest.mark.parametrize(
    "filename", ["report.pdf", "archive.zip", "photo.png", "clip.mp4", "doc.docx"]
)
async def test_non_text_extension_link_not_injected(
    tmp_path, monkeypatch, filename: str
):
    """二进制/图片/视频扩展名链接不产文本块（不属文本注入分支，现状保持）。"""
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    (tmp_path / filename).write_bytes(b"\x00\x01binary")
    pre = MultimodalPreprocessor()

    result = await pre.execute(_make_ctx(text=f"[{filename}](/uploads/{filename})"))

    blocks = result.state_updates["multimodal_content"]
    # 图片/PDF 扩展名可能被既有图片链路（本地路径兜底）认领为 image_url 块，
    # 但文本注入分支不得产 text 块
    assert all(b["type"] != "text" for b in blocks)


async def test_external_site_text_link_not_hijacked():
    """外站 .txt 链接不注入——只认 /uploads/ 前缀（平台管理的引用）。"""
    pre = MultimodalPreprocessor()

    result = await pre.execute(_make_ctx(text="[notes](https://example.com/a.txt)"))

    assert result.state_updates["multimodal_content"] == []
    assert result.state_updates["has_multimodal"] is False


async def test_image_markdown_token_not_detected_as_text_attachment():
    """图片 token（![...](...)）不产文本块——图片归 llm_core 就地投影
    （2026-12-04 ADR），本插件单一职责只管文本附件。"""
    pre = MultimodalPreprocessor()

    result = await pre.execute(_make_ctx(text="看 ![a.png](/uploads/a.png)"))

    assert result.state_updates["multimodal_content"] == []
    assert result.state_updates["has_multimodal"] is False


async def test_image_and_text_attachment_both_injected(tmp_path, monkeypatch):
    """同一消息图片 token + 文本附件：只文本附件产块（图片归 llm_core 投影）。"""
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    (tmp_path / "n.txt").write_text("正文事实", encoding="utf-8")
    pre = MultimodalPreprocessor()

    result = await pre.execute(
        _make_ctx(text="![p.png](/uploads/p.png)\n[n.txt](/uploads/n.txt)")
    )

    blocks = result.state_updates["multimodal_content"]
    assert [b["type"] for b in blocks] == ["text"]
    assert "正文事实" in blocks[0]["text"]


def test_text_attachment_seen_cap_drops_oldest():
    """登记集超上限逐最旧（防御性有界，正常会话远不可达）——文本附件链路
    沿用同一登记集与截断语义。"""
    pre = MultimodalPreprocessor()
    seen: dict[tuple[str, str], None] = {(f"k{i}", "/uploads/x.txt"): None for i in range(10)}
    pre._MAX_SEEN_ENTRIES = 5
    _, capped = pre._detect_message_text_attachments(
        [{"role": "user", "content": "[n](/uploads/n.txt)"}], seen
    )
    assert len(capped) == 5
    assert ("k0", "/uploads/x.txt") not in capped
    assert ("k6", "/uploads/x.txt") in capped  # 11 条超 5 → 逐最旧删 6 条
    # 新检出的条目不因截断丢失
    assert [url for _, url in capped if url == "/uploads/n.txt"] == ["/uploads/n.txt"]


def test_extract_text_attachment_refs_matrix():
    """引用提取器：整 token 匹配；图片 token（! 前缀）与外站/二进制链接排除。"""
    refs = MultimodalPreprocessor._extract_text_attachment_refs(
        "正文 [a.txt](/uploads/a.txt) 中 [b](/uploads/x.py) "
        "图 ![c](/uploads/c.png) 外 [d](https://e.com/f.txt) 非 [e](/uploads/e.exe)"
    )

    assert refs == [("a.txt", "/uploads/a.txt"), ("b", "/uploads/x.py")]


def test_detect_text_attachments_non_list_messages_returns_empty():
    """messages 非 list → 空结果，不抛（同图片链路防御口径）。"""
    pre = MultimodalPreprocessor()
    for messages in (None, {"role": "user"}, "junk", 7):
        blocks, seen = pre._detect_message_text_attachments(messages, {})
        assert blocks == [] and seen == {}


def test_detect_text_attachments_non_user_messages_skipped():
    """assistant/tool 消息里的文本链接不注入（防历史回灌重发）。"""
    pre = MultimodalPreprocessor()
    blocks, seen = pre._detect_message_text_attachments(
        [
            {"role": "assistant", "content": "[a.txt](/uploads/a.txt)"},
            {"role": "tool", "content": "[b.txt](/uploads/b.txt)"},
            {"role": "user", "content": "[c.txt](/uploads/c.txt)"},
        ],
        {},
    )
    assert len(blocks) == 1 and "c.txt" in blocks[0]["text"]
    assert len(seen) == 1


@pytest.mark.parametrize("content", [{"text": "x"}, "", None, 123])
def test_detect_text_attachments_non_string_content_skipped(content):
    """user 消息 content 非非空字符串（dict/空串/None/数字）→ 跳过该条。"""
    pre = MultimodalPreprocessor()
    blocks, seen = pre._detect_message_text_attachments(
        [{"role": "user", "content": content}], {}
    )
    assert blocks == [] and seen == {}


# ── 读取面（state.reads 尾部窗口）────────────────────────────


def _manifest_reads() -> list[str]:
    manifest_path = Path(__file__).resolve().parent / "plugin.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    return list(manifest["state"]["reads"])


def test_state_reads_declares_tail_window_not_full_messages():
    """读取面契约：state.reads 声明 messages_tail:50（尾部窗口）而非裸 messages。

    等价性依据（PL-4 交付说明 §2）：messages 为 append-only + 每轮 prepare
    检出即登记清空未登记集 ⇒ 未登记 user 消息必然位于最近追加的尾部连续段；
    全部槽位 op 生产者逐一核对（host_context/duplicate_check 只改写最近消息、
    context_window_guard 只删旧消息、model_prompt_adapter 头部插非 user 消息、
    恢复路径消息已登记）。引擎 messages_tail:N 语义：切片投喂进同名键
    messages、N ≥ 数组长度即全量（invoker/shared.rs resolve_read_entry_with_base）。
    """
    reads = _manifest_reads()
    assert "messages_tail:50" in reads
    assert "messages" not in reads, "裸 messages = 全量投喂，读取面未收窄"


async def test_tail_window_slice_behaves_identical_to_full_history(
    tmp_path, monkeypatch
):
    """窗口等价基准：同一历史分别以全量与尾部 50 条切片投喂，execute 输出
    逐字段一致（state_updates 三键：multimodal_content / has_multimodal /
    multimodal_seen）。

    场景：窗口外旧 user 附件已登记（seen 防重发 → 两种投喂都不再注入），
    窗口内新 user 附件未登记 → 两种投喂都检出同一内容块、登记集同序增长。
    """
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    (tmp_path / "old.txt").write_text("旧附件内容", encoding="utf-8")
    (tmp_path / "new.txt").write_text("新附件内容", encoding="utf-8")
    pre = MultimodalPreprocessor()

    filler = [{"role": "assistant", "content": f"历史填充 {i}"} for i in range(70)]
    old_msg = {"role": "user", "content": "旧消息 [old.txt](/uploads/old.txt)"}
    new_msg = {"role": "user", "content": "新消息 [new.txt](/uploads/new.txt)"}

    # 第一轮 prepare：只有旧消息 → 检出登记（模拟旧消息已被早先轮次处理）
    first = await pre.execute(
        SimpleNamespace(state={"messages": [old_msg, *filler]})
    )
    seen = first.state_updates["multimodal_seen"]
    assert len(seen) == 1

    # 新消息到达后同一 run 的下一轮 prepare：全量投喂（现状读取面形态）
    # vs 尾部 50 条切片（目标读取面形态，引擎 messages_tail 语义）
    history = [old_msg, *filler, new_msg]
    full_second = await pre.execute(
        SimpleNamespace(state={"messages": history, "multimodal_seen": seen})
    )
    tail_second = await pre.execute(
        SimpleNamespace(
            state={"messages": history[-50:], "multimodal_seen": seen}
        )
    )
    assert full_second.state_updates == tail_second.state_updates
    assert [b["type"] for b in tail_second.state_updates["multimodal_content"]] == [
        "text"
    ]
    assert "新附件内容" in tail_second.state_updates["multimodal_content"][0]["text"]
    assert len(tail_second.state_updates["multimodal_seen"]) == len(seen) + 1


async def test_tail_window_multiple_new_messages_all_detected(tmp_path, monkeypatch):
    """窗口内多条新 user 消息（单迭代并发追加形态）→ 尾部切片与全量同检出。"""
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    for name in ("m1.txt", "m2.txt"):
        (tmp_path / name).write_text(f"{name} 内容", encoding="utf-8")
    pre = MultimodalPreprocessor()
    filler = [{"role": "assistant", "content": f"填充 {i}"} for i in range(48)]
    messages = [
        *filler,
        {"role": "user", "content": "一 [m1.txt](/uploads/m1.txt)"},
        {"role": "user", "content": "二 [m2.txt](/uploads/m2.txt)"},
    ]

    full = await pre.execute(SimpleNamespace(state={"messages": messages}))
    tail = await pre.execute(
        SimpleNamespace(state={"messages": messages[-50:]})
    )
    assert full.state_updates == tail.state_updates
    assert len(tail.state_updates["multimodal_content"]) == 2


# ── 模块自举行（plugins/shared 入 sys.path）──────────────────────────


class TestSharedRootBootstrap:
    """模块顶部自举行：plugins/shared 不在路径时按文件路径装载会补插。

    触发场景 = 插件经文件路径装载（spec_from_file_location 不依赖 sys.path），
    随后模块内 ``from uploads_path import`` 要求 shared 在路径上——自举行即兜底。
    """

    def test_shared_root_reinserted_when_load_by_file_path(self) -> None:
        import importlib.util as _ilu
        from pathlib import Path as _Path

        plugin_file = _Path(__file__).resolve().parent / "plugin.py"
        shared_root = str(_Path(__file__).resolve().parents[1])
        original = sys.path[:]
        mod_name = "multimodal_preprocessor_bootstrap_probe"
        sys.modules.pop(mod_name, None)
        try:
            sys.path[:] = [p for p in original if p != shared_root]
            spec = _ilu.spec_from_file_location(mod_name, str(plugin_file))
            assert spec is not None and spec.loader is not None
            mod = _ilu.module_from_spec(spec)
            sys.modules[mod_name] = mod
            spec.loader.exec_module(mod)

            assert shared_root in sys.path, "装载必须把 plugins/shared 推回 sys.path"
            assert hasattr(mod, "MultimodalPreprocessor")
            assert callable(mod.resolve_uploads_url), "兄弟裸名模块经自举行后可用"
        finally:
            sys.path[:] = original
            sys.modules.pop(mod_name, None)


# ── 事件循环活性：文本附件整读不冻合宿心跳 ──────────────────────
#
# 审计 P2-3 同族：``execute`` 是 async handler（合宿 light 组同宿主连坐），
# ``_extract_text_from_attachment`` 的整附件读是同步 ``open().read()``——附件
# 体积量级（前端上传闸 10MB 级）读+解码可达秒级，阻塞超 watchtick 阈值即整组
# ``os._exit(1)``。锁面 = 读取段出事件循环（心跳 tick 间隔不出现 ≥0.1s 空窗）。

# （阈值归本文件：装配单源收敛不弱化断言强度。）
_MAX_TICK_GAP = 0.1
_BLOCK_SECS = 0.3


def _slow_open(delay: float) -> Any:
    """``builtins.open`` 假身：等 delay 秒后转真实 open（观测读取是否出循环）。"""
    real_open = builtins.open

    def _opener(*args: Any, **kwargs: Any) -> Any:
        time.sleep(delay)
        return real_open(*args, **kwargs)

    return _opener


async def test_ticker_detects_blocking_call() -> None:
    """仪器的区分度自证：协程内同步 sleep 必被 max_gap 捕获。"""
    async with _Ticker() as ticker:
        time.sleep(_BLOCK_SECS)
    assert ticker.max_gap >= 0.2


async def test_plain_text_attachment_read_keeps_event_loop_ticking(tmp_path, monkeypatch):
    """文本附件整读（0.3s 量级）期间心跳持续打点；提取结果与体积语义不变。"""
    payload = "正文" * 1024
    (tmp_path / "note.txt").write_text(payload, encoding="utf-8")
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))
    monkeypatch.setattr(builtins, "open", _slow_open(_BLOCK_SECS))
    pre = MultimodalPreprocessor()

    async with _Ticker() as ticker:
        result = await pre.execute(
            _make_ctx("", [{"url": "/uploads/note.txt", "mime_type": "text/plain"}])
        )

    assert ticker.max_gap < _MAX_TICK_GAP, (
        f"附件整读冻结事件循环（期间心跳最大空窗 {ticker.max_gap:.3f}s）"
    )
    assert result.state_updates["multimodal_content"] == [{"type": "text", "text": payload}]


async def test_plain_text_attachment_read_error_stays_offloop_and_reports_notice(tmp_path, monkeypatch):
    """读取 OSError 跨线程语义不变：仍产出显式占位块，且阻塞段出事件循环。"""
    (tmp_path / "note.txt").write_bytes(b"hello")
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path))

    def _boom(*args: Any, **kwargs: Any) -> Any:
        time.sleep(_BLOCK_SECS)
        raise OSError("disk error")

    monkeypatch.setattr(builtins, "open", _boom)
    pre = MultimodalPreprocessor()

    async with _Ticker() as ticker:
        result = await pre.execute(
            _make_ctx("", [{"url": "/uploads/note.txt", "mime_type": "text/plain"}])
        )

    assert ticker.max_gap < _MAX_TICK_GAP
    assert result.state_updates["multimodal_content"] == [
        {"type": "text", "text": "[附件 /uploads/note.txt 解析失败：文件读取失败]"}
    ]
