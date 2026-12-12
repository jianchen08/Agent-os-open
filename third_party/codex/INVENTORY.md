# 搬运清单

由 `scripts/vendor_codex_stack.py` 生成，手改无效。裁掉项的理由见功能点设计 §2.2。

| crate | 目录 | verbatim | derived | shim | test | 没搬的模块 |
|---|---|---|---|---|---|---|
| codex-api | codex-api | 3 | 2 | 0 | 0 | 40 |
| codex-apply-patch | apply-patch | 6 | 2 | 0 | 1 | 1 |
| codex-async-utils | async-utils | 2 | 1 | 0 | 0 | 0 |
| codex-build-info | build-info | 2 | 1 | 0 | 1 | 0 |
| codex-client | codex-client | 2 | 2 | 0 | 0 | 2 |
| codex-config | config | 67 | 3 | 0 | 44 | 6 |
| codex-core | core | 21 | 14 | 32 | 9 | 461 |
| codex-exec-server | exec-server | 59 | 10 | 14 | 18 | 44 |
| codex-exec-server-protocol | exec-server-protocol | 7 | 1 | 0 | 3 | 0 |
| codex-execpolicy | execpolicy | 3 | 2 | 0 | 0 | 2 |
| codex-execpolicy-rules | execpolicy-rules | 5 | 2 | 0 | 0 | 0 |
| codex-extension-items | ext/items | 4 | 1 | 0 | 1 | 0 |
| codex-features | features | 3 | 2 | 0 | 1 | 0 |
| codex-file-system | file-system | 3 | 2 | 0 | 0 | 3 |
| codex-git-utils | git-utils | 1 | 2 | 0 | 0 | 12 |
| codex-http-client | http-client | 26 | 3 | 0 | 15 | 2 |
| codex-install-context | install-context | 1 | 1 | 0 | 2 | 0 |
| codex-linux-sandbox | linux-sandbox | 20 | 3 | 0 | 12 | 0 |
| codex-model-provider-info | model-provider-info | 3 | 2 | 0 | 2 | 0 |
| codex-mxc-sandbox | mxc-sandbox | 6 | 1 | 0 | 2 | 0 |
| codex-network-policy-types | network-policy-types | 1 | 1 | 0 | 0 | 0 |
| codex-network-proxy | network-proxy | 51 | 2 | 0 | 25 | 0 |
| codex-process-hardening | process-hardening | 1 | 1 | 0 | 0 | 0 |
| codex-protocol | protocol | 64 | 2 | 0 | 25 | 5 |
| codex-sandboxing | sandboxing | 24 | 3 | 0 | 12 | 0 |
| codex-shell-command | shell-command | 15 | 2 | 0 | 5 | 1 |
| codex-skills | skills | 56 | 2 | 0 | 1 | 8 |
| codex-tools | tools | 10 | 3 | 0 | 8 | 15 |
| codex-uds | uds | 4 | 2 | 0 | 1 | 0 |
| codex-utils-absolute-path | utils/absolute-path | 3 | 1 | 0 | 1 | 0 |
| codex-utils-cache | utils/cache | 1 | 1 | 0 | 2 | 0 |
| codex-utils-cached-str | utils/cached-str | 1 | 1 | 0 | 0 | 0 |
| codex-utils-head-tail-buffer | utils/head-tail-buffer | 1 | 1 | 0 | 1 | 0 |
| codex-utils-home-dir | utils/home-dir | 1 | 1 | 0 | 0 | 0 |
| codex-utils-image | utils/image | 3 | 1 | 0 | 1 | 0 |
| codex-utils-model-facing-id | utils/model-facing-id | 1 | 2 | 0 | 0 | 1 |
| codex-utils-output-truncation | utils/output-truncation | 1 | 1 | 0 | 1 | 0 |
| codex-utils-path | utils/path-utils | 1 | 2 | 0 | 1 | 1 |
| codex-utils-path-uri | utils/path-uri | 6 | 1 | 0 | 4 | 0 |
| codex-utils-process | utils/process | 1 | 1 | 0 | 1 | 0 |
| codex-utils-pty | utils/pty | 14 | 6 | 0 | 7 | 0 |
| codex-utils-redacted-string | utils/redacted-string | 1 | 1 | 0 | 0 | 0 |
| codex-utils-rustls-provider | utils/rustls-provider | 1 | 1 | 0 | 0 | 0 |
| codex-utils-string | utils/string | 2 | 2 | 0 | 1 | 0 |
| codex-websocket-auth | websocket-auth | 1 | 1 | 0 | 1 | 0 |
| codex-websocket-client | websocket-client | 2 | 1 | 0 | 4 | 0 |
| codex-windows-sandbox | windows-sandbox-rs | 72 | 4 | 0 | 33 | 6 |

## codex-api

没搬的模块：`api_bridge`、`common`、`endpoint`、`endpoint::images`、`endpoint::memories`、`endpoint::models`、`endpoint::realtime_call`、`endpoint::realtime_websocket`、`endpoint::realtime_websocket::methods`、`endpoint::realtime_websocket::methods::sideband`、`endpoint::realtime_websocket::methods_common`、`endpoint::realtime_websocket::methods_frameless_bidi`、`endpoint::realtime_websocket::methods_v1`、`endpoint::realtime_websocket::methods_v2`、`endpoint::realtime_websocket::protocol`、`endpoint::realtime_websocket::protocol_common`、`endpoint::realtime_websocket::protocol_frameless_bidi`、`endpoint::realtime_websocket::protocol_v1`、`endpoint::realtime_websocket::protocol_v2`、`endpoint::responses`、`endpoint::responses_websocket`、`endpoint::responses_websocket::connector`、`endpoint::responses_websocket_probe`、`endpoint::search`、`endpoint::session`、`endpoint::usage`、`files`、`guardian_assessment`、`images`、`provider`、`requests`、`requests::headers`、`requests::responses`、`responses_headers`、`safety_buffering`、`search`、`sse`、`sse::responses`、`sse::responses_error`、`telemetry`

