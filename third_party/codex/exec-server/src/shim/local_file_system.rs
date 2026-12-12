//! 垫片：上游的 `local_file_system` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - environment 经 crate::local_file_system::LocalFileSystem
//! - fs_helper 经 crate::LocalFileSystem
//! - server::handler 经 crate::LOCAL_FS
//! - server::processor 经 crate::LocalFileSystem
//! - server::registry 经 crate::local_file_system::resolve_existing_path
//!
//! 上游是本地文件系统后端（无沙箱直通、沙箱内路径解析）。本仓两个工具不经过执行器的文件系统
//! 通道，垫片只提供构造与类型：读写操作一律回「不支持」，路径解析原样返回。

use std::path::Path;
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::LazyLock;

use codex_file_system::CopyOptions;
use codex_file_system::CreateDirectoryOptions;
use codex_file_system::ExecutorFileSystem;
use codex_file_system::ExecutorFileSystemFuture;
use codex_file_system::FileMetadata;
use codex_file_system::FileSystemReadStream;
use codex_file_system::FileSystemSandboxContext;
use codex_file_system::GetMetadataOptions;
use codex_file_system::ReadDirectoryEntry;
use codex_file_system::ReadFileOptions;
use codex_file_system::RemoveOptions;
use codex_file_system::WalkOptions;
use codex_file_system::WalkOutcome;
use codex_file_system::WriteFileOptions;
use codex_utils_path_uri::PathUri;

pub static LOCAL_FS: LazyLock<Arc<dyn ExecutorFileSystem>> = LazyLock::new(|| Arc::new(LocalFileSystem));

#[derive(Clone, Default)]
pub struct LocalFileSystem;

impl LocalFileSystem {
    pub fn unsandboxed() -> Self {
        Self
    }

    pub fn with_runtime_paths(_runtime_paths: crate::ExecServerRuntimeOptions) -> Self {
        Self
    }
}

/// 上游这里是直通文件系统类型。调用点写 `let file_system = DirectFileSystem;`（值位置），
/// 所以用常量而不是类型别名，构造与本地实现共用同一套方法。
pub const DirectFileSystem: LocalFileSystem = LocalFileSystem;

pub(crate) fn resolve_existing_path(path: &Path) -> std::io::Result<PathBuf> {
    Ok(path.to_path_buf())
}

fn unsupported<T>() -> std::io::Result<T> {
    Err(std::io::Error::new(
        std::io::ErrorKind::Unsupported,
        "local filesystem is not built into this shim",
    ))
}

impl ExecutorFileSystem for LocalFileSystem {
    fn canonicalize<'a>(
        &'a self,
        _path: &'a PathUri,
        _sandbox: Option<&'a FileSystemSandboxContext>,
    ) -> ExecutorFileSystemFuture<'a, PathUri> {
        Box::pin(async { unsupported() })
    }

    fn read_file<'a>(
        &'a self,
        _path: &'a PathUri,
        _options: ReadFileOptions,
        _sandbox: Option<&'a FileSystemSandboxContext>,
    ) -> ExecutorFileSystemFuture<'a, Vec<u8>> {
        Box::pin(async { unsupported() })
    }

    fn read_file_stream<'a>(
        &'a self,
        _path: &'a PathUri,
        _sandbox: Option<&'a FileSystemSandboxContext>,
    ) -> ExecutorFileSystemFuture<'a, FileSystemReadStream> {
        Box::pin(async { unsupported() })
    }

    fn write_file<'a>(
        &'a self,
        _path: &'a PathUri,
        _contents: Vec<u8>,
        _options: WriteFileOptions,
        _sandbox: Option<&'a FileSystemSandboxContext>,
    ) -> ExecutorFileSystemFuture<'a, ()> {
        Box::pin(async { unsupported() })
    }

    fn create_directory<'a>(
        &'a self,
        _path: &'a PathUri,
        _create_directory_options: CreateDirectoryOptions,
        _sandbox: Option<&'a FileSystemSandboxContext>,
    ) -> ExecutorFileSystemFuture<'a, ()> {
        Box::pin(async { unsupported() })
    }

    fn get_metadata<'a>(
        &'a self,
        _path: &'a PathUri,
        _options: GetMetadataOptions,
        _sandbox: Option<&'a FileSystemSandboxContext>,
    ) -> ExecutorFileSystemFuture<'a, FileMetadata> {
        Box::pin(async { unsupported() })
    }

    fn read_directory<'a>(
        &'a self,
        _path: &'a PathUri,
        _sandbox: Option<&'a FileSystemSandboxContext>,
    ) -> ExecutorFileSystemFuture<'a, Vec<ReadDirectoryEntry>> {
        Box::pin(async { unsupported() })
    }

    fn walk<'a>(
        &'a self,
        _path: &'a PathUri,
        _options: WalkOptions,
        _sandbox: Option<&'a FileSystemSandboxContext>,
    ) -> ExecutorFileSystemFuture<'a, WalkOutcome> {
        Box::pin(async { unsupported() })
    }

    fn remove<'a>(
        &'a self,
        _path: &'a PathUri,
        _remove_options: RemoveOptions,
        _sandbox: Option<&'a FileSystemSandboxContext>,
    ) -> ExecutorFileSystemFuture<'a, ()> {
        Box::pin(async { unsupported() })
    }

    fn copy<'a>(
        &'a self,
        _source_path: &'a PathUri,
        _destination_path: &'a PathUri,
        _copy_options: CopyOptions,
        _sandbox: Option<&'a FileSystemSandboxContext>,
    ) -> ExecutorFileSystemFuture<'a, ()> {
        Box::pin(async { unsupported() })
    }
}
