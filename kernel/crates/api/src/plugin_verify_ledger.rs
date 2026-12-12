// @feature: FP-0.2.一 插件协议（G2 boot 复验账本） | @ci: rust-test
//! G2 boot 复验内容指纹账本（启动提速 K1）。
//!
//! boot 主路径的 G2 一致性校验要给每个 enabled sidecar 插件 spawn 宿主并拉
//! `tools/list`（实测 6 个目标合计约 9.5s，见
//! `docs/working/perf_20261209/WP-M_启动链路归因.md` §10）。预烤发现缓存
//! （[`agentos_plugin_loader`] T4/R-2 层 2）只覆盖"打包期烘焙的内置根胜者"，
//! 装机面（缓存文件不随仓分发、且多数 G2 目标胜者副本在用户根）实测
//! `cache_skipped = 0`——首次之后每次启动都要重付这笔 spawn 账。
//!
//! 本账本把"上一轮已判定 verified 的那个内容"记在用户空间，下次 boot 对同一
//! 插件算内容指纹：**指纹一致且上次裁决为 verified → 免 spawn 复验**（等价
//! "同一份字节不重验两次"）。内容任何变化（manifest 声明或源码面字节）→ 指纹
//! 变化 → 照常全量复验。
//!
//! 安全性（fail-safe 方向恒成立）：
//! - 账本缺失/损坏/版本不识别/env 逃生门 → 全量复验（本模块返回 `None` 或空账）；
//! - 判定漂移/观测失败 → 本轮条目即时淘汰（[`VerifyLedger::forget`]），下次必复验；
//! - watcher 常态复验（`g2_verify_and_sanitize`）逐轮照跑，账本只影响 boot 这一轮
//!   的探测面，不改变任何判定语义。
//!
//! 落点：`<用户数据根>/plugin_verify_ledger.json`（[`agentos_core::user_space::user_data_dir`]）。
//! 用户空间不可用（`AGENTOS_USER_ROOT` 未交付）= 不启用账本（dev 最小启动不落盘）。

use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use tracing::warn;

/// 账本文件名（落在用户数据根下）。
pub const LEDGER_FILENAME: &str = "plugin_verify_ledger.json";

/// 逃生门：`=1` 关闭账本（每次 boot 全量复验，排障用）。
pub const DISABLE_ENV: &str = "AGENTOS_DISABLE_VERIFY_LEDGER";

/// 只识别本版本的账本格式；其它版本（含更高）→ 视为空账本，本轮全量复验并覆写。
const LEDGER_VERSION: u64 = 1;

/// 单插件账本条目。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
struct LedgerEntry {
    /// 验证通过时的内容指纹（manifest 声明 ⊕ 插件目录源码面，见
    /// `plugin_watcher::boot_verify_fingerprint`）。
    fingerprint: String,
    /// 判定 verified 的 Unix 毫秒时刻（观测面用，不参与命中判定）。
    verified_at_ms: u64,
}

/// 账本文件形态（serde 宽容缺字段：缺失/畸形一律回落空账本，不 panic）。
#[derive(Debug, Default, Serialize, Deserialize)]
struct LedgerFile {
    version: u64,
    #[serde(default)]
    entries: HashMap<String, LedgerEntry>,
}

/// 一次 boot 的账本视图：读取上一轮 → 命中/记录/淘汰 → 收口落盘。
///
/// 生命周期 = 单次 `g2_boot_verify_all`（无跨线程共享，`&mut` 串行使用）；
/// `active` 记录"本轮仍有效"的插件 id，落盘时其余条目一并淘汰（插件卸载/
/// 漂移/观测失败的条目不留）。
pub struct VerifyLedger {
    path: PathBuf,
    entries: HashMap<String, LedgerEntry>,
    active: HashSet<String>,
}

impl VerifyLedger {
    /// 加载账本。`None` = 本轮不启用（env 逃生门 / 用户空间不可用）。
    ///
    /// 文件缺失 = 首次启动（常态，不告警）；解析失败或版本不识别 = 告警后按
    /// 空账本起（本轮全量复验，落盘时覆写自愈）。
    pub fn load() -> Option<Self> {
        if disabled_from_env(std::env::var(DISABLE_ENV).ok().as_deref()) {
            return None;
        }
        Some(Self::load_from_path(ledger_path()?))
    }

