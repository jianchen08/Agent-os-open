//! YAML 目录递归扫描（config_center / plugin-loader 共用骨架）。
//!
//! 目录遍历、隐藏文件跳过、yaml/yml 扩展名过滤、stem 键名、空子目录折叠——
//! 这套骨架是 config crate（`load_dir`）与 plugin-loader crate（插件配置注入）
//! 的单源共享实现（两处各持副本必漂移，故收敛于此）；单文件如何读取/解析
//! （缓存、warn+跳过 vs 读失败传播）属调用方语义，经 `load_file` 闭包注入。
//!
//! 文件选择谓词单点在 [`is_selected_yaml_file`]：内容装载
//! （[`collect_yaml_dir`]）与免读内容的指纹采集（[`collect_yaml_stamps`]，
//! mtime 缓存键）共用，两套遍历的收录面恒一致。

use std::path::{Path, PathBuf};

/// yaml/yml 文件选择谓词（[`collect_yaml_dir`] 与 [`collect_yaml_stamps`]
/// 共用单点，防两套遍历过滤规则漂移）：跳过 `.` 前缀隐藏文件、只收
/// yaml/yml 扩展名。
fn is_selected_yaml_file(path: &Path) -> bool {
    // 隐藏文件（`.` 前缀，Unix 惯例的元数据/规范文档）
    let is_hidden = path
        .file_name()
        .map(|n| n.to_string_lossy().starts_with('.'))
        .unwrap_or(false);
    if is_hidden {
        return false;
    }
    let ext = path.extension().map(|e| e.to_string_lossy().to_string());
    ext.as_deref() == Some("yaml") || ext.as_deref() == Some("yml")
}

/// 单个 yaml 文件的装载面指纹（mtime 缓存键）：绝对路径 + 修改时间 + 字节长度。
///
/// `(modified, size)` 二元组足以识别常规编辑器/写入工具的内容变更
/// （正常写路径必 bump mtime）；同 mtime 同 size 的原位改写属不可检测面，
/// 缓存消费方须在文档中如实声明该窗口。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct YamlFileStamp {
    pub path: PathBuf,
    pub modified: std::time::SystemTime,
    pub size: u64,
}

/// 递归收集目录下 yaml/yml 文件的装载面指纹（不做任何文件内容读取）。
///
/// 与 [`collect_yaml_dir`] 同一套选择规则（经 [`is_selected_yaml_file`
/// ](fn@is_selected_yaml_file) 单点共享）：`.` 前缀隐藏文件跳过、仅
/// yaml/yml、递归全部子目录。供 mtime 缓存在不读内容的前提下做变更检测。
///
/// 类型判定用目录项自带的 [`std::fs::DirEntry::file_type`]（Windows/常规 Unix
/// 文件系统零额外 stat；本函数在每次带配置的插件调用路径上执行，逐条目两次
/// 显式 stat 的开销按目录项数量线性放大）。`file_type()` 不跟符号链接：链接
/// 项回退 [`std::fs::metadata`]（跟链）判定，与跟链语义一致；判定失败的项
/// （如断链）按非目录非文件跳过，不报错。
///
/// 目录不可读 → `io::Error` 原样传播；单文件 `metadata` 失败同样传播
/// （文件在扫描窗口内消失，与内容读取期失败的传播语义一致）。
pub fn collect_yaml_stamps(dir: &Path, out: &mut Vec<YamlFileStamp>) -> std::io::Result<()> {
    for entry in std::fs::read_dir(dir)?.flatten() {
        let path = entry.path();
        let Ok(file_type) = entry.file_type() else {
            continue;
        };
        let is_dir = if file_type.is_symlink() {
            std::fs::metadata(&path)
                .map(|m| m.is_dir())
                .unwrap_or(false)
        } else {
            file_type.is_dir()
        };
        let is_file = if file_type.is_symlink() {
            std::fs::metadata(&path)
                .map(|m| m.is_file())
                .unwrap_or(false)
        } else {
            file_type.is_file()
        };
        if is_dir {
            collect_yaml_stamps(&path, out)?;
        } else if is_file && is_selected_yaml_file(&path) {
            let meta = entry.metadata()?;
            out.push(YamlFileStamp {
                path,
                modified: meta.modified()?,
                size: meta.len(),
            });
        }
    }
    Ok(())
}

