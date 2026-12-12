//! 垫片：上游的 `tools::user_messaging` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。
//! - tools 经 user_messaging::record_confirmed_code_mode_send
//!
//! 上游把确认过的用户消息记进会话。本仓不带该路径，保留文件只 re-export 不调用：给个空入口。

pub fn record_confirmed_code_mode_send() {}
