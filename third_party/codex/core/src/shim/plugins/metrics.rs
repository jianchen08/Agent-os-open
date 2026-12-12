//! 垫片：上游的 `plugins::metrics` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - tools::runtimes::unified_exec 经 crate::plugins::metrics::sidecar_for_command
//! - unified_exec::async_watcher 经 crate::plugins::metrics::finish_and_track_measurements
//! - unified_exec::process_manager 经 crate::plugins::metrics::finish_and_track_measurements
//!
//! 插件命令的度量挂点：本仓不带插件度量，挂点恒答「没有边车」，收尾什么都不做。
//! 入参按调用点的类型泛化，不把会话/回合/模型上下文钉进这里。

use codex_core_plugins::PluginMetricsSidecar;

pub(crate) async fn sidecar_for_command<Ctx, Cwd, Environment>(
    _ctx: &Ctx,
    _command: &[String],
    _cwd: &Cwd,
    _environment: &Environment,
) -> Option<PluginMetricsSidecar> {
    None
}

pub(crate) async fn finish_and_track_measurements<Session, Turn, ModelContext>(
    _metrics_sidecar: Option<PluginMetricsSidecar>,
    _exit_code: i32,
    _session: &Session,
    _turn: &Turn,
    _model_context: &ModelContext,
    _item_id: &str,
) {
}
