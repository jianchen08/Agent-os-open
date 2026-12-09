// @feature: FP-0.2.一 插件协议 | @ci: rust-test
//! 目标管道坐标 → 派发属主的单一解析点。
//!
//! 接口间调用的身份是基础设施职责，不由调用方持有：调用链完全无身份时（无执行
//! 上下文注入、形参缺省），内核按目标管道坐标解析属主派发。后台发起的调用
//! （触发器到期注入、HTTP 面审批回传）不在任何执行上下文里——此前两个派发面
//! 各自要求调用方给身份或依赖任务域键，到点必败、续跑被拒。消费方 =
//! `chat_send_handler` 注入分支与 `pipeline-executor.resume_pipeline`。契约与
//! 被否方案见 ADR
//! docs/decisions/2026-12-08-interface-call-identity-from-target-pipeline.md。

use agentos_core::traits::StorageBackend;
use agentos_core::types::StorageError;

/// 按目标管道坐标解析属主：映射行租户 → 内核自有属主二源（先命中先得）——
/// 会话行 `sessions.metadata.user_id` → 管道身份键 `pipeline_state.user_id`。
///
/// 坐标自洽：租户取映射行自身（`pipeline_sessions.tenant_id`），不取调用上下文
/// ——后台发起的调用上下文租户回落 default，而管道数据住在属主用户的租户下
/// （装机实测 379 条映射行里 85 条不在 default 租户）。映射行缺席（孤儿/伪造
/// id）或两源皆无 = None，调用方按既有拒绝语义 fail-fast。
///
/// 内核对业务域键零知识：只读内核自己写入的身份锚（建会话写的会话属主 / 出生与
/// 运行起步写的管道身份键 `user_id`），不读任何插件/业务域键（如 `task.submitted_by`）。
pub async fn resolve(
    store: &dyn StorageBackend,
    pipeline_id: &str,
    thread_id: &str,
) -> Result<Option<String>, StorageError> {
    let Some(tenant_id) = store.get_pipeline_tenant_id(pipeline_id).await? else {
        return Ok(None);
    };
    if let Some(user_id) = session_owner(store, thread_id, &tenant_id).await? {
        return Ok(Some(user_id));
    }
    let fields = store
        .load_pipeline_state_keys(pipeline_id, &tenant_id, &["user_id".to_string()])
        .await?;
    Ok(non_empty(fields.get("user_id")))
}

/// 会话行属主（`sessions.metadata.user_id`）：会话行按租户存，读面取调用上下文
/// 租户，须在映射行租户的 scope 内读。
async fn session_owner(
    store: &dyn StorageBackend,
    thread_id: &str,
    tenant_id: &str,
) -> Result<Option<String>, StorageError> {
    agentos_tenant::scope(
        agentos_core::types::TenantContext::new(tenant_id.to_string(), thread_id.to_string()),
        async move {
            Ok(store
                .get_session(thread_id)
                .await?
                .and_then(|s| non_empty(s.metadata.as_ref().and_then(|m| m.get("user_id")))))
        },
    )
    .await
}

/// 属主取值：非空字符串才算，空串/非字符串视同缺席。
fn non_empty(value: Option<&serde_json::Value>) -> Option<String> {
    value
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty())
        .map(str::to_string)
}

/// 属主解析读面的故障注入探针（测试期共享件：chat 注入面与 resume 面的失败
/// 路径共用，随解析点同址维护）。
#[cfg(test)]
pub mod test_support {
    use agentos_core::traits::{MessageQueryOpts, SessionListFilter, StorageBackend};
    use agentos_core::types::{MessageRecord, RunRecord, StorageError, TraceEntry, UserRecord};
    use async_trait::async_trait;
    use std::sync::Arc;

    /// 注入的故障面：命中的单个存储面返回错误，其余转发真实库。
    #[derive(Clone, Copy, Debug, PartialEq, Eq)]
    pub(crate) enum Fault {
        /// `upsert_state_field`（no_dispatch 单键落库）
        UpsertField,
        /// 属主解析的状态键读（`load_pipeline_state_keys`）
        OwnerStateRead,
        /// 会话行读（`get_session`）
        SessionRead,
        /// 映射行租户读（`get_pipeline_tenant_id`）
        PipelineTenantRead,
    }

    /// 单故障面探针 store。
    pub(crate) struct FaultStore {
        pub inner: Arc<agentos_engine::SqliteStore>,
        pub fault: Fault,
    }

