//! db-admin capability handler——SQL 能力层（boot-plugin 第一刀）。
//!
//! 把原 `/api/v1/db/*` 7 端点的全部逻辑收敛为 `db-admin` namespace 的
//! [`CapabilityHandler`]，注册进内核 `CapabilityHandlerRegistry`
//! （agentos-kernel.rs 启动期，先于任何 sidecar spawn）。HTTP 面由
//! `plugins/shared/db_admin`（Python sidecar 插件）承载：内核 `/ext/{*rest}`
//! 通配分发 → 插件 `http.handle` → 反向调用 `db-admin.<method>` → 本 handler。
//!
//! ## method 清单（8 个；前 7 个与原端点一一对应）
//!
//! | method | 原端点 | 角色要求 |
//! |---|---|---|
//! | `list_tables` | GET /api/v1/db/tables | admin/viewer |
//! | `table_query` | GET /api/v1/db/table/{table} | admin/viewer |
//! | `table_insert` | POST /api/v1/db/table/{table} | admin |
//! | `table_get_row` | GET /api/v1/db/table/{table}/{pk} | admin/viewer |
//! | `table_update_row` | PATCH /api/v1/db/table/{table}/{pk} | admin |
//! | `table_delete_row` | DELETE /api/v1/db/table/{table}/{pk} | admin |
//! | `execute` | POST /api/v1/db/execute | admin |
//! | `clear_execution_data` | （新设，无原端点） | admin |
//!
//! 注：任务书原文 method 写作 `tables/list_tables`、`table/query` 等（含 `/`），
//! 但内核反向调用协议 [`parse_capability_method_with`] 拒绝含 `/` 的 method
//! （capability.rs:125，`/` 是 MCP 标准方法前缀的分隔符），故以 `_` 替代 `/`。
//!
//! ## 鉴权落点（信任锚点）
//!
//! HTTP 面插件**只透传凭证、不做鉴权决策**：它把入站请求的 `Authorization`
//! 头原样放进 params 的 `_authorization` 字段；本 handler 在内核侧重建
//! HeaderMap 后复用拆分前的 `resolve_request_user` + `require_read_role` /
//! `require_admin_role`（与 api 管理面同一实现）。角色/租户解析、租户隔离
//! 注入全部留在内核——插件无法伪造 `_user_role`/`_tenant_id`（不接收这类参数）。
//! manifest 的 `http_endpoints[].auth: "admin"` 由内核 dispatcher 执行（W3-2/D2
//! 第一刀），本 handler 内再校验一次（纵深防御，语义一致）。
//!
//! ## 响应信封
//!
//! capability 调用成功返回 `{status, body}`（status=200/201）；
//! 业务失败返回 `{status, error: {code, message}}`（400/401/403/404/500，
//! 与拆分前 ApiError → HTTP 状态码语义一致）。插件据此组 HTTP 响应，
//! body 形状与拆分前 JSON 端点完全一致（前端无感知）。
//!
//! [来源: docs/working/重要设计/boot-plugin内核能力插件化立项.md §三]

use std::sync::Arc;
use std::time::Duration;

use agentos_http::auth::resolve_request_user;
use agentos_http::error::ApiError;
use agentos_mcp::{CapabilityHandler, McpError};
use async_trait::async_trait;
use axum::http::{header::AUTHORIZATION, HeaderMap, HeaderValue};
use serde_json::{json, Value};
use tokio::task::spawn_blocking;

use crate::db_routes::{
    delete_row_inner, execute_sql_inner, get_row_inner, insert_row_inner, query_rows_inner,
    update_row_inner, ListParams,
};

/// db-admin capability 的 namespace。
pub const NAMESPACE: &str = "db-admin";

/// handler 所需状态（原 [`crate::db_routes::DbAdminState`] 语义不变）。
#[derive(Clone)]
pub struct DbAdminState {
    /// 存储后端（用户解析 / 租户解析用；与 api `AppState.store` 同一实例）。
    pub store: Option<Arc<dyn agentos_core::traits::StorageBackend>>,
    /// 统一数据接口 db 句柄（引擎 SqliteStore）。
    pub db: Option<Arc<agentos_engine::SqliteStore>>,
}

/// 只读接口角色校验：admin 或 viewer。返回当前请求租户 ID。
pub async fn require_read_role(
    state: &DbAdminState,
    headers: &HeaderMap,
) -> Result<String, ApiError> {
    let (_, _, role, tenant_id) = resolve_request_user(state.store.as_ref(), headers).await?;
    if role != "admin" && role != "viewer" {
        return Err(ApiError::Forbidden {
            message: "需要 admin 或 viewer 角色".to_string(),
        });
    }
    Ok(tenant_id)
}

/// 写接口角色校验：仅 admin。返回当前请求租户 ID。
pub async fn require_admin_role(
    state: &DbAdminState,
    headers: &HeaderMap,
) -> Result<String, ApiError> {
    let (_, _, role, tenant_id) = resolve_request_user(state.store.as_ref(), headers).await?;
    if role != "admin" {
        return Err(ApiError::Forbidden {
            message: "写操作需要 admin 角色".to_string(),
        });
    }
    Ok(tenant_id)
}

/// 获取统一数据接口 db 句柄。
fn get_db(state: &DbAdminState) -> Result<Arc<agentos_engine::SqliteStore>, ApiError> {
    state.db.clone().ok_or_else(|| ApiError::BadRequest {
        message: "统一数据接口未启用（db 未注入）".to_string(),
    })
}

/// `db-admin` namespace 的 capability handler（8 method，逻辑与拆分前端点一致）。
pub struct DbAdminCapabilityHandler {
    state: DbAdminState,
}

