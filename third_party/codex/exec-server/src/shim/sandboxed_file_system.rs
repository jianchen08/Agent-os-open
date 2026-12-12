//! 垫片：上游的 `sandboxed_file_system` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - fs_helper 经 crate::sandboxed_file_system::map_sandbox_error
//!
//! 上游把沙箱文件系统的 JSON-RPC 错误码翻成 `io::Error`。这里照上游逐字搬：
//! `-32004` 找不到了、`-32600` 参数错，其余归 `other`。

use codex_exec_server_protocol::JSONRPCErrorError;

pub(crate) fn map_sandbox_error(error: JSONRPCErrorError) -> std::io::Error {
    match error.code {
        -32004 => std::io::Error::new(std::io::ErrorKind::NotFound, error.message),
        -32600 => std::io::Error::new(std::io::ErrorKind::InvalidInput, error.message),
        _ => std::io::Error::other(error.message),
    }
}