删掉的清单条目：`dependencies.async-channel`、`dependencies.base64`、`dependencies.bytes`、`dependencies.chrono`、`dependencies.codex-utils-rustls-provider`、`dependencies.codex-utils-string`、`dependencies.codex-websocket-client`、`dependencies.futures`、`dependencies.rustls`、`dependencies.schemars`、`dependencies.tokio`、`dependencies.tokio-tungstenite`、`dependencies.tungstenite`、`dependencies.tracing`、`dependencies.eventsource-stream`、`dependencies.regex-lite`、`dependencies.tokio-util`、`dependencies.url`、`dependencies.uuid`、`dev-dependencies.anyhow`、`dev-dependencies.assert_matches`、`dev-dependencies.log`、`dev-dependencies.rcgen`、`dev-dependencies.tempfile`、`dev-dependencies.tokio`、`dev-dependencies.tokio-test`、`dev-dependencies.tracing-subscriber`、`dev-dependencies.wiremock`


## codex-apply-patch

没搬的模块：`standalone_executable`

删掉的清单条目：`bin.name`、`bin.path`、`dependencies.tokio`、`dev-dependencies.assert_cmd`、`dev-dependencies.codex-utils-cargo-bin`


## codex-async-utils


## codex-build-info


## codex-client

没搬的模块：`sse`、`telemetry`

删掉的清单条目：`dependencies.eventsource-stream`、`dependencies.futures`


## codex-config

没搬的模块：`codex_home_symlink`、`marketplace_edit`、`mcp_edit`、`model_provider_defaults`、`plugin_edit`、`test_support`

删掉的清单条目：`example.name`、`example.path`、`dev-dependencies.tonic-prost-build`


## codex-core

