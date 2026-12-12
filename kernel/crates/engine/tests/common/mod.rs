// @feature: FP-0.2.〇 管道引擎 | @ci: rust-test
//! engine 集成测试共享替身与样板（CD-K 测试去重 2026-12-10）。
//! 各 `tests/*_test.rs` 二进制以 `#[macro_use] mod common;`（样板宏）+
//! `use common::…;`（类型）接用；本模块不是独立测试目标。
// 各二进制只取自己用到的子集（超集替身在不用它的二进制里必然"死代码"）。
#![allow(dead_code)]

use agentos_core::traits::StorageBackend;
use agentos_core::types::{MessageRecord, RunRecord, TraceEntry};
use async_trait::async_trait;
use serde_json::Value;

/// 录制型 StorageBackend：持久化空操作 + 录制 upsert_state_fields 批次
/// （断言终态 run_status / run_ended_at 真实落库面）。
// 测试共享模块（各测试 binary 的私有 mod common）内条目须 pub 才能被父级
// 使用，而 unreachable-pub 与 redundant_pub_crate 在私有模块内对一切受限可见
// 性互顶（pub→前者红、pub(crate)/pub(super)→后者红）——按存量机械闸口径以
// #[allow]+归因注释吸收（run_gates.py kernel-clippy 节同源）。
#[allow(unreachable_pub, clippy::redundant_pub_crate)]
#[derive(Default)]
pub struct RecordingStorage {
    upserts: std::sync::Mutex<Vec<(String, Value)>>,
}

impl RecordingStorage {
    #[allow(unreachable_pub, clippy::redundant_pub_crate)]
    pub fn upsert_keys_snapshot(&self) -> Vec<(String, Value)> {
        self.upserts.lock().unwrap().clone()
    }
}

#[async_trait]
impl StorageBackend for RecordingStorage {
    async fn get_run(&self, _run_id: &str) -> Result<RunRecord, agentos_core::types::StorageError> {
        Err(agentos_core::types::StorageError::NotFound("null".into()))
    }
    async fn get_messages_by_pipeline(
        &self,
        _pipeline_id: &str,
        _opts: agentos_core::traits::MessageQueryOpts,
    ) -> Result<Vec<MessageRecord>, agentos_core::types::StorageError> {
        Ok(vec![])
    }
    async fn get_blob(&self, _blob_id: &str) -> Result<Vec<u8>, agentos_core::types::StorageError> {
        Ok(vec![])
    }
    async fn append_trace(
        &self,
        _entry: TraceEntry,
    ) -> Result<(), agentos_core::types::StorageError> {
        Ok(())
    }
    async fn store_blob(
        &self,
        _data: &[u8],
        _mime_type: &str,
    ) -> Result<String, agentos_core::types::StorageError> {
        Ok("null".to_string())
    }
    async fn create_session(
        &self,
        _session: &agentos_core::types::SessionRecord,
    ) -> Result<(), agentos_core::types::StorageError> {
        Ok(())
    }
    async fn get_session(
        &self,
        _thread_id: &str,
    ) -> Result<Option<agentos_core::types::SessionRecord>, agentos_core::types::StorageError> {
        Ok(None)
    }
    async fn list_sessions(
        &self,
        _filter: agentos_core::traits::SessionListFilter,
    ) -> Result<Vec<agentos_core::types::SessionRecord>, agentos_core::types::StorageError> {
        Ok(vec![])
    }
    async fn update_session(
        &self,
        _session: &agentos_core::types::SessionRecord,
    ) -> Result<(), agentos_core::types::StorageError> {
        Ok(())
    }
    async fn delete_session(
        &self,
        _thread_id: &str,
    ) -> Result<Vec<String>, agentos_core::types::StorageError> {
        Ok(Vec::new())
    }
    async fn link_pipeline_session(
        &self,
        _pipeline_id: &str,
        _session_id: &str,
        _tenant_id: &str,
    ) -> Result<(), agentos_core::types::StorageError> {
        Ok(())
    }
    async fn list_pipeline_ids_by_thread(
        &self,
        _thread_id: &str,
        _tenant_id: &str,
    ) -> Result<Vec<String>, agentos_core::types::StorageError> {
        Ok(vec![])
    }
    async fn get_step_traces_by_thread(
        &self,
        _thread_id: &str,
        _tenant_id: &str,
    ) -> Result<Vec<TraceEntry>, agentos_core::types::StorageError> {
        Ok(vec![])
    }
    async fn create_user(
        &self,
        _user: &agentos_core::types::UserRecord,
    ) -> Result<(), agentos_core::types::StorageError> {
        Ok(())
    }
    async fn get_user_by_id(
        &self,
        _user_id: &str,
    ) -> Result<Option<agentos_core::types::UserRecord>, agentos_core::types::StorageError> {
        Err(agentos_core::types::StorageError::NotFound("null".into()))
    }
    async fn list_users(
        &self,
    ) -> Result<Vec<agentos_core::types::UserRecord>, agentos_core::types::StorageError> {
        Ok(vec![])
    }
    async fn get_user_by_username(
        &self,
        _username: &str,
    ) -> Result<Option<agentos_core::types::UserRecord>, agentos_core::types::StorageError> {
        Err(agentos_core::types::StorageError::NotFound("null".into()))
    }
    async fn update_last_login(
        &self,
        _user_id: &str,
    ) -> Result<(), agentos_core::types::StorageError> {
        Ok(())
    }
    async fn update_user_password(
        &self,
        _user_id: &str,
        _password_hash: &str,
        _must_change_password: bool,
    ) -> Result<bool, agentos_core::types::StorageError> {
        unreachable!("RecordingStorage 不提供口令更新")
    }
    async fn delete_user(&self, _user_id: &str) -> Result<bool, agentos_core::types::StorageError> {
        Ok(false)
    }
    async fn upsert_state_fields(
        &self,
        pipeline_id: &str,
        _tenant_id: &str,
        fields: &serde_json::Map<String, Value>,
    ) -> Result<(), agentos_core::types::StorageError> {
        let mut upserts = self.upserts.lock().unwrap();
        for (key, value) in fields {
            upserts.push((format!("{pipeline_id}:{key}"), value.clone()));
        }
        Ok(())
    }
}

