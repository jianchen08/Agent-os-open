# @feature: FP-EXTAGENT | @vision: V2 全能闭环 | @ci: python-coverage
"""FP-EXTAGENT AC-3b 附项守卫——插件 manifest 无 LLM 工具入口。

`capabilities.tools` 恒为空数组：插件一旦声明工具入口，任何 agent 即可在
任务链之外发起外部派发——「没有那个入口」这个形状比任何纪律都硬。
[来源: docs/req/M-AGENTS/FP-EXTAGENT/design.md §4.2 治理面]
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parents[1]


def test_manifest_capabilities_tools_is_empty_array() -> None:
    manifest = json.loads((_PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))

    assert manifest["capabilities"]["tools"] == []