没搬的模块：`agent`、`agent::agent_resolver`、`agent::api`、`agent::child_config`、`agent::control`、`agent::control::api`、`agent::control::budget`、`agent::control::completion`、`agent::control::delivery`、`agent::control::execution`、`agent::control::guardian_root_evidence`、`agent::control::inspection`、`agent::control::interrupt`、`agent::control::legacy`、`agent::control::mailbox`、`agent::control::residency`、`agent::control::resume`、`agent::control::root_handoff`、`agent::control::runtime`、`agent::control::runtime_context`、`agent::control::sender_context`、`agent::control::service_tier`、`agent::control::spawn`、`agent::control::spawn_guard`、`agent::control::spawn_telemetry`、`agent::control::target`、`agent::control::user_authorization`、`agent::control::watch`、`agent::helper_daybreak`、`agent::helper_daybreak::goal`、`agent::helper_daybreak::turn`、`agent::history`、`agent::host`、`agent::host::admission`、`agent::host::completion`、`agent::host::guardian`、`agent::host::invocation`、`agent::host::mcp_metadata`、`agent::host::ownership`、`agent::host::service_tier`、`agent::host::session_reader`、`agent::host::spawn`、`agent::host::types`、`agent::host::usage`、`agent::registry`、`agent::role`、`agent::status`、`agent::turn_metrics`、`agent::types`、`agent_communication`、`agents_md`、`agents_md_manager`、`apply_patch`、`apps`、`attestation`、`client`、`client::response_delivery`、`client::tool_metadata`、`client_common`、`code_mode_host`、`codex_delegate`、`codex_thread`、`compact`、`compact_audio`、`compact_audio::retry`、`compact_model_fallback`、`compact_pending_input`、`compact_remote_history`、`compact_remote_v2`、`compact_remote_v2::attempt`、`compact_remote_v2::installation`、`compact_remote_v2::media`、`compact_retained_tool_outputs`、`compact_token_budget`、`config`、`config::auth_keyring`、`config::edit`、`config::edit::bedrock`、`config::edit::document_helpers`、`config::guardian_policy`、`config::managed_features`、`config::metrics`、`config::network_config`、`config::network_proxy_spec`、`config::otel`、`config::permission_path`、`config::permission_profile_catalog`、`config::permission_profile_selection`、`config::permissions`、`config::requirements`、`config::resolved_permission_profile`、`config::runtime_refresh`、`config::token_budget_startup`、`config::windows_sandbox_config`、`connectors`、`context`、`context::agent_message_board_notification`、`context::approved_command_prefix_saved`、`context::apps_instructions`、`context::audio_transcript_provider`、`context::available_plugins_instructions`、`context::base_instructions`、`context::compaction_summary`、`context::content_filter_guidance`、`context::contextual_user_message`、`context::current_time_reminder`、`context::developer_instructions`、`context::environment_context`、`context::environments_instructions`、`context::guardian_approved_action`、`context::guardian_assistant_context`、`context::guardian_budget_omission`、`context::guardian_conversation_history`、`context::guardian_followup_review_reminder`、`context::guardian_node_repl_policy`、`context::guardian_policy`、`context::guardian_retained_instructions`、`context::guardian_review_evidence`、`context::guardian_sender_messages`、`context::hook_additional_context`、`context::image_resize_notice`、`context::inter_agent_completion_message`、`context::inter_agent_message`、`context::internal_model_context`、`context::legacy_apply_patch_exec_command_warning`、`context::legacy_model_mismatch_warning`、`context::legacy_unified_exec_process_limit_warning`、`context::memory`、`context::model_instructions`、`context::model_switch_instructions`、`context::multi_agent_mode_instructions`、`context::multi_agent_usage_hint`、`context::network_rule_saved`、`context::node_repl_review_evidence`、`context::plugin_instructions`、`context::realtime_delegation`、`context::realtime_end_instructions`、`context::realtime_start_instructions`、`context::realtime_start_with_instructions`、`context::recommended_plugins_instructions`、`context::rollout_budget`、`context::subagent_notification`、`context::token_budget_context`、`context::turn_aborted`、`context::unsupported_media`、`context::user_goal`、`context::user_instructions`、`context::user_shell_command`、`context::user_verification_notice`、`context::world_state`、`context::world_state::additional_context`、`context::world_state::agents_md`、`context::world_state::apps_instructions`、`context::world_state::collaboration_mode`、`context::world_state::command_sessions`、`context::world_state::compact_permissions`、`context::world_state::context_window_guidance`、`context::world_state::environment`、`context::world_state::environment::entries`、`context::world_state::environment::info`、`context::world_state::environments_instructions`、`context::world_state::managed_developer_instructions`、`context::world_state::model`、`context::world_state::model_catalog`、`context::world_state::multi_agent_mode`、`context::world_state::multi_agent_usage_hint`、`context::world_state::permissions`、`context::world_state::persistent_mode`、`context::world_state::plugins_instructions`、`context::world_state::realtime`、`context::world_state::tools`、`context::world_state::tools::budget`、`context::world_state::top_level_tools`、`context_manager`、`context_manager::history`、`context_manager::history::rejected_audio`、`context_manager::history::user_authorization`、`context_manager::media_availability`、`context_manager::normalize`、`context_manager::sampling`、`context_manager::updates`、`current_time`、`cyber_access_program`、`elicitation`、`environment_selection`、`environment_selection::attachment`、`event_mapping`、`exec`、`feedback_config`、`function_tool`、`guardian`、`guardian::approval_request`、`guardian::coverage`、`guardian::decision`、`guardian::inference`、`guardian::input_budget`、`guardian::permissions`、`guardian::prompt`、`guardian::recorded_tool_call`、`guardian::request_budget`、`guardian::response_resampling`、`guardian::review`、`guardian::review::request`、`guardian::review::request::attached`、`guardian::review::request::attached::shadow`、`guardian::review_session`、`guardian::review_session::context_policy`、`guardian::review_session::feedback`、`guardian::review_session::prompt_builder`、`guardian::review_session::setup`、`guardian::reviewer_config`、`guardian::routing`、`guardian::runtime`、`guardian::score_authorization`、`guardian_review`、`hook_environment_executor`、`hook_mcp_executor`、`hook_runtime`、`hook_runtime::executor`、`hook_runtime::sampling`、`image_preparation`、`mcp`、`mcp_openai_file`、`mcp_skill_dependencies`、`mcp_tool_approval_templates`、`mcp_tool_call`、`mcp_tool_call::account`、`mcp_tool_call::conversation_history`、`mcp_tool_call::recorded`、`mcp_tool_call::telemetry`、`mcp_tool_exposure`、`memory_usage`、`mention_syntax`、`model_request`、`observation_clock`、`original_image_detail`、`otel_init`、`plugins`、`plugins::discoverable`、`plugins::injection`、`plugins::mentions`、`plugins::metrics`、`plugins::render`、`prompt_debug`、`realtime_context`、`realtime_conversation`、`realtime_conversation::bem`、`realtime_conversation::caller_sideband`、`realtime_conversation::existing_call`、`realtime_conversation::sideband`、`realtime_conversation::transcript_tail`、`realtime_history`、`realtime_history::handoff`、`realtime_history::presentation`、`responses_headers`、`responses_metadata`、`responses_retry`、`rollout`、`rollout_budget`、`rollout_budget::work_gate`、`runtime_auth`、`search_mcp`、`session`、`session::approved_plan`、`session::async_compaction`、`session::audio_transcript_capture`、`session::cloud_plugins`、`session::code_mode_warning`、`session::command_approval`、`session::compaction_replacement`、`session::config_refresh`、`session::context_window`、`session::daemon_recovery`、`session::environment`、`session::environment_attach`、`session::executor_discovery`、`session::extension_interruption`、`session::extension_metrics`、`session::file_audio`、`session::guardian_checkpoint`、`session::handlers`、`session::inject`、`session::input_origin`、`session::input_queue`、`session::mcp`、`session::mcp_prewarm`、`session::mcp_refresh`、`session::mcp_runtime`、`session::model_catalog_settings`、`session::model_id_mapping`、`session::multi_agents`、`session::plugin_selection`、`session::prompts`、`session::prompts::pending`、`session::realtime_handoff`、`session::realtime_history`、`session::reasoning_effort`、`session::retained_context`、`session::review`、`session::rollout_budget`、`session::rollout_reconstruction`、`session::sampling_interrupt`、`session::session`、`session::startup`、`session::startup_prewarm`、`session::step_activation`、`session::step_activation::confirmed`、`session::step_context`、`session::step_settings`、`session::submission`、`session::thread_settings`、`session::time_reminder`、`session::token_budget`、`session::turn`、`session::turn_context`、`session::turn_context::continuation_cyber_access_program`、`session::turn_input`、`session::turn_input::agent`、`session::turn_suspension`、`session::worker_stop`、`session::world_state`、`session_prefix`、`session_rollout_init_error`、`skills`、`spawn`、`state`、`state::auto_compact_window`、`state::service`、`state::session`、`state::turn`、`state::turn_token_usage`、`state_db_bridge`、`statsig`、`stream_events_utils`、`tasks`、`tasks::admission`、`tasks::compact`、`tasks::lifecycle`、`tasks::regular`、`tasks::review`、`tasks::user_shell`、`test_support`、`thread_input`、`thread_manager`、`thread_manager::managed`、`thread_manager::model_catalog`、`thread_manager::registry`、`thread_manager::shared_instructions`、`thread_manager::shutdown`、`thread_rollout_truncation`、`thread_spawn`、`thread_startup_metadata`、`thread_store_builder`、`tools::approvals`、`tools::call_trace`、`tools::code_mode`、`tools::code_mode::delegate`、`tools::code_mode::execute_handler`、`tools::code_mode::execute_spec`、`tools::code_mode::output`、`tools::code_mode::response_adapter`、`tools::code_mode::telemetry`、`tools::code_mode::tool_definitions`、`tools::code_mode::wait_handler`、`tools::code_mode::wait_spec`、`tools::context`、`tools::control_tool_analytics`、`tools::events`、`tools::executed_tool_calls`、`tools::executed_tool_calls::request_metadata`、`tools::executed_tool_calls::seen_ids`、`tools::handlers`、`tools::handlers::apply_patch`、`tools::handlers::apply_patch_spec`、`tools::handlers::config`、`tools::handlers::current_time`、`tools::handlers::dynamic`、`tools::handlers::environment_info`、`tools::handlers::extension_tools`、`tools::handlers::get_context_remaining`、`tools::handlers::get_context_remaining_spec`、`tools::handlers::list_agent_models`、`tools::handlers::list_available_plugins_to_install`、`tools::handlers::list_available_plugins_to_install_spec`、`tools::handlers::mcp`、`tools::handlers::mcp_resource`、`tools::handlers::mcp_resource::list_mcp_resource_templates`、`tools::handlers::mcp_resource::list_mcp_resources`、`tools::handlers::mcp_resource::read_mcp_resource`、`tools::handlers::mcp_resource_spec`、`tools::handlers::multi_agents`、`tools::handlers::multi_agents::close_agent`、`tools::handlers::multi_agents::resume_agent`、`tools::handlers::multi_agents::send_input`、`tools::handlers::multi_agents::spawn`、`tools::handlers::multi_agents::wait`、`tools::handlers::multi_agents_common`、`tools::handlers::multi_agents_spec`、`tools::handlers::multi_agents_v2`、`tools::handlers::multi_agents_v2::analytics`、`tools::handlers::multi_agents_v2::followup_task`、`tools::handlers::multi_agents_v2::interrupt_agent`、`tools::handlers::multi_agents_v2::list_agents`、`tools::handlers::multi_agents_v2::message_tool`、`tools::handlers::multi_agents_v2::send_message`、`tools::handlers::multi_agents_v2::spawn`、`tools::handlers::multi_agents_v2::wait`、`tools::handlers::new_context_window`、`tools::handlers::new_context_window_spec`、`tools::handlers::plan`、`tools::handlers::plan_spec`、`tools::handlers::request_permissions`、`tools::handlers::request_plugin_install`、`tools::handlers::request_plugin_install_spec`、`tools::handlers::request_user_input`、`tools::handlers::request_user_input_async`、`tools::handlers::request_user_input_spec`、`tools::handlers::send_message_to_user_async`、`tools::handlers::shell_spec`、`tools::handlers::sleep`、`tools::handlers::test_sync`、`tools::handlers::test_sync_spec`、`tools::handlers::tool_search`、`tools::handlers::tool_search_spec`、`tools::handlers::unified_exec`、`tools::handlers::unified_exec::exec_command`、`tools::handlers::unified_exec::preparation`、`tools::handlers::unified_exec::write_stdin`、`tools::handlers::view_image`、`tools::handlers::view_image_spec`、`tools::handlers::wait_for_environment`、`tools::hosted_spec`、`tools::lifecycle`、`tools::metadata_metrics`、`tools::multi_agent_tool`、`tools::native_tool_review`、`tools::network_approval`、`tools::orchestrator`、`tools::parallel`、`tools::registry`、`tools::router`、`tools::runtimes::apply_patch`、`tools::spec_plan`、`tools::tool_dispatch_trace`、`tools::tool_namespaces_info`、`tools::user_messaging`、`turn_diff_tracker`、`turn_extension_data`、`turn_metadata`、`turn_timing`、`turn_timing::blockers`、`turn_timing::milestones`、`turn_timing::report`、`turn_timing::review_execution`、`user_shell_command`、`util`、`utils`、`utils::path_utils`、`web_search`、`windows_sandbox_read_grants`、`windows_system_config`

