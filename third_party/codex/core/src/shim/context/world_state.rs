//! 垫片：上游的 `context::world_state` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - unified_exec::command_sessions 经 crate::context::world_state::CommandSession
//!
//! 后台命令会话的快照件照上游 world_state/command_sessions.rs 逐字搬（只留数据与构造）；
//! 把它渲染进模型上下文的那一半（WorldStateSection）不带。

use serde::Deserialize;
use serde::Serialize;
use std::collections::BTreeMap;

const MAX_SESSIONS: usize = 16;

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub(crate) enum CommandSessionStatus {
    Running,
    Exited,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub(crate) struct CommandSession {
    pub(crate) session_id: i32,
    pub(crate) status: CommandSessionStatus,
    pub(crate) in_use: bool,
}

#[derive(Clone, Debug, Default, Deserialize, Eq, PartialEq, Serialize)]
pub(crate) struct CommandSessionsState {
    sessions: BTreeMap<i32, CommandSession>,
    omitted: usize,
    #[serde(default)]
    pub(crate) polling_unavailable: bool,
}

impl CommandSessionsState {
    pub(crate) fn new(sessions: impl Iterator<Item = CommandSession>) -> Self {
        let mut state = Self::default();
        for session in sessions {
            state.sessions.insert(session.session_id, session);
            if state.sessions.len() > MAX_SESSIONS {
                state.sessions.pop_last();
                state.omitted += 1;
            }
        }
        state
    }
}
