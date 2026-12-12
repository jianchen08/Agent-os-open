"""task_submit 的 project.* 服务消费面（T6a：登记簿读面收口项目域主 project_manager）。

自 submit_tool.py 按职责拆出（文件长度闸）；submit_tool 模块裸名再导出本模块
符号——server.py 注入、TaskSubmitTool 调用方与 tests 都经 submit_tool 模块属性取用。
"""

import logging
from typing import Any

from agentos_plugin_sdk import ToolExecutionResult, create_failure_result

logger = logging.getLogger(__name__)

# ── project.* 服务消费面（T6a：登记簿读面收口项目域主 project_manager）──
#
# 注入约定照 set_chat_sender 族：server.py on_load 注入 async (method, args)
# -> dict 调用方（capability handle 直连 provides namespace=project）；
# 未注入/调用失败/返回非 dict → ProjectServiceUnavailable 上抛 → 调用方
# fail-closed 落失败信封（禁止静默放行——plan 态闸/项目归属解析不可降级）。

_project_service: Any = None


class ProjectServiceUnavailable(RuntimeError):
    """project.* 服务未注入/调用失败（消费方 fail-closed 信号）。"""


def set_project_service(caller: Any) -> None:
    """注入 project.* 服务调用方（server.py on_load 调用）。

    约定签名：``async caller(method: str, args: dict) -> dict``（短方法名，
    ns 由 get_capability("project") 承载；provider 返回裸 dict，失败经
    ``error`` 键表达）。
    """
    global _project_service  # noqa: PLW0603
    _project_service = caller
    logger.info("[TaskSubmit] project.* 服务调用方已注入（project_manager）")


async def _project_call(method: str, args: dict[str, Any]) -> dict[str, Any]:
    """project.<method> 统一调用点（未注入/异常/非 dict 信封统一翻译）。"""
    if _project_service is None:
        raise ProjectServiceUnavailable("project service caller not injected")
    try:
        result = await _project_service(method, args)
    except Exception as exc:
        raise ProjectServiceUnavailable(f"project.{method} failed: {exc}") from exc
    if not isinstance(result, dict):
        raise ProjectServiceUnavailable(f"project.{method} returned non-dict payload")
    return result


def _project_unavailable_fail(exc: Exception) -> ToolExecutionResult:
    """服务不可用统一失败信封（登记簿读面不可降级，明确报错不静默）。"""
    return create_failure_result(
        error=f"项目登记服务不可用: {exc}",
        error_code="PROJECT_SERVICE_UNAVAILABLE",
    )