删掉的清单条目：`dependencies.codex-thread-context-ids`、`dependencies.async-channel`、`dependencies.base64`、`dependencies.bm25`、`dependencies.chrono`、`dependencies.codex-analytics`、`dependencies.codex-agent-graph-store`、`dependencies.codex-agent-roles`、`dependencies.codex-api`、`dependencies.codex-app-server-protocol`、`dependencies.codex-async-utils`、`dependencies.codex-attachment-store`、`dependencies.codex-client`、`dependencies.codex-code-mode`、`dependencies.codex-connectors`、`dependencies.codex-context-fragments`、`dependencies.codex-diagnostics`、`dependencies.codex-direct-tool-timing`、`dependencies.codex-environment-id`、`dependencies.codex-extension-api`、`dependencies.codex-extension-items`、`dependencies.codex-feedback`、`dependencies.codex-memories-read`、`dependencies.codex-mcp`、`dependencies.codex-model-provider-info`、`dependencies.codex-models-manager`、`dependencies.codex-git-utils`、`dependencies.codex-guardian-context`、`dependencies.codex-history`、`dependencies.codex-hooks`、`dependencies.codex-http-client`、`dependencies.codex-plugin`、`dependencies.codex-model-provider`、`dependencies.codex-response-debug-context`、`dependencies.codex-prompts`、`dependencies.codex-rollout-trace`、`dependencies.codex-runtime-agent-instance`、`dependencies.codex-rmcp-client`、`dependencies.codex-skills`、`dependencies.codex-skills-extension`、`dependencies.codex-state`、`dependencies.codex-statsig`、`dependencies.codex-terminal-detection`、`dependencies.codex-thread-store`、`dependencies.codex-tool-call-id`、`dependencies.codex-turn-milestones`、`dependencies.codex-user-input`、`dependencies.codex-utils-audio`、`dependencies.codex-utils-cache`、`dependencies.codex-utils-cached-str`、`dependencies.codex-utils-critical-path`、`dependencies.codex-utils-git-discovery`、`dependencies.codex-utils-image`、`dependencies.codex-utils-home-dir`、`dependencies.codex-utils-path`、`dependencies.codex-utils-plugins`、`dependencies.codex-utils-stream-parser`、`dependencies.dirs`、`dependencies.dunce`、`dependencies.eventsource-stream`、`dependencies.http`、`dependencies.http-body-util`、`dependencies.hyper-util`、`dependencies.iana-time-zone`、`dependencies.image`、`dependencies.indexmap`、`dependencies.libc`、`dependencies.once_cell`、`dependencies.regex-lite`、`dependencies.rmcp`、`dependencies.schemars`、`dependencies.os_info`、`dependencies.sys-locale`、`dependencies.sha1`、`dependencies.similar`、`dependencies.tempfile`、`dependencies.toml`、`dependencies.toml_edit`、`dependencies.tonic`、`dependencies.tower`、`dependencies.url`、`dependencies.which`、`dev-dependencies.codex-thread-context-ids-test-support`、`dev-dependencies.codex-backend-client`、`dev-dependencies.codex-message-board`、`dev-dependencies.codex-agent-message-board-host`、`dev-dependencies.assert_cmd`、`dev-dependencies.assert_matches`、`dev-dependencies.codex-exec-server-test-support`、`dev-dependencies.codex-image-generation-extension`、`dev-dependencies.codex-home`、`dev-dependencies.codex-mcp-extension`、`dev-dependencies.codex-message-board-mcp`、`dev-dependencies.codex-protocol-test-support`、`dev-dependencies.codex-test-binary-support`、`dev-dependencies.codex-utils-cargo-bin`、`dev-dependencies.codex-utils-redacted-string`、`dev-dependencies.codex-utils-rustls-provider`、`dev-dependencies.codex-web-search-extension`、`dev-dependencies.codex-windows-sandbox-test-support`、`dev-dependencies.core_test_support`、`dev-dependencies.ctor`、`dev-dependencies.insta`、`dev-dependencies.opentelemetry`、`dev-dependencies.predicates`、`dev-dependencies.rcgen`、`dev-dependencies.opentelemetry_sdk`、`dev-dependencies.serial_test`、`dev-dependencies.test-log`、`dev-dependencies.tokio-rustls`、`dev-dependencies.tokio-tungstenite`、`dev-dependencies.tracing-opentelemetry`、`dev-dependencies.tracing-subscriber`、`dev-dependencies.tracing-test`、`dev-dependencies.walkdir`、`dev-dependencies.whoami`、`dev-dependencies.wiremock`、`dev-dependencies.zstd`、`target.'cfg(windows)'.dev-dependencies.windows-sys`、`package.metadata.cargo-shear.ignored`、`package.metadata.cargo-shear.ignored-paths`

