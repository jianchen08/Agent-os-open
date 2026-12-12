#!/usr/bin/env python3
"""Resource Merge 工具 MCP 服务端——接口适配层。"""
from __future__ import annotations

import os
import sys
from typing import Any

sys.path.insert(0, os.path.dirname(__file__))

from agentos_plugin_sdk import AgentOSPlugin  # noqa: E402

plugin = AgentOSPlugin("resource_merge_tool")

_rm_tool_cls: Any = None


def _load_resource_merge_tool() -> Any:
    """显式按文件路径加载本目录 tool.py 的 ResourceMergeTool。

    合宿平铺 sys.path 下裸名 ``tool`` 被多个成员的同名模块争用（部分成员在
    exec 期绑定，静息态槽位是异成员模块），handler 内裸名 import 运行期会
    命中他人实现。exec 期间临时把本目录置顶 sys.path，保证 tool.py 内部的
    裸名依赖同样命中本目录；加载结果模块级缓存。
    """
    global _rm_tool_cls
    if _rm_tool_cls is not None:
        return _rm_tool_cls
    import importlib.util

    here = os.path.dirname(__file__)
    sys.path.insert(0, here)
    try:
        spec = importlib.util.spec_from_file_location(
            "resource_merge_tool_impl", os.path.join(here, "tool.py")
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules["resource_merge_tool_impl"] = mod
        spec.loader.exec_module(mod)
    finally:
        while here in sys.path:
            sys.path.remove(here)
    _rm_tool_cls = mod.ResourceMergeTool
    return _rm_tool_cls


@plugin.tool(
    name="resource_merge",
    schema={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "prepare", "merge", "rollback",
                    "git_status", "git_commit", "git_diff", "git_log",
                    "git_merge_abort", "cleanup",
                ],
            },
            "workspace": {"type": "string", "description": "工作空间目录（绝对路径或相对项目根）"},
            "target_files": {
                "type": "array",
                "items": {"type": "string"},
                "description": "merge：限定合并范围的文件（相对 workspace）；缺省取全部变更",
            },
            "target_dir": {"type": "string", "description": "merge：合并目标目录；缺省项目根"},
            "message": {"type": "string", "description": "git_commit：提交消息"},
            "checkpoint_id": {"type": "string", "description": "merge（copy）的 diff 基线：只合并该 commit 到 HEAD 已提交的变更；缺省与 HEAD 比（含未提交改动）；rollback 不用"},
            "merge_strategy": {
                "type": "string",
                "enum": ["copy", "git_merge", "git_merge_no_ff"],
                "default": "copy",
                "description": "merge：copy=逐文件复制到 target_dir；git_merge/git_merge_no_ff=合进主仓库（需已 prepare，冲突自动中止并报冲突文件）",
            },
        },
        "required": ["action", "workspace"],
    },
    description=(
        "worktree 工作空间：prepare 建分支工作区 / merge 合并回目标目录 / "
        "rollback 丢弃未提交改动与未跟踪文件 / cleanup 移除 worktree 与分支；"
        "git_status/git_diff/git_log 只读，git_commit 提交全部变更，git_merge_abort 中止主仓库 merge。"
        "通常系统自动调用，手动主要用 git_diff、rollback。"
    ),
)
async def resource_merge(**kwargs: dict[str, Any]) -> dict[str, Any]:
    """资源合并与回滚。"""
    merge = _load_resource_merge_tool()()
    result = await merge.execute(kwargs)
    if result.success:
        return result.output
    return {"success": False, "error": result.error}


if __name__ == "__main__":
    plugin.run()
