"""多模态预处理 Input 插件。

检测用户消息中的文本类附件（markdown 链接），提取内容以 text 块注入；
音频附件经 ASR 转写、文档附件经文本抽取。**图片链路已退役**
（2026-12-04 ADR 就地投影）：历史消息里的图片标记由 llm_core 在请求
装配时原位转 content blocks（视觉闸门 + 预算收口在其
_project_history_images），本插件不再扫描图片引用。

State 命名空间：
    - multimodal_content : 本轮待发送的多模态内容块列表（每轮全量重建；
      图片退役后只承载 text 块）
    - has_multimodal     : 本轮是否有待发送的多模态内容
    - multimodal_seen    : 已检出的 (消息键, 引用) 登记集（防文本附件重发）

输入面（0.2）：引擎把用户输入 append 进 ``state["messages"]``（route_user_input
只写 messages 键，``user_input`` 键在 0.2 无生产者）；本插件扫描其中
role=user 的消息文本。

引用语义（ADR 2026-08-21）：附件内容在 llm_core 请求装配时转换
（发送前转换，二进制瞬态不落持久层）。消息文本不改写：markdown 引用
原样保留（前端渲染与历史回看依赖它）。

文本附件注入（BUG-52）：前端把文本类附件以 markdown 链接
（``[name](/uploads/x.txt)``）并入消息正文，图片链路只认图片扩展名——
文本附件内容对 LLM 不可见，且 /uploads/ 不在 file_read 可见范围，
用户旅程「传文件问内容」断裂。本插件对用户消息里的 /uploads/ 文本类
链接读出内容、以明确分隔的 text 块注入（任何模型都能接收文本），
检出即登记（防工具循环每轮重发）；超过 256KB 不注入内容、产出引导走
知识库的降级提示，读取失败产出显式占位块（禁静默丢内容）。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any

# 共享上传目录解析（plugins/shared/uploads_path.py，ADR 2026-08-21 三方对齐）：
# 本文件位于 plugins/shared/multimodal_preprocessor/，上溯 1 级到 shared。
_SHARED_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SHARED_ROOT not in sys.path:
    sys.path.insert(0, _SHARED_ROOT)

from _libs.pipeline_base.plugin import IInputPlugin, PluginContext, PluginResult  # noqa: E402
from _root_api import resolve_uploads_url  # noqa: E402

logger = logging.getLogger(__name__)

# 文本类附件扩展名（与前端 files.ts TEXT_FILE_EXTENSIONS 集合对齐，对账测试
# tests/plugins/shared/test_multimodal_patterns.py 执法；.svg 前端归文本集、
# 后端归图片链路，是唯一有意差集）
_TEXT_ATTACHMENT_EXTS = (
    "txt|md|markdown|log|csv|tsv|json|yaml|yml|toml|xml|ini|cfg|conf|properties|env"
    "|py|js|jsx|ts|tsx|java|kt|go|rs|c|cpp|h|hpp|cs|rb|php|swift|dart"
    "|sh|bash|bat|ps1|sql|r|lua|pl|vue|svelte|scss|less|css|html|htm"
    "|graphql|gql|proto|zig"
)

# markdown 文本附件链接（前端发送时并入正文的附件索引，BUG-52）：
# [filename](/uploads/xxx.txt)——(?<!!) 排除图片 token（![...](...) 归图片链路），
# 只认 /uploads/ 前缀（平台管理的引用），不劫持用户手打的任意 markdown 外链。
_MD_TEXT_LINK_PATTERN = re.compile(
    rf"(?<!!)\[([^\]]*)\]\((/uploads/[^\s)]+\.(?:{_TEXT_ATTACHMENT_EXTS}))\)",
    re.IGNORECASE,
)


def _read_file_bytes(path: str) -> bytes:
    """整文件读字节（纯同步；调用方经 ``asyncio.to_thread`` 下放出事件循环）。"""
    with open(path, "rb") as f:
        return f.read()


class MultimodalPreprocessor(IInputPlugin):
    """多模态预处理 Input 插件。

    扫描对话历史中 role=user 的消息文本，将新检出的文本类附件内容
    以 text 块写入管道状态，供 llm_core 请求装配时合并（图片标记不在此
    处理——2026-12-04 ADR 就地投影，归 llm_core 装配面）。

    优先级：40（预处理级，在参数注入之前）
    检测失败不影响管道执行。

    Attributes:
        _config: 插件配置字典
    """

    # seen 登记集上限：条目 = 消息键 × 图片引用，量级跟随会话历史中的图片
    # token 数（正常会话远不可达），超限逐最旧防长会话无界增长。
    _MAX_SEEN_ENTRIES = 4096

    # 文本附件注入上限（BUG-52）：超出不注入内容、产出引导走知识库的降级
    # 提示——防单条附件把请求 token 顶爆（前端上传闸 10MB，注入闸收紧到 256KB）。
    _MAX_TEXT_ATTACHMENT_BYTES = 256 * 1024

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        """初始化多模态预处理插件。

        Args:
            config: 插件配置字典，支持以下键：
                - priority: 插件优先级（默认 40）
        """
        self._config = config or {}

    @property
    def name(self) -> str:
        """插件唯一标识名称。"""
        return "multimodal_preprocessor"

    @property
    def priority(self) -> int:
        """插件执行优先级。"""
        return self._config.get("priority", 40)

    async def execute(self, ctx: PluginContext) -> PluginResult:
        """执行多模态预处理。

        扫描对话历史中 role=user 的消息与附件列表，检出未登记过的文本类
        附件内容并转换为 text 块（图片标记不在此处理，2026-12-04 ADR）。

        Args:
            ctx: 插件执行上下文

        Returns:
            包含多模态内容状态更新的插件执行结果。multimodal_content 每轮
            全量重建（prepare 在主循环里反复执行）：无新块也显式写空列表，
            清掉上一轮残留块——否则 llm_core 会把旧块再次合并进新的最后
            一条用户消息，同一附件随每个工具循环重复进请求。
        """
        state = ctx.state
        attachments = state.get("attachments", [])

        attachment_blocks = await self._process_attachments(attachments)

        seen = self._load_seen(state.get("multimodal_seen"))
        text_blocks, seen = self._detect_message_text_attachments(
            state.get("messages", []), seen
        )

        all_blocks = attachment_blocks + text_blocks

        return PluginResult(
            state_updates={
                "multimodal_content": all_blocks,
                "has_multimodal": bool(all_blocks),
                "multimodal_seen": self._dump_seen(seen),
            }
        )

    async def _process_attachments(self, attachments: list[dict]) -> list[dict]:
        """处理 state 中的附件列表。

        将附件转换为 OpenAI vision 格式的 content blocks：
        - 图片：转为 base64 data URL 的 image_url 块（本地引用读取失败 →
          解析失败占位块，不产出空 url 图块）
        - 音频：当前模型不支持音频输入时，经 ASR 转写为文字 text 块
          （与图片走 image_url 对称，统一在多模态体系内处理音频）
        - 文本/文档/代码：提取文本后作为 text 块，和用户消息一起发给 LLM
          （任何模型都能接收文本，无需多模态能力声明）；提取失败 → 解析
          失败占位块

        每附件独立 try：单附件处理异常只对该附件产出占位块，不拖垮其他
        附件/文本（2026-09-08 附件解析失败显式化裁定）。

        Args:
            attachments: 附件列表，每个附件包含 url、type 等字段

        Returns:
            多模态内容块列表
        """
        content_blocks: list[dict] = []

        for attachment in attachments:
            try:
                block = await self._process_single_attachment(attachment)
            except Exception as exc:  # noqa: BLE001
                logger.error("[MultimodalPreprocessor] 附件处理异常: %r | %s", attachment, exc)
                url = attachment.get("url", attachment) if isinstance(attachment, dict) else attachment
                block = {
                    "type": "text",
                    "text": self._attachment_failure_notice(str(url), "处理异常"),
                }
            if block is not None:
                content_blocks.append(block)

        return content_blocks

    async def _process_single_attachment(self, attachment: dict) -> dict | None:
        """处理单个附件，产出至多一个 content block；无可产出内容返回 None。

        Args:
            attachment: 附件字段（url、mime_type/type）

        Returns:
            OpenAI vision content block；附件无 url 或视频类型返回 None
        """
        url = attachment.get("url")
        mime_type = attachment.get("mime_type") or attachment.get("type", "")

        if not url:
            return None

        # 处理图片类型
        if mime_type.startswith("image/"):
            # 如果是相对路径，转为 base64 data URL；解析失败 → 显式占位块
            if url.startswith("/"):
                image_url = self._local_file_to_data_url(url, mime_type)
                if not image_url:
                    return {
                        "type": "text",
                        "text": self._attachment_failure_notice(
                            url, "文件读取失败或来源不支持"
                        ),
                    }
            else:
                image_url = url

            return {"type": "image_url", "image_url": {"url": image_url}}

        # 处理音频类型：不支持音频的模型，经 ASR 转写为文字
        if mime_type.startswith("audio/"):
            text = await self._audio_to_text(url, mime_type)
            return {"type": "text", "text": text} if text else None

        # 处理文本/文档/代码类型：提取文本后拼进用户消息
        # 非图片/音频/视频一律视为可提取文本的附件
        if not mime_type.startswith("video/"):
            text_content = await self._extract_text_from_attachment(url, mime_type)
            if text_content:
                return {"type": "text", "text": text_content}

        return None

    @staticmethod
    def _attachment_failure_notice(url: str, reason: str) -> str:
        """构造附件解析失败的 LLM 可见占位文本（禁静默丢内容，同音频降级）。"""
        return f"[附件 {url} 解析失败：{reason}]"

    async def _audio_to_text(self, url: str, mime_type: str) -> str:
        """将音频附件转写为文本。

        读取音频文件字节（本地路径或 data URL），调用 ASR 服务转写。
        任一环节失败时降级为用户可见提示文本（非核心降级须有提示——
        音频内容不能静默丢失），调用方将其作为 text 块拼进消息。

        Args:
            url: 音频 URL 或本地路径
            mime_type: 音频 MIME 类型

        Returns:
            转写文本；失败/不可用时返回非空的降级提示文本
        """
        audio_bytes = self._read_audio_bytes(url, mime_type)
        if not audio_bytes:
            return self._audio_degrade_notice(url, "音频文件读取失败或来源不支持")

        try:
            from multimodal import get_asr_service  # noqa: PLC0415

            asr = get_asr_service()
            if not asr.is_available():
                logger.warning(
                    "[MultimodalPreprocessor] ASR 服务未配置，音频附件降级为提示文本 | url=%s",
                    url,
                )
                return self._audio_degrade_notice(url, "ASR 服务未配置")
            return await asr.transcribe(audio_bytes, mime_type)
        except Exception as exc:  # noqa: BLE001
            logger.error("[MultimodalPreprocessor] 音频转写失败: %s", exc)
            return self._audio_degrade_notice(url, "转写失败")

    @staticmethod
    def _audio_degrade_notice(url: str, reason: str) -> str:
        """构造音频转写降级的用户可见提示（禁静默丢内容）。"""
        return f"[音频附件 {url} 未能转为文字：{reason}]"

    def _read_audio_bytes(self, url: str, mime_type: str) -> bytes:
        """读取音频附件为字节流。

        支持本地 /uploads/ 引用和 base64 data URL 两种来源。

        Args:
            url: /uploads/ 引用或 data URL
            mime_type: 音频 MIME 类型（用于解析 data URL）

        Returns:
            音频字节流；读取失败返回空 bytes
        """
        # base64 data URL
        if url.startswith("data:"):
            try:
                # data:{mime};base64,{payload}
                header, _, payload = url.partition(",")
                if "base64" in header:
                    return base64.b64decode(payload)
            except Exception as exc:  # noqa: BLE001
                logger.error("[MultimodalPreprocessor] 解析 data URL 失败: %s", exc)
                return b""
            return b""

        # /uploads/ 引用（shared/uploads_path.py 统一解析，ADR 2026-08-21）
        full_path = resolve_uploads_url(url)
        if full_path is not None:
            if not full_path.is_file():
                logger.warning("[MultimodalPreprocessor] 音频文件不存在: %s", full_path)
                return b""
            try:
                return full_path.read_bytes()
            except OSError as exc:
                logger.error("[MultimodalPreprocessor] 读取音频文件失败: %s, %s", full_path, exc)
                return b""

        logger.warning("[MultimodalPreprocessor] 不支持的音频来源: %s", url)
        return b""

    async def _extract_text_from_attachment(self, url: str, mime_type: str) -> str:
        """从文本/文档类附件提取文本内容。

        纯文本类（text/*、json、xml、html、代码）直接按 UTF-8 解码；
        二进制文档（pdf/docx/xlsx/pptx 等）转换未支持，返回显式失败占位。
        提取的文本会和用户消息一起发给 LLM（任何模型都能接收文本）。

        解析失败（文件不存在、读取错误、文档转换未支持）
        返回非空的 `[附件 … 解析失败：原因]` 占位文本（禁静默丢内容）；
        成功但内容为空返回空串（非失败）。

        Args:
            url: 附件 URL（如 /uploads/xxx.pdf）
            mime_type: MIME 类型（用于判定提取路径）

        Returns:
            提取的文本内容；解析失败返回占位文本；成功无内容返回空串
        """
        full_path = self._resolve_upload_path(url)
        if not full_path or not os.path.isfile(full_path):
            logger.warning("[MultimodalPreprocessor] 文本附件文件不存在: %s", url)
            return self._attachment_failure_notice(url, "文件不存在")

        # 纯文本类：直接 UTF-8 解码（整文件读是同步阻塞，出事件循环执行）
        if self._is_plain_text_mime(mime_type):
            try:
                raw = await asyncio.to_thread(_read_file_bytes, full_path)
                return raw.decode("utf-8", errors="replace")
            except OSError as exc:
                logger.error("[MultimodalPreprocessor] 读取文本附件失败: %s, %s", full_path, exc)
                return self._attachment_failure_notice(url, "文件读取失败")

        # 二进制文档（pdf/docx/xlsx/pptx 等）：转换未支持，显式占位
        return self._convert_document_to_text(url)

    def _resolve_upload_path(self, url: str) -> str:
        """将附件引用（如 /uploads/xxx）解析为本地磁盘绝对路径。

        经 shared/uploads_path.py 统一解析（UPLOADS_DIR 环境变量 >
        data/{tenant}/uploads，与 channel_api 落盘/内核静态服务三方对齐）。

        Args:
            url: 附件引用 URL

        Returns:
            本地文件路径；非 /uploads/ 形态时返回空串
        """
        resolved = resolve_uploads_url(url)
        return str(resolved) if resolved is not None else ""

    @staticmethod
    def _is_plain_text_mime(mime_type: str) -> bool:
        """判断 MIME 类型是否为可直接 UTF-8 解码的纯文本类。

        包括 text/* 以及常见的结构化文本/代码 MIME（json/xml/html/css/javascript）。
        这些文件不走文档转换分支，直接读取即可。

        Args:
            mime_type: MIME 类型

        Returns:
            是纯文本类返回 True
        """
        if mime_type.startswith("text/"):
            return True
        plain_text_mimes = {
            "application/json",
            "application/xml",
            "application/javascript",
            "application/x-yaml",
            "application/x-sh",
        }
        return mime_type in plain_text_mimes

    def _convert_document_to_text(self, url: str) -> str:
        """二进制文档（pdf/docx/xlsx/pptx）转换未支持，返回显式失败占位。

        文档转换器（markitdown 链路）尚未在 0.2 重建；按禁静默丢内容契约
        （2026-09-08 用户裁定：附件失败要显式说明）返回占位文本，
        LLM 与 trace 均可见，不静默跳过。

        Args:
            url: 附件引用 URL（占位文本回指来源）

        Returns:
            `[附件 … 解析失败：文档转换未支持]` 占位文本
        """
        logger.warning("[MultimodalPreprocessor] 文档转换未支持: %s", url)
        return self._attachment_failure_notice(url, "文档转换未支持")

    def _local_file_to_data_url(self, file_path: str, mime_type: str) -> str:
        """将 /uploads/ 引用文件转为 base64 data URL。

        仅供附件分支（state["attachments"]，0.2 链路暂无生产者）使用；
        content 检测出的图片引用保持原样（llm_core 发送前解析，ADR 2026-08-21）。

        Args:
            file_path: /uploads/ 引用（如 /uploads/xxx.jpg）
            mime_type: MIME 类型

        Returns:
            base64 data URL 字符串；解析/读取失败返回空串
        """
        resolved = resolve_uploads_url(file_path)
        if resolved is None:
            logger.warning("[MultimodalPreprocessor] 非 /uploads/ 引用: %s", file_path)
            return ""
        try:
            if not resolved.is_file():
                logger.warning("文件不存在: %s", resolved)
                return ""

            b64_data = base64.b64encode(resolved.read_bytes()).decode("utf-8")
            return f"data:{mime_type};base64,{b64_data}"
        except Exception as e:  # noqa: BLE001
            logger.error("读取文件失败: %s, error=%s", resolved, e)
            return ""

    def _cap_seen(
        self, seen: dict[tuple[str, str], None]
    ) -> dict[tuple[str, str], None]:
        """登记集超上限逐最旧（防御性有界，正常会话远不可达）。"""
        overflow = len(seen) - self._MAX_SEEN_ENTRIES
        for entry in list(seen)[:overflow]:
            seen.pop(entry, None)
        return seen

    def _detect_message_text_attachments(
        self, messages: Any, seen: dict[tuple[str, str], None]
    ) -> tuple[list[dict], dict[tuple[str, str], None]]:
        """扫描对话历史里的用户消息，注入新检出的 /uploads/ 文本附件内容。

        前端把文本类附件以 markdown 链接（``[name](/uploads/x.txt)``）并入
        消息正文（BUG-52）：图片链路只认图片扩展名，文本附件内容对 LLM
        不可见且 /uploads/ 不在 file_read 可见范围。此处读出文件内容以明确
        分隔的 text 块注入；检出即登记 (消息键, 引用)（同图片防重发语义，
        防工具循环每轮重发/token 爆炸）。

        超过 ``_MAX_TEXT_ATTACHMENT_BYTES`` 不注入内容、产出引导走知识库的
        降级提示；文件缺失/读错误/内容为空产出显式占位块（禁静默丢内容）。

        Args:
            messages: state["messages"] 对话历史
            seen: 已登记集（插入序 dict，键 (msg_key, url)，与图片链路共享）

        Returns:
            (新增文本附件块列表, 更新后的登记集)
        """
        blocks: list[dict] = []
        if not isinstance(messages, list):
            return blocks, seen
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("role") != "user":
                continue
            content = msg.get("content")
            if not isinstance(content, str) or not content:
                continue
            msg_key = self._message_key(msg)
            for name, url in self._extract_text_attachment_refs(content):
                entry = (msg_key, url)
                if entry in seen:
                    continue
                seen[entry] = None
                blocks.append(self._build_text_attachment_block(name, url))

        return blocks, self._cap_seen(seen)

    @staticmethod
    def _extract_text_attachment_refs(text: str) -> list[tuple[str, str]]:
        """提取消息文本中的文本附件引用 ``[(显示名, url)]``。

        只认 /uploads/ 前缀 + 文本类扩展名的 markdown 链接（``(?<!!)`` 排除
        图片 token——图片引用归图片链路），不劫持用户手打的任意 markdown。

        Args:
            text: 用户消息文本

        Returns:
            (markdown 链接文本, /uploads/ 引用) 列表（出现序）
        """
        return [
            (match.group(1).strip() or "附件", match.group(2))
            for match in _MD_TEXT_LINK_PATTERN.finditer(text)
        ]

    def _build_text_attachment_block(self, name: str, url: str) -> dict:
        """读出文本附件内容构造 text 块（失败/超限/空内容产出显式占位）。

        Args:
            name: 附件显示名（markdown 链接文本）
            url: /uploads/ 引用

        Returns:
            ``{"type": "text", "text": ...}`` 内容块
        """
        full_path = self._resolve_upload_path(url)
        if not full_path or not os.path.isfile(full_path):
            logger.warning("[MultimodalPreprocessor] 文本附件文件不存在: %s", url)
            return {
                "type": "text",
                "text": self._attachment_failure_notice(url, "文件不存在"),
            }
        try:
            if Path(full_path).stat().st_size > self._MAX_TEXT_ATTACHMENT_BYTES:
                return {
                    "type": "text",
                    "text": self._text_attachment_oversize_notice(name, url),
                }
            content = Path(full_path).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            logger.error(
                "[MultimodalPreprocessor] 读取文本附件失败: %s, %s", full_path, exc
            )
            return {
                "type": "text",
                "text": self._attachment_failure_notice(url, "文件读取失败"),
            }
        if not content.strip():
            return {"type": "text", "text": f"[附件 {name}（{url}）内容为空]"}
        return {
            "type": "text",
            "text": f"[用户附件 {name}（{url}）的内容开始]\n{content}\n[用户附件内容结束]",
        }

    @staticmethod
    def _text_attachment_oversize_notice(name: str, url: str) -> str:
        """构造文本附件超限的 LLM 可见降级提示（引导替代路径，禁静默丢弃）。"""
        max_kb = MultimodalPreprocessor._MAX_TEXT_ATTACHMENT_BYTES // 1024
        return (
            f"[附件 {name}（{url}）超过 {max_kb}KB 注入上限，内容未读取——"
            f"请建议用户改用知识库上传该文件，或直接粘贴需要的部分]"
        )

    @staticmethod
    def _message_key(msg: dict) -> str:
        """消息防重键：client_message_id 优先（路由器随消息 metadata 落的
        幂等键），缺失退化内容指纹（触发器注入等无幂等键路径）。"""
        metadata = msg.get("metadata")
        client_message_id = (
            metadata.get("client_message_id") if isinstance(metadata, dict) else ""
        )
        if client_message_id:
            return f"id:{client_message_id}"
        content = msg.get("content") or ""
        return "sha1:" + hashlib.sha1(content.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _load_seen(raw: Any) -> dict[tuple[str, str], None]:
        """还原上轮登记集（state 经 JSON 往返，条目为 [msg_key, url] 列表）。"""
        if not isinstance(raw, list):
            return {}
        seen: dict[tuple[str, str], None] = {}
        for entry in raw:
            if isinstance(entry, (list, tuple)) and len(entry) == 2:
                seen[(entry[0], entry[1])] = None
        return seen

    @staticmethod
    def _dump_seen(seen: dict[tuple[str, str], None]) -> list[list[str]]:
        """登记集落 state 形态（JSON 可序列化，插入序保持）。"""
        return [[key, url] for (key, url) in seen]