根上删掉的悬空代码项：`mentions`、`ConversationManager`、`NewConversation`、`CodexConversation`

- 垫片 `codex_thread`（挂在 `根`）：$root 经 codex_thread::CodexThread；unified_exec::process_manager 经 crate::codex_thread::BackgroundTerminalInfo
- 垫片 `config`（挂在 `根`）：exec_policy 经 crate::config::Config；tools::runtimes::unified_exec 经 crate::config::NetworkProxySpec::credential_broker_enabled；tools::runtimes::unified_exec::snapshot_metrics 经 crate::config::Config；unified_exec::shell_snapshot 经 crate::config::NetworkProxySpec；unified_exec::stdin_approval 经 crate::config::NetworkProxySpec；windows_sandbox 经 crate::config::Config
- 垫片 `config::edit`（挂在 `根`）：windows_sandbox 经 crate::config::edit::ConfigEditsBuilder
- 垫片 `context::world_state`（挂在 `根`）：unified_exec::command_sessions 经 crate::context::world_state::CommandSession
- 垫片 `exec`（挂在 `根`）：sandboxing 经 crate::exec::ExecCapturePolicy；shell_snapshot::sandbox 经 crate::exec::ExecCapturePolicy；tools::runtimes::unified_exec 经 crate::exec::ExecCapturePolicy；unified_exec::async_watcher 经 crate::exec::MAX_EXEC_OUTPUT_DELTAS_PER_CALL
- 垫片 `guardian`（挂在 `根`）：tools::runtimes::unified_exec 经 crate::guardian::GUARDIAN_REVIEW_TIMEOUT；unified_exec::process_manager 经 crate::guardian::GuardianReviewContext
- 垫片 `plugins::metrics`（挂在 `根`）：tools::runtimes::unified_exec 经 crate::plugins::metrics::sidecar_for_command；unified_exec::async_watcher 经 crate::plugins::metrics::finish_and_track_measurements；unified_exec::process_manager 经 crate::plugins::metrics::finish_and_track_measurements
- 垫片 `responses_metadata`（挂在 `根`）：sandbox_tags 经 crate::responses_metadata::CodexResponsesMetadata
- 垫片 `rollout`（挂在 `根`）：shell_snapshot 经 crate::rollout::list::find_thread_path_by_id_str
- 垫片 `session::command_approval`（挂在 `根`）：tools::runtimes::unified_exec 经 crate::session::command_approval::CommandApproval；tools::runtimes::unified_exec::launch 经 crate::session::command_approval::CommandApproval；tools::sandboxing 经 crate::session::command_approval::CommandApproval
- 垫片 `session::session`（挂在 `根`）：tools::sandboxing 经 crate::session::session::Session；unified_exec 经 crate::session::session::Session；unified_exec::async_watcher 经 crate::session::session::Session；unified_exec::shell_snapshot 经 crate::session::session::Session
- 垫片 `session::step_context`（挂在 `根`）：tools::sandboxing 经 crate::session::step_context::StepContext；unified_exec 经 crate::session::step_context::StepContext；unified_exec::shell_snapshot 经 crate::session::step_context::StepContext
- 垫片 `session::turn_context`（挂在 `根`）：tools 经 crate::session::turn_context::TurnContext；tools::runtimes::unified_exec 经 crate::session::turn_context::TurnEnvironment；tools::sandboxing 经 crate::session::turn_context::TurnEnvironment；unified_exec 经 crate::session::turn_context::TurnContext；unified_exec::async_watcher 经 crate::session::turn_context::TurnContext；unified_exec::stdin_approval 经 crate::session::turn_context::TurnContext
- 垫片 `spawn`（挂在 `根`）：sandboxing 经 crate::spawn::CODEX_SANDBOX_ENV_VAR
- 垫片 `state`（挂在 `根`）：tools::sandboxing 经 crate::state::SessionServices
- 垫片 `state_db_bridge`（挂在 `根`）：shell_snapshot 经 crate::StateDbHandle
- 垫片 `tools::approvals`（挂在 `tools`）：tools 经 approvals::ApprovalContext；tools::sandboxing 经 super::approvals::ApprovalAction
- 垫片 `tools::context`（挂在 `tools`）：unified_exec::oneshot 经 crate::tools::context::ExecCommandToolOutput；unified_exec::process_manager 经 crate::tools::context::ExecCommandToolOutput
- 垫片 `tools::events`（挂在 `tools`）：tools::runtimes::unified_exec::launch 经 crate::tools::events::ToolEmitter；unified_exec::async_watcher 经 crate::tools::events::ToolEmitter；unified_exec::process_manager 经 crate::tools::events::ToolEmitter
- 垫片 `tools::executed_tool_calls`（挂在 `tools`）：tools 经 executed_tool_calls::ExecutedToolCalls
- 垫片 `tools::handlers::unified_exec::preparation`（挂在 `tools`）：tools::runtimes::unified_exec 经 crate::tools::handlers::unified_exec::preparation::PreparedExecCommand；tools::runtimes::unified_exec::launch 经 crate::tools::handlers::unified_exec::preparation::PreparedExecCommand；unified_exec 经 crate::tools::handlers::unified_exec::preparation::PreparedExecCommand；unified_exec::process_manager 经 crate::tools::handlers::unified_exec::preparation::PreparedExecCommand；unified_exec::shell_snapshot 经 crate::tools::handlers::unified_exec::preparation::PreparedExecCommand
- 垫片 `tools::multi_agent_tool`（挂在 `tools`）：tools 经 multi_agent_tool::MULTI_AGENT_V2_NAMESPACE_DESCRIPTION
- 垫片 `tools::native_tool_review`（挂在 `tools`）：tools 经 native_tool_review::review as review_native_tool_call
- 垫片 `tools::network_approval`（挂在 `tools`）：tools::runtimes::unified_exec 经 crate::tools::network_approval::NetworkApprovalSpec；tools::sandboxing 经 crate::tools::network_approval::NetworkApprovalSpec；unified_exec 经 crate::tools::network_approval::DeferredNetworkApproval；unified_exec::process_manager 经 crate::tools::network_approval::DeferredNetworkApproval
- 垫片 `tools::orchestrator`（挂在 `tools`）：unified_exec::process_manager 经 crate::tools::orchestrator::ToolOrchestrator
- 垫片 `tools::router`（挂在 `tools`）：tools 经 router::ToolRouter
- 垫片 `tools::user_messaging`（挂在 `tools`）：tools 经 user_messaging::record_confirmed_code_mode_send


