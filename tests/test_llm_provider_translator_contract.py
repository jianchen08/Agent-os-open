# @feature: FP-GATE LLM 流式退化循环守卫——via=plugin provider 流出路径契约 | @ci: python-coverage
"""via=plugin provider 的流出路径契约门禁：不得绕开共享翻译器。

设计真值：ADR 2026-11-07-llm-stream-repetition-guard。退化循环守卫的落点是
共享根协议翻译器 ``_llm_streaming.StreamTranslator``，不是网关的 chunk 回调——
``providers.<name>.via=plugin`` 的模型由 provider 插件**跨进程**跑自己的传输与
流循环时，网关根本看不到 chunk。合规的流出路径只有两条：

- **自持翻译器**：provider 插件用同一个翻译器出 DSH 事件，判定后读
  ``translator.stopped`` 自行收流；
- **聚合契约经网关重放**：插件一次返回整体结果 ``{status: "streamed", text,
  tool_calls, thinking_text, usage, finish_reason}``（ADR 2026-11-04），不产任何
  流事件；网关 ``plugin_response_replay`` 把它还原成归一 chunk 流喂给既有消费机，
  翻译器（含守卫）照常运行。重放行为的载体是
  ``plugins/shared/llm/test_plugin_provider_route.py``。

两条路以外的形态都会让**退化守卫与 DSH 8 事件协议同时失效**（且不会有任何运行时
报错——正是 2026-11-07 事故的失效形态）。故按 llm.yaml 反查：声明的 provider 类型
必须有对应插件目录，且实现源码落在这两条路之一。新增 provider 漏了就是 CI 红，
而不是运行时静默失守。
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO = Path(__file__).resolve().parent.parent
_LLM_YAML = _REPO / "config" / "plugins" / "llm" / "llm.yaml"
_PLUGINS_SHARED = _REPO / "plugins" / "shared"

#: 自持翻译器的源码证据（任一命中即视为经共享面出事件）
_TRANSLATOR_MARKERS = ("StreamTranslator", "_llm_streaming")
#: 聚合契约的源码证据：成功态字面量与思考通道键同时出现才算声明
_AGGREGATE_STATUS = re.compile(r"""["']status["']\s*:\s*["']streamed["']""")
_AGGREGATE_THINKING_KEY = re.compile(r"""["']thinking_text["']""")
#: 自造流事件的源码证据：DSH 8 事件里带块语义的事件类型字面量
_SELF_MADE_EVENT = re.compile(r"""["'](?:block_start|text_delta|reasoning_delta|tool_call_delta)["']""")
#: 非实现目录：契约由实现兑现，测试件与 venv / 缓存里的字面量不算声明
_NON_IMPLEMENTATION_DIRS = frozenset({".venv", "venv", "__pycache__", "tests"})

#: 两条路都不落的实现：没有任何契约证据
_NEITHER_PATH_BODY = "def complete_stream(params):\n    return {'text': 'ok'}\n"
#: 声明聚合契约的实现（字典字面量，单引号）
_AGGREGATED_BODY = (
    "def complete_stream(params):\n"
    "    return {'status': 'streamed', 'text': 'ok', 'tool_calls': [],\n"
    "            'thinking_text': None, 'usage': {}, 'finish_reason': 'stop'}\n"
)


def _plugin_providers(config: dict[str, Any]) -> list[tuple[str, str]]:
    """从 llm.yaml 提取 ``via=plugin`` 的 provider 声明 [(provider 名, provider_type)]。

    与 router_factory 同口径：``provider_type`` 缺省回落 provider 名，
    命名空间 = ``llm_provider.<provider_type>``。
    """
    out: list[tuple[str, str]] = []
    providers = config.get("providers") or {}
    if not isinstance(providers, dict):
        return out
    for name, conf in providers.items():
        if isinstance(conf, dict) and conf.get("via") == "plugin":
            out.append((str(name), str(conf.get("provider_type") or name)))
    return out


