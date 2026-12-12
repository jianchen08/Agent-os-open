// @feature: FP-0.2.一 插件协议 | @ci: rust-test
//! 插件宿主子进程 stdio 编码 env 注入。

use super::host_acquire::python_stdio_env;
use super::*;

/// 父进程未设置（装机由 Explorer 拉起、无开发终端 ambient 的常态）：注入 utf-8——
/// Windows 非 tty 管道上 Python 按 ANSI 代码页写 stderr，内核按 UTF-8 解码转发，
/// 不注入则插件日志中文全部有损。
#[test]
fn python_stdio_env_injects_utf8_when_ambient_unset() {
    let _serial = HOST_START_TIMEOUT_ENV_LOCK.lock();
    let _unset = EnvVarGuard::remove("PYTHONIOENCODING");
    assert_eq!(
        python_stdio_env(),
        vec![("PYTHONIOENCODING".to_string(), "utf-8".to_string())]
    );
}

/// 父进程显式设置过（开发终端 ambient 带值）：不覆盖，子进程继承原值。
#[test]
fn python_stdio_env_keeps_explicit_ambient_value() {
    let _serial = HOST_START_TIMEOUT_ENV_LOCK.lock();
    let _g = EnvVarGuard::set("PYTHONIOENCODING", "latin-1");
    assert!(python_stdio_env().is_empty(), "显式 ambient 值优先");
}

/// 空串等同未设置（与 LOG_* 透传同口径）。
#[test]
fn python_stdio_env_treats_empty_as_unset() {
    let _serial = HOST_START_TIMEOUT_ENV_LOCK.lock();
    let _g = EnvVarGuard::set("PYTHONIOENCODING", "");
    assert_eq!(
        python_stdio_env(),
        vec![("PYTHONIOENCODING".to_string(), "utf-8".to_string())]
    );
}