    /// 从指定路径加载（与 [`Self::load`] 同一套降级语义，路径由调用方给定）。
    fn load_from_path(path: PathBuf) -> Self {
        let mut entries = HashMap::new();
        match std::fs::read(&path) {
            Ok(bytes) => match serde_json::from_slice::<LedgerFile>(&bytes) {
                Ok(file) if file.version == LEDGER_VERSION => entries = file.entries,
                Ok(file) => warn!(
                    target: "plugin-g2-boot",
                    path = %path.display(),
                    version = file.version,
                    expected = LEDGER_VERSION,
                    "G2 复验账本版本不识别，本轮全量复验（落盘覆写自愈）"
                ),
                Err(e) => warn!(
                    target: "plugin-g2-boot",
                    path = %path.display(),
                    error = %e,
                    "G2 复验账本解析失败，本轮全量复验（落盘覆写自愈）"
                ),
            },
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
            Err(e) => warn!(
                target: "plugin-g2-boot",
                path = %path.display(),
                error = %e,
                "G2 复验账本读取失败，本轮全量复验"
            ),
        }
        Self {
            path,
            entries,
            active: HashSet::new(),
        }
    }

    /// 命中判定：账本里该插件上次判定 verified 且指纹与本次一致 → 免 spawn 复验。
    ///
    /// 命中即标记本轮有效（落盘时保留该条目）。
    pub fn hit(&mut self, plugin_id: &str, fingerprint: &str) -> bool {
        match self.entries.get(plugin_id) {
            Some(entry) if entry.fingerprint == fingerprint => {
                self.active.insert(plugin_id.to_string());
                true
            }
            _ => false,
        }
    }

    /// 记录本轮判定 verified 的插件（刷新指纹与时刻，标记本轮有效）。
    pub fn keep(&mut self, plugin_id: &str, fingerprint: &str) {
        self.active.insert(plugin_id.to_string());
        self.entries.insert(
            plugin_id.to_string(),
            LedgerEntry {
                fingerprint: fingerprint.to_string(),
                verified_at_ms: now_ms(),
            },
        );
    }

    /// 淘汰该插件条目（判定漂移 / 观测失败——下次 boot 必须复验）。
    pub fn forget(&mut self, plugin_id: &str) {
        self.active.remove(plugin_id);
    }

    /// 落盘（best-effort）：只写本轮有效条目；本轮无任何有效条目则不写
    /// （不覆写上一轮账本，避免全失败轮把可用证据清空）。
    ///
    /// 写失败只告警不阻断 boot——账本是提速优化面，缺失恒回落全量复验。
    pub fn save(mut self) {
        if self.active.is_empty() {
            return;
        }
        let active = &self.active;
        self.entries.retain(|id, _| active.contains(id));
        let file = LedgerFile {
            version: LEDGER_VERSION,
            entries: self.entries,
        };
        let json = match serde_json::to_vec_pretty(&file) {
            Ok(json) => json,
            Err(e) => {
                warn!(target: "plugin-g2-boot", error = %e, "G2 复验账本序列化失败，跳过落盘");
                return;
            }
        };
        if let Some(parent) = self.path.parent() {
            if let Err(e) = std::fs::create_dir_all(parent) {
                warn!(
                    target: "plugin-g2-boot",
                    dir = %parent.display(),
                    error = %e,
                    "G2 复验账本目录创建失败，跳过落盘"
                );
                return;
            }
        }
        // 临时文件 + rename：避免半写文件被下次 boot 读成畸形账本。
        let tmp = self.path.with_extension("json.tmp");
        if let Err(e) = std::fs::write(&tmp, &json) {
            warn!(target: "plugin-g2-boot", path = %tmp.display(), error = %e, "G2 复验账本写入失败，跳过落盘");
            return;
        }
        if let Err(e) = std::fs::rename(&tmp, &self.path) {
            warn!(
                target: "plugin-g2-boot",
                path = %self.path.display(),
                error = %e,
                "G2 复验账本落盘失败（临时文件已清）"
            );
            let _ = std::fs::remove_file(&tmp);
        }
    }
}

