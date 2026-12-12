//! Shared tool definitions and Responses API tool primitives that can live
//! outside `codex-core`.

mod dynamic_tool;
mod goal_spec;
mod json_schema;
mod mcp_tool;
mod output_schema;
mod responses_api;
mod tool_definition;
mod tool_spec;

pub use codex_protocol::ToolName;
pub use dynamic_tool::parse_dynamic_tool;
pub use goal_spec::CREATE_GOAL_TOOL_NAME;
pub use goal_spec::GET_GOAL_TOOL_NAME;
pub use goal_spec::GOALS_NAMESPACE;
pub use goal_spec::UPDATE_GOAL_TOOL_NAME;
pub use json_schema::JsonSchema;
pub use json_schema::has_encrypted_arguments;
pub use mcp_tool::mcp_call_tool_result_output_schema;
pub use mcp_tool::parse_agent_plugin_mcp_tool;
pub use mcp_tool::parse_mcp_tool;
pub use output_schema::ToolOutputSchema;
pub use responses_api::FreeformTool;
pub use responses_api::LoadableToolSpec;
pub use responses_api::ResponsesApiNamespace;
pub use responses_api::ResponsesApiNamespaceTool;
pub use responses_api::ResponsesApiTool;
pub use responses_api::default_namespace_description;
pub use tool_definition::ToolDefinition;
pub use tool_spec::ToolSpec;
