# @feature: FP-0.2.〇 管道引擎 | @ci: python-coverage
"""file-content 图片二进制面行为测试（缺陷C：图片产物能直接查看内容）。

修复前断点（file:line 实测）：
- server.py get_file_content 用 ``full_path.read_text(encoding='utf-8')`` 读
  图片 → 二进制被 UTF-8 replace 解码损坏，前端拿到的是乱码文本；
- 前端 ``<img src>`` 直拼该端点，浏览器原生 img 请求不带 Authorization →
  401（实测复现）。修复后后端对图片扩展名返回 HttpHandleResponse 二进制体
  （Content-Type: image/*、body base64、body_encoding: base64），前端经
  apiClient（带 Bearer）blob 取流后 objectURL 渲染。

防拟合：≥2 组有区分度输入（png 魔数 / jpeg 魔数）、字节级相等断言（不是只断
言 success）、文本路径回归（JSON 形态不受影响）。
"""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent

if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))


def _load_flat(name: str) -> Any:
    """以裸名加载本目录模块（与运行时平铺 import 同构，防跨插件同名串扰）。"""
    target = (_PLUGIN_DIR / f"{name}.py").resolve()
    cached = sys.modules.get(name)
    if cached is not None and Path(getattr(cached, "__file__", "")).resolve() == target:
        return cached
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, _PLUGIN_DIR / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_WS = _load_flat("workspace_service")


def _load_server() -> Any:
    mod_name = "workspace_file_content_binary_probe"
    if mod_name in sys.modules:
        del sys.modules[mod_name]
    sdk_dir = Path(__file__).resolve().parents[2] / "sdk" / "src"
    if str(sdk_dir) not in sys.path:
        sys.path.insert(0, str(sdk_dir))
    spec = importlib.util.spec_from_file_location(mod_name, _PLUGIN_DIR / "server.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def _load_server_authed() -> Any:
    """加载 server 并把 token 解码补丁成固定身份。

    被测面 = file-content 二进制分支与路由，不是内核 token 签名校验——
    补丁 ``_decode_kernel_token``（返回恒有效 sub）让 caller 闸处于透传态，
    token 解码本身由 kernel 侧测试覆盖。
    """
    import time as _time

    srv = _load_server()
    srv._decode_kernel_token = lambda _token: ("user-test", "tester", int(_time.time()) + 3600)
    return srv


_AUTH_HEADERS = {"Authorization": "Bearer test-token"}


def _run(coro: Any) -> Any:
    import asyncio

    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


@pytest.fixture(autouse=True)
def _clean_state_reader() -> Any:
    """每个测试前后清空模块级 state 读面（防跨测试串扰）。"""
    _WS.set_state_reader(None)
    yield
    _WS.set_state_reader(None)


PNG_MAGIC = bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A])
JPEG_MAGIC = bytes([0xFF, 0xD8, 0xFF, 0xE0])


class TestFileContentBinaryImage:
    """图片扩展名 → HttpHandleResponse 二进制体（Content-Type image/*）。"""

    def test_png_served_as_binary_image_response(self, tmp_path: Path) -> None:
        """PNG 按字节原样出图：Content-Type=image/png + base64 body 字节级相等。"""
        srv = _load_server_authed()
        png = tmp_path / "shot.png"
        # 故意含非 UTF-8 合法序列的字节：read_text 损坏、read_bytes 完好——
        # 旧实现下这组字节经 utf-8 replace 后 b64decode 必不相等（Red 判据）
        raw = PNG_MAGIC + bytes(range(256)) * 4 + b"\xff\xfe\x00\x81"
        png.write_bytes(raw)

        result = _run(
            srv.http_handle(
                path="/ext/workspace_service/workspaces/_local/file-content",
                method="GET",
                headers=_AUTH_HEADERS,
                query={"path": str(png)},
            )
        )
        assert result["success"] is True
        data = result["data"]
        assert data["status"] == 200
        assert data["headers"]["Content-Type"] == "image/png"
        assert data["body_encoding"] == "base64"
        assert base64.b64decode(data["body"]) == raw

    def test_jpeg_served_with_jpeg_mime(self, tmp_path: Path) -> None:
        """扩展名 → MIME 映射有区分度：jpg 出 image/jpeg（不是恒 png）。"""
        srv = _load_server_authed()
        jpg = tmp_path / "photo.JPG"  # 大写扩展名也命中（大小写不敏感）
        raw = JPEG_MAGIC + b"\x00\x01\x02" * 16
        jpg.write_bytes(raw)

        result = _run(
            srv.http_handle(
                path="/ext/workspace_service/workspaces/_local/file-content",
                method="GET",
                headers=_AUTH_HEADERS,
                query={"path": str(jpg)},
            )
        )
        data = result["data"]
        assert data["headers"]["Content-Type"] == "image/jpeg"
        assert base64.b64decode(data["body"]) == raw

    def test_text_file_still_json_payload(self, tmp_path: Path) -> None:
        """回归锚：非图片文件仍走 JSON 文本形态（success/content/has_more）。"""
        srv = _load_server_authed()
        txt = tmp_path / "note.txt"
        txt.write_text("普通文本内容", encoding="utf-8")

        result = _run(
            srv.http_handle(
                path="/ext/workspace_service/workspaces/_local/file-content",
                method="GET",
                headers=_AUTH_HEADERS,
                query={"path": str(txt)},
            )
        )
        data = result["data"]
        assert data["headers"]["Content-Type"].startswith("application/json")
        body = json.loads(base64.b64decode(data["body"]))
        assert body["success"] is True
        assert body["content"] == "普通文本内容"
        assert body["has_more"] is False

    def test_missing_image_reports_json_error_not_binary(self, tmp_path: Path) -> None:
        """图片不存在 → 仍走 JSON 错误形态（不伪造空图）。"""
        srv = _load_server_authed()
        result = _run(
            srv.http_handle(
                path="/ext/workspace_service/workspaces/_local/file-content",
                method="GET",
                headers=_AUTH_HEADERS,
                query={"path": str(tmp_path / "nope.png")},
            )
        )
        body = json.loads(base64.b64decode(result["data"]["body"]))
        assert body["success"] is False