/// 账本落点：`<用户数据根>/plugin_verify_ledger.json`；用户空间不可用 → `None`。
fn ledger_path() -> Option<PathBuf> {
    #[cfg(test)]
    if let Some(path) = TEST_PATH_OVERRIDE.with(|cell| cell.borrow().clone()) {
        return Some(path);
    }
    agentos_core::user_space::user_data_dir().map(|dir| dir.join(LEDGER_FILENAME))
}

#[cfg(test)]
thread_local! {
    /// 单测专用账本路径覆盖。用户空间落点经进程级 env 解析（`AGENTOS_USER_*`），
    /// 而 libtest 并行跑用例、线程又会被复用——env 在用例之间不是可靠隔离面。
    /// 故单测用 thread-local 显式钉路径：与并发用例零共享，断言只反映本用例写面。
    static TEST_PATH_OVERRIDE: std::cell::RefCell<Option<PathBuf>> =
        const { std::cell::RefCell::new(None) };
}

/// 单测钉账本路径（`None` = 恢复 env 解析）。仅 `cfg(test)` 可见。
#[cfg(test)]
pub(crate) fn set_test_path_override(path: Option<PathBuf>) {
    TEST_PATH_OVERRIDE.with(|cell| *cell.borrow_mut() = path);
}

/// env 逃生门解析（纯函数，吃 Option 便于测试注入）。
fn disabled_from_env(value: Option<&str>) -> bool {
    matches!(value, Some(v) if v.trim() == "1")
}

/// Unix 毫秒时间戳。
fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 坏账本（畸形 JSON / 版本不识别）→ 空账本（零误免）；本轮写回后自愈为
    /// 可再次加载的合法账本，且指纹/淘汰语义经落盘往返保持。
    #[test]
    fn corrupted_or_stale_ledger_falls_back_to_empty_and_heals_on_save() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("data").join(LEDGER_FILENAME);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();

        for bad in [
            b"{ not-json".as_slice(),
            br#"{"version": 99, "entries": {"ok1": {"fingerprint": "x", "verified_at_ms": 1}}}"#,
        ] {
            std::fs::write(&path, bad).unwrap();
            let mut ledger = VerifyLedger::load_from_path(path.clone());
            assert!(!ledger.hit("ok1", "x"), "坏账本不产生任何命中");
            // 本轮判定 verified → 写回；淘汰件不落盘。
            ledger.keep("ok1", "fp-new");
            ledger.keep("gone", "fp-gone");
            ledger.forget("gone");
            ledger.save();

            let reloaded = VerifyLedger::load_from_path(path.clone());
            assert_eq!(
                reloaded.entries.get("ok1").map(|e| e.fingerprint.as_str()),
                Some("fp-new"),
                "落盘后可重新加载本轮指纹"
            );
            assert!(!reloaded.entries.contains_key("gone"), "淘汰条目不得落盘");
        }
    }

    /// 本轮无任何有效条目 → 不覆写上一轮账本（全失败轮不清可用证据）。
    #[test]
    fn save_keeps_previous_file_when_no_entry_is_active() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join(LEDGER_FILENAME);
        let mut first = VerifyLedger::load_from_path(path.clone());
        first.keep("ok1", "fp-1");
        first.save();
        let before = std::fs::read_to_string(&path).unwrap();

        let empty = VerifyLedger::load_from_path(path.clone());
        empty.save();
        assert_eq!(
            std::fs::read_to_string(&path).unwrap(),
            before,
            "空轮不写盘"
        );
    }

    /// env 逃生门解析：仅显式 `1`（去空白）关闭。
    #[test]
    fn disable_env_parsing_is_explicit_one_only() {
        assert!(disabled_from_env(Some("1")));
        assert!(disabled_from_env(Some(" 1 ")));
        for value in [None, Some("0"), Some("true"), Some("")] {
            assert!(!disabled_from_env(value), "{value:?} 不关闭账本");
        }
    }

    /// 逃生门生效形态：置 `1` 时 `load` 返回 `None`（调用方按"无账本"全量复验，
    /// 即不读不写）。
    #[test]
    fn load_yields_none_when_disable_gate_set() {
        let _env = crate::test_env::pin_env(DISABLE_ENV, Some("1"));
        assert!(VerifyLedger::load().is_none());
    }
}