## codex-exec-server

没搬的模块：`capability_discovery`、`capability_discovery_cache`、`capability_discovery_v2_cache`、`discover_v2`、`discover_v2::capability_discoveries`、`discover_v2::capability_locations`、`discover_v2::capability_locations::candidates`、`discover_v2::capability_manager`、`discover_v2::capability_manager::capability_watchers`、`environment_registry`、`file_handle`、`forward`、`fs_helper_main`、`fs_sandbox`、`local_file_system`、`local_file_system_read`、`no_follow`、`no_follow::unix`、`no_follow::windows`、`no_follow::windows::volume_fallback`、`noise_channel`、`noise_relay`、`noise_relay::admission`、`noise_relay::executor_stream`、`noise_relay::harness`、`noise_relay::harness::diagnostics`、`noise_relay::message_framing`、`noise_relay::ordered_ciphertext`、`noise_relay::stream_handler`、`regular_file`、`relay`、`relay::writer`、`relay_proto`、`relay_proto::generated`、`remote`、`remote::auth`、`remote::connection_diagnostics`、`remote::direct`、`remote::reconnect_backoff`、`remote::registration_retry`、`sandboxed_file_open`、`sandboxed_file_system`、`server::file_system_handler`、`websocket_pong_watchdog`

删掉的清单条目：`package.metadata.cargo-shear.ignored-paths`、`dependencies.clatter`、`dependencies.codex-core-plugin-common`、`dependencies.codex-file-watcher`、`dependencies.codex-skills`、`dependencies.prost`、`target.'cfg(windows)'.dependencies.windows-sys`、`dev-dependencies.codex-exec-server-test-support`、`dev-dependencies.codex-test-binary-support`、`dev-dependencies.codex-utils-cargo-bin`、`dev-dependencies.codex-windows-sandbox-test-support`、`dev-dependencies.rcgen`、`dev-dependencies.rustls`、`dev-dependencies.serial_test`、`dev-dependencies.wiremock`

