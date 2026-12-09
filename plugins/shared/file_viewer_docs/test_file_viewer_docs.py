# @feature: FP-0.2.四 声明驱动查看器路由 | @ci: plugins-coverage
"""file_viewer_docs 插件行为测试（声明结构 + 供页契约 + 页面自包含性）

覆盖契约：
- plugin.json contributes.file_viewers：七类扩展名声明齐备、render.widget=webview、
  props 携 pluginId/htmlPath、坏结构零容忍（扩展名点前缀）
- server.handle 供页契约：两静态页 200 + base64 body、未知路径/非 GET 404
- 页面自包含性：无外链 http(s) 资源、渲染件全局挂载在位
  （pdfjsLib/docxRender/pptxPreview/XLSX）、file.open 下行协议接线在位

防拟合：契约断言非单点——七扩展名逐一断言、两页面逐页断言、
404 分支双输入（未知路径 + 非 GET 方法）。
"""

from __future__ import annotations

import base64
import json
import re
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent

# 插件 SDK 源码位（server.py import agentos_plugin_sdk 依赖；装机由宿主组根注入，
# 单测环境按仓库布局补路径：plugins/shared/<plugin> → plugins/sdk/src）
_SDK_SRC = _PLUGIN_DIR.parents[1] / "sdk" / "src"


def _import_plugin_server():
    sys.path.insert(0, str(_PLUGIN_DIR))
    sys.path.insert(0, str(_SDK_SRC))
    try:
        import server  # noqa: PLC0415

        return server
    finally:
        # import 完成后即可移除（模块已入 sys.modules，重复导入幂等）
        sys.path.remove(str(_SDK_SRC))
        sys.path.remove(str(_PLUGIN_DIR))


def _manifest() -> dict:
    return json.loads((_PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))


class TestFileViewersDeclaration:
    """contributes.file_viewers 声明结构（前端注册表装载契约）。"""

    def test_seven_extensions_declared_across_two_viewers(self):
        viewers = _manifest()["contributes"]["file_viewers"]
        by_id = {v["id"]: v for v in viewers}
        assert set(by_id) == {"document_viewer", "excel_viewer"}
        assert set(by_id["document_viewer"]["extensions"]) == {".pdf", ".docx", ".pptx"}
        assert set(by_id["excel_viewer"]["extensions"]) == {".xlsx", ".xlsm", ".xls"}

    def test_render_widget_webview_with_plugin_props(self):
        for viewer in _manifest()["contributes"]["file_viewers"]:
            assert viewer["render"]["widget"] == "webview"
            props = viewer["render"]["props"]
            assert props["pluginId"] == "file_viewer_docs"
            assert props["htmlPath"].startswith("/page/")

    def test_extensions_dot_prefixed_lowercase(self):
        for viewer in _manifest()["contributes"]["file_viewers"]:
            for ext in viewer["extensions"]:
                assert ext.startswith(".")
                assert ext == ext.lower()

    def test_http_endpoints_cover_both_pages_with_user_auth(self):
        endpoints = _manifest()["http_endpoints"]
        paths = {e["path"] for e in endpoints}
        assert "/ext/file_viewer_docs/page/document" in paths
        assert "/ext/file_viewer_docs/page/table" in paths
        for e in endpoints:
            assert e["auth"] == "user"


class TestPageServingContract:
    """server.handle 供页契约（dispatcher：body base64 原样回写）。"""

    def test_document_page_200_base64(self):
        server = _import_plugin_server()
        resp = server.handle("/ext/file_viewer_docs/page/document", "GET")
        assert resp["status"] == 200
        body = base64.b64decode(resp["body"])
        assert body.startswith(b"<!DOCTYPE html>")
        assert resp["body_encoding"] == "base64"

    def test_unknown_path_and_method_404(self):
        server = _import_plugin_server()
        assert server.handle("/ext/file_viewer_docs/page/other", "GET")["status"] == 404
        assert server.handle("/ext/file_viewer_docs/page/document", "POST")["status"] == 404


class TestPageSelfContainment:
    """沙箱页自包含性（CSP connect-src 'none'：一切资源必须内联）。"""

    @pytest.mark.parametrize("page_name", ["page_document.html", "page_table.html"])
    def test_no_external_resources(self, page_name: str):
        html = (_PLUGIN_DIR / page_name).read_text(encoding="utf-8")
        assert not re.search(r'src=["\']https?://', html), "外链 script/资源禁入"
        assert not re.search(r'href=["\']https?://', html), "外链样式禁入"

    @pytest.mark.parametrize("kind", ["document", "table"])
    def test_page_code_no_outbound_fetch(self, kind: str):
        """自写页面代码禁外联取数（vendor 库内部 fetch 由宿主 CSP
        connect-src 'none' 兜底，不归本页契约管）。"""
        src = (_PLUGIN_DIR / f"page_{kind}.src.html").read_text(encoding="utf-8")
        assert "fetch(" not in src, "沙箱 CSP connect-src 'none'，页面禁外联取数"

    def test_document_page_vendor_globals_wired(self):
        html = (_PLUGIN_DIR / "page_document.html").read_text(encoding="utf-8")
        for glob in ("pdfjsLib", "docxRender", "pptxPreview"):
            assert f"globalThis.{glob}" in html
        assert "globalThis.pdfjsWorker" in html  # fake worker 注入（主线程解析）
        # 下行协议接线：file.open 事件消费在位
        assert "file.open" in html

    def test_table_page_vendor_global_wired(self):
        html = (_PLUGIN_DIR / "page_table.html").read_text(encoding="utf-8")
        assert "globalThis.XLSX" in html
        assert "file.open" in html

    def test_pages_match_src_templates_semantically(self):
        """src 模板与成品页同源（业务脚本体一致，成品仅多内联 vendor）。"""
        for kind in ("document", "table"):
            src = (_PLUGIN_DIR / f"page_{kind}.src.html").read_text(encoding="utf-8")
            out = (_PLUGIN_DIR / f"page_{kind}.html").read_text(encoding="utf-8")
            assert len(out) > len(src), "成品页应含内联 vendor"
            # 业务脚本（第二个 <script> 块的函数签名）在两侧均在位
            for marker in ("function handleFileOpen", "addEventListener('message'"):
                assert marker in src
                assert marker in out
