# @feature: FP-T07 llm api | @ci: python-coverage
"""诊断面注入开关——「单写者」语义的开关面（Tier1 共享件）。

收敛裁定（㉛ 报告 §3 / §8.5，ADR 2026-11-18 诊断面归属）：payload 落盘、
chunk 流动日志、速度统计、接收端点明细等**诊断面归网关**（文件名/内容契约
对端 = monitoring 与前端「LLM 请求」页）。单源后实现点从「两份代码」（网关
复制件有 / 适配面复制件无）变为「一份代码 + 开关」：

- **缺省关**：适配面（llm_core）进程不开启，诊断调用点零动作（零落盘、
  零双写者）；
- **网关显式开启**：llm_service 进程 on_load 声明网关身份（批 4 切换时接线），
  开启后诊断面行为与网关复制件现状逐点一致（payload 落盘仍受 SDK
  diagnostics_settings 的 ``payload_diag`` 开关二次门控——用户侧旋钮不变）。

开关是进程级单态：sidecar 每进程一份模块实例，互不可见。注入式（装载方
显式声明）而非 env 旋钮：不新增 env 键登记面，进程身份由 on_load 一行
声明，「单写者」由缺省关保证（忘开 = 诊断缺席可见，不会反向造成双写）。
"""

from __future__ import annotations

__all__ = [
    "disable",
    "enable_gateway_diagnostics",
    "enabled",
]

_ENABLED = False


def enable_gateway_diagnostics() -> None:
    """声明本进程为网关（llm_service），开启全部诊断面调用点。

    幂等；仅在网关进程 on_load 调用。适配面进程**不得**调用——调用即违背
    「payload 落盘/速度统计仅网关进程产出」的归属裁定。
    """
    global _ENABLED  # noqa: PLW0603
    _ENABLED = True


def disable() -> None:
    """关闭诊断面（缺省态；测试复位与显式降级用）。幂等。"""
    global _ENABLED  # noqa: PLW0603
    _ENABLED = False


def enabled() -> bool:
    """当前进程诊断面是否开启（诊断调用点统一消费此判定）。"""
    return _ENABLED
