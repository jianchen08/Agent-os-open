"""插件接口与上下文的 re-export 路径——单一真源 = ``agentos_plugin_sdk.pipeline_types``。

``_libs.pipeline_base.plugin`` 是对外保留的导入路径，既有消费方零改动；
新代码直接 import SDK 真源。``find_plugin_config`` 即 SDK 版（入参类型
``dict[str, dict[str, Any]]``）。
"""

from agentos_plugin_sdk.pipeline_types import (
    ICorePlugin,
    IInputPlugin,
    IOutputPlugin,
    IPlugin,
    OutputResult,
    PluginContext,
    PluginResult,
    find_plugin_config,
)

__all__ = [
    "ICorePlugin",
    "IInputPlugin",
    "IOutputPlugin",
    "IPlugin",
    "OutputResult",
    "PluginContext",
    "PluginResult",
    "find_plugin_config",
]