def _implementation_sources(plugin_dir: Path) -> list[str]:
    """插件的实现源码全文（测试件与 venv / 缓存目录不计）。"""
    sources: list[str] = []
    for root, dirs, files in os.walk(plugin_dir):
        dirs[:] = sorted(d for d in dirs if d not in _NON_IMPLEMENTATION_DIRS)
        sources.extend(
            (Path(root) / name).read_text(encoding="utf-8", errors="replace")
            for name in sorted(files)
            if name.endswith(".py") and not name.startswith("test_")
        )
    return sources


def _stream_path_violation(sources: list[str]) -> str | None:
    """单个 provider 插件的流出路径判据；合规返回 None，否则返回违规说明。"""
    if any(marker in source for source in sources for marker in _TRANSLATOR_MARKERS):
        return None
    declares_aggregate = any(_AGGREGATE_STATUS.search(source) for source in sources) and any(
        _AGGREGATE_THINKING_KEY.search(source) for source in sources
    )
    if not declares_aggregate:
        return (
            f"未引用共享翻译器（{' / '.join(_TRANSLATOR_MARKERS)}）也未声明聚合契约"
            '（status "streamed" + thinking_text）——绕开共享翻译器则退化循环守卫'
            "与 DSH 8 事件协议对该 provider 失效"
        )
    if any(_SELF_MADE_EVENT.search(source) for source in sources):
        return (
            "声明了聚合契约却自造流事件（实现源码里有 DSH 事件类型字面量）——"
            "自造通道不经共享翻译器，退化循环守卫对该 provider 失效"
        )
    return None


def _contract_violations(config: dict[str, Any], plugins_dir: Path) -> list[str]:
    """返回违规清单（空 = 全绿）。

    违规判据：声明了 via=plugin 但 (a) 对应插件目录不存在 / 无 Python 实现，
    (b) 实现源码两条合规路都不落，或 (c) 声明了聚合契约却自造流事件。
    """
    violations: list[str] = []
    for provider_name, provider_type in _plugin_providers(config):
        plugin_dir = plugins_dir / f"llm_provider_{provider_type}"
        if not plugin_dir.is_dir():
            violations.append(
                f"providers.{provider_name}: via=plugin 但插件目录缺失 "
                f"{plugin_dir.name}/（命名空间 llm_provider.{provider_type}）"
            )
            continue
        sources = _implementation_sources(plugin_dir)
        if not sources:
            violations.append(
                f"providers.{provider_name}: {plugin_dir.name}/ 无 Python 实现"
            )
            continue
        problem = _stream_path_violation(sources)
        if problem:
            violations.append(f"providers.{provider_name}: {plugin_dir.name}/ {problem}")
    return violations


def _write_plugin(plugins_dir: Path, body: str, extra: dict[str, str] | None = None) -> None:
    """在临时 plugins 目录落一个 dsh provider 插件；extra = 旁证文件（相对路径 → 内容）。"""
    plugin_dir = plugins_dir / "llm_provider_dsh"
    plugin_dir.mkdir()
    (plugin_dir / "plugin.py").write_text(body, encoding="utf-8")
    for rel, content in (extra or {}).items():
        path = plugin_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def test_real_config_providers_are_conformant() -> None:
    """真实配置面：所有 via=plugin provider 的流出路径都合规。"""
    assert _LLM_YAML.is_file(), f"llm 配置缺失: {_LLM_YAML}"
    config = yaml.safe_load(_LLM_YAML.read_text(encoding="utf-8")) or {}

    assert _contract_violations(config, _PLUGINS_SHARED) == []


def test_gate_flags_missing_plugin_dir(tmp_path: Path) -> None:
    """负控制：声明了 via=plugin 但插件目录不存在 → 逐条可辨。"""
    config = {"providers": {"dsh": {"via": "plugin", "type": "openai"}}}

    violations = _contract_violations(config, tmp_path)

    assert len(violations) == 1
    assert "dsh" in violations[0]
    assert "插件目录缺失" in violations[0]


