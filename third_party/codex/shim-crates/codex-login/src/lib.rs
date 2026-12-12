//! 垫片 crate：上游的 `codex-login` 已整个裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! 下面的实现只覆盖保留文件实际用到的面：originator 身份。
//! - codex-core: default_client::originator

pub mod default_client {
    /// 产出方身份（客户端标识）。本仓进程自报本名，不读环境覆盖。
    #[derive(Debug, Clone)]
    pub struct Originator {
        pub value: String,
    }

    pub const DEFAULT_ORIGINATOR: &str = "agentos_kernel";

    pub fn originator() -> Originator {
        Originator {
            value: DEFAULT_ORIGINATOR.to_string(),
        }
    }
}
