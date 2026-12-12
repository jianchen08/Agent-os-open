//! 垫片 crate：上游的 `codex-rollout` 已整个裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - codex-core: state_db::StateDbHandle

pub mod state_db {
    use std::ops::Deref;

    /// 状态库句柄的空壳：本仓不接上游的 rollout 状态库。保留文件按 `Option<&StateRuntime>`
    /// 调用点传参（`.as_deref()`），所以它得能解引用。
    #[derive(Clone, Debug, Default)]
    pub struct StateDbHandle;

    impl Deref for StateDbHandle {
        type Target = Self;

        fn deref(&self) -> &Self {
            self
        }
    }
}
