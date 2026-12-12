//! 垫片：上游的 `tools::router` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - tools 经 router::ToolRouter
//!
//! 上游是工具路由（按名字分派处理器）。本仓工具面由插件承载；垫片只保留
//! 「该工具是否注册」的查询形态（shell 快照预热据此决定是否启动）。

use codex_tools::ToolName;

#[derive(Debug, Default)]
pub struct ToolRouter;

impl ToolRouter {
    pub fn registered_tool(&self, _name: &ToolName) -> Option<()> {
        None
    }
}
