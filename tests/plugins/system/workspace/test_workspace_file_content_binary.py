# @feature: FP-0.2.二 workspace 插件 http 面 | @vision: V3 可嵌入 | @ci: python-coverage
"""workspace 插件 get_file_content_binary 二进制读面测试（缺陷C 出图分支）。

覆盖（对齐 server.py::get_file_content_binary 契约，缺陷C 修复面）：
1. 图片扩展名 → read_bytes 原字节 base64 体 + image/* Content-Type（文本面
   read_text(utf-8, replace) 损坏图片字节的对治，前端 <img> 可渲染）
2. 绝对路径直读 / 相对路径锚定工作空间根（与文本面同源：锚定仅定位不越界，
   ADR 2026-09-28-file-content-absolute-direct-read）
3. 非图片扩展名 → None（调用方回落 JSON 文本面，契约不变）
4. 文件不存在且无重定位 → None
5. 已合并 worktree 死路径重定位 → 按 service 映射读到新位置
6. 读字节 OSError → None（不冒泡，回落文本面报错）

外部依赖（工作空间坐标解析 / workspace_service 重定位）经注入替身隔离，
不接真实内核；路径解析与存在性检查出事件循环（async-blocking 门禁），
读失败分支经 to_thread 替身注入 OSError 构造。
"""

from __future__ import annotations

import base64
import asyncio
import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parents[4] / "plugins" / "shared" / "workspace"


def _load_server() -> Any:
    """动态加载 workspace/server.py（每次新建，隔离模块级状态）。"""
    spec = importlib.util.spec_from_file_location(
        "workspace_server_binary_test",
        str(_PLUGIN_DIR / "server.py"),
    )
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["workspace_server_binary_test"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def server() -> Any:
    return _load_server()


def _inject_workspace_path(server: Any, ws_path: str) -> None:
    """控制 _resolve_container_path：固定返回工作空间坐标。"""

    async def fake(container_task_id: str, caller: dict[str, Any] | None = None) -> str | None:  # noqa: ARG001
        return ws_path

    server._resolve_container_path = fake


def _fake_service(remapped: str | None) -> Any:
    """workspace_service 替身：只表达 resolve_merged_worktree_target 结果。

    签名含 hint_pipeline_id（743e7f9c6 起 server 传调用方 cid 作点查 hint）——
    替身缺该形参时调用抛 TypeError，被图片面 except 吞掉回落 None，命中测试
    假阴性（remapped 恒不生效）。
    """

    class _FakeService:
        async def resolve_merged_worktree_target(
            self, path: str, hint_pipeline_id: str | None = None
        ) -> str | None:  # noqa: ARG002
            return remapped

    return _FakeService()


PNG_BYTES = b"\x89PNG\r\n\x1a\n-fake-image-bytes"


def test_image_absolute_path_returns_binary_body(server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    png = tmp_path / "pic.png"
    png.write_bytes(PNG_BYTES)
    _inject_workspace_path(server, str(tmp_path))
    monkeypatch.setattr(server, "get_workspace_service", lambda: _fake_service(None))

    r = asyncio.run(server.get_file_content_binary("t1", str(png)))

    assert r == {
        "status": 200,
        "headers": {"Content-Type": "image/png", "Cache-Control": "no-store"},
        "body": base64.b64encode(PNG_BYTES).decode("ascii"),
        "body_encoding": "base64",
    }


def test_relative_path_anchors_workspace(server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "pics").mkdir()
    png = tmp_path / "pics" / "shot.jpg"
    png.write_bytes(PNG_BYTES)
    _inject_workspace_path(server, str(tmp_path))
    monkeypatch.setattr(server, "get_workspace_service", lambda: _fake_service(None))

    r = asyncio.run(server.get_file_content_binary("t1", "pics/shot.jpg"))

    assert r is not None
    assert r["headers"]["Content-Type"] == "image/jpeg"
    assert base64.b64decode(r["body"]) == PNG_BYTES


def test_non_image_extension_falls_back_to_none(server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    txt = tmp_path / "notes.txt"
    txt.write_text("hello", encoding="utf-8")
    _inject_workspace_path(server, str(tmp_path))
    monkeypatch.setattr(server, "get_workspace_service", lambda: _fake_service(None))

    assert asyncio.run(server.get_file_content_binary("t1", str(txt))) is None


def test_missing_file_returns_none(server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _inject_workspace_path(server, str(tmp_path))
    monkeypatch.setattr(server, "get_workspace_service", lambda: _fake_service(None))

    assert asyncio.run(server.get_file_content_binary("t1", str(tmp_path / "ghost.png"))) is None


def test_merged_worktree_remapped_path_read(server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    elsewhere = tmp_path / "merged" / "real.png"
    elsewhere.parent.mkdir()
    elsewhere.write_bytes(b"remapped-bytes")
    _inject_workspace_path(server, str(tmp_path / "gone"))
    monkeypatch.setattr(server, "get_workspace_service", lambda: _fake_service(str(elsewhere)))

    r = asyncio.run(server.get_file_content_binary("t1", str(tmp_path / "gone" / "real.png")))

    assert r is not None
    assert base64.b64decode(r["body"]) == b"remapped-bytes"


def test_read_oserror_returns_none(server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    png = tmp_path / "pic.webp"
    png.write_bytes(PNG_BYTES)
    _inject_workspace_path(server, str(tmp_path))
    monkeypatch.setattr(server, "get_workspace_service", lambda: _fake_service(None))
    real_to_thread = asyncio.to_thread

    def fake_to_thread(fn: Any, *args: Any, **kwargs: Any) -> Any:
        if getattr(fn, "__name__", "") == "read_bytes":
            raise OSError("disk gone")
        return real_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", fake_to_thread)

    assert asyncio.run(server.get_file_content_binary("t1", str(png))) is None