    impl FaultStore {
        fn hit(&self, face: Fault) -> Result<(), StorageError> {
            if self.fault == face {
                Err(StorageError::Database(format!("injected {face:?} failure")))
            } else {
                Ok(())
            }
        }
    }

    #[async_trait]
    impl StorageBackend for FaultStore {
        async fn upsert_state_field(
            &self,
            pipeline_id: &str,
            tenant_id: &str,
            key: &str,
            value: &serde_json::Value,
        ) -> Result<(), StorageError> {
            self.hit(Fault::UpsertField)?;
            self.inner
                .upsert_state_field(pipeline_id, tenant_id, key, value)
        }
        async fn load_pipeline_state_keys(
            &self,
            pipeline_id: &str,
            tenant_id: &str,
            keys: &[String],
        ) -> Result<std::collections::HashMap<String, serde_json::Value>, StorageError> {
            self.hit(Fault::OwnerStateRead)?;
            StorageBackend::load_pipeline_state_keys(
                self.inner.as_ref(),
                pipeline_id,
                tenant_id,
                keys,
            )
            .await
        }
        async fn get_session(
            &self,
            thread_id: &str,
        ) -> Result<Option<agentos_core::types::SessionRecord>, StorageError> {
            self.hit(Fault::SessionRead)?;
            self.inner.get_session(thread_id).await
        }
        async fn get_pipeline_tenant_id(
            &self,
            pipeline_id: &str,
        ) -> Result<Option<String>, StorageError> {
            self.hit(Fault::PipelineTenantRead)?;
            self.inner.get_pipeline_tenant_id(pipeline_id).await
        }
        async fn get_run(&self, run_id: &str) -> Result<RunRecord, StorageError> {
            self.inner.get_run(run_id).await
        }
        async fn get_messages_by_pipeline(
            &self,
            pipeline_id: &str,
            opts: MessageQueryOpts,
        ) -> Result<Vec<MessageRecord>, StorageError> {
            self.inner.get_messages_by_pipeline(pipeline_id, opts).await
        }
        async fn get_blob(&self, blob_id: &str) -> Result<Vec<u8>, StorageError> {
            self.inner.get_blob(blob_id).await
        }
        async fn append_trace(&self, entry: TraceEntry) -> Result<(), StorageError> {
            self.inner.append_trace(entry).await
        }
        async fn record_run_start(
            &self,
            pipeline_id: &str,
            tenant_id: &str,
            run_id: &str,
            config_hash: &str,
            started_at: &str,
        ) -> Result<(), StorageError> {
            self.inner
                .record_run_start(pipeline_id, tenant_id, run_id, config_hash, started_at)
        }
        async fn store_blob(&self, data: &[u8], mime_type: &str) -> Result<String, StorageError> {
            StorageBackend::store_blob(self.inner.as_ref(), data, mime_type).await
        }
        async fn create_session(
            &self,
            session: &agentos_core::types::SessionRecord,
        ) -> Result<(), StorageError> {
            self.inner.create_session(session).await
        }
        async fn list_sessions(
            &self,
            filter: SessionListFilter,
        ) -> Result<Vec<agentos_core::types::SessionRecord>, StorageError> {
            self.inner.list_sessions(filter).await
        }
        async fn update_session(
            &self,
            session: &agentos_core::types::SessionRecord,
        ) -> Result<(), StorageError> {
            self.inner.update_session(session).await
        }
        async fn delete_session(&self, thread_id: &str) -> Result<Vec<String>, StorageError> {
            self.inner.delete_session(thread_id).await
        }
        async fn link_pipeline_session(
            &self,
            pipeline_id: &str,
            thread_id: &str,
            tenant_id: &str,
        ) -> Result<(), StorageError> {
            self.inner
                .link_pipeline_session(pipeline_id, thread_id, tenant_id)
                .await
        }
        async fn list_pipeline_ids_by_thread(
            &self,
            thread_id: &str,
            tenant_id: &str,
        ) -> Result<Vec<String>, StorageError> {
            self.inner
                .list_pipeline_ids_by_thread(thread_id, tenant_id)
                .await
        }
        async fn get_thread_id_by_pipeline(
            &self,
            pipeline_id: &str,
        ) -> Result<Option<String>, StorageError> {
            self.inner.get_thread_id_by_pipeline(pipeline_id).await
        }
        async fn get_step_traces_by_thread(
            &self,
            thread_id: &str,
            tenant_id: &str,
        ) -> Result<Vec<TraceEntry>, StorageError> {
            self.inner
                .get_step_traces_by_thread(thread_id, tenant_id)
                .await
        }
        async fn create_user(&self, user: &UserRecord) -> Result<(), StorageError> {
            self.inner.create_user(user).await
        }
        async fn get_user_by_id(&self, user_id: &str) -> Result<Option<UserRecord>, StorageError> {
            self.inner.get_user_by_id(user_id).await
        }
        async fn get_user_by_username(
            &self,
            username: &str,
        ) -> Result<Option<UserRecord>, StorageError> {
            self.inner.get_user_by_username(username).await
        }
        async fn list_users(&self) -> Result<Vec<UserRecord>, StorageError> {
            self.inner.list_users().await
        }
        async fn update_last_login(&self, user_id: &str) -> Result<(), StorageError> {
            self.inner.update_last_login(user_id).await
        }
        async fn update_user_password(
            &self,
            user_id: &str,
            password_hash: &str,
            must_change_password: bool,
        ) -> Result<bool, StorageError> {
            self.inner
                .update_user_password(user_id, password_hash, must_change_password)
                .await
        }
        async fn delete_user(&self, user_id: &str) -> Result<bool, StorageError> {
            self.inner.delete_user(user_id).await
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use agentos_core::types::SessionRecord;
    use std::sync::Arc;

    /// 属主解析口径：映射行缺席 / 映射在但无内核属主 / 仅有业务域键
    /// （`task.submitted_by`）→ None；内核二源（会话属主 → 管道身份键）各自
    /// 独立命中且会话属主优先；空串属主视同缺席。数据一律落在非 default 租户
    /// （坐标取自映射行，不取调用上下文）。
    #[tokio::test]
    async fn resolve_reads_owner_sources_in_priority_order() {
        type Case = (
            &'static str,
            bool,
            Option<&'static str>,
            Option<&'static str>,
            Option<&'static str>,
            Option<&'static str>,
        );
        let cases: [Case; 6] = [
            ("映射缺席", false, None, None, None, None),
            ("映射在但无属主", true, None, None, None, None),
            (
                "仅任务域键不被内核识别",
                true,
                Some("u_task_only"),
                None,
                None,
                None,
            ),
            (
                "会话属主优先于身份键且不受任务域键干扰",
                true,
                Some("u_task_ignored"),
                Some("u_session"),
                Some("u_state"),
                Some("u_session"),
            ),
            (
                "无会话行时身份键兜底",
                true,
                Some("u_task_ignored"),
                None,
                Some("u_state"),
                Some("u_state"),
            ),
            ("空串属主视同缺席", true, None, Some(""), Some(""), None),
        ];
        for (label, mapped, task_key, session_owner, state_user, expected) in cases {
            let store: Arc<dyn StorageBackend> =
                Arc::new(agentos_engine::SqliteStore::open_memory().unwrap());
            let (pipeline_id, thread, tenant) =
                ("pipe_owner_unit", "thread-owner-unit", "u-private-tenant");
            if mapped {
                store
                    .link_pipeline_session(pipeline_id, thread, tenant)
                    .await
                    .unwrap();
            }
            let mut fields = serde_json::Map::new();
            for (key, value) in [("task.submitted_by", task_key), ("user_id", state_user)] {
                if let Some(v) = value {
                    fields.insert(key.to_string(), serde_json::json!(v));
                }
            }
            if !fields.is_empty() {
                store
                    .upsert_state_fields(pipeline_id, tenant, &fields)
                    .await
                    .unwrap();
            }
            if let Some(owner) = session_owner {
                agentos_tenant::scope(
                    agentos_core::types::TenantContext::new(tenant.to_string(), thread.to_string()),
                    store.create_session(&SessionRecord {
                        thread_id: thread.to_string(),
                        title: None,
                        intent: None,
                        current_state: "active".to_string(),
                        agent_id: None,
                        active_pipeline_id: None,
                        pipeline_ids: vec![],
                        metadata: Some(serde_json::json!({"user_id": owner})),
                        created_at: "2026-12-08T00:00:00Z".to_string(),
                        updated_at: "2026-12-08T00:00:00Z".to_string(),
                        last_active_at: None,
                    }),
                )
                .await
                .unwrap();
            }
            let owner = resolve(store.as_ref(), pipeline_id, thread)
                .await
                .unwrap_or_else(|e| panic!("{label}: {e}"));
            assert_eq!(owner.as_deref(), expected, "{label}: 属主解析口径");
        }
    }
}