- 垫片 `capability_discovery`（挂在 `根`）：environment 经 crate::discover_capability_roots；fs_helper 经 crate::discover_capability_roots
- 垫片 `discover_v2::capability_discoveries`（挂在 `根`）：fs_helper 经 crate::discover_v2::capability_discoveries::load_capability_discovery_batch
- 垫片 `discover_v2::capability_locations`（挂在 `根`）：fs_helper 经 crate::discover_v2::capability_locations::CapabilityLocation
- 垫片 `discover_v2::capability_manager`（挂在 `根`）：server::handler 经 crate::discover_v2::capability_manager::CapabilityManager；server::processor 经 crate::discover_v2::capability_manager::CapabilityManager
- 垫片 `local_file_system`（挂在 `根`）：environment 经 crate::local_file_system::LocalFileSystem；fs_helper 经 crate::LocalFileSystem；server::handler 经 crate::LOCAL_FS；server::processor 经 crate::LocalFileSystem；server::registry 经 crate::local_file_system::resolve_existing_path
- 垫片 `noise_channel`（挂在 `根`）：client::refresh 经 crate::NoiseChannelPublicKey；client_api 经 crate::NoiseChannelIdentity；client_transport 经 crate::NoiseChannelPublicKey；environment 经 crate::NoiseChannelIdentity；server::transport 经 crate::noise_channel::NoiseChannelIdentity
- 垫片 `noise_relay`（挂在 `根`）：client_transport 经 crate::noise_relay::NoiseHarnessConnectionArgs；server::transport 经 crate::noise_relay::MAX_NOISE_RELAY_WEBSOCKET_MESSAGE_SIZE
- 垫片 `noise_relay::admission`（挂在 `根`）：server::transport 经 crate::noise_relay::admission::HandshakeBudget
- 垫片 `noise_relay::stream_handler`（挂在 `根`）：server::handler 经 crate::noise_relay::stream_handler::DirectNoiseAttachment；server::processor 经 crate::noise_relay::stream_handler::DirectNoiseAttachment；server::session_registry 经 crate::noise_relay::stream_handler::DirectNoiseAttachment
- 垫片 `relay`（挂在 `根`）：client_transport 经 crate::relay::HARNESS_KEY_VALIDATION_TIMEOUT；server::transport 经 crate::relay::run_multiplexed_environment
- 垫片 `remote`（挂在 `根`）：environment 经 crate::remote::NoiseRendezvousEnvironmentConfig；environment_bootstrap 经 crate::remote::NoiseRendezvousEnvironmentConfig；server::transport 经 crate::remote::RegistryHarnessKeyValidator
- 垫片 `sandboxed_file_system`（挂在 `根`）：fs_helper 经 crate::sandboxed_file_system::map_sandbox_error
- 垫片 `server::file_system_handler`（挂在 `server`）：server::handler 经 crate::server::file_system_handler::FileSystemHandler


## codex-exec-server-protocol


## codex-execpolicy

没搬的模块：`execpolicycheck`、`sandbox_migration`

删掉的清单条目：`bin.name`、`bin.path`、`dependencies.clap`、`dependencies.serde`、`dependencies.tempfile`、`dependencies.tokio`


## codex-execpolicy-rules


## codex-extension-items


## codex-features


## codex-file-system

没搬的模块：`environment_accessor`、`local_logs`、`nfs`

删掉的清单条目：`target.'cfg(target_os = "linux")'.dependencies.rustix`


## codex-git-utils

没搬的模块：`apply`、`baseline`、`branch`、`errors`、`fsmonitor`、`git_process`、`info`、`info::remotes`、`operations`、`platform`、`status`、`worktree`

