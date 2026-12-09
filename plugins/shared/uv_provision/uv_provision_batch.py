#!/usr/bin/env python3
# @feature: FP-0.2.一 插件协议 venv 供给归层 uv 插件（刀5 供给归一+启动屏障） | @ci: python-coverage
"""装机首启 venv 供给批量触发器（electron boot 屏障的消费端）。

electron 在拉起内核**之前**同步运行本文件（stdlib-only，包内 prereqs/python
可直接解释，零 venv 依赖）：按插件清单逐个调 [`ProvisionService.provision`]——
即 `uv_provision.provision` 服务的本体方法，服务面与批量面共用同一供给主体
（ADR 2026-11-28-plugin-uv-provision-decouple-kernel D1：构建动作只发生在
uv_provision 内，electron 零 uv/venv 构建逻辑）。供给完成后 electron 才
spawn 内核（启动屏障：G2 首 spawning 跑在 venv 就绪之后，消灭刀4 实测的
首启竞态窗——合宿双组熔断 + 13 件 awaiting + 窗内 502）。

形态假设（任务书授权「形态自定最简可用」，逐条标注）：
1. **批量面直调 ProvisionService 方法而非经内核 HTTP 服务通道**——内核未起时
   插件 sidecar 不可达（uv_provision 自身 venv 也尚未供给，鸡生蛋）；屏障
   语义要求供给先于内核 spawn，故 electron 以子进程形态触发同一供给代码。
   服务面（uv_provision.provision）保留：运行期补供给与前端诊断继续走服务
   通道。供给结果（built/hit/skip/shared_host_ok/noop/failed）两版同构。
2. **目标声明派生**见 [`uv_provision_core.derive_provision_decl`]：manifest
   显式 `provision` 字段优先；缺省按既有事实派生（host_group→shared-host、
   pyproject+uv.lock→uv、其余零动作、_host 恒 uv）。内核 manifest 结构
   deny_unknown_fields 且刀5 禁碰 kernel/，manifest 暂不能携带该字段；内核
   增补后显式声明自动接管，本派生零改动退役。

用法：`python uv_provision_batch.py --plugins-dir <dir> [--only <id>]...`
输出：stdout 单个 JSON 汇总（stderr=供给日志，INFO 起可见）；全部成功
exit 0，任一 failed exit 1（electron 据此留痕但不阻断降级路径）。
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from uv_provision_core import (  # noqa: E402
    PROVISION_SHARED_HOST,
    PROVISION_UV,
    ProvisionService,
    enumerate_provision_targets,
)

logger = logging.getLogger("uv_provision_batch")

# 单插件供给认得的 outcome（与 plugin.json output_schema 同源；未知取值归入
# other 计数，不让汇总面漏账）。skip=增量判定命中（健康+指纹一致零动作，
# 2026-12-08 用户裁定：不全盘重建）。
KNOWN_OUTCOMES = (
    "built",
    "hit",
    "skip",
    "noop",
    "shared_host_ok",
    "failed",
)


class ProvisionCallable(Protocol):
    """批量面消费的供给接口（结构化类型：ProvisionService 与测试替身同型）。"""

    def provision(
        self,
        plugin_id: str,
        plugin_dir: Path,
        *,
        decl_override: str | None = None,
    ) -> dict: ...


def run_batch(
    plugins_dir: Path,
    *,
    only: list[str] | None = None,
    service: ProvisionCallable | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict:
    """批量供给主流程：枚举 → 逐个 provision → 汇总。纯逻辑可注入测试。

    `only` 非空时只供给点名插件（ revival 巡检单点补供给用），顺序约束
    （_host 先于 shared-host 校验）在点名单内仍成立。
    """
    started = clock()
    svc: ProvisionCallable = service if service is not None else ProvisionService()
    targets = enumerate_provision_targets(plugins_dir)
    if only:
        wanted = set(only)
        targets = [t for t in targets if t[0] in wanted]

    results: list[dict] = []
    for plugin_id, plugin_dir, decl in targets:
        if decl is None:
            # 零动作目标不进服务调用（stdlib-only 零动作语义等价，省一遍
            # manifest 重读）；汇总面显式计数，不静默漏账。
            results.append({"plugin_id": plugin_id, "decl": None, "outcome": "noop"})
            continue
        if decl == PROVISION_SHARED_HOST and plugin_id != "_host":
            # 合宿成员免建：_host 供结完成后只校验（ProvisionService 的
            # shared-host 语义：永不单独建）。校验失败（共享 venv 缺失）=
            # 结构化 failed，不阻断其余目标。
            logger.info("uv_provision_batch: %s 合宿成员校验（免建）", plugin_id)
        elif decl != PROVISION_UV:
            # 未知声明值：原样交服务面按失败语义上报（不许派生层吞）
            logger.warning(
                "uv_provision_batch: %s 声明值未知 %r（允许: %s | %s）",
                plugin_id,
                decl,
                PROVISION_UV,
                PROVISION_SHARED_HOST,
            )
        result = svc.provision(plugin_id, plugin_dir, decl_override=decl)
        results.append({"plugin_id": plugin_id, "decl": decl, **result})

    summary: dict[str, int] = {key: 0 for key in KNOWN_OUTCOMES}
    summary["other"] = 0
    for item in results:
        outcome = item.get("outcome")
        key = outcome if outcome in summary else "other"
        summary[key] += 1
    failed = [
        {"plugin_id": item["plugin_id"], "error": item.get("error", "供给失败")}
        for item in results
        if item.get("outcome") == "failed"
    ]
    return {
        "plugins_dir": str(plugins_dir),
        "target_count": len(targets),
        "summary": summary,
        "failed": failed,
        "results": results,
        "duration_secs": round(clock() - started, 3),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="插件 venv 供给批量触发器（uv_provision 唯一供给主体的 CLI 面）"
    )
    parser.add_argument("--plugins-dir", required=True, help="插件根目录（plugins/shared）")
    parser.add_argument(
        "--only",
        action="append",
        default=None,
        help="只供给点名插件 id（可重复；缺省全量）",
    )
    args = parser.parse_args(argv)

    # 管道形态下 Python 缺省用 locale 编码（Windows=GBK），electron 侧按
    # UTF-8 解码必炸——两侧显式钉 UTF-8（JSON 汇总与供给日志同一契约）。
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8")
    # 供给日志走 stderr（INFO 起，进度可见）；stdout 只承载 JSON 汇总，
    # electron 两侧分管道消费。
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    report = run_batch(Path(args.plugins_dir), only=args.only)
    json.dump(report, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    sys.stdout.flush()
    return 0 if not report["failed"] else 1


if __name__ == "__main__":
    sys.exit(main())
