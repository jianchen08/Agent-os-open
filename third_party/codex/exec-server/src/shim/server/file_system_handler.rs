//! 垫片：上游的 `server::file_system_handler` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - server::handler 经 crate::server::file_system_handler::FileSystemHandler
//!
//! 上游把执行器的 `fs/*` 请求接到本地文件系统与句柄表上。本仓两个工具不经过执行器的文件系统
//! 通道，垫片保留构造与逐请求入口：请求进来了直接「未实现」，句柄不会有残留。

use codex_exec_server_protocol::JSONRPCErrorError;

use crate::CapabilityRootsDiscoverParams;
use crate::CapabilityRootsDiscoverResponse;
use crate::ExecServerRuntimeOptions;
use crate::protocol::FsCanonicalizeParams;
use crate::protocol::FsCanonicalizeResponse;
use crate::protocol::FsCloseParams;
use crate::protocol::FsCloseResponse;
use crate::protocol::FsCopyParams;
use crate::protocol::FsCopyResponse;
use crate::protocol::FsCreateDirectoryParams;
use crate::protocol::FsCreateDirectoryResponse;
use crate::protocol::FsGetMetadataBatchParams;
use crate::protocol::FsGetMetadataBatchResponse;
use crate::protocol::FsGetMetadataParams;
use crate::protocol::FsGetMetadataResponse;
use crate::protocol::FsOpenParams;
use crate::protocol::FsOpenResponse;
use crate::protocol::FsReadBlockParams;
use crate::protocol::FsReadBlockResponse;
use crate::protocol::FsReadDirectoryParams;
use crate::protocol::FsReadDirectoryResponse;
use crate::protocol::FsReadFileParams;
use crate::protocol::FsReadFileResponse;
use crate::protocol::FsRemoveParams;
use crate::protocol::FsRemoveResponse;
use crate::protocol::FsWalkParams;
use crate::protocol::FsWalkResponse;
use crate::protocol::FsWriteBlockParams;
use crate::protocol::FsWriteBlockResponse;
use crate::protocol::FsWriteFileParams;
use crate::protocol::FsWriteFileResponse;

pub(crate) struct FileSystemHandler;

impl FileSystemHandler {
    pub(crate) fn new(_runtime_paths: ExecServerRuntimeOptions) -> Self {
        Self
    }

    pub(crate) async fn shutdown(&self) {}

    pub(crate) async fn discover_capability_roots(
        &self,
        _params: CapabilityRootsDiscoverParams,
    ) -> Result<CapabilityRootsDiscoverResponse, JSONRPCErrorError> {
        unimplemented!("file system handler is not built into this shim")
    }

    pub(crate) async fn open(&self, _params: FsOpenParams) -> Result<FsOpenResponse, JSONRPCErrorError> {
        unimplemented!("file system handler is not built into this shim")
    }

    pub(crate) async fn read_block(
        &self,
        _params: FsReadBlockParams,
    ) -> Result<FsReadBlockResponse, JSONRPCErrorError> {
        unimplemented!("file system handler is not built into this shim")
    }

    pub(crate) async fn write_block(
        &self,
        _params: FsWriteBlockParams,
    ) -> Result<FsWriteBlockResponse, JSONRPCErrorError> {
        unimplemented!("file system handler is not built into this shim")
    }

    pub(crate) async fn close(&self, _params: FsCloseParams) -> Result<FsCloseResponse, JSONRPCErrorError> {
        unimplemented!("file system handler is not built into this shim")
    }

    pub(crate) async fn read_file(&self, _params: FsReadFileParams) -> Result<FsReadFileResponse, JSONRPCErrorError> {
        unimplemented!("file system handler is not built into this shim")
    }

    pub(crate) async fn write_file(
        &self,
        _params: FsWriteFileParams,
    ) -> Result<FsWriteFileResponse, JSONRPCErrorError> {
        unimplemented!("file system handler is not built into this shim")
    }

    pub(crate) async fn create_directory(
        &self,
        _params: FsCreateDirectoryParams,
    ) -> Result<FsCreateDirectoryResponse, JSONRPCErrorError> {
        unimplemented!("file system handler is not built into this shim")
    }

    pub(crate) async fn get_metadata_batch(
        &self,
        _params: FsGetMetadataBatchParams,
    ) -> Result<FsGetMetadataBatchResponse, JSONRPCErrorError> {
        unimplemented!("file system handler is not built into this shim")
    }

    pub(crate) async fn get_metadata(
        &self,
        _params: FsGetMetadataParams,
    ) -> Result<FsGetMetadataResponse, JSONRPCErrorError> {
        unimplemented!("file system handler is not built into this shim")
    }

    pub(crate) async fn canonicalize(
        &self,
        _params: FsCanonicalizeParams,
    ) -> Result<FsCanonicalizeResponse, JSONRPCErrorError> {
        unimplemented!("file system handler is not built into this shim")
    }

    pub(crate) async fn read_directory(
        &self,
        _params: FsReadDirectoryParams,
    ) -> Result<FsReadDirectoryResponse, JSONRPCErrorError> {
        unimplemented!("file system handler is not built into this shim")
    }

    pub(crate) async fn walk(&self, _params: FsWalkParams) -> Result<FsWalkResponse, JSONRPCErrorError> {
        unimplemented!("file system handler is not built into this shim")
    }

    pub(crate) async fn remove(&self, _params: FsRemoveParams) -> Result<FsRemoveResponse, JSONRPCErrorError> {
        unimplemented!("file system handler is not built into this shim")
    }

    pub(crate) async fn copy(&self, _params: FsCopyParams) -> Result<FsCopyResponse, JSONRPCErrorError> {
        unimplemented!("file system handler is not built into this shim")
    }
}