删掉的清单条目：`dependencies.codex-utils-process`、`dependencies.anyhow`、`dependencies.chrono`、`dependencies.codex-protocol`、`dependencies.codex-utils-pty`、`dependencies.futures`、`dependencies.gix`、`dependencies.once_cell`、`dependencies.regex`、`dependencies.schemars`、`dependencies.serde`、`dependencies.similar`、`dependencies.tempfile`、`dependencies.thiserror`、`dependencies.ts-rs`、`dependencies.walkdir`、`dev-dependencies.codex-utils-cargo-bin`、`dev-dependencies.pretty_assertions`


## codex-http-client

没搬的模块：`transport`、`windows_tls`

删掉的清单条目：`target.'cfg(target_os = "windows")'.dependencies.rustls-platform-verifier`、`dev-dependencies.codex-utils-cargo-bin`


## codex-install-context


## codex-linux-sandbox

删掉的清单条目：`target.'cfg(target_os = "linux")'.dev-dependencies.codex-core`、`target.'cfg(target_os = "linux")'.dev-dependencies.codex-utils-cargo-bin`


## codex-model-provider-info


## codex-mxc-sandbox

删掉的清单条目：`package.metadata.cargo-shear.ignored`


## codex-network-policy-types


## codex-network-proxy

删掉的清单条目：`bin.name`、`bin.path`、`dependencies.tracing-subscriber`、`target.'cfg(windows)'.dev-dependencies.codex-windows-sandbox`


## codex-process-hardening


## codex-protocol

没搬的模块：`budget_units`、`mcp_approval_meta`、`permission_profile_intersection`、`review_format`、`security_risk`

删掉的清单条目：`package.metadata.cargo-shear.ignored`


## codex-sandboxing

删掉的清单条目：`dev-dependencies.codex-utils-cargo-bin`


## codex-shell-command

没搬的模块：`parse_command`

删掉的清单条目：`dependencies.base64`、`dependencies.serde_json`


## codex-skills

没搬的模块：`interface`、`invocation`、`loading`、`mentions`、`metadata`、`name_counts`、`parser`、`selection`

删掉的清单条目：`dependencies.codex-shell-command`、`dependencies.serde_yaml`、`dependencies.shlex`、`dependencies.tracing`、`dev-dependencies.pretty_assertions`


## codex-tools

没搬的模块：`catalog_tool_message`、`code_mode`、`function_call_error`、`functions_namespace_function_prefixes`、`image_detail`、`indirect_namespace_prefixes`、`request_plugin_install`、`response_history`、`tool_call`、`tool_config`、`tool_discovery`、`tool_executor`、`tool_output`、`tool_payload`、`tool_search`

删掉的清单条目：`dependencies.bitflags`、`dependencies.codex-attachment-store`、`dependencies.codex-code-mode`、`dependencies.codex-features`、`dependencies.codex-file-system`、`dependencies.codex-extension-items`、`dependencies.codex-utils-output-truncation`、`dependencies.codex-utils-path-uri`、`dependencies.thiserror`、`dependencies.tracing`、`dev-dependencies.codex-utils-cargo-bin`、`dev-dependencies.divan`、`bench.name`、`bench.harness`


## codex-uds


## codex-utils-absolute-path


## codex-utils-cache


## codex-utils-cached-str


## codex-utils-head-tail-buffer


## codex-utils-home-dir


## codex-utils-image

删掉的清单条目：`package.metadata.cargo-shear.ignored`、`dependencies.tokio`、`dev-dependencies.divan`、`bench.name`、`bench.harness`


## codex-utils-model-facing-id

没搬的模块：`bindings`

删掉的清单条目：`dependencies.serde_json`、`dev-dependencies.pretty_assertions`


## codex-utils-output-truncation


## codex-utils-path

没搬的模块：`system_commands`

删掉的清单条目：`target.'cfg(windows)'.dependencies.windows-sys`


## codex-utils-path-uri


## codex-utils-process


## codex-utils-pty

删掉的清单条目：`dev-dependencies.codex-utils-cargo-bin`、`dev-dependencies.ctor`


## codex-utils-redacted-string


## codex-utils-rustls-provider


## codex-utils-string


## codex-websocket-auth


## codex-websocket-client


## codex-windows-sandbox

没搬的模块：`elevated_impl`、`uninstall_windows`、`uninstall_windows::firewall`、`uninstall_windows::principals`、`uninstall_windows::processes`、`uninstall_windows::retained_logons`

删掉的清单条目：`bin.name`、`bin.path`、`dev-dependencies.codex-utils-cargo-bin`、`dev-dependencies.codex-windows-sandbox-test-support`

## 垫片 crate（被整个裁掉、仍被引用）

- `shim-crates/codex-core-plugins`：codex-core 引 PLUGIN_METRICS_OUTPUT_ENV_VAR、PluginCommandAttribution、PluginMetricsSidecar、strip_output_env
- `shim-crates/codex-guardian-reviewer`：codex-core 引 guardian_approval_request_to_json
- `shim-crates/codex-login`：codex-core 引 default_client::originator
- `shim-crates/codex-otel`：codex-core 引 SessionTelemetry、global、sanitize_metric_tag_value；codex-exec-server 引 EXEC_SERVER_CLIENT_REQUEST_COUNT_METRIC、MetricsClient、Timer、context_from_w3c_trace_context、current_span_w3c_trace_context、global、inject_span_w3c_trace_headers、set_parent_from_context、set_parent_from_w3c_trace_context、w3c_trace_context_from_context；codex-sandboxing 引 global；codex-windows-sandbox 引 BlockingHttpService、BlockingMetricsDestination、OtelProvider、StatsigMetricsSettings、global、global_statsig_metrics_settings
- `shim-crates/codex-rollout`：codex-core 引 state_db::StateDbHandle

