"""任务标识与继承源解析纯函数（task_submit 的 id/继承解析簇）。

无 I/O 纯函数：短 id ↔ 全 id 映射、继承源参数解析、继承拓扑提示归一。
submit_tool re-import 同名符号——调用点运行时经 submit_tool 模块全局解析，
调用方与测试的 patch 面不受本模块影响。
"""

from __future__ import annotations

from typing import Any


def _inherit_topology_hint(ws_meta: dict[str, Any]) -> str:
    """继承坐标的拓扑提示（execution_context.workspace.mode 用）。

    坐标本体整份复制（源 mode 一字不改）；此处只给执行上下文的拓扑提示：
    worktree 源 → worktree，其余（plain/shared）→ plain。
    """
    return "worktree" if str(ws_meta.get("mode") or "") == "worktree" else "plain"


def _short_id(full_id: str) -> str:
    """全 id → 短 id（LLM 展示用，12 位；短 id 原样返回）。"""
    if not full_id:
        return full_id
    return full_id[:12]


async def _resolve_short_id(rows: list[dict[str, Any]] | None, candidate: str) -> str:
    """短 id → 全 id（state 聚合前缀唯一解析；精确命中原样；歧义返回 AMBIGUOUS:<id>）。

    规则：
    1. 精确命中（pipeline_id / task.owned.<id>）→ 原样；
    2. 候选 ≤12 位 → 前缀匹配（pipeline_id + task.owned.<id>）；
       唯一命中返回全 id，多命中返回 `AMBIGUOUS:<candidate>`，无命中原样。
    """
    if not candidate:
        return candidate
    for row in rows or []:
        if str(row.get("pipeline_id") or "") == candidate:
            return candidate
        if any(str(k).startswith(f"task.owned.{candidate}.") for k in row):
            return candidate
    if len(candidate) <= 12:
        hits: list[str] = []
        for row in rows or []:
            pid = str(row.get("pipeline_id") or "")
            if pid.startswith(candidate):
                hits.append(pid)
            for k in row:
                ks = str(k)
                if ks.startswith("task.owned."):
                    owned_id = ks[len("task.owned.") :].split(".", 1)[0]
                    if owned_id.startswith(candidate) and owned_id not in hits:
                        hits.append(owned_id)
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            return f"AMBIGUOUS:{candidate}"
    return candidate


def _inherit_source_id(inp: dict[str, Any]) -> str:
    """继承源任务 ID（扁平 inherit_from 优先；旧式嵌套 inherit.from 同口径）。

    只承载一个源任务 ID——任务 ID 由系统生成（工具返回值与失败通知给出），
    agent 不自选坐标对象。
    """
    direct = str(inp.get("inherit_from") or "").strip()
    if direct:
        return direct
    cfg = inp.get("inherit")
    if isinstance(cfg, dict):
        return str(cfg.get("from") or "").strip()
    return ""


def _retired_inherit_mode_given(inp: dict[str, Any]) -> bool:
    """inherit_mode 是否被显式传入（该参数已撤下——pipe 是空壳，上下文按
    「重新开始即重新开始」不进该字段）。

    命中只留 WARN 不报错：旧调用方仍在传该键，而新语义（inherit_from 单参数
    = 接续工作空间）已覆盖其唯一有效意图（继承文件），报错会打断在跑的
    面板续写路径却不带来额外正确性。
    """
    if inp.get("inherit_mode"):
        return True
    cfg = inp.get("inherit")
    return isinstance(cfg, dict) and bool(cfg.get("mode"))
