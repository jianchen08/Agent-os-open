# @feature: FP-0.2.spill_guard bash 工具面 | @ci: plugins-coverage
"""磁盘降级路径的 owner 第二段校验（tool._log_result_from_disk → _check_owner）。

定位契约（ADR 2026-11-25）：命令引用命中「活跃条目 / 已收尾登记」时
read_log 不看 owner 入参——这条路径上拒绝跨会话读取的唯一依据，是读回
日志头 owner 后工具层的第二段 _check_owner 比对。本文件钉死它的两个
定位分支都必须拒绝伪造 owner 的句柄：

1. 已收尾登记分支：条目退表、登记在场，伪造 owner（会话键碰撞形态，
   "sess/a" 与 "sess a" 归一后同落一个目录）→ PROCESS_FORBIDDEN；
2. 规则路径分支（sidecar 重启同构，登记为空）：伪造 owner 经落点规则
   推导命中同一份文件 → 同样被日志头 owner 比对拒绝；
3. 对照组：完全异会话的伪造（落点目录不同）→ LOG_FILE_NOT_FOUND，
   读不到任何内容（不是 forbidden 是因为规则路径先定位不到）。

确定性：复用验收基座的 OS spawn/击杀桩（事件驱动收尾，不睡真实时间）。
"""

from __future__ import annotations

import pytest
from test_accept_log_identity_vf import _inputs, _restart, _spawn
from tool import ToolResult, decode_handle, encode_handle

pytestmark = pytest.mark.unit


async def _forged_handle(rig, victim_owner: str, forger_owner: str) -> tuple[str, str]:
    """登记一条已收尾命令并按伪造者身份编造句柄，返回 (受害句柄, 伪造句柄)。"""
    victim = await _spawn(rig, "OUT-VICTIM", victim_owner, code=0)
    victim_id = decode_handle(victim.handle)
    assert victim_id is not None, "前置：受害命令的句柄应可解码"
    forged = encode_handle(victim_id.pid, forger_owner, victim_id.run_id)
    return victim.handle, forged


def _assert_forbidden(result: ToolResult, where: str) -> None:
    assert result is not None, f"{where}：磁盘降级路径不应返回 None"
    assert not result.success, f"{where}：伪造 owner 的句柄读到了日志"
    assert result.error_code == "PROCESS_FORBIDDEN", f"{where}：拒绝码不符：{result.error_code}"


async def test_forged_owner_rejected_on_registered_disk_path(rig) -> None:
    """分支 1（已收尾登记在场）：命令引用即定位键，owner 入参不参与定位——
    唯一防线是日志头 owner 比对，伪造 owner（过第一段校验）必须在此被拒。"""
    victim_handle, forged = await _forged_handle(rig, "sess/a", "sess a")

    # 正例对照：同身份凭句柄走磁盘路径读回自己（证明拒绝不是文件不可读）
    ok = await rig.tool.read_log(_inputs(rig, "sess/a", handle=victim_handle))
    assert ok.success, ok.error
    assert ok.metadata["source"] == "file", "前置：条目已退表，应走磁盘路径"
    assert "OUT-VICTIM" in str(ok.output["output"])

    _assert_forbidden(await rig.tool.read_log(_inputs(rig, "sess a", handle=forged)), "登记分支")


async def test_forged_owner_rejected_on_rule_path_after_restart(rig) -> None:
    """分支 2（sidecar 重启同构，登记为空）：伪造 owner 的落点规则推导命中同一份
    文件（会话键归一碰撞），仍必须被日志头 owner 比对拒绝。"""
    victim_handle, forged = await _forged_handle(rig, "sess/a", "sess a")
    await _restart(rig)
    assert rig.tool.process_manager.active_processes == {}, "前置：重启后进程表为空"

    # 正例对照：重启后正确身份凭规则路径仍读回自己
    ok = await rig.tool.read_log(_inputs(rig, "sess/a", handle=victim_handle))
    assert ok.success, ok.error
    assert ok.metadata["source"] == "file"

    _assert_forbidden(await rig.tool.read_log(_inputs(rig, "sess a", handle=forged)), "规则路径分支")


async def test_forged_owner_from_foreign_session_finds_nothing(rig) -> None:
    """对照组（区分输入）：完全异会话的伪造——落点目录不同，规则路径定位不到
    文件，返回 LOG_FILE_NOT_FOUND 而非任何日志内容。"""
    victim_handle, forged = await _forged_handle(rig, "sess/a", "sess-b")
    await _restart(rig)

    rejected = await rig.tool.read_log(_inputs(rig, "sess-b", handle=forged))
    assert not rejected.success, "异会话伪造的句柄读到了日志"
    assert rejected.error_code == "LOG_FILE_NOT_FOUND", rejected.error_code
