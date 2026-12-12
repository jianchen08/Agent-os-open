# @feature: FP-EXTAGENT | @vision: V2 全能闭环 | @ci: python-coverage
"""FP-EXTAGENT 执法载体——AC-1b 清单冒烟 + AC-2 初始档位 + AC-3 无凭据字段。

三层执法面：

1. **AC-1b 冒烟**：schema 面 = 第一批清单逐家参数化断言真仓 providers.toml
   在册且派发面可达；派发面 = 逐家完成一次 S0 只读冒烟派发并返回结构完整
   回执。真实二进制（npx 包 / gemini / cursor-agent）在 CI/开发环境不具备，
   按 fake_acp_agent.py 现有 fixture 形态顶替 spawn 目标——仍走真实
   acp_engine 子进程链路（握手→会话→prompt→收回执，非 mock）；真实 agent
   端到端冒烟随 B3 定档轮在装机环境补录 docs/records/。
2. **AC-2a 初始档位**：新接入九家 strength 恒为 "unverified"（接入提交时点
   断言；基准题定档前 S2 禁接）。
3. **AC-3a 无凭据字段**：新接入条目不含 env/auth 类键——凭据经子进程环境
   继承传递（引擎 spawn 不洗环境），注册表不承载凭据面。
"""

from __future__ import annotations

import re
import sys
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest
from acp_engine import DispatchRequest, dispatch
from acp_ledger import QuotaLedger
from acp_pool import _pick_provider
from acp_registry import ProviderSpec, load_registry_file
from extagent_batch import FIRST_BATCH_IDS

pytestmark = pytest.mark.unit

_SHIPPED_TOML = Path(__file__).resolve().parents[1] / "scripts" / "providers.toml"
_FAKE_AGENT = Path(__file__).resolve().parent / "fake_acp_agent.py"

# 凭据面黑名单键网（AC-3a）：env/auth/key/token/secret/credential 族一律不得出现
_FORBIDDEN_KEY_NET = re.compile(r"env|auth|key|secret|token|credential", re.IGNORECASE)


def _shipped_registry() -> dict[str, ProviderSpec]:
    return load_registry_file(_SHIPPED_TOML)


def _raw_batch_entry(pid: str) -> dict:
    with open(_SHIPPED_TOML, "rb") as f:
        return tomllib.load(f)["providers"][pid]


# ── AC-1b 清单冒烟 ────────────────────────────────────────────────────────


def _smoke_spec(pid: str) -> ProviderSpec:
    """真仓定义 → fake 顶替 spawn 目标（条目 ACP 调用 token 保留在 argv 尾部）。

    派发链路本身是真实的（子进程 + ndjson JSON-RPC 握手→回合），只把不可达
    的真二进制换成 fake_acp_agent——与 test_acp_dispatch 既有 fixture 形态一致。
    """
    spec = _pick_provider(_shipped_registry(), pid)
    return replace(
        spec,
        command=sys.executable,
        args=(str(_FAKE_AGENT), "echo"),
        timeout_seconds=60.0,
    )


@pytest.mark.parametrize("pid", FIRST_BATCH_IDS)
async def test_batch_entry_acp_engine_roundtrip_via_fake_agent(tmp_path: Path, pid: str) -> None:
    ledger = QuotaLedger(tmp_path / "ledger.json")

    result = await dispatch(
        DispatchRequest(
            goal="Reply with exactly PONG and nothing else. Do not read or modify any files.",
            cwd=str(tmp_path),
        ),
        _smoke_spec(pid),
        ledger,
    )

    assert result["provider"] == pid
    assert result["status"] == "ok", f"{pid} 冒烟派发失败: {result.get('summary')}"
    assert result["session_id"]  # 回执结构完整：会话锚非空
    assert "PONG" in result["summary"].upper()
    assert ledger.report()[0]["ok_total"] == 1  # 冒烟记账闭环


# ── AC-2a 初始档位 ────────────────────────────────────────────────────────


@pytest.mark.parametrize("pid", FIRST_BATCH_IDS)
def test_batch_entry_strength_unverified_at_integration(pid: str) -> None:
    """接入提交时点档位锁定：unverified（基准题实测前 S2 禁接）。"""
    spec = _pick_provider(_shipped_registry(), pid)

    assert spec.strength == "unverified"


# ── AC-3a 无凭据字段 ──────────────────────────────────────────────────────


@pytest.mark.parametrize("pid", FIRST_BATCH_IDS)
def test_batch_entry_carries_no_credential_fields(pid: str) -> None:
    """注册表条目零凭据面：env/auth 类键缺席，凭据走子进程环境继承。"""
    raw = _raw_batch_entry(pid)

    forbidden = sorted(k for k in raw if _FORBIDDEN_KEY_NET.search(k))
    assert not forbidden, f"providers.{pid} 含凭据面字段（凭据经子进程环境继承，禁入注册表）: {forbidden}"