/// Null 型 StorageBackend 的恒等 no-op 方法集（CD-K 测试去重 2026-12-10）：
/// 15 个旁路方法（blob / session 族 / user 族 / trace 读 / delete_user）在
/// multi_body / orphan_tool_result_synthesis / persist_retry 三处替身间字节级
/// 相同，宏单源供给；有行为的入口（get_run / append_trace / upsert_state_field(s) /
/// apply_messages_ops_to_table / 口令面）由用例以 $custom 自持。宏内自展
/// `#[async_trait]`（async_trait 不改写 impl 内宏调用展开出的裸 async fn，
/// 故必须由本宏接管整个 impl，见 E0195 排障记录）。
#[macro_export]
macro_rules! storage_noop_boilerplate {
    ($ty:ty, { $($custom:tt)* }) => {
        #[async_trait::async_trait]
        impl agentos_core::traits::StorageBackend for $ty {
            $($custom)*
        async fn store_blob(
            &self,
            _data: &[u8],
            _mime_type: &str,
        ) -> Result<String, agentos_core::types::StorageError> {
            Ok("null".to_string())
        }
        async fn create_session(
            &self,
            _session: &agentos_core::types::SessionRecord,
        ) -> Result<(), agentos_core::types::StorageError> {
            Ok(())
        }
        async fn get_session(
            &self,
            _thread_id: &str,
        ) -> Result<Option<agentos_core::types::SessionRecord>, agentos_core::types::StorageError>
        {
            Ok(None)
        }
        async fn list_sessions(
            &self,
            _filter: agentos_core::traits::SessionListFilter,
        ) -> Result<Vec<agentos_core::types::SessionRecord>, agentos_core::types::StorageError> {
            Ok(vec![])
        }
        async fn update_session(
            &self,
            _session: &agentos_core::types::SessionRecord,
        ) -> Result<(), agentos_core::types::StorageError> {
            Ok(())
        }
        async fn delete_session(
            &self,
            _thread_id: &str,
        ) -> Result<Vec<String>, agentos_core::types::StorageError> {
            Ok(Vec::new())
        }
        async fn link_pipeline_session(
            &self,
            _pipeline_id: &str,
            _session_id: &str,
            _tenant_id: &str,
        ) -> Result<(), agentos_core::types::StorageError> {
            Ok(())
        }
        async fn list_pipeline_ids_by_thread(
            &self,
            _thread_id: &str,
            _tenant_id: &str,
        ) -> Result<Vec<String>, agentos_core::types::StorageError> {
            Ok(vec![])
        }
        async fn get_step_traces_by_thread(
            &self,
            _thread_id: &str,
            _tenant_id: &str,
        ) -> Result<Vec<agentos_core::types::TraceEntry>, agentos_core::types::StorageError> {
            Ok(vec![])
        }
        async fn create_user(
            &self,
            _user: &agentos_core::types::UserRecord,
        ) -> Result<(), agentos_core::types::StorageError> {
            Ok(())
        }
        async fn get_user_by_id(
            &self,
            _user_id: &str,
        ) -> Result<Option<agentos_core::types::UserRecord>, agentos_core::types::StorageError> {
            Ok(None)
        }
        async fn get_user_by_username(
            &self,
            _username: &str,
        ) -> Result<Option<agentos_core::types::UserRecord>, agentos_core::types::StorageError> {
            Ok(None)
        }
        async fn list_users(
            &self,
        ) -> Result<Vec<agentos_core::types::UserRecord>, agentos_core::types::StorageError> {
            Ok(Vec::new())
        }
        async fn update_last_login(
            &self,
            _user_id: &str,
        ) -> Result<(), agentos_core::types::StorageError> {
            Ok(())
        }
        async fn delete_user(&self, _user_id: &str) -> Result<bool, agentos_core::types::StorageError> {
            Ok(false)
        }
        }
    };
}
