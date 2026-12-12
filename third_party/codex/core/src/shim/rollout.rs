//! 垫片：上游的 `rollout` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - shell_snapshot 经 crate::rollout::list::find_thread_path_by_id_str

pub mod list {
    use std::path::Path;
    use std::path::PathBuf;

    use crate::StateDbHandle;

    /// 上游拿它按会话的 rollout 记录判「这个会话还在不在」，清理过期 shell 快照用。
    /// 本仓没有 rollout，一律答「查不到」：当前会话之外的快照都当过期清掉
    /// （真接法是按本仓的会话存活性判定，由适配层补）。
    pub(crate) async fn find_thread_path_by_id_str(
        _codex_home: &Path,
        _id_str: &str,
        _state_db: Option<&StateDbHandle>,
    ) -> std::io::Result<Option<PathBuf>> {
        Ok(None)
    }
}
