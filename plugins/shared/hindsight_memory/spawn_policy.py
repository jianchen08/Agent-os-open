#!/usr/bin/env python3
"""hindsight spawn 前端口清障判定——纯函数面（零 I/O）。

「孤儿判定收窄」裁定（2026-12-11 用户裁定，perf Q6）：端口占用者只有能证明是
**本安装面自己拉起过的**（spawn 记录命中）才允许清掉；其余一律不清，按既有
「被无关活进程占用 → fail-fast、不静默换端口」处理。背景：开发版与装机版默认
实例名同为 hindsight、默认 API 端口同为 8420，旧判定（cmdline 含
hindsight_api.main 即孤儿）会把装机版生产 API 当孤儿杀掉（API 优雅退出还会停掉
它连的 pg0 实例），违反「装机/开发版严禁运行时耦合」。

身份载体（win32 跳板/真身结构下的跨进程重启判据）：

- 本安装面每次 spawn 时生成一次性 token（uuid4，经 **Popen env** 注入——上游
  API 不认识该键、惰性忽略；不走命令行参数以免 argparse 拒识），并把 token 落
  **本面数据目录**的 spawn 记录注册表（server.py 读写，本模块只定义条目形态与
  判定谓词）；
- win32 上 Popen 拿到的 pid 是 venv 跳板（uv cpython launcher），真正监听端口
  的是跳板 spawn 出来的真身（base 解释器，经父子创建原子入 Job）——pid 与
  cmdline[0]（base 解释器路径）都不可作判据；**env 随父子继承**，真身进程环境
  里的 token 与注册表对账才是本面身份（psutil environ 读取在 server.py 调用方）；
- 占用者命中判定三要件：token 相等 + 记录端口一致 + cmdline 仍是
  hindsight_api.main（纵深防御：token 之外再核进程形态）；
- token 是安装面身份的精确载体：dev 与装机各自注册表里的 token 不同，天然
  隔离；token 随进程消亡，不怕 PID 复用；
- 判不命中（token 不同 / env 读不到 / 无记录）→ 不清 fail-fast。

代价（裁定已接受）：旧版本遗留、无 token 的真孤儿不再自动清，须人工处置；
旧形态注册表条目（无 token 键）读入即跳过，同按无记录处理。

本模块零 I/O：不 import subprocess / psutil / socket，不做任何文件/网络/进程
访问——占用者信息（cmdline、env token）与本安装面记录由调用方（server.py）
取好后传入；本模块亦不做 token 生成（uuid 由调用方持有并写入 env 与注册表）。

[来源: plugins/shared/hindsight_memory/server.py _pre_clean_port（Q6 收窄判定）]
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

# 判定结论（消费方按结论分支：OWN_ORPHAN → 清；其余 → fail-fast，文案区分面）
VERDICT_OWN_ORPHAN = "own-orphan"
VERDICT_FOREIGN_HINDSIGHT = "foreign-hindsight"
VERDICT_UNRELATED = "unrelated"

# 占用者被认定为 hindsight-api 进程的命令行词元（spawn 命令 ``python -m hindsight_api.main``）
API_MODULE_TOKEN = "hindsight_api.main"

# spawn 记录保留条数上限（单安装面累计 spawn 次数有限；截尾防注册文件无界增长）
SPAWN_RECORD_CAP_DEFAULT = 16


@dataclass(frozen=True)
class SpawnRecord:
    """本安装面一次 spawn 的持久身份（spawn 记录注册表的条目形态）。

    token 是唯一判定键（dev 与装机天然不同；随进程消亡，不怕 PID 复用）。
    venv_python 不参与判定，只作排查信息（记 spawn 用的辅助 venv 解释器）；
    旧形态条目的 pid 已废弃——win32 上那是 venv 跳板 pid，与监听真身无关。
    """

    token: str
    port: int
    venv_python: str
    spawned_at: str  # UTC ISO8601（排查用，不参与判定）

    def to_dict(self) -> dict[str, Any]:
        """注册表落盘形态（plain types，json 直写）。"""
        return {
            "token": self.token,
            "port": self.port,
            "venv_python": self.venv_python,
            "spawned_at": self.spawned_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SpawnRecord | None:
        """容忍形态解析：缺键/非法形态返回 None（调用方跳过该条，不抛）。

        缺/空 token 的条目（含旧形态 pid 条目）一律跳过——过渡期旧记录等同
        无记录，对占用者按非自起 fail-fast（裁定接受口径）。
        """
        try:
            token = str(raw["token"])
            port = int(raw["port"])
            venv_python = str(raw.get("venv_python", ""))
            spawned_at = str(raw.get("spawned_at", ""))
        except (KeyError, TypeError, ValueError):
            return None
        if not token or not port:
            return None
        return cls(token=token, port=port, venv_python=venv_python, spawned_at=spawned_at)


def record_matches_occupant(record: SpawnRecord, occupant_cmdline: Sequence[str], occupant_token: str | None, port: int) -> bool:
    """单条 spawn 记录与端口占用者的匹配谓词（三要件全过才算「本面拉起过」）。

    occupant_token 是调用方从占用者进程环境读出的 spawn token（真身继承跳板
    env；读不到为 None → 不命中，按未知占用者契约 fail-fast 不清）。
    """
    if not occupant_token or record.token != occupant_token:
        return False
    if record.port != port:
        return False
    if not occupant_cmdline:
        return False
    return any(API_MODULE_TOKEN in part for part in occupant_cmdline)


def classify_port_occupant(
    occupant_cmdline: Sequence[str],
    occupant_token: str | None,
    port: int,
    own_records: Sequence[SpawnRecord],
) -> str:
    """端口占用者判定（纯函数）：返回 VERDICT_* 三值之一。

    own_records = 本安装面 spawn 记录注册表内容（调用方已从本面数据目录读出）。
    """
    if any(record_matches_occupant(rec, occupant_cmdline, occupant_token, port) for rec in own_records):
        return VERDICT_OWN_ORPHAN
    if not occupant_cmdline:
        # 未知占用者（cmdline 不可得）：按既有契约按无关占用 fail-fast，不清
        return VERDICT_UNRELATED
    if any(API_MODULE_TOKEN in part for part in occupant_cmdline):
        # hindsight-api 但 token 无命中（另一安装面 / env 不可读 / 无记录）：不清
        return VERDICT_FOREIGN_HINDSIGHT
    return VERDICT_UNRELATED


def fail_fast_reason(verdict: str, port: int, pid: int, cmdline: Sequence[str]) -> str:
    """fail-fast 报错文案（一眼区分「别的安装面占口」与「无关活进程」）。"""
    if verdict == VERDICT_FOREIGN_HINDSIGHT:
        return (
            f"[hindsight] 端口 {port} 被另一安装面的 hindsight-api 占用（PID={pid}，"
            f"spawn token 无命中或占用者环境不可读，cmdline={list(cmdline)}）——按 "
            "2026-12-11 裁定不跨安装面清障（装机/开发版严禁运行时耦合），拒绝 spawn "
            "不静默换端口；若确认是本面无 token 记录的遗留孤儿请人工处置后重试"
        )
    return (
        f"[hindsight] 端口 {port} 被无关活进程占用 PID={pid} cmdline={list(cmdline)}——"
        "按 fail-fast 拒绝 spawn（不静默换端口）；请人工处置占用者后重试"
    )


def prune_spawn_records(records: Sequence[SpawnRecord], cap: int = SPAWN_RECORD_CAP_DEFAULT) -> list[SpawnRecord]:
    """保留最近 cap 条 spawn 记录（注册表追加序即时间序，按写入顺序截尾）。"""
    if cap <= 0:
        return list(records)
    return list(records[-cap:])