impl DbAdminCapabilityHandler {
    /// 创建 handler。
    ///
    /// Args:
    /// - `store`: 用户/租户解析用的存储后端（api `AppState.store` 同一实例）；
    /// - `db`: 统一数据接口 db 句柄（引擎 SqliteStore）。
    pub fn new(
        store: Option<Arc<dyn agentos_core::traits::StorageBackend>>,
        db: Option<Arc<agentos_engine::SqliteStore>>,
    ) -> Self {
        Self {
            state: DbAdminState { store, db },
        }
    }

    /// 从 params 的 `_authorization`（HTTP 面插件转发的原始 Authorization 头值，
    /// 如 `Bearer eyJ...`）重建 HeaderMap，复用既有 require_* 鉴权链。
    fn auth_headers(params: &Value) -> HeaderMap {
        let mut headers = HeaderMap::new();
        if let Some(auth) = params.get("_authorization").and_then(|v| v.as_str()) {
            if let Ok(v) = HeaderValue::from_str(auth) {
                headers.insert(AUTHORIZATION, v);
            }
        }
        headers
    }

    /// 必填 string 参数提取（缺失/类型不符 → 400，对齐原路径参数语义）。
    fn require_str<'a>(params: &'a Value, key: &str) -> Result<&'a str, ApiError> {
        params
            .get(key)
            .and_then(|v| v.as_str())
            .ok_or_else(|| ApiError::BadRequest {
                message: format!("缺少或非法的 {key} 参数"),
            })
    }

    /// 把 params 中的 limit/offset/filter/sort 组装为 [`ListParams`]。
    ///
    /// `filter` 接受单字符串或字符串数组（capability 层保留多条件 AND 全量语义；
    /// HTTP 面经内核 dispatcher 的 `HashMap<String, String>` query 透传时重复
    /// key 会塌缩成最后一个值——见 server.py 与交付报告的取舍说明）。
    fn list_params(params: &Value) -> ListParams {
        let mut p = ListParams::default();
        if let Some(v) = params.get("limit") {
            p.limit = v
                .as_i64()
                .or_else(|| v.as_str().and_then(|s| s.parse().ok()));
        }
        if let Some(v) = params.get("offset") {
            p.offset = v
                .as_i64()
                .or_else(|| v.as_str().and_then(|s| s.parse().ok()));
        }
        match params.get("filter") {
            Some(Value::String(s)) => p.filter.push(s.clone()),
            Some(Value::Array(arr)) => {
                for v in arr {
                    if let Some(s) = v.as_str() {
                        p.filter.push(s.to_string());
                    }
                }
            }
            _ => {}
        }
        if let Some(s) = params.get("sort").and_then(|v| v.as_str()) {
            p.sort = Some(s.to_string());
        }
        p
    }

    // ─── 端点 1：list_tables（原 GET /tables） ─────────────────────────

    async fn list_tables(&self, params: &Value) -> Result<(u16, Value), ApiError> {
        let headers = Self::auth_headers(params);
        let _tenant_id = require_read_role(&self.state, &headers).await?;
        let db = get_db(&self.state)?;
        let result = spawn_blocking(move || {
            db.with_conn(|conn| {
                let names = crate::db_routes::list_table_names(conn)?;
                let mut tables = Vec::with_capacity(names.len());
                for name in &names {
                    let cols = crate::db_routes::get_table_columns(conn, name)?;
                    let col_objs: Vec<Value> = cols
                        .iter()
                        .map(|c| {
                            json!({
                                "name": c.name,
                                "type": c.type_name,
                                "pk": c.pk,
                                "notnull": c.notnull,
                            })
                        })
                        .collect();
                    let count_sql = format!(
                        "SELECT COUNT(*) FROM {}",
                        crate::db_routes::quote_ident(name)
                    );
                    let row_count: i64 =
                        conn.query_row(&count_sql, [], |r| r.get(0)).map_err(|e| {
                            ApiError::Internal {
                                message: format!("统计行数失败: {e}"),
                            }
                        })?;
                    tables.push(json!({
                        "name": name,
                        "columns": col_objs,
                        "row_count": row_count,
                    }));
                }
                Ok(json!({ "tables": tables }))
            })
        })
        .await
        .map_err(|e| ApiError::Internal {
            message: format!("数据库任务失败: {e}"),
        })??;
        Ok((200, result))
    }

    // ─── 端点 2：table_query（原 GET /table/{table}） ──────────────────

    async fn query_rows(&self, params: &Value) -> Result<(u16, Value), ApiError> {
        let headers = Self::auth_headers(params);
        let tenant_id = require_read_role(&self.state, &headers).await?;
        let table = Self::require_str(params, "table")?.to_string();
        let list_params = Self::list_params(params);
        let db = get_db(&self.state)?;
        let result = spawn_blocking(move || {
            db.with_conn(|conn| query_rows_inner(conn, &table, &list_params, &tenant_id))
        })
        .await
        .map_err(|e| ApiError::Internal {
            message: format!("数据库任务失败: {e}"),
        })??;
        Ok((200, result))
    }

    // ─── 端点 3：table_insert（原 POST /table/{table}，201） ───────────

    async fn insert_row(&self, params: &Value) -> Result<(u16, Value), ApiError> {
        let headers = Self::auth_headers(params);
        let tenant_id = require_admin_role(&self.state, &headers).await?;
        let table = Self::require_str(params, "table")?.to_string();
        let row = params
            .get("row")
            .cloned()
            .ok_or_else(|| ApiError::BadRequest {
                message: "缺少 row 参数".to_string(),
            })?;
        let db = get_db(&self.state)?;
        let result = spawn_blocking(move || {
            db.with_conn(|conn| insert_row_inner(conn, &table, &row, &tenant_id))
        })
        .await
        .map_err(|e| ApiError::Internal {
            message: format!("数据库任务失败: {e}"),
        })??;
        Ok((201, result))
    }

    // ─── 端点 4：table_get_row（原 GET /table/{table}/{pk}） ───────────

    async fn get_row(&self, params: &Value) -> Result<(u16, Value), ApiError> {
        let headers = Self::auth_headers(params);
        let tenant_id = require_read_role(&self.state, &headers).await?;
        let table = Self::require_str(params, "table")?.to_string();
        let pk_value = Self::require_str(params, "pk_value")?.to_string();
        let db = get_db(&self.state)?;
        let result = spawn_blocking(move || {
            db.with_conn(|conn| get_row_inner(conn, &table, &pk_value, &tenant_id))
        })
        .await
        .map_err(|e| ApiError::Internal {
            message: format!("数据库任务失败: {e}"),
        })??;
        Ok((200, result))
    }

    // ─── 端点 5：table_update_row（原 PATCH /table/{table}/{pk}） ──────

    async fn update_row(&self, params: &Value) -> Result<(u16, Value), ApiError> {
        let headers = Self::auth_headers(params);
        let tenant_id = require_admin_role(&self.state, &headers).await?;
        let table = Self::require_str(params, "table")?.to_string();
        let pk_value = Self::require_str(params, "pk_value")?.to_string();
        let updates = params
            .get("updates")
            .cloned()
            .ok_or_else(|| ApiError::BadRequest {
                message: "缺少 updates 参数".to_string(),
            })?;
        let db = get_db(&self.state)?;
        let result = spawn_blocking(move || {
            db.with_conn(|conn| update_row_inner(conn, &table, &pk_value, &updates, &tenant_id))
        })
        .await
        .map_err(|e| ApiError::Internal {
            message: format!("数据库任务失败: {e}"),
        })??;
        Ok((200, result))
    }

    // ─── 端点 6：table_delete_row（原 DELETE /table/{table}/{pk}） ─────

    async fn delete_row(&self, params: &Value) -> Result<(u16, Value), ApiError> {
        let headers = Self::auth_headers(params);
        let tenant_id = require_admin_role(&self.state, &headers).await?;
        let table = Self::require_str(params, "table")?.to_string();
        let pk_value = Self::require_str(params, "pk_value")?.to_string();
        let db = get_db(&self.state)?;
        let result = spawn_blocking(move || {
            db.with_conn(|conn| delete_row_inner(conn, &table, &pk_value, &tenant_id))
        })
        .await
        .map_err(|e| ApiError::Internal {
            message: format!("数据库任务失败: {e}"),
        })??;
        Ok((200, result))
    }

    // ─── 端点 7：execute（原 POST /execute，5s 超时） ──────────────────

    async fn execute_sql(&self, params: &Value) -> Result<(u16, Value), ApiError> {
        let headers = Self::auth_headers(params);
        let _tenant_id = require_admin_role(&self.state, &headers).await?;
        let sql = Self::require_str(params, "sql")?.to_string();
        let confirm = params
            .get("confirm")
            .and_then(|v| v.as_bool())
            .unwrap_or(false);
        let db = get_db(&self.state)?;
        let handle =
            spawn_blocking(move || db.with_conn(|conn| execute_sql_inner(conn, &sql, confirm)));
        let result = tokio::time::timeout(Duration::from_secs(5), handle)
            .await
            .map_err(|_| ApiError::Internal {
                message: "SQL 执行超时（>5s）".to_string(),
            })?
            .map_err(|e| ApiError::Internal {
                message: format!("数据库任务失败: {e}"),
            })??;
        Ok((200, result))
    }

    // ─── 端点 8：clear_execution_data（全量执行数据清理） ────────────────
    // 调试中心"清空全部执行记录与轨迹"的内核侧落点：快照备份 + 事务清 9 表
    //（users 保留）+ 内存 registry 同清。活跃管道防呆（409）在 inner 内。

    async fn clear_execution_data(&self, params: &Value) -> Result<(u16, Value), ApiError> {
        let headers = Self::auth_headers(params);
        let _tenant_id = require_admin_role(&self.state, &headers).await?;
        let db = get_db(&self.state)?;
        let result =
            spawn_blocking(move || db.with_conn(crate::db_routes::clear_execution_data_inner))
                .await
                .map_err(|e| ApiError::Internal {
                    message: format!("数据库任务失败: {e}"),
                })??;
        Ok((200, result))
    }
}

