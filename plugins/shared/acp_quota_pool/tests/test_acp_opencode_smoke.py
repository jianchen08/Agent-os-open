# @feature: FP-0.2.ACP额度池 M0 | @ci: python-coverage
"""OpenCode 原生 ACP 真端到端冒烟（M0 验收车道）。

本机装有 opencode（`opencode acp` 子命令，2026-10-15 实证 1.18.18）时跑
真实派发：引擎 spawn opencode → ACP 握手 → 新会话 → prompt → 收文本。
环境不可用（CI/未装机）则 skip 登记——禁全 mock 替代本车道。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from acp_engine import DispatchRequest, dispatch
from acp_ledger import QuotaLedger
from acp_registry import ProviderSpec

_OPENCODE = shutil.which("opencode")


def _opencode_unready_reason() -> str:
    """真派发车道不可跑的原因；空串 = 可跑（二进制可用且 initialize 应答）。

    PATH 命中 ≠ 可用：混合环境（容器继承 Windows PATH）命中的 npm shim 缺
    linux 平台包，起进程即退——按本车道自述意图（环境不可用 skip 登记）
    补握手探针：二进制在且应答才跑真派发。CI（无二进制）不进探针，行为
    与成本不变。
    """
    if _OPENCODE is None:
        return "本机无 opencode CLI——真端到端冒烟仅装机环境跑（CI skip 登记）"
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": 1, "clientCapabilities": {}},
    }
    try:
        probe = subprocess.run(
            [_OPENCODE, "acp"],
            input=(json.dumps(init) + "\n").encode("utf-8"),
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"opencode CLI 握手探针异常：{exc!r}"
    for line in probe.stdout.decode("utf-8", "replace").splitlines():
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(message, dict) and message.get("id") == 1 and "result" in message:
            return ""
    detail = (probe.stderr or probe.stdout).decode("utf-8", "replace").strip()
    detail = detail[:200] or f"exit={probe.returncode}"
    return f"opencode CLI 不可用（initialize 无应答）：{detail}"


_UNREADY = _opencode_unready_reason()

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(bool(_UNREADY), reason=_UNREADY or "opencode 真派发车道可跑"),
]


async def test_opencode_real_acp_dispatch_roundtrip(tmp_path: Path) -> None:
    assert _OPENCODE is not None  # skipif 已守；窄化类型
    spec = ProviderSpec(
        id="opencode",
        name="OpenCode",
        command=_OPENCODE,
        args=("acp",),
        timeout_seconds=180.0,
        quota_model="Zen 免费模型档",
        cost_class="free",
        strength="unverified",
    )
    ledger = QuotaLedger(tmp_path / "ledger.json")

    result = await dispatch(
        DispatchRequest(
            goal="Reply with exactly PONG and nothing else. Do not read or modify any files.",
            cwd=str(tmp_path),
        ),
        spec,
        ledger,
    )

    assert result["status"] == "ok", f"opencode 派发失败: {result['summary']}"
    assert result["session_id"]
    assert "PONG" in result["summary"].upper()
    assert ledger.report()[0]["ok_total"] == 1
