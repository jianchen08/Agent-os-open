# @feature: FP-0.2.二 内部模块manifest | @vision: V3 可嵌入 | @ci: python-coverage
"""通道成员模块重依赖（aiohttp）惰性导入结构契约（Q23 宿主内存优化）。

Q17 §3 懒导入候选 2：四个通道成员装载期模块级 import aiohttp（全家 +6.8MB），
而通道只有实际建连时才用——未配置通道的部署里 aiohttp 纯白付。

结构性契约（子进程全新解释器，隔离 sys.modules）：
- 装载 stream_client / onebot_client 本体不把 aiohttp 带进 sys.modules；
- 区分度对照：同探针显式 `import aiohttp` 后成员模块照常可用（缺席源于惰性
  而非坏依赖）。
行为面（建连真实路径上的 aiohttp 首调导入）由既有通道测试承载
（test_dingtalk/test_feishu_stream_client 的 ClientSession 替身缝、
test_qq 的反向 WS 真服务端、test_wecom 的 connect 会话），本文件不重复。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_REPO_SHARED = Path(__file__).resolve().parents[2] / "plugins" / "shared"

# (探针名, 插件目录, 目标文件, 构造用客户端类名, 类参 kwargs)
PROBES = [
    ("dingtalk/stream_client", "channel_dingtalk", "stream_client.py", "DingTalkStreamClient",
     {"client_id": "cid", "client_secret": "sec"}),
    ("feishu/stream_client", "channel_feishu", "stream_client.py", "FeishuStreamClient",
     {"app_id": "cli_x", "app_secret": "sec"}),
    ("wecom/stream_client", "channel_wecom", "stream_client.py", "WeComStreamClient",
     {"corp_id": "ww1", "agent_id": 1, "secret": "sec"}),
    ("qq/onebot_client", "channel_qq", "onebot_client.py", "OneBotClient", {}),
]

# 子进程探针：argv[1]=共享目录 argv[2]=插件目录 argv[3]=目标文件
# argv[4]=类名 argv[5]=JSON 类参。区分度双输入：
# A) 装载成员模块后 aiohttp 不在 sys.modules（惰性成立）且客户端可实例化；
# B) 随后显式 import aiohttp → 在 sys.modules（依赖本身可用，缺席非坏依赖）。
_CHILD_CODE = r"""
import importlib.util, json, sys
from pathlib import Path

shared_dir, plugin_dir_name, target_file, class_name = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
class_kwargs = json.loads(sys.argv[5])

plugin_dir = Path(plugin_dir_name)
if str(plugin_dir) not in sys.path:
    sys.path.insert(0, str(plugin_dir))
if shared_dir not in sys.path:
    sys.path.append(shared_dir)

unique = "q23_channel_probe_" + target_file.replace(".", "_")
spec = importlib.util.spec_from_file_location(unique, plugin_dir / target_file)
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
sys.modules[unique] = module
spec.loader.exec_module(module)

before = "aiohttp" in sys.modules
client = getattr(module, class_name)(**class_kwargs)

import aiohttp  # noqa: PLC0415 — 区分度对照输入（显式首调）

after = "aiohttp" in sys.modules
print(json.dumps({
    "aiohttp_before_first_use": before,
    "instantiated": client is not None,
    "aiohttp_after_explicit_import": after,
}))
"""


def _probe(plugin_dir: str, target_file: str, class_name: str, class_kwargs: dict[str, Any]) -> dict[str, Any]:
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            _CHILD_CODE,
            str(_REPO_SHARED / "channel_common"),
            str(_REPO_SHARED / plugin_dir),
            target_file,
            class_name,
            json.dumps(class_kwargs),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"探针子进程失败: {result.stderr}"
    return dict(json.loads(result.stdout.strip().splitlines()[-1]))


class TestChannelMemberImportDoesNotLoadAiohttp:
    """装载期结构契约：导入通道成员模块不带 aiohttp（web 同族一并断言）。"""

    @pytest.mark.parametrize("probe", PROBES, ids=[p[0] for p in PROBES])
    def test_member_import_keeps_aiohttp_out_of_sys_modules(self, probe: tuple) -> None:
        name, plugin_dir, target_file, class_name, class_kwargs = probe

        payload = _probe(plugin_dir, target_file, class_name, class_kwargs)

        assert payload["aiohttp_before_first_use"] is False, (
            f"{name} 装载期把 aiohttp 带进 sys.modules（应建连首调才导入）"
        )
        assert payload["instantiated"] is True, "成员模块装载后客户端必须可实例化（不依赖 aiohttp 预载）"
        assert payload["aiohttp_after_explicit_import"] is True, "对照输入：显式首调后 aiohttp 可用（缺席源于惰性）"
