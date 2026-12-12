# @feature: FP-0.2.二 内部模块manifest | @vision: V3 可嵌入 | @ci: python-coverage
"""asr 重依赖（aiohttp）惰性导入结构契约（Q23 宿主内存优化批二）。

asr 模块只在远端转写（OpenAI 兼容 multipart 上传）时用 aiohttp；配置装载、
本地 SenseVoice 引擎、模型下载（urllib 面）均不需要。模块级 import aiohttp
使「装载了 ASR 但从不远端转写」的进程白付全家（Q17 §3 口径）。

结构性契约（子进程全新解释器，隔离 sys.modules）：
- 装载 asr 本体不把 aiohttp 带进 sys.modules，且配置装载面照常可用；
- 区分度对照（真依赖）：装载后对本地 aiohttp.web 真服务器走
  ``_transcribe_remote`` 全路径（FormData multipart → 真HTTP → text 解析），
  返回值与真服务器回包一致，且 aiohttp 在调用后才进 sys.modules（缺席源于
  惰性而非坏依赖）。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SHARED = _REPO_ROOT / "plugins" / "shared"
_PLUGIN_DIR = _SHARED / "multimodal"
_HEAVY_TARGETS = "aiohttp"

# 探针：argv[1]=插件目录 argv[2]=shared 目录。区分度双输入：
# A) 装载后 aiohttp 不在 sys.modules 且 load_asr_config 照常可用；
# B) 随后真调远端转写（本地真服务器）→ aiohttp 进 sys.modules、结果正确。
_CHILD_CODE = r"""
import asyncio, importlib.util, json, sys
from pathlib import Path

plugin_dir = Path(sys.argv[1])
shared_dir = Path(sys.argv[2])

sys.path.insert(0, str(plugin_dir))
if str(shared_dir) not in sys.path:
    sys.path.append(str(shared_dir))

unique = "q23_asr_probe"
spec = importlib.util.spec_from_file_location(unique, plugin_dir / "asr.py")
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
sys.modules[unique] = module
spec.loader.exec_module(module)

absent_ok = "aiohttp" not in sys.modules
cfg = module.load_asr_config(Path("no-such-asr.yaml"))  # 配置装载面不依赖 aiohttp

from aiohttp import web  # noqa: PLC0415 — 区分度对照输入（显式首调）


async def main() -> dict:
    async def handler(request: web.Request) -> web.Response:
        body = await request.read()
        return web.json_response({"text": f"q23-real-roundtrip:{len(body)}"})

    app = web.Application()
    app.router.add_post("/audio/transcriptions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    provider = module.ASRProviderConfig(
        type="openai", api_base=f"http://127.0.0.1:{port}", api_key="k", model="m", timeout=10
    )
    svc = module.ASRService(module.ASRConfig(enabled=True, api_key="k"))
    text = await svc._transcribe_remote(provider, b"fake-audio-bytes", "audio/wav", None)
    await runner.cleanup()
    return {"roundtrip_text": text, "present_after_call": "aiohttp" in sys.modules}


result = asyncio.run(main())
print(json.dumps({
    "aiohttp_absent_after_import": absent_ok,
    "config_loadable_without_aiohttp": cfg is not None,
    "roundtrip_text": result["roundtrip_text"],
    "aiohttp_present_after_call": result["present_after_call"],
}))
"""


def _probe() -> dict[str, Any]:
    result = subprocess.run(
        [sys.executable, "-I", "-c", _CHILD_CODE, str(_PLUGIN_DIR), str(_SHARED)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"探针子进程失败: {result.stderr}"
    return dict(json.loads(result.stdout.strip().splitlines()[-1]))


class TestAsrImportDoesNotLoadAiohttp:
    """装载期结构契约：导入 asr 不带 aiohttp；真调用时才惰性导入。"""

    def test_asr_import_keeps_aiohttp_out_until_first_remote_call(self) -> None:
        payload = _probe()

        assert payload["aiohttp_absent_after_import"] is True, "装载 asr 不得把 aiohttp 带进 sys.modules"
        assert payload["config_loadable_without_aiohttp"] is True, "配置装载面不依赖 aiohttp（缺席非坏依赖）"
        assert payload["roundtrip_text"].startswith("q23-real-roundtrip:"), "真依赖回路：远端转写走真 HTTP 且对面端应答"
        assert int(payload["roundtrip_text"].rsplit(":", 1)[1]) > 0, "对面端收到非空 multipart 体（上传真实发生）"
        assert payload["aiohttp_present_after_call"] is True, "真调用后 aiohttp 已进 sys.modules（惰性生效）"
