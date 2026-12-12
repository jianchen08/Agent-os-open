//! 垫片：上游的 `codex_thread` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - $root 经 codex_thread::CodexThread
//! - unified_exec::process_manager 经 crate::codex_thread::BackgroundTerminalInfo
//!
//! 会话主体（CodexThread）不带；后台终端的对外描述件照上游逐字搬。

use codex_utils_path_uri::PathUri;

#[derive(Debug, Eq, PartialEq)]
pub struct BackgroundTerminalInfo {
    pub item_id: String,
    pub process_id: String,
    pub command: String,
    pub cwd: PathUri,
}
