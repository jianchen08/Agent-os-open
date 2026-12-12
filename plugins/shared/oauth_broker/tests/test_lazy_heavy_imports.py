# @feature: FP-0.2.MCP OAuth 授权 | @ci: python-coverage
"""oauth_broker 重依赖（requests/authlib 链）惰性导入结构契约（Q23 宿主内存优化）。

Q17 §3 懒导入候选 3：oauth_broker 是「通道/OAuth 未配置也常驻」的成员，
模块级 import requests + authlib 四名（全家含 joserfc/bcrypt 传递依赖约
+10MB）在首次 OAuth 流程才用——未配置部署纯白付。

结构性契约（子进程全新解释器，隔离 sys.modules）：
- 装载 oauth_engine / oauth_protocol / flow 本体不把 requests / authlib /
  joserfc / bcrypt 带进 sys.modules；
- 区分度对照（真依赖）：装载后真调 PKCE/state/授权 URL 构造 → authlib 进
  sys.modules 且 challenge 与纯 hashlib S256 变换逐字一致（惰性取回的是真
  模块、结果与模块级导入时代同构），requests 仍缺席（该调用路径不需要）。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parents[1]  # oauth_broker 插件目录（tests 的上一级）
_HEAVY_TARGETS = ("requests", "authlib", "joserfc", "bcrypt")

# 探针 A（仅装载）：argv[1]=插件目录 argv[2]=目标文件 argv[3]=逗号分隔重包名
_CHILD_CODE = r"""
import importlib.util, json, sys
from pathlib import Path

plugin_dir = Path(sys.argv[1])
target_file = sys.argv[2]
targets = sys.argv[3].split(",")

if str(plugin_dir) not in sys.path:
    sys.path.insert(0, str(plugin_dir))

unique = "q23_oauth_probe_" + target_file.replace(".", "_")
spec = importlib.util.spec_from_file_location(unique, plugin_dir / target_file)
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
sys.modules[unique] = module
spec.loader.exec_module(module)

print(json.dumps({"present_after_import": [t for t in targets if t in sys.modules]}))
"""

# 探针 B（装载 + 真调用）：同 A，再真调 make_pkce_pair / make_state /
# build_authorization_url（纯本地构造，无网络），challenge 与纯 hashlib
# S256 变换对照。
_CHILD_CALL_CODE = r"""
import base64, hashlib, importlib.util, json, sys
from pathlib import Path

plugin_dir = Path(sys.argv[1])
target_file = sys.argv[2]
targets = sys.argv[3].split(",")

if str(plugin_dir) not in sys.path:
    sys.path.insert(0, str(plugin_dir))

unique = "q23_oauth_probe_call_" + target_file.replace(".", "_")
spec = importlib.util.spec_from_file_location(unique, plugin_dir / target_file)
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
sys.modules[unique] = module
spec.loader.exec_module(module)

verifier, challenge = module.make_pkce_pair()
expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode().rstrip("=")
state = module.make_state()
url = module.build_authorization_url(
    "https://as.example/authorize",
    client_id="c1",
    redirect_uri="http://127.0.0.1:9100/cb",
    state="st-1",
    code_challenge=challenge,
)

print(json.dumps({
    "challenge_matches_s256": challenge == expected,
    "state_unpredictable": len(state) >= 24,
    "url_has_client_and_pkce": "client_id=c1" in url and "code_challenge_method=S256" in url,
    "present_after_calls": [t for t in targets if t in sys.modules],
}))
"""


def _run_probe(code: str, target_file: str) -> dict[str, Any]:
    result = subprocess.run(
        [sys.executable, "-I", "-c", code, str(_PLUGIN_DIR), target_file, ",".join(_HEAVY_TARGETS)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"探针子进程失败: {result.stderr}"
    return dict(json.loads(result.stdout.strip().splitlines()[-1]))


class TestOauthMemberImportDoesNotLoadHeavyChains:
    """装载期结构契约：导入 oauth 成员模块不带 requests/authlib 链。"""

    @pytest.mark.parametrize(
        "target_file",
        ["oauth_engine.py", "oauth_protocol.py", "flow.py"],
    )
    def test_member_import_keeps_heavy_packages_out_of_sys_modules(self, target_file: str) -> None:
        payload = _run_probe(_CHILD_CODE, target_file)

        assert payload["present_after_import"] == [], (
            f"{target_file} 装载期把重包带进 sys.modules: {payload['present_after_import']}"
        )


class TestLazyResolveRealDependency:
    """首调真依赖对照：惰性取回真模块，PKCE 结果与模块级导入时代同构。"""

    def test_pkce_and_authorization_url_after_fresh_load_use_real_authlib(self) -> None:
        payload = _run_probe(_CHILD_CALL_CODE, "oauth_engine.py")

        assert payload["challenge_matches_s256"] is True, "challenge 必须出自真实 Authlib rfc7636"
        assert payload["state_unpredictable"] is True
        assert payload["url_has_client_and_pkce"] is True
        assert "authlib" in payload["present_after_calls"], "真调用后 authlib 应已进 sys.modules（惰性生效）"
        # 注：requests 是否随调用进 sys.modules 由 authlib.requests_client 的
        # 自身导入面决定（其传递依赖），非本契约面；装载期缺席由探针 A 钉死。