/// 递归收集目录下 yaml/yml 文件到 `config_map`。
///
/// - 文件：以 stem（不含扩展名）为 key，`load_file` 返回的 Value 为 value；
///   `load_file` 返回 `Ok(None)` 表示调用方已告警并跳过该文件，`Err` 原样传播。
/// - 子目录：递归收集后以目录名为 key 收录（空子目录折叠、不产生空对象）。
/// - 跳过：`.` 前缀隐藏文件、非 yaml/yml 扩展名。
/// - 目录不可读：经 `read_dir_error` 映射为调用方错误类型（保留触发目录，
///   逐层映射与原各自实现的消息逐字一致）。
pub fn collect_yaml_dir<F, G, E>(
    dir: &Path,
    config_map: &mut serde_json::Map<String, serde_json::Value>,
    load_file: &mut F,
    read_dir_error: &mut G,
) -> Result<(), E>
where
    F: FnMut(&Path) -> Result<Option<serde_json::Value>, E>,
    G: FnMut(&Path, std::io::Error) -> E,
{
    let entries = std::fs::read_dir(dir).map_err(|e| read_dir_error(dir, e))?;

    for entry in entries.flatten() {
        let path = entry.path();

        if path.is_dir() {
            let dir_name = path
                .file_name()
                .map(|n| n.to_string_lossy().to_string())
                .unwrap_or_default();
            let mut sub_map = serde_json::Map::new();
            collect_yaml_dir(&path, &mut sub_map, load_file, read_dir_error)?;
            if !sub_map.is_empty() {
                config_map.insert(dir_name, serde_json::Value::Object(sub_map));
            }
        } else if path.is_file() {
            if !is_selected_yaml_file(&path) {
                continue;
            }
            let stem = path
                .file_stem()
                .map(|n| n.to_string_lossy().to_string())
                .unwrap_or_default();
            match load_file(&path) {
                Ok(Some(value)) => {
                    config_map.insert(stem, value);
                }
                Ok(None) => {}
                Err(e) => return Err(e),
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    /// 建目录写文件：相对 `root` 建父目录后写入内容。
    fn write(root: &Path, rel: &str, content: &str) {
        let p = root.join(rel);
        fs::create_dir_all(p.parent().unwrap()).unwrap();
        fs::write(p, content).unwrap();
    }

    /// 测试用单文件装载：读文本，字节内容即 JSON 字符串值；
    /// 文件名含 "boom" 时返回自定义错误（错误传播路径）。
    fn string_loader(path: &Path) -> Result<Option<serde_json::Value>, String> {
        let name = path.file_name().unwrap().to_string_lossy().to_string();
        if name.contains("boom") {
            return Err(format!("io failure: {name}"));
        }
        let content = fs::read_to_string(path).unwrap();
        Ok(Some(serde_json::Value::String(content)))
    }

    #[test]
    fn nests_subdirs_and_keys_by_stem() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path();
        write(root, "a.yaml", "A");
        write(root, "b.yml", "B");
        write(root, "sub/c.yaml", "C");
        write(root, "sub/deep/d.yaml", "D");

        let mut map = serde_json::Map::new();
        let mut read_dir_error = |_: &Path, e: std::io::Error| e.to_string();
        collect_yaml_dir(root, &mut map, &mut string_loader, &mut read_dir_error).unwrap();

        assert_eq!(map.get("a"), Some(&serde_json::json!("A")));
        assert_eq!(map.get("b"), Some(&serde_json::json!("B")));
        assert_eq!(
            map.get("sub"),
            Some(&serde_json::json!({"c": "C", "deep": {"d": "D"}}))
        );
    }

    #[test]
    fn skips_hidden_and_non_yaml_files() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path();
        write(root, ".hidden.yaml", "H");
        write(root, "notes.txt", "T");
        write(root, "spec.json", "J");
        write(root, "plainyaml", "no-ext");

        let mut map = serde_json::Map::new();
        let mut read_dir_error = |_: &Path, e: std::io::Error| e.to_string();
        collect_yaml_dir(root, &mut map, &mut string_loader, &mut read_dir_error).unwrap();

        assert!(map.is_empty(), "隐藏/非 yaml 文件不应收录，实际: {map:?}");
    }

    #[test]
    fn empty_subdir_is_folded_away() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path();
        fs::create_dir_all(root.join("empty")).unwrap();
        write(root, "a.yaml", "A");

        let mut map = serde_json::Map::new();
        let mut read_dir_error = |_: &Path, e: std::io::Error| e.to_string();
        collect_yaml_dir(root, &mut map, &mut string_loader, &mut read_dir_error).unwrap();

        assert_eq!(map.get("a"), Some(&serde_json::json!("A")));
        assert!(!map.contains_key("empty"), "空子目录不应产生空对象");
    }

    #[test]
    fn load_file_none_skips_without_entry() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path();
        write(root, "skipme.yaml", "S");
        write(root, "keep.yaml", "K");

        let mut map = serde_json::Map::new();
        let mut loader = |p: &Path| {
            let name = p.file_name().unwrap().to_string_lossy().to_string();
            if name.starts_with("skip") {
                return Ok(None); // 调用方已告警跳过
            }
            string_loader(p)
        };
        let mut read_dir_error = |_: &Path, e: std::io::Error| e.to_string();
        collect_yaml_dir(root, &mut map, &mut loader, &mut read_dir_error).unwrap();

        assert!(map.contains_key("keep"));
        assert!(!map.contains_key("skipme"));
    }

    #[test]
    fn load_file_error_propagates_and_aborts() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path();
        write(root, "ok.yaml", "A");
        write(root, "sub/boom.yaml", "B");

        let mut map = serde_json::Map::new();
        let mut loader = string_loader;
        let mut read_dir_error = |_: &Path, e: std::io::Error| e.to_string();
        let err = collect_yaml_dir(root, &mut map, &mut loader, &mut read_dir_error)
            .expect_err("文件级 Err 应传播");
        assert!(err.contains("boom"), "错误应保留根因: {err}");
        assert!(!map.values().any(|v| v == "B"), "出错的文件自身不得被收录");
    }

    #[test]
    fn missing_dir_maps_via_read_dir_error() {
        let tmp = tempfile::tempdir().unwrap();
        let missing = tmp.path().join("no-such-dir");

        let mut map = serde_json::Map::new();
        let mut loader = string_loader;
        let mut read_dir_error =
            |dir: &Path, e: std::io::Error| format!("read failed at {}: {}", dir.display(), e);
        let err = collect_yaml_dir(&missing, &mut map, &mut loader, &mut read_dir_error)
            .expect_err("目录不存在应映射为调用方错误");
        assert!(err.contains("no-such-dir"), "映射应保留触发目录: {err}");
    }

    /// 指纹采集与内容装载的收录面恒一致（同一谓词单点）：递归子目录、
    /// 跳过隐藏/非 yaml、mtime/size 如实反映文件元数据。
    #[test]
    fn stamps_mirror_collect_selection_and_metadata() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path();
        write(root, "a.yaml", "alpha");
        write(root, "b.yml", "beta");
        write(root, "sub/deep/c.yaml", "gamma");
        write(root, ".hidden.yaml", "h");
        write(root, "notes.txt", "t");

        let mut stamps = Vec::new();
        collect_yaml_stamps(root, &mut stamps).unwrap();
        stamps.sort_by(|x, y| x.path.cmp(&y.path));

        assert_eq!(stamps.len(), 3, "只收 yaml/yml 非隐藏文件: {stamps:?}");
        let expected_files = ["a.yaml", "b.yml", "sub/deep/c.yaml"];
        for (stamp, rel) in stamps.iter().zip(expected_files) {
            assert!(
                stamp
                    .path
                    .ends_with(rel.replace('/', std::path::MAIN_SEPARATOR_STR)),
                "路径应含 {rel}: {}",
                stamp.path.display()
            );
            let meta =
                std::fs::metadata(root.join(rel.replace('/', std::path::MAIN_SEPARATOR_STR)))
                    .unwrap();
            assert_eq!(stamp.size, meta.len(), "{rel} size 应与磁盘一致");
            assert_eq!(
                stamp.modified,
                meta.modified().unwrap(),
                "{rel} mtime 应与磁盘一致"
            );
        }
    }

    /// 变更检测的区分度：内容改写（mtime 变）后指纹集必不同；未动文件
    /// 指纹稳定（重复采集相等）——mtime 缓存"未变即命中"的键语义。
    #[test]
    fn stamps_change_only_when_file_changes() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path();
        write(root, "a.yaml", "v1");

        let mut first = Vec::new();
        collect_yaml_stamps(root, &mut first).unwrap();

        let mut again = Vec::new();
        collect_yaml_stamps(root, &mut again).unwrap();
        assert_eq!(first, again, "未变更时两次采集指纹应相等");

        std::thread::sleep(std::time::Duration::from_millis(20));
        write(root, "a.yaml", "v2-longer-content");

        let mut after = Vec::new();
        collect_yaml_stamps(root, &mut after).unwrap();
        assert_ne!(first, after, "内容变更后指纹集应不同");
        assert_eq!(
            after[0].size,
            first[0].size + ("v2-longer-content".len() - "v1".len()) as u64,
            "size 应反映新内容长度"
        );
    }

    /// 缺失目录传播 io::Error（调用方按自身错误分级映射）。
    #[test]
    fn stamps_missing_dir_propagates_io_error() {
        let missing = tempfile::tempdir().unwrap().path().join("gone");
        let mut out = Vec::new();
        assert!(collect_yaml_stamps(&missing, &mut out).is_err());
        assert!(out.is_empty());
    }

    /// 修复前实现（逐条目 `path.is_dir()` + `path.is_file()` 两次显式 stat），
    /// 留作等价性对照与修复前后计时的"修复前"载体——语义单源在 git 历史。
    fn collect_yaml_stamps_reference(
        dir: &Path,
        out: &mut Vec<YamlFileStamp>,
    ) -> std::io::Result<()> {
        for entry in std::fs::read_dir(dir)?.flatten() {
            let path = entry.path();
            if path.is_dir() {
                collect_yaml_stamps_reference(&path, out)?;
            } else if path.is_file() && is_selected_yaml_file(&path) {
                let meta = entry.metadata()?;
                out.push(YamlFileStamp {
                    path,
                    modified: meta.modified()?,
                    size: meta.len(),
                });
            }
        }
        Ok(())
    }

    /// 等价性（基础树）：嵌套子目录 / 空子目录 / 隐藏文件 / 非 yaml 文件 /
    /// yaml+yml 混合——新旧采集的指纹集完全相等（路径、mtime、size 逐项）。
    #[test]
    fn stamps_match_reference_on_plain_tree() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path();
        write(root, "a.yaml", "A");
        write(root, "b.yml", "B");
        write(root, "sub/c.yaml", "C");
        write(root, "sub/deep/d.yaml", "D");
        write(root, "empty/.keep", "x");
        write(root, ".hidden.yaml", "H");
        write(root, "notes.txt", "T");

        let mut got = Vec::new();
        collect_yaml_stamps(root, &mut got).unwrap();
        let mut want = Vec::new();
        collect_yaml_stamps_reference(root, &mut want).unwrap();
        got.sort_by(|x, y| x.path.cmp(&y.path));
        want.sort_by(|x, y| x.path.cmp(&y.path));
        assert_eq!(got, want, "新采集必须与修复前实现逐项相等");
        assert_eq!(got.len(), 4, "收录面 = 4 个 yaml/yml: {got:?}");
    }

    /// 等价性（链接树，平台允许时）：目录符号链接递归进入、指向 yaml 文件的
    /// 链接按跟链语义收录、断链静默跳过——与修复前实现逐项相等。
    #[test]
    #[cfg(unix)]
    fn stamps_match_reference_on_symlink_tree() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path();
        write(root, "a.yaml", "A");
        write(root, "sub/b.yaml", "B");
        std::os::unix::fs::symlink(root.join("sub"), root.join("dir_link")).unwrap();
        std::os::unix::fs::symlink(root.join("a.yaml"), root.join("file_link.yaml")).unwrap();
        std::os::unix::fs::symlink(root.join("gone-target"), root.join("broken.yaml")).unwrap();

        let mut got = Vec::new();
        collect_yaml_stamps(root, &mut got).unwrap();
        let mut want = Vec::new();
        collect_yaml_stamps_reference(root, &mut want).unwrap();
        got.sort_by(|x, y| x.path.cmp(&y.path));
        want.sort_by(|x, y| x.path.cmp(&y.path));
        assert_eq!(got, want, "链接树上新采集必须与修复前实现逐项相等");
    }

    /// 修复前后单遍耗时对照（`cargo test -- --ignored --nocapture` 手跑，不进
    /// CI——墙钟断言不进自动车道）。对开发仓 config/ 树各扫 N 遍取 p50，
    /// 输出新旧实测值供提交说明/交付说明引用。
    #[test]
    #[ignore = "timing probe: run manually with --ignored --nocapture"]
    fn stamps_timing_probe_on_repo_config_tree() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../config");
        let passes = 60;
        let p50 = |mut ms: Vec<f64>| -> f64 {
            ms.sort_by(|a, b| a.partial_cmp(b).unwrap());
            ms[ms.len() / 2]
        };
        let (mut new_ms, mut old_ms) = (Vec::new(), Vec::new());
        for _ in 0..passes {
            let t0 = std::time::Instant::now();
            let mut out = Vec::new();
            collect_yaml_stamps(&root, &mut out).unwrap();
            new_ms.push(t0.elapsed().as_secs_f64() * 1000.0);
            let t1 = std::time::Instant::now();
            let mut out = Vec::new();
            collect_yaml_stamps_reference(&root, &mut out).unwrap();
            old_ms.push(t1.elapsed().as_secs_f64() * 1000.0);
        }
        let files = {
            let mut out = Vec::new();
            collect_yaml_stamps(&root, &mut out).unwrap();
            out.len()
        };
        eprintln!(
            "KE1TIMING files={files} passes={passes} old_p50={:.2}ms new_p50={:.2}ms",
            p50(old_ms),
            p50(new_ms)
        );
    }
}
