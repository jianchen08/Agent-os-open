# @feature: FP-EXTAGENT | @vision: V2 全能闭环 | @ci: python-coverage
"""FP-EXTAGENT AC-1a 注册即接入——纯配置接入通道契约。

任一 ACP registry 认证 agent 的启动定义（command + args 照抄 registry 条目）
加入 scripts/providers.toml `[providers.<id>]` 分节（backend="acp"）后：
注册表加载成功且该家出现在可派发集合。本文件只经插件公共接口
（acp_registry.load_registry_file / acp_pool._pick_provider）执法——不
import 任何内核模块，即"内核与派发引擎零代码改动"的结构性证据。

参数化输入取自 ACP registry 条目形态（extagent_batch 单源），不限定具体
家数；另以合成条目（清单外新 id）验证通道对任意未来 registry 条目同样
成立（泛化性：机制通吃全集，不靠清单枚举拟合）。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from acp_pool import _pick_provider
from acp_registry import load_registry_file
from extagent_batch import FIRST_BATCH_IDS, FIRST_BATCH_PROVIDERS

pytestmark = pytest.mark.unit

_SHIPPED_TOML = Path(__file__).resolve().parents[1] / "scripts" / "providers.toml"


@pytest.mark.parametrize("pid", FIRST_BATCH_IDS)
def test_batch_entry_registered_and_dispatchable(pid: str) -> None:
    """清单内每家：真仓 providers.toml 在册 + 可被派发面选中（注册即接入）。"""
    registry = load_registry_file(_SHIPPED_TOML)

    spec = _pick_provider(registry, pid)

    assert spec.backend == "acp"  # registry 全集为原生 ACP 形态（零适配器通道）
    assert spec.command == FIRST_BATCH_PROVIDERS[pid]["command"]
    assert list(spec.args) == FIRST_BATCH_PROVIDERS[pid]["args"]  # 启动定义照抄 registry 条目


def test_batch_registration_keeps_existing_pool_intact() -> None:
    """九家加入后整表仍 fail-closed 可加载：清单全集在册，M0/M1 现役两家不被挤掉。"""
    registry = load_registry_file(_SHIPPED_TOML)

    assert set(FIRST_BATCH_IDS) <= set(registry)
    assert {"opencode", "zcode"} <= set(registry)


def test_any_registry_entry_registration_requires_zero_kernel_change(tmp_path: Path) -> None:
    """泛化性：清单外任一 registry 条目形态加入注册表同样即接（通道契约对全集成立）。

    以合成家（不在清单、不在真仓）验证——机制通吃任意未来接入，禁清单枚举拟合。
    """
    assert "acme-future-agent" not in load_registry_file(_SHIPPED_TOML)
    toml_text = _SHIPPED_TOML.read_text(encoding="utf-8") + (
        "\n[providers.acme-future-agent]\n"
        'name = "Acme Future Agent"\n'
        'command = "npx"\n'
        'args = ["-y", "@acme/future-agent", "--acp"]\n'
        'backend = "acp"\n'
        'strength = "unverified"\n'
    )
    target = tmp_path / "providers.toml"
    target.write_text(toml_text, encoding="utf-8")

    registry = load_registry_file(target)

    assert _pick_provider(registry, "acme-future-agent").backend == "acp"
