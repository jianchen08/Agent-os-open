//! 垫片 crate：上游的 `codex-guardian-reviewer` 已整个裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! 下面的实现只覆盖保留文件实际用到的面：审批动作的请求形态与 JSON 渲染。
//! - codex-core: guardian_approval_request_to_json

use codex_protocol::models::AdditionalPermissionProfile;
use codex_protocol::models::SandboxPermissions;
use codex_utils_path_uri::LegacyAppPathString;
use codex_utils_path_uri::PathUri;

/// 交给 Guardian 复审的审批请求（保留文件只构造这两个变体）。
#[derive(Clone, PartialEq)]
pub enum GuardianApprovalRequest {
    ExecCommand {
        id: String,
        environment_id: String,
        command: Vec<String>,
        cwd: PathUri,
        /// 执行器原生路径渲染；cwd 保留类型化形式做归因。
        guardian_cwd: LegacyAppPathString,
        sandbox_permissions: SandboxPermissions,
        additional_permissions: Option<AdditionalPermissionProfile>,
        justification: Option<String>,
        tty: bool,
    },
    WriteStdin {
        id: String,
        approval_id: String,
        environment_id: String,
        process_id: i32,
        /// 终端的启动命令，不是它当前的状态。
        original_command: String,
        input: String,
        cwd: PathUri,
        tty: bool,
        sandbox_permissions: SandboxPermissions,
        additional_permissions: Option<AdditionalPermissionProfile>,
    },
}

/// 审批请求的可审视图。请求里可能带凭据，Debug 输出不展开动作参数。
pub fn guardian_approval_request_to_json(
    action: &GuardianApprovalRequest,
) -> serde_json::Result<serde_json::Value> {
    let mut map = serde_json::Map::new();
    match action {
        GuardianApprovalRequest::ExecCommand {
            id,
            environment_id,
            command,
            cwd,
            guardian_cwd,
            sandbox_permissions,
            additional_permissions,
            justification,
            tty,
        } => {
            map.insert("type".into(), serde_json::json!("exec_command"));
            map.insert("id".into(), serde_json::json!(id));
            map.insert("environment_id".into(), serde_json::json!(environment_id));
            map.insert("command".into(), serde_json::json!(command));
            map.insert("cwd".into(), serde_json::json!(cwd.to_string()));
            map.insert("guardian_cwd".into(), serde_json::json!(guardian_cwd.as_str()));
            map.insert(
                "sandbox_permissions".into(),
                serde_json::to_value(sandbox_permissions)?,
            );
            map.insert(
                "additional_permissions".into(),
                serde_json::to_value(additional_permissions)?,
            );
            map.insert("justification".into(), serde_json::json!(justification));
            map.insert("tty".into(), serde_json::json!(tty));
        }
        GuardianApprovalRequest::WriteStdin {
            id,
            approval_id,
            environment_id,
            process_id,
            original_command,
            input,
            cwd,
            tty,
            sandbox_permissions,
            additional_permissions,
        } => {
            map.insert("type".into(), serde_json::json!("write_stdin"));
            map.insert("id".into(), serde_json::json!(id));
            map.insert("approval_id".into(), serde_json::json!(approval_id));
            map.insert("environment_id".into(), serde_json::json!(environment_id));
            map.insert("process_id".into(), serde_json::json!(process_id));
            map.insert(
                "original_command".into(),
                serde_json::json!(original_command),
            );
            map.insert("input".into(), serde_json::json!(input));
            map.insert("cwd".into(), serde_json::json!(cwd.to_string()));
            map.insert("tty".into(), serde_json::json!(tty));
            map.insert(
                "sandbox_permissions".into(),
                serde_json::to_value(sandbox_permissions)?,
            );
            map.insert(
                "additional_permissions".into(),
                serde_json::to_value(additional_permissions)?,
            );
        }
    }
    Ok(serde_json::Value::Object(map))
}