/// ApiError → (HTTP 状态码, 消息)。与拆分前 `ApiError::IntoResponse` 的映射一致。
fn api_error_parts(e: &ApiError) -> (u16, String) {
    match e {
        ApiError::BadRequest { message } => (400, message.clone()),
        ApiError::Unauthorized { message } => (401, message.clone()),
        ApiError::Forbidden { message } => (403, message.clone()),
        ApiError::NotFound { message } => (404, message.clone()),
        ApiError::Conflict { message } => (409, message.clone()),
        ApiError::UnprocessableEntity { message } => (422, message.clone()),
        ApiError::TooManyRequests { message, .. } => (429, message.clone()),
        ApiError::Internal { message } | ApiError::WebSocket { message } => (500, message.clone()),
        ApiError::ServiceUnavailable { message } => (503, message.clone()),
    }
}

#[async_trait]
impl CapabilityHandler for DbAdminCapabilityHandler {
    fn namespace(&self) -> &str {
        NAMESPACE
    }

    async fn handle(&self, method: &str, params: Value) -> Result<Value, McpError> {
        let result: Result<(u16, Value), ApiError> = match method {
            "list_tables" => self.list_tables(&params).await,
            "table_query" => self.query_rows(&params).await,
            "table_insert" => self.insert_row(&params).await,
            "table_get_row" => self.get_row(&params).await,
            "table_update_row" => self.update_row(&params).await,
            "table_delete_row" => self.delete_row(&params).await,
            "execute" => self.execute_sql(&params).await,
            "clear_execution_data" => self.clear_execution_data(&params).await,
            other => {
                return Err(McpError::Protocol {
                    message: format!(
                        "{NAMESPACE}.{other} not implemented (known: list_tables, table_query, \
                         table_insert, table_get_row, table_update_row, table_delete_row, execute, \
                         clear_execution_data)"
                    ),
                });
            }
        };
        Ok(match result {
            Ok((status, body)) => json!({ "status": status, "body": body }),
            Err(e) => {
                let (status, message) = api_error_parts(&e);
                json!({
                    "status": status,
                    "error": { "code": status.to_string(), "message": message },
                })
            }
        })
    }
}