@pytest.mark.parametrize(
    "body",
    [
        _NEITHER_PATH_BODY,
        "EVENT = {'status': 'streamed'}\n",
        "def f(params):\n    return params.get('thinking_text')\n",
    ],
    ids=["no-evidence", "status-only", "thinking-key-only"],
)
def test_gate_flags_provider_without_translator(tmp_path: Path, body: str) -> None:
    """负控制：插件在但两条合规路都不落——不引共享翻译器，聚合契约证据也不齐 → 红。"""
    _write_plugin(tmp_path, body)
    config = {"providers": {"dsh": {"via": "plugin"}}}

    violations = _contract_violations(config, tmp_path)

    assert len(violations) == 1
    assert "未引用共享翻译器" in violations[0]


@pytest.mark.parametrize(
    "body",
    [
        _AGGREGATED_BODY,
        (
            'def complete_stream(params):\n    return {"status": "streamed", "text": "ok",\n'
            '            "thinking_text": None}\n'
        ),
    ],
    ids=["dict-literal", "json-style"],
)
def test_gate_accepts_aggregated_contract_provider(tmp_path: Path, body: str) -> None:
    """正控制：声明聚合契约且不自造事件的 provider 插件 → 绿（不误伤合规实现）。"""
    _write_plugin(tmp_path, body)
    config = {"providers": {"dsh": {"via": "plugin"}}}

    assert _contract_violations(config, tmp_path) == []


@pytest.mark.parametrize("event", ["block_start", "text_delta", "reasoning_delta", "tool_call_delta"])
def test_gate_flags_aggregated_provider_that_emits_own_events(tmp_path: Path, event: str) -> None:
    """负控制：声明了聚合契约却自造 DSH 流事件 → 红（自造通道不经共享翻译器）。"""
    _write_plugin(tmp_path, _AGGREGATED_BODY + f"EVENT = '{event}'\n")
    config = {"providers": {"dsh": {"via": "plugin"}}}

    violations = _contract_violations(config, tmp_path)

    assert len(violations) == 1
    assert "自造流事件" in violations[0]


@pytest.mark.parametrize(
    "evidence",
    ["tests/test_contract.py", "test_contract.py", ".venv/site-packages/pkg/mod.py"],
)
def test_gate_ignores_non_implementation_contract_evidence(tmp_path: Path, evidence: str) -> None:
    """负控制：聚合契约字面量只出现在测试件 / venv 里，实现本身两条路都不落 → 仍红。"""
    _write_plugin(tmp_path, _NEITHER_PATH_BODY, extra={evidence: _AGGREGATED_BODY})
    config = {"providers": {"dsh": {"via": "plugin"}}}

    violations = _contract_violations(config, tmp_path)

    assert len(violations) == 1
    assert "未引用共享翻译器" in violations[0]


def test_gate_accepts_translator_based_provider(tmp_path: Path) -> None:
    """正控制：引用共享翻译器的 provider 插件 → 绿（不误伤合规实现）。"""
    _write_plugin(tmp_path, "from _llm_streaming import StreamTranslator\n")
    config = {"providers": {"dsh": {"via": "plugin"}}}

    assert _contract_violations(config, tmp_path) == []


def test_gate_ignores_config_face_providers(tmp_path: Path) -> None:
    """未声明 via=plugin 的配置面 provider 不进门禁（37 家零迁移面）。"""
    config = {"providers": {"cpa_gateway": {"type": "openai", "api_base": "http://x"}}}

    assert _contract_violations(config, tmp_path) == []


if __name__ == "__main__":  # pragma: no cover - 手工排查入口
    _cfg = yaml.safe_load(_LLM_YAML.read_text(encoding="utf-8")) or {}
    _bad = _contract_violations(_cfg, _PLUGINS_SHARED)
    print(f"via=plugin providers: {_plugin_providers(_cfg)}")
    print("violations:", _bad or "none")
    pytest.main([__file__, "-q"])