// ─── 测试 ────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;
    use agentos_http::auth::{default_users, encode_token, TokenType};
    use agentos_mcp::CapabilityRouter;
    use serde_json::json;

    /// 内存库 + 仅注入 db 的 state（无 store：token 校验走内置 admin 回退）。
    /// 专用夹具表 test_notes：0.1 投影表 memory 已 DROP（2026-08-19），通用
    /// CRUD/过滤/租户隔离语义用结构等价测试表承载，断言语义不变。
    fn handler_with_db() -> (DbAdminCapabilityHandler, Arc<agentos_engine::SqliteStore>) {
        let store = Arc::new(agentos_engine::SqliteStore::open_memory().unwrap());
        store
            .with_conn(|conn| {
                conn.execute_batch(
                    "CREATE TABLE test_notes (                         id TEXT PRIMARY KEY, content TEXT, note_type TEXT, score REAL,                         tenant_id TEXT NOT NULL DEFAULT 'default', created_at TEXT NOT NULL                     );",
                )
                .unwrap();
                Ok::<(), String>(())
            })
            .unwrap();
        (
            DbAdminCapabilityHandler::new(None, Some(store.clone())),
            store,
        )
    }

    /// 铸造内置 admin 的 access token（与 api 登录签发同格式）。
    fn admin_token() -> String {
        let admin = default_users().into_iter().next().unwrap();
        encode_token(TokenType::Access, &admin, 3600)
    }

    fn authed(extra: Value) -> Value {
        let mut params = extra;
        params["_authorization"] = json!(format!("Bearer {}", admin_token()));
        params
    }

    #[tokio::test]
    async fn list_tables_without_auth_returns_401_envelope() {
        let (handler, _store) = handler_with_db();
        let envelope = handler.handle("list_tables", json!({})).await.unwrap();
        assert_eq!(envelope["status"], 401, "无凭证应 401: {envelope}");
        assert!(envelope["error"]["message"].is_string());
    }

    #[tokio::test]
    async fn list_tables_with_admin_token_returns_tables() {
        let (handler, _store) = handler_with_db();
        let envelope = handler
            .handle("list_tables", authed(json!({})))
            .await
            .unwrap();
        assert_eq!(envelope["status"], 200, "{envelope}");
        let names: Vec<&str> = envelope["body"]["tables"]
            .as_array()
            .unwrap()
            .iter()
            .map(|t| t["name"].as_str().unwrap())
            .collect();
        assert!(names.contains(&"traces"), "应枚举引擎表: {names:?}");
    }

    #[tokio::test]
    async fn query_rows_multi_filter_and_at_capability_layer() {
        // capability 层 filter 接受数组——多条件 AND 全量语义在此保留
        //（HTTP 面经 dispatcher 的单值 query 透传会塌缩，见模块文档）。
        let (handler, store) = handler_with_db();
        store
            .with_conn(|conn| {
                for (i, (mt, sc)) in
                    [("episode", 1.0f64), ("episode", 5.0), ("semantic", 2.0)].iter().enumerate()
                {
                    conn.execute(
                        "INSERT INTO test_notes (id, content, note_type, score, tenant_id, created_at) VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
                        rusqlite::params![
                            format!("mf{i}"),
                            format!("content {i}"),
                            mt,
                            sc,
                            "default",
                            format!("2025-01-0{}T00:00:00Z", i + 1),
                        ],
                    )
                    .unwrap();
                }
                Ok::<(), String>(())
            })
            .unwrap();
        let envelope = handler
            .handle(
                "table_query",
                authed(json!({
                    "table": "test_notes",
                    "filter": ["note_type:eq:episode", "score:gt:3"],
                })),
            )
            .await
            .unwrap();
        assert_eq!(envelope["status"], 200, "{envelope}");
        assert_eq!(envelope["body"]["total"], 1, "多条件 AND 交集: {envelope}");
        assert_eq!(envelope["body"]["rows"][0]["id"], "mf1");
    }

    #[tokio::test]
    async fn insert_get_update_delete_roundtrip() {
        let (handler, _store) = handler_with_db();
        // 插入 → 201 + row/row_id
        let env = handler
            .handle(
                "table_insert",
                authed(json!({
                    "table": "test_notes",
                    "row": { "id": "cap1", "content": "hello", "note_type": "episode", "created_at": "2025-01-01T00:00:00Z" },
                })),
            )
            .await
            .unwrap();
        assert_eq!(env["status"], 201, "{env}");
        assert_eq!(env["body"]["row_id"], "cap1");
        assert_eq!(env["body"]["row"]["tenant_id"], "default", "租户自动注入");

        // 单行读
        let env = handler
            .handle(
                "table_get_row",
                authed(json!({ "table": "test_notes", "pk_value": "cap1" })),
            )
            .await
            .unwrap();
        assert_eq!(env["status"], 200);
        assert_eq!(env["body"]["content"], "hello");

        // 更新
        let env = handler
            .handle(
                "table_update_row",
                authed(json!({ "table": "test_notes", "pk_value": "cap1", "updates": { "content": "updated" } })),
            )
            .await
            .unwrap();
        assert_eq!(env["status"], 200, "{env}");
        assert_eq!(env["body"]["row"]["content"], "updated");

        // 更新不存在 → 404
        let env = handler
            .handle(
                "table_update_row",
                authed(
                    json!({ "table": "test_notes", "pk_value": "nope", "updates": { "content": "x" } }),
                ),
            )
            .await
            .unwrap();
        assert_eq!(env["status"], 404, "{env}");

        // 删除
        let env = handler
            .handle(
                "table_delete_row",
                authed(json!({ "table": "test_notes", "pk_value": "cap1" })),
            )
            .await
            .unwrap();
        assert_eq!(env["status"], 200);
        assert_eq!(env["body"]["deleted"], true);
    }

    #[tokio::test]
    async fn execute_sql_write_requires_confirm() {
        let (handler, _store) = handler_with_db();
        let envelope = handler
            .handle(
                "execute",
                authed(json!({
                    "sql": "UPDATE test_notes SET content='x' WHERE id='none'",
                    "confirm": false,
                })),
            )
            .await
            .unwrap();
        assert_eq!(
            envelope["status"], 400,
            "写语句无 confirm 应 400: {envelope}"
        );
    }

    #[tokio::test]
    async fn execute_sql_dangerous_returns_403_envelope() {
        let (handler, _store) = handler_with_db();
        let envelope = handler
            .handle(
                "execute",
                authed(json!({ "sql": "DROP TABLE test_notes", "confirm": true })),
            )
            .await
            .unwrap();
        assert_eq!(envelope["status"], 403, "DROP 应 403: {envelope}");
    }

    #[tokio::test]
    async fn unknown_method_rejected() {
        let (handler, _store) = handler_with_db();
        let err = handler.handle("tables/list_tables", json!({})).await;
        assert!(err.is_err(), "含 / 的 method 不在清单，应拒绝");
        let msg = format!("{}", err.unwrap_err());
        assert!(msg.contains("not implemented"), "{msg}");
    }

    #[tokio::test]
    async fn registry_route_via_trait_roundtrip() {
        // 经 CapabilityHandlerRegistry（生产 reader loop 的真实路由路径）验证注册即路由。
        let registry = Arc::new(agentos_mcp::CapabilityHandlerRegistry::new());
        let (handler, _store) = handler_with_db();
        registry.register(Arc::new(handler));
        assert!(registry.has_namespace(NAMESPACE));
        let router: Arc<dyn CapabilityRouter> = registry;
        assert!(router.known_namespaces().contains(&NAMESPACE.to_string()));
        let envelope = router
            .handle(NAMESPACE, "list_tables", authed(json!({})))
            .await
            .unwrap();
        assert_eq!(envelope["status"], 200);
    }

    // ─── clear_execution_data（第 8 method）────────────────────────────
    // 涉及全局 pipeline_state_registry 的场景合并在单个串行测试里
    // （全局单例 + cargo 并行测试 = 串扰源，见 clear_execution_data_scenarios_matrix）。

    /// 播种全量执行数据（9 表）+ users 1 行；运行状态与管道名可参数化。
    /// runs/branches 已退役（ADR 2026-09-18）：运行簿记 = pipeline_state 标量键。
    fn seed_execution_data(store: &agentos_engine::SqliteStore, runs_status: &str, pid: &str) {
        store
            .with_conn(|conn| {
                conn.execute_batch(&format!(
                    "INSERT INTO traces (trace_id, pipeline_id, seq, plugin_id, patch_type, patch_data, created_at) VALUES
                        ('t1','{pid}',1,'p','StateUpdate','{{}}','2026-01-01T00:00:00Z');
                     INSERT INTO blobs (blob_id, mime_type, size_bytes, data, created_at) VALUES
                        ('bl1','application/json',2,x'7B7D','2026-01-01T00:00:00Z');
                     INSERT INTO sessions (thread_id, created_at, updated_at) VALUES ('th1','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z');
                     INSERT INTO pipeline_sessions (pipeline_id, thread_id, created_at) VALUES ('{pid}','th1','2026-01-01T00:00:00Z');
                     INSERT OR IGNORE INTO pipeline_state (pipeline_id, field_key, value, value_kind, tenant_id, updated_at) VALUES
                        ('{pid}','track.total_tokens','10','int','default','2026-01-01T00:00:00Z'),
                        ('{pid}','run_id','run1','str','default','2026-01-01T00:00:00Z'),
                        ('{pid}','run_status','{runs_status}','str','default','2026-01-01T00:00:00Z'),
                        ('pipe_done','run_id','run2','str','default','2026-01-01T00:00:00Z'),
                        ('pipe_done','run_status','completed','str','default','2026-01-01T00:00:00Z');
                     INSERT INTO pipeline_checkpoints (checkpoint_id, pipeline_id, step_no, state_json, created_at) VALUES ('cp1','{pid}',1,'{{}}','2026-01-01T00:00:00Z');
                     INSERT INTO message_slots (tenant_id, pipeline_id, seq, message_id, blob_id, run_id, created_at) VALUES ('default','{pid}',1,'m1','bl1','run1','2026-01-01T00:00:00Z');
                     INSERT INTO message_segments (id, tenant_id, pipeline_id, base_seq, base_len, members_blob_id, created_at) VALUES ('seg1','default','{pid}',1,1,'bl1','2026-01-01T00:00:00Z');
                     INSERT INTO pipeline_pending_inputs (id, pipeline_id, tenant_id, client_message_id, created_at, request) VALUES ('pin1','{pid}','default','','2026-01-01T00:00:00Z','{{\"pipeline_id\":\"{pid}\",\"content\":\"hi\"}}');
                     INSERT INTO users (user_id, username, password, role, tenant_id, created_at) VALUES ('u_test','tester','x','user','default','2026-01-01T00:00:00Z');"
                ))
                .unwrap();
                Ok::<(), String>(())
            })
            .unwrap();
    }

    fn count_table(store: &agentos_engine::SqliteStore, table: &str) -> i64 {
        store
            .with_conn(|conn| {
                Ok::<i64, String>(
                    conn.query_row(&format!("SELECT COUNT(*) FROM {table}"), [], |r| r.get(0))
                        .unwrap(),
                )
            })
            .unwrap()
    }

    const NINE_TABLES: [&str; 9] = [
        "traces",
        "blobs",
        "sessions",
        "pipeline_sessions",
        "pipeline_state",
        "pipeline_checkpoints",
        "message_slots",
        "message_segments",
        "pipeline_pending_inputs",
    ];

    #[tokio::test]
    async fn clear_execution_data_without_auth_returns_401() {
        let (handler, _store) = handler_with_db();
        let envelope = handler
            .handle("clear_execution_data", json!({}))
            .await
            .unwrap();
        assert_eq!(envelope["status"], 401, "无凭证应 401: {envelope}");
    }

    #[tokio::test]
    async fn clear_execution_data_non_admin_returns_403() {
        // 带真实 store（播种 user 角色用户）：token 可解析出 role=user → 403。
        let store = Arc::new(agentos_engine::SqliteStore::open_memory().unwrap());
        store
            .with_conn(|conn| {
                conn.execute(
                    "INSERT INTO users (user_id, username, password, role, tenant_id, created_at)
                     VALUES ('u_test','tester','x','user','default','2026-01-01T00:00:00Z')",
                    [],
                )
                .unwrap();
                Ok::<(), String>(())
            })
            .unwrap();
        let handler = DbAdminCapabilityHandler::new(Some(store.clone()), Some(store));
        let user = agentos_http::auth::BuiltInUser {
            id: "u_test".to_string(),
            username: "tester".to_string(),
            password: "x".to_string(),
            email: String::new(),
            role: "user".to_string(),
            tenant_id: "default".to_string(),
            created_at: "2026-01-01T00:00:00Z".to_string(),
            must_change_password: false,
        };
        let mut params = json!({});
        params["_authorization"] = json!(format!(
            "Bearer {}",
            encode_token(TokenType::Access, &user, 3600)
        ));
        let envelope = handler
            .handle("clear_execution_data", params)
            .await
            .unwrap();
        assert_eq!(envelope["status"], 403, "user 角色应 403: {envelope}");
    }

    #[tokio::test]
    #[allow(clippy::await_holding_lock)] // 全程持锁=整用例串行化的目的本身，同任务不重入
    async fn clear_execution_data_scenarios_matrix() {
        let _guard = crate::CLEAR_EXEC_REGISTRY_LOCK
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        let registry = agentos_session::pipeline_state_registry::global_registry();

        // 场景 1：真运行中（DB running + 内存 registry 命中）→ 409，数据不动。
        let (handler, store) = handler_with_db();
        seed_execution_data(&store, "running", "pipe_live");
        registry.get_or_init(
            "default",
            "pipe_live",
            "th1",
            "agentos",
            json!({"messages": []}),
        );
        let envelope = handler
            .handle("clear_execution_data", authed(json!({})))
            .await
            .unwrap();
        assert_eq!(envelope["status"], 409, "运行中管道应拒绝: {envelope}");
        assert_eq!(count_table(&store, "pipeline_state"), 5, "拒绝时数据未动");
        assert_eq!(count_table(&store, "message_slots"), 1);
        assert_eq!(count_table(&store, "message_segments"), 1);
        assert_eq!(count_table(&store, "pipeline_pending_inputs"), 1);
        assert_eq!(count_table(&store, "users"), 1);

        // 场景 2：僵尸 running（DB 残留但内存无条目，重启后典型态）→ 放行；
        // 同时验证 9 表清空、users 保留、内存 registry 同清、内存库无备份、幂等。
        registry.remove("default", "pipe_live");
        let envelope = handler
            .handle("clear_execution_data", authed(json!({})))
            .await
            .unwrap();
        assert_eq!(envelope["status"], 200, "僵尸 running 应放行: {envelope}");
        let body = envelope["body"].clone();
        // 播种行数：traces1+blobs1+sessions1+pipeline_sessions1+pipeline_state5
        //           +checkpoints1+message_slots1+segments1+pending1 = 13
        assert_eq!(body["cleared_count"], 13, "清除计数=播种总数: {body}");
        for t in NINE_TABLES {
            assert_eq!(count_table(&store, t), 0, "{t} 应清空");
        }
        assert_eq!(count_table(&store, "users"), 1, "users 必须保留");
        assert!(
            !registry.contains("default", "pipe_live"),
            "内存 registry 应同步清空"
        );
        assert!(body["backup_path"].is_null(), "内存库不产备份: {body}");
        // 幂等：再清一次仍 200，计数为 0
        let envelope2 = handler
            .handle("clear_execution_data", authed(json!({})))
            .await
            .unwrap();
        assert_eq!(envelope2["status"], 200);
        assert_eq!(
            envelope2["body"]["cleared_count"], 0,
            "空库再清=0: {envelope2}"
        );

        // 场景 3：文件库 → 生成 .clear-backup-* 备份文件（含 users 快照）。
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("kernel.db");
        let fstore =
            Arc::new(agentos_engine::SqliteStore::open(db_path.to_str().unwrap()).unwrap());
        seed_execution_data(&fstore, "completed", "pipe_done");
        let fhandler = DbAdminCapabilityHandler::new(None, Some(fstore.clone()));
        let envelope = fhandler
            .handle("clear_execution_data", authed(json!({})))
            .await
            .unwrap();
        assert_eq!(envelope["status"], 200, "{envelope}");
        let backup = envelope["body"]["backup_path"]
            .as_str()
            .unwrap()
            .to_string();
        assert!(backup.contains("clear-backup-"), "备份名带标记: {backup}");
        let meta = std::fs::metadata(&backup).unwrap();
        assert!(meta.len() > 0, "备份文件非空");
        // 备份是清理前快照：恢复出的备份库仍含清理前数据（VACUUM INTO 一致性）
        let bconn = rusqlite::Connection::open(&backup).unwrap();
        let state_rows: i64 = bconn
            .query_row("SELECT COUNT(*) FROM pipeline_state", [], |r| r.get(0))
            .unwrap();
        assert_eq!(state_rows, 3, "备份保留清理前数据");
        let users: i64 = bconn
            .query_row("SELECT COUNT(*) FROM users", [], |r| r.get(0))
            .unwrap();
        assert_eq!(users, 1, "备份含 users");

        registry.clear(); // 全局单例：测试收尾清场
    }

    // ── 未注入 db 的诚实降级（8 method 全覆盖）──

    /// db 未注入 → 每个 method 都报 400「统一数据接口未启用」，不 panic、
    /// 不静默返回空结果。用无 store 的 state（认证走内置 admin 回退）让
    /// 鉴权先过，从而精确定位到 db 缺失这一层。
    #[tokio::test]
    async fn missing_db_reports_400_for_every_method() {
        let handler = DbAdminCapabilityHandler::new(None, None);
        let cases: [(&str, Value); 8] = [
            ("list_tables", json!({})),
            ("table_query", json!({ "table": "test_notes" })),
            ("table_insert", json!({ "table": "test_notes", "row": {} })),
            (
                "table_get_row",
                json!({ "table": "test_notes", "pk_value": "x" }),
            ),
            (
                "table_update_row",
                json!({ "table": "test_notes", "pk_value": "x", "updates": {} }),
            ),
            (
                "table_delete_row",
                json!({ "table": "test_notes", "pk_value": "x" }),
            ),
            ("execute", json!({ "sql": "SELECT 1" })),
            ("clear_execution_data", json!({})),
        ];
        for (method, params) in cases {
            let envelope = handler.handle(method, authed(params)).await.unwrap();
            assert_eq!(envelope["status"], 400, "{method} 缺 db 应 400: {envelope}");
            assert!(
                envelope["error"]["message"]
                    .as_str()
                    .unwrap()
                    .contains("统一数据接口未启用"),
                "{method} 错误文案应说明原因: {envelope}"
            );
        }
    }

    // ── 必填参数缺失 / 类型不符 → 400 ──

    /// table 参数缺失或非字符串 → 400 且报文点名 table。
    /// 表驱动覆盖 query/insert/get/update/delete 五条需要 table 的 method。
    #[tokio::test]
    async fn missing_table_param_is_bad_request() {
        let (handler, _store) = handler_with_db();
        let methods = [
            "table_query",
            "table_insert",
            "table_get_row",
            "table_update_row",
            "table_delete_row",
        ];
        for method in methods {
            // 完全缺 table
            let envelope = handler.handle(method, authed(json!({}))).await.unwrap();
            assert_eq!(envelope["status"], 400, "{method} 缺 table 应 400");
            assert!(
                envelope["error"]["message"]
                    .as_str()
                    .unwrap()
                    .contains("table"),
                "{method} 报文应点名 table: {envelope}"
            );

            // table 存在但非字符串
            let envelope = handler
                .handle(method, authed(json!({ "table": 42 })))
                .await
                .unwrap();
            assert_eq!(
                envelope["status"], 400,
                "{method} 非字符串 table 应 400: {envelope}"
            );
        }
    }

    /// insert 缺 row / update 缺 updates / execute 缺 sql → 400 且报文点名。
    #[tokio::test]
    async fn missing_payload_params_are_bad_request() {
        let (handler, _store) = handler_with_db();

        let envelope = handler
            .handle("table_insert", authed(json!({ "table": "test_notes" })))
            .await
            .unwrap();
        assert_eq!(envelope["status"], 400, "缺 row 应 400: {envelope}");
        assert!(envelope["error"]["message"]
            .as_str()
            .unwrap()
            .contains("row"));

        let envelope = handler
            .handle(
                "table_update_row",
                authed(json!({ "table": "test_notes", "pk_value": "x" })),
            )
            .await
            .unwrap();
        assert_eq!(envelope["status"], 400, "缺 updates 应 400: {envelope}");
        assert!(envelope["error"]["message"]
            .as_str()
            .unwrap()
            .contains("updates"));

        let envelope = handler.handle("execute", authed(json!({}))).await.unwrap();
        assert_eq!(envelope["status"], 400, "缺 sql 应 400: {envelope}");
        assert!(envelope["error"]["message"]
            .as_str()
            .unwrap()
            .contains("sql"));
    }

    // ── list_params 解析：limit/offset/filter/sort 的数字与字符串两形态 ──

    /// limit/offset 接受 JSON 数字与数字字符串两形态（HTTP query 透传为字符串）；
    /// 非法值忽略（保持 None 语义，不报错、不误设 0）。
    #[test]
    fn list_params_accepts_numbers_and_numeric_strings() {
        let numeric = DbAdminCapabilityHandler::list_params(&json!({ "limit": 25, "offset": 5 }));
        assert_eq!(numeric.limit, Some(25));
        assert_eq!(numeric.offset, Some(5));

        let stringly =
            DbAdminCapabilityHandler::list_params(&json!({ "limit": "30", "offset": "7" }));
        assert_eq!(stringly.limit, Some(30), "数字字符串应可解析");
        assert_eq!(stringly.offset, Some(7));

        let invalid = DbAdminCapabilityHandler::list_params(
            &json!({ "limit": "not-a-number", "offset": true }),
        );
        assert_eq!(invalid.limit, None, "非法 limit 应忽略");
        assert_eq!(invalid.offset, None, "非法 offset 应忽略");
    }

    /// filter 接受单字符串与字符串数组；数组中的非字符串元素丢弃（不 panic）。
    #[test]
    fn list_params_filter_accepts_string_and_array() {
        let single = DbAdminCapabilityHandler::list_params(&json!({ "filter": "a=1" }));
        assert_eq!(single.filter, vec!["a=1".to_string()]);

        let multi = DbAdminCapabilityHandler::list_params(&json!({ "filter": ["a=1", "b=2"] }));
        assert_eq!(multi.filter, vec!["a=1".to_string(), "b=2".to_string()]);

        let mixed = DbAdminCapabilityHandler::list_params(
            &json!({ "filter": ["ok", 42, null, {"x": 1}, "also-ok"] }),
        );
        assert_eq!(
            mixed.filter,
            vec!["ok".to_string(), "also-ok".to_string()],
            "非字符串元素应丢弃: {mixed:?}"
        );

        let none = DbAdminCapabilityHandler::list_params(&json!({ "filter": 7 }));
        assert!(none.filter.is_empty(), "非字符串/数组的 filter 忽略");
    }

    /// sort 仅接受字符串；缺省为 None（调用方默认排序）。
    #[test]
    fn list_params_sort_only_from_string() {
        let s = DbAdminCapabilityHandler::list_params(&json!({ "sort": "created_at:desc" }));
        assert_eq!(s.sort.as_deref(), Some("created_at:desc"));
        let none = DbAdminCapabilityHandler::list_params(&json!({ "sort": 123 }));
        assert_eq!(none.sort, None, "非字符串 sort 忽略");
        assert_eq!(DbAdminCapabilityHandler::list_params(&json!({})).sort, None);
    }

    // ── 角色门：viewer 读放行 / 写拒绝 ──

    /// viewer 角色：只读 method 放行，写 method → 403（读写分权的最小验证）。
    #[tokio::test]
    async fn viewer_can_read_but_not_write() {
        let sqlite = Arc::new(agentos_engine::SqliteStore::open_memory().unwrap());
        sqlite
            .with_conn(|conn| {
                conn.execute(
                    "INSERT INTO users (user_id, username, password, role, tenant_id, created_at)
                     VALUES ('u_view','v','x','viewer','default','2026-01-01T00:00:00Z')",
                    [],
                )
                .unwrap();
                Ok::<(), String>(())
            })
            .unwrap();
        let handler = DbAdminCapabilityHandler::new(Some(sqlite.clone()), Some(sqlite));

        let viewer = agentos_http::auth::BuiltInUser {
            id: "u_view".to_string(),
            username: "v".to_string(),
            password: "x".to_string(),
            email: String::new(),
            role: "viewer".to_string(),
            tenant_id: "default".to_string(),
            created_at: "2026-01-01T00:00:00Z".to_string(),
            must_change_password: false,
        };
        let mut params = json!({});
        params["_authorization"] = json!(format!(
            "Bearer {}",
            encode_token(TokenType::Access, &viewer, 3600)
        ));

        // 只读放行
        let envelope = handler.handle("list_tables", params.clone()).await.unwrap();
        assert_eq!(envelope["status"], 200, "viewer 读应放行: {envelope}");

        // 写拒绝
        let mut write_params = params.clone();
        write_params["table"] = json!("test_notes");
        write_params["row"] = json!({"id": "n1", "content": "x", "note_type": "t",
            "score": 1.0, "tenant_id": "default", "created_at": "2026-01-01T00:00:00Z"});
        let envelope = handler.handle("table_insert", write_params).await.unwrap();
        assert_eq!(envelope["status"], 403, "viewer 写应 403: {envelope}");
        assert!(
            envelope["error"]["message"]
                .as_str()
                .unwrap()
                .contains("admin"),
            "403 报文应说明需要 admin: {envelope}"
        );
    }

    // ── 未知 method 的报错列出已知清单 ──

    /// 未实现的 method → McpError 且报文列出已知 method 清单（排障友好）。
    #[tokio::test]
    async fn unknown_method_error_lists_known_methods() {
        let (handler, _store) = handler_with_db();
        let err = handler.handle("table_drop", json!({})).await.unwrap_err();
        let msg = format!("{err}");
        assert!(msg.contains("table_drop"), "应报出请求的 method: {msg}");
        assert!(msg.contains("not implemented"), "{msg}");
        for known in [
            "list_tables",
            "table_query",
            "execute",
            "clear_execution_data",
        ] {
            assert!(msg.contains(known), "报文应列出已知 method {known}: {msg}");
        }
    }

    // ── db_routes 辅助函数：list_table_names / get_table_columns ──

    /// 列结构导出：pk / notnull / type 三属性如实反映 DDL，供前端建表视图。
    #[tokio::test]
    async fn get_table_columns_reports_pk_notnull_and_types() {
        let (handler, store) = handler_with_db();
        let _ = handler;

        let cols = store
            .with_conn(|conn| crate::db_routes::get_table_columns(conn, "test_notes"))
            .unwrap();
        let by_name: std::collections::HashMap<&str, &crate::db_routes::ColumnMeta> =
            cols.iter().map(|c| (c.name.as_str(), c)).collect();

        assert!(by_name["id"].pk, "id 应标为主键");
        assert!(!by_name["content"].pk, "content 非主键");
        assert_eq!(by_name["id"].type_name.to_uppercase(), "TEXT");
        assert_eq!(by_name["score"].type_name.to_uppercase(), "REAL");
        // tenant_id / created_at 声明 NOT NULL
        assert!(by_name["tenant_id"].notnull, "tenant_id 声明 NOT NULL");
        assert!(by_name["created_at"].notnull, "created_at 声明 NOT NULL");

        // 不存在的表：PRAGMA table_info 对未知表返回空结果集（SQLite 语义），
        // 故本层返回空列表——表名合法性由消费方（require_str + 白名单/查询失败）把关。
        let unknown = store
            .with_conn(|conn| crate::db_routes::get_table_columns(conn, "no_such_table"))
            .expect("PRAGMA 对未知表不报错");
        assert!(unknown.is_empty(), "未知表列列表为空: {unknown:?}");
    }

    /// list_table_names：返回库内表名集合，含投影表；未知库结构不 panic。
    #[tokio::test]
    async fn list_table_names_includes_projection_tables() {
        let (_handler, store) = handler_with_db();
        let names = store.with_conn(crate::db_routes::list_table_names).unwrap();
        for expected in ["traces", "blobs", "sessions", "message_slots"] {
            assert!(
                names.iter().any(|n| n == expected),
                "应包含投影表 {expected}: {names:?}"
            );
        }
        assert!(
            names.iter().any(|n| n == "test_notes"),
            "应包含夹具表: {names:?}"
        );
    }
}
