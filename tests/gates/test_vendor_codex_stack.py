# @feature: FP-EXEC 命令执行面 | @ci: python-coverage
"""vendor_codex_stack 回归：闭包清单怎么落成上游副本。

防拟合口径：在合成的小工作区上断行为——保留文件字节不变、根文件与父文件只删被裁声明并接垫片、
没被用到的依赖条目被删、被裁的外部 crate 的根 re-export 被删而保留文件按名字用到的留着；
每条断言至少两组有区分度的输入（裁与不裁、保留与不保留）。
"""

from __future__ import annotations

import hashlib
import json
import sys
import tomllib
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))

import vendor_codex_stack as vcs  # noqa: E402


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def make_upstream(root: Path) -> Path:
    """合成上游工作区：core 有被引用的已裁模块 b、c::k 与测试模块；other 是独立小 crate；unused 不在闭包里。"""
    _write(
        root / "Cargo.toml",
        "\n".join(
            [
                "[workspace]",
                'resolver = "3"',
                "members = [",
                '    "core",',
                '    "utils/other",',
                '    "gone",',
                '    "unused",',
                "]",
                "",
                "[workspace.package]",
                'version = "0.1.0"',
                'edition = "2024"',
                "",
                "[workspace.dependencies]",
                'serde = "1"',
                'demo-other = { path = "utils/other" }',
                'gone = { path = "gone" }',
                'tokio-tungstenite = { git = "https://example.invalid/tt", rev = "abc" }',
                'leftover = "9"',
                "",
                "[patch.crates-io]",
                'tokio-tungstenite = { git = "https://example.invalid/tt", rev = "abc" }',
                'crossterm = { git = "https://example.invalid/cr", rev = "def" }',
                "",
                '[patch."ssh://git@example.invalid/tt.git"]',
                'tokio-tungstenite = { git = "https://example.invalid/tt", rev = "abc" }',
                "",
                "[workspace.metadata]",
                'release = { repo = "x" }',
                "",
            ]
        ),
    )
    _write(
        root / "core" / "Cargo.toml",
        "\n".join(
            [
                "[package]",
                'name = "demo-core"',
                "version.workspace = true",
                "",
                "[package.metadata.cargo-shear]",
                "ignored-paths = []",
                "",
                "[[bin]]",
                'name = "demo-cli"',
                'path = "src/main.rs"',
                "",
                "[dependencies]",
                "serde = { workspace = true, features = [",
                '    "derive",',
                "] }",
                "demo-other = { workspace = true }",
                "leftover = { workspace = true }",
                "gone = { workspace = true }",
                "",
                "[target.'cfg(unix)'.dependencies]",
                "demo-other = { workspace = true }",
                "",
                "[target.'cfg(unix)'.dependencies.libc]",
                'features = ["use_std"]',
                "",
                "[dev-dependencies]",
                "pretty_assertions = { workspace = true }",
                "wiremock = { workspace = true }",
                "",
                "[target.'cfg(windows)'.dev-dependencies]",
                "winapi-util = { workspace = true }",
                "",
            ]
        ),
    )
    _write(
        root / "core" / "src" / "lib.rs",
        "\n".join(
            [
                "//! Root.",
                "",
                "/// Kept doc.",
                "#[cfg(unix)]",
                "mod posix;",
                "mod a;",
                "mod d;",
                "pub mod c;",
                "pub(crate) mod b;",
                "mod orphan;",
                "pub use crate::a::A as RootA;",
                "pub use crate::d::D;",
                "pub use crate::b::B as RootB;",
                "/// Gone doc.",
                "pub use gone::G;",
                "pub use demo_other::Other;",
                "pub use crate::{a::A, orphan::Orphan};",
                "pub type Legacy = Orphan;",
                "pub type Older = Legacy;",
                "pub type KeptAlias = RootB;",
                "pub(crate) mod mentions {",
                "    pub(crate) use crate::orphan::slug;",
                "}",
                "#[cfg(test)]",
                "mod root_tests;",
                "",
            ]
        ),
    )
    _write(
        root / "core" / "src" / "a.rs",
        "use crate::b::B;\nuse crate::c::k::f;\nuse crate::d::D;\nuse crate::RootB;\nuse gone::G;\npub fn take(g: G) { gone::helper(); }\n",
    )
    _write(root / "core" / "src" / "b.rs", "pub struct B;\n")
    # 保留文件里的行内测试块：它用到的 dev 依赖要留
    _write(
        root / "core" / "src" / "d.rs",
        "pub struct D;\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn same() {\n        pretty_assertions::assert_eq!(1, 1);\n    }\n}\n",
    )
    _write(root / "core" / "src" / "c.rs", "pub mod k;\npub mod k2;\n")
    _write(root / "core" / "src" / "c" / "k.rs", "pub fn f() {}\n")
    _write(root / "core" / "src" / "c" / "k2.rs", "pub struct K2;\nuse crate::KeptAlias;\n")
    _write(root / "core" / "src" / "root_tests.rs", "use crate::a::A;\nfn t() { let _ = A; }\n")
    _write(root / "core" / "src" / "posix.rs", "pub struct P;\n")
    _write(root / "core" / "src" / "orphan.rs", "pub struct Orphan;\n")
    _write(
        root / "utils" / "other" / "Cargo.toml",
        '[package]\nname = "demo-other"\nversion.workspace = true\n\n[dependencies]\nleftover = { workspace = true }\n\n[dependencies.serde]\nfeatures = ["derive"]\n',
    )
    # leftover 只在根文件里用到：闭包的 externs_used 不含根文件的引用，清单要按落下来的根补
    _write(
        root / "utils" / "other" / "src" / "lib.rs",
        "pub struct Other;\nuse leftover::Thing;\npub fn thing() -> Thing {\n    Thing\n}\n",
    )
    _write(root / "Cargo.lock", 'version = 4\n[[package]]\nname = "demo-core"\n')
    _write(root / "ext" / "g" / "dep.rs", "pub struct Dep;\n")  # 经 #[path] 挂进 core 的 crate 外文件
    # gone：整个裁掉，但保留文件仍引用它的两个项——靠垫片 crate 接
    _write(root / "gone" / "Cargo.toml", '[package]\nname = "gone"\nversion.workspace = true\n')
    _write(root / "gone" / "src" / "lib.rs", "pub struct G;\npub fn helper() {}\n")
    _write(root / "unused" / "Cargo.toml", '[package]\nname = "unused"\nversion.workspace = true\n')
    _write(root / "unused" / "src" / "lib.rs", "")
    return root


def core_closure() -> dict[str, object]:
    """core 的闭包（形状照 derive_exec_closure 工作区模式的输出：根文件在保留集里）：根、a、c、c::k2、d 保留；
    b 与 c::k 被裁但仍被引用；orphan、posix 既没保留也没被引用。"""
    return {
        "kept_modules": ["$root", "a", "c", "c::k2", "d"],
        "kept_files": ["src/lib.rs", "src/a.rs", "src/c.rs", "src/c/k2.rs", "src/d.rs"],
        "test_files": ["src/root_tests.rs", "../ext/g/dep.rs"],
        "cut_edges": [
            {"from": "a", "to": "b", "via": "crate::b::B"},
            {"from": "a", "to": "c::k", "via": "crate::c::k::f"},
            {"from": "c", "to": "c::k", "via": "mod k;"},
            {"from": "a", "to": "b", "via": "crate::RootB"},
            {"from": "a", "to": "x::y::z", "via": "crate::x::y::z::W"},
            {"from": "$root", "to": "orphan", "via": "crate::orphan::slug"},  # 只被根上的悬空内联模块引用
        ],
        "externs_used": ["demo-other", "gone", "serde"],
        "pruned": ["b", "c::k", "orphan", "posix"],
        "extern_names": [],
    }


def other_closure() -> dict[str, object]:
    return {
        "kept_modules": ["$root"],
        "kept_files": ["src/lib.rs"],
        "test_files": [],
        "cut_edges": [],
        "externs_used": ["leftover", "serde"],
        "pruned": [],
        "extern_names": [],
    }


def make_plan(tmp_path: Path, cut_b: bool) -> tuple[Path, Path]:
    upstream = make_upstream(tmp_path / "up")
    plan = json.loads(
        json.dumps(
            {
                "workspace": str(upstream.resolve()),
                "crates": {"demo-core": core_closure(), "demo-other": other_closure()},
                "forbidden": ["gone"],
            }
        )
    )
    if not cut_b:
        core = plan["crates"]["demo-core"]
        core["kept_modules"] = [*core["kept_modules"], "b"]
        core["kept_files"] = [*core["kept_files"], "src/b.rs"]
        core["cut_edges"] = [edge for edge in core["cut_edges"] if edge["to"] != "b"]
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    return path, upstream


class TestToml:
    def test_drop_entries_removes_multiline_array_entry_and_keeps_others(self) -> None:
        text = '[dependencies]\nkeep = "1"\ndrop = { workspace = true, features = [\n    "a",\n] }\nafter = "2"\n'
        out, dropped = vcs.drop_entries(text, {"dependencies": {"drop"}})
        assert out == '[dependencies]\nkeep = "1"\nafter = "2"\n'
        assert dropped == ["dependencies.drop"]

    def test_drop_entries_removes_header_when_table_empties(self) -> None:
        text = '[package.metadata.x]\na = 1\n\n[dependencies]\nkeep = "1"\n'
        out, dropped = vcs.drop_entries(text, {"package.metadata.x": {"a"}})
        assert out == '\n[dependencies]\nkeep = "1"\n'
        assert dropped == ["package.metadata.x.a"]

    def test_drop_entries_takes_comments_of_dropped_entries_only(self) -> None:
        text = '[dependencies]\n# about keep\nkeep = "1"\n# about drop\ndrop = "2"\n\n# about the next table\n[dev-dependencies]\nx = "1"\n'
        out, _dropped = vcs.drop_entries(text, {"dependencies": {"drop"}})
        assert out == (
            '[dependencies]\n# about keep\nkeep = "1"\n\n# about the next table\n[dev-dependencies]\nx = "1"\n'
        )
        # 整表删空：表头与表头上方的注释一起走，前面的空行留着
        out, _dropped = vcs.drop_entries(text, {"dev-dependencies": {"x"}})
        assert out.endswith('[dependencies]\n# about keep\nkeep = "1"\n# about drop\ndrop = "2"\n\n')

    def test_drop_entries_takes_comments_after_the_last_dropped_entry(self) -> None:
        """表尾最后一条被删后，跟在后面的注释说的是它（「取消注释可本地调试」）；最后一条没删则不动。"""
        text = (
            '[patch.crates-io]\nkeep = { git = "k" }\ndrop = { git = "d" }\n\n'
            '# Uncomment to debug local changes.\n# rmcp = { path = "../../rust-sdk/rust-sdk" }\n'
        )
        out, dropped = vcs.drop_entries(text, {"patch.crates-io": {"drop"}})
        assert out == '[patch.crates-io]\nkeep = { git = "k" }\n\n'
        assert dropped == ["patch.crates-io.drop"]
        out, _dropped = vcs.drop_entries(text, {"patch.crates-io": {"keep"}})
        assert "# Uncomment to debug local changes." in out

    def test_with_members_replaces_member_list(self) -> None:
        assert vcs.with_members('[workspace]\nmembers = ["a", "b"]\nresolver = "3"\n', ["b", "a"]) == (
            '[workspace]\nmembers = [\n    "a",\n    "b",\n]\nresolver = "3"\n'
        )

    def test_with_members_without_members_array_is_an_error(self) -> None:
        with pytest.raises(vcs.VendorError):
            vcs.with_members('[workspace]\nresolver = "3"\n', ["a"])

    def test_build_script_follows_declared_path_or_default(self, tmp_path: Path) -> None:
        _write(tmp_path / "build.rs", "// b")
        assert vcs.build_script('[package]\nname = "x"\n', tmp_path) is not None
        assert vcs.build_script('[package]\nname = "x"\nbuild = false\n', tmp_path) is None
        _write(tmp_path / "build" / "main.rs", "// m")
        assert vcs.build_script('[package]\nname = "x"\nbuild = "build/main.rs"\n', tmp_path).name == "main.rs"
        assert vcs.build_script('[package]\nname = "x"\nbuild = "missing.rs"\n', tmp_path) is None

    def test_build_script_assets_are_literals_naming_sibling_files(self, tmp_path: Path) -> None:
        """构建脚本按文件名引用的同 crate 资产要认出来：路径分隔/通配的不算，不存在的也不算。"""
        manifest = tmp_path / "codex-windows-sandbox-setup.manifest"
        _write(manifest, "<assembly/>")
        build = tmp_path / "build.rs"
        _write(build, 'const NAME: &str = "codex-windows-sandbox-setup.manifest";\n')
        assert vcs.build_script_assets(build, tmp_path) == [manifest]
        # 带分隔符、通配或变量形态的字面量不是同目录资产
        _write(
            build,
            'let a = "dir/file.manifest";\nlet b = "*.manifest";\nlet c = "{}-x";\nlet d = "missing.txt";\n',
        )
        assert vcs.build_script_assets(build, tmp_path) == []
        # build.rs 自身不会被当成资产
        _write(build, 'let s = "build.rs";\n')
        assert vcs.build_script_assets(build, tmp_path) == []

    def test_entry_scan_ignores_comments_and_string_escapes(self) -> None:
        assert vcs._code('a = "x\\"y" # note') == 'a = "  " '
        assert vcs._code("b = 'c' # note") == "b = ' ' "
        assert vcs.entry_spans(['k = "v" # note', 'after = "1"'], 0, 2) == [("k", 0, 1), ("after", 1, 2)]

    def test_dotted_dependency_entry_counts_as_its_dependency(self) -> None:
        """点分写法的依赖 `tokio-util.workspace = true` 是 tokio-util 这一条：用得到就留，用不到就删。"""
        text = '[dependencies]\nrand = { version = "1" }\ntokio-util.workspace = true\nserde.features = [\n    "derive",\n]\n'
        assert vcs.entry_spans(text.split("\n"), 1, 7) == [
            ("rand", 1, 2),
            ("tokio-util", 2, 3),
            ("serde", 3, 6),
        ]
        assert vcs.crate_manifest_plan(text, ["rand", "serde"], [], []) == {"dependencies": {"tokio-util"}}
        used = vcs.workspace_keys_used(text, {"dependencies": {"tokio-util"}})
        assert "serde" in used  # 根清单跟着留 serde
        assert "tokio-util" not in used
        assert "tokio-util" in vcs.workspace_keys_used(text, {})
        out, dropped = vcs.drop_entries(text, {"dependencies": {"tokio-util", "serde"}})
        assert out == '[dependencies]\nrand = { version = "1" }\n'
        assert dropped == ["dependencies.tokio-util", "dependencies.serde"]

    def test_toml_sections_when_first_line_is_a_header(self) -> None:
        assert [(section.header, section.body) for section in vcs.toml_sections("[dependencies]\na = 1\n")] == [
            ("dependencies", 1)
        ]

    def test_toml_sections_keep_preamble_before_first_header(self) -> None:
        assert [(section.header, section.body) for section in vcs.toml_sections("# c\nx = 1\n\n[a]\ny = 2\n")] == [
            (None, 0),
            ("a", 4),
        ]
        assert vcs._keys("# c\nx = 1\n\n[a]\ny = 2\n", "a") == {"y"}

    def test_stub_decl_guesses_kind_from_name(self) -> None:
        assert vcs.stub_decl("SOME_ENV_KEY") == 'pub const SOME_ENV_KEY: &str = "";'
        assert vcs.stub_decl("Thing") == "pub struct Thing;"
        assert vcs.stub_decl("do_thing") == "pub fn do_thing() {}"
        stub = vcs.stub_text("gone", {"a-crate": {"G", "sub::helper"}, "b-crate": {"G"}})
        assert "pub struct G;" in stub
        assert "pub mod sub {\n    pub fn helper() {}\n}" in stub
        assert "//! - b-crate: G" in stub

    def test_stub_plan_ignores_malformed_or_unknown_crates(self, tmp_path: Path) -> None:
        assert vcs.stub_plan({"workspace": str(tmp_path), "crates": "x"}, {}, {}) == {}
        assert vcs.stub_plan({"workspace": str(tmp_path), "crates": {"nope": {}}}, {}, {}) == {}

    def test_point_dependency_replaces_or_inserts_entry(self) -> None:
        text = '[workspace.dependencies]\na = "1"\nb = { path = "old" }\n\n[workspace.lints.rust]\nx = "warn"\n'
        assert vcs.point_dependency(text, "b", "shim-crates/b") == (
            '[workspace.dependencies]\na = "1"\nb = { path = "shim-crates/b" }\n\n[workspace.lints.rust]\nx = "warn"\n'
        )
        assert vcs.point_dependency(text, "c", "shim-crates/c").startswith(
            '[workspace.dependencies]\nc = { path = "shim-crates/c" }\na = "1"\n'
        )
        with pytest.raises(vcs.VendorError):
            vcs.point_dependency("[workspace]\nmembers = []\n", "c", "x")

    def test_dependency_subtable_is_one_dependency(self) -> None:
        text = '[dependencies]\nkeep = { workspace = true }\n\n[dependencies.gone]\nfeatures = ["a"]\n\n[dependencies.keep2]\nfeatures = ["b"]\n'
        drop = vcs.crate_manifest_plan(text, {"keep", "keep2"}, set(), set())
        out, dropped = vcs.drop_entries(text, drop)
        assert dropped == ["dependencies.gone.features"]
        assert "gone" not in out
        assert vcs.workspace_keys_used(text, drop) == {"keep", "keep2"}
        assert vcs._dep_owner("target.'cfg(windows)'.dependencies.windows-sys") == "target.'cfg(windows)'.dependencies"
        assert vcs._dep_owner("package.metadata.x") is None

    def test_closure_of_rejects_wrong_shapes(self) -> None:
        good = core_closure()
        with pytest.raises(vcs.VendorError, match="缺 pruned"):
            vcs.Closure.of({key: value for key, value in good.items() if key != "pruned"})
        with pytest.raises(vcs.VendorError, match="cut_edges"):
            vcs.Closure.of({**good, "cut_edges": [{"from": "a"}]})
        with pytest.raises(vcs.VendorError, match="bins 不是数组"):
            vcs.Closure.of({**good, "bins": "demo-cli"})
        closure = vcs.Closure.of(good)
        assert closure.kept_modules == ["$root", "a", "c", "c::k2", "d"]
        assert closure.bins == []  # 旧清单没有这一项：等于没点名


class TestRustEdits:
    def test_mod_decl_spans_only_top_level_with_attached_attrs(self) -> None:
        text = '//! doc\n\n#[cfg(test)]\n#[path = "x.rs"]\nmod t;\nmod a;\npub(crate) mod b;\nfn f() {\n    mod inner;\n}\n'
        spans = vcs.mod_decl_spans(text)
        assert [(span.name, span.visibility) for span in spans] == [("t", "mod"), ("a", "mod"), ("b", "pub(crate) mod")]
        assert text.split("\n")[spans[0].start] == "#[cfg(test)]"

    def test_derive_module_file_drops_named_decls_and_appends_wiring(self) -> None:
        text = "//! doc\n\nmod keep;\n// note\n#[cfg(unix)]\nmod gone;\nfn f() {}\n"
        out, removed = vcs.derive_module_file(text, {"gone"}, [vcs.Wiring("shim", "pub mod", "../shim/gone.rs")])
        assert removed == ["gone"]
        assert "gone" not in out.split(vcs.WIRE_HEAD)[0]
        assert out.startswith("//! doc\n\nmod keep;\nfn f() {}\n")
        assert out.endswith(vcs.WIRE_HEAD + '\n#[path = "../shim/gone.rs"]\npub mod shim;\n')

    def test_derive_module_file_without_changes_returns_same_lines(self) -> None:
        text = "mod a;\n"
        assert vcs.derive_module_file(text, {"missing"}) == (text, [])

    def test_plan_root_uses_keeps_reexports_whose_name_is_used(self) -> None:
        """re-export 留不留看名字有没有人用；目标模块已裁就垫。名字没人用的整条删。"""
        root = (
            "pub use crate::b::B as RootB;\npub use crate::d::D;\npub use gone::G;\n"
            "pub use demo_other::Other;\npub use crate::{a::A, orphan::Orphan};\n"
        )
        kept = {("a",), ("d",)}
        modules = {("a",), ("b",), ("d",), ("orphan",)}
        plan = vcs.plan_root_uses(root, kept, {"demo_other"}, {"RootB", "D", "Other", "A"}, modules)
        assert plan.shim_modules == {("b",)}
        out = vcs.apply_root_plan(root, plan)
        assert "crate::b::B as RootB" in out
        assert "crate::d::D" in out
        assert "demo_other::Other" in out
        assert "gone::G" not in out
        assert "pub use crate::a::A;" in out  # 花括号分组里只留有人用的那支
        plan = vcs.plan_root_uses(root, kept, {"demo_other"}, set(), modules)
        assert plan.shim_modules == set()
        assert vcs.apply_root_plan(root, plan) == ""

    def test_plan_root_uses_keeps_private_imports_and_standard_library_roots(self) -> None:
        """非 pub 的 use 一律留（看着没用的导入可能在给方法调用提供 trait）；没人用的 re-export 删。"""
        root = "use std::path::PathBuf;\npub use core::fmt;\nuse gone::G;\n"
        plan = vcs.plan_root_uses(root, set(), {"gone"}, set(), set())
        assert vcs.apply_root_plan(root, plan) == "use std::path::PathBuf;\nuse gone::G;\n"
        # 依赖没留在清单里的，非 pub 的 use 也留不得
        assert vcs.apply_root_plan(root, vcs.plan_root_uses(root, set(), set(), set(), set())) == (
            "use std::path::PathBuf;\n"
        )

    def test_plan_root_uses_keeps_bare_paths_into_kept_child_modules(self) -> None:
        """根上不带前缀、直接指名保留子模块的 use（等价于 self::）原样留；指不进任何已知模块的删。"""
        root = "use child::thing;\npub use child::Other;\nuse pruned::Gone;\npub fn o(x: Other) {}\n"
        plan = vcs.plan_root_uses(root, {("child",)}, set(), set(), {("child",), ("child", "deep")})
        assert vcs.apply_root_plan(root, plan) == "use child::thing;\npub use child::Other;\npub fn o(x: Other) {}\n"
        plan = vcs.plan_root_uses(
            "use child::deep::Item;\n", {("child",)}, set(), set(), {("child",), ("child", "deep")}
        )
        assert plan.empty
        assert plan.shim_modules == {("child", "deep")}

    def test_plan_root_uses_drops_when_nothing_uses_the_name(self) -> None:
        root = "/// doc\npub use crate::b::B as RootB;\nmod a;\n"
        plan = vcs.plan_root_uses(root, {("a",)}, set(), set(), {("a",), ("b",)})
        assert plan.shim_modules == set()
        assert vcs.apply_root_plan(root, plan) == "mod a;\n"

    def test_dropped_use_takes_its_attributes_but_not_inner_attrs(self) -> None:
        root = "#![deny(x)]\n#[cfg(unix)]\npub use gone::G;\npub mod keep;\n"
        assert vcs.apply_root_plan(root, vcs.plan_root_uses(root, {("keep",)}, set(), set(), {("keep",)})) == (
            "#![deny(x)]\npub mod keep;\n"
        )
        root = "/// doc\n#[cfg_attr(\n    unix,\n    allow(a)\n)]\npub use gone::G;\nmod k;\n"
        assert vcs.apply_root_plan(root, vcs.plan_root_uses(root, {("k",)}, set(), set(), {("k",)})) == "mod k;\n"
        # 多行的内部属性紧贴在上方：它属于整个文件，不能跟着语句走
        root = "#![cfg_attr(\n    unix,\n    allow(a)\n)]\npub use gone::G;\nmod k;\n"
        assert vcs.apply_root_plan(root, vcs.plan_root_uses(root, {("k",)}, set(), set(), {("k",)})) == (
            "#![cfg_attr(\n    unix,\n    allow(a)\n)]\nmod k;\n"
        )

    def test_root_names_used_reads_brace_groups_and_plain_paths(self) -> None:
        scan, _ = vcs.dec.code_text("use crate::{A, b::C as D};\nlet x = crate::E;\nlet y = crate::b::f();\n")
        assert vcs.root_names_used([scan]) == {"A", "C", "E", "b"}

    def test_relative_path_uses_forward_slashes(self, tmp_path: Path) -> None:
        assert vcs.relative_path(tmp_path / "src" / "c", tmp_path / "src" / "shim" / "c" / "k.rs") == "../shim/c/k.rs"
        assert vcs.relative_path(tmp_path / "src", tmp_path / "src" / "shim" / "b.rs") == "shim/b.rs"

    def test_mod_decl_spans_attach_multiline_attrs(self) -> None:
        text = '#[cfg_attr(\n    unix,\n    path = "x.rs"\n)]\nmod t;\n'
        assert [(span.name, span.start) for span in vcs.mod_decl_spans(text)] == [("t", 0)]

    def test_use_spans_skips_nested_statements(self) -> None:
        text = "pub use a::A;\nfn f() {\n    use b::B;\n}\nuse c::C;\n"
        assert [span.leaves for span in vcs.use_spans(text)] == [
            ((("a", "A"), None),),
            ((("c", "C"), None),),
        ]

    def test_plan_root_uses_keeps_reexport_through_kept_module_and_shims_its_target(self) -> None:
        root = "pub use crate::c::k::K;\n"
        plan = vcs.plan_root_uses(root, {("c",)}, set(), {"K"}, {("c",), ("c", "k")})
        assert plan.empty
        assert plan.shim_modules == {("c", "k")}

    def test_plan_root_uses_shims_bare_reexports_into_pruned_modules_but_not_items(self) -> None:
        """不带前缀的 re-export 指进已裁子模块、名字有人用：留着并垫模块；路径穿过枚举（不是模块）不垫。"""
        root = "pub use json_schema::JsonSchema;\npub use parser::ParseError::*;\npub use parser::ParseError;\n"
        modules = {("json_schema",), ("parser",), ("parser", "streaming")}
        plan = vcs.plan_root_uses(root, {("parser",)}, set(), {"JsonSchema", "ParseError"}, modules)
        assert plan.dropped == []
        assert plan.rewrite == {}
        assert plan.shim_modules == {("json_schema",)}
        # 没人用到名字的 re-export：删；glob 进已裁模块的照留并垫
        assert vcs.plan_root_uses("pub use json_schema::JsonSchema;\n", set(), set(), set(), modules).shim_modules == (
            set()
        )
        assert vcs.plan_root_uses("pub use json_schema::*;\n", set(), set(), set(), modules).shim_modules == {
            ("json_schema",)
        }

    def test_root_reexport_used_by_root_code_itself_stays(self) -> None:
        """根文件代码用到的 re-export（`pub type Legacy = ThreadManager;`）删不得，目标模块已裁就垫。"""
        root = (
            "pub use thread_manager::ThreadManager;\npub use codex_thread::CodexThread;\n"
            "pub type Legacy = ThreadManager;\n"
        )
        modules = {("thread_manager",), ("codex_thread",)}
        names = vcs.root_self_names(root)
        assert names == {"ThreadManager"}
        out = vcs.apply_root_plan(root, vcs.plan_root_uses(root, set(), set(), names, modules))
        assert "thread_manager::ThreadManager" in out
        assert "codex_thread::CodexThread" not in out

    def test_reexport_through_a_name_imported_into_the_root_stays(self) -> None:
        """根上先 `pub(crate) use elevated::ipc;`，再 `pub use ipc::Payload;`：第二条的首段是根
        引入的名字，按第一条 use 落到模块。名字只在别的 use 里出现也算用到，两条都留。"""
        root = "pub(crate) use elevated::ipc;\npub use ipc::Payload;\nmod elevated;\n"
        kept = {("elevated",), ("elevated", "ipc")}
        modules = {("elevated",), ("elevated", "ipc")}
        plan = vcs.plan_root_uses(root, kept, set(), {"Payload"}, modules)
        out = vcs.apply_root_plan(root, plan)
        assert "pub(crate) use elevated::ipc;" in out
        assert "pub use ipc::Payload;" in out
        assert plan.shim_modules == set()
        # 被转出的模块没保留：两条都留着并为它垫模块
        plan = vcs.plan_root_uses(root, {("elevated",)}, set(), {"Payload"}, modules)
        assert plan.shim_modules == {("elevated", "ipc")}
        out = vcs.apply_root_plan(root, plan)
        assert "pub use ipc::Payload;" in out

    def test_reexport_through_a_dependency_alias_stays(self) -> None:
        """`use dep_crate as alias;` 之后 `pub use alias::Item;`：第二条的首段是依赖别名，照留。"""
        root = "use codex_exec_server_protocol as protocol;\npub use protocol::HttpRequestParams;\n"
        plan = vcs.plan_root_uses(root, set(), {"codex_exec_server_protocol"}, {"HttpRequestParams"}, set())
        out = vcs.apply_root_plan(root, plan)
        assert "use codex_exec_server_protocol as protocol;" in out
        assert "pub use protocol::HttpRequestParams;" in out

    def test_use_span_sees_test_only_attributes(self) -> None:
        """属性可跨行（带尾随逗号）；只在测试构建里存在的 use 语句要认出来。"""
        text = (
            '#[cfg(all(\n    test,\n    target_os = "linux",\n))]\nuse tests::helper;\n'
            "#[cfg(any(windows, test))]\nuse policy::build;\n"
            "pub use std::collections::HashMap;\n"
        )
        assert [span.test_only for span in vcs.use_spans(text)] == [True, False, False]

    def test_test_only_use_of_an_uncarried_test_module_is_dropped_without_shim(self) -> None:
        """`#[cfg(test)] use tests::*;`：tests 没随测试带走的，这条 use 连属性删，也不为它垫模块；带走了就留。"""
        root = "#[cfg(test)]\nuse tests::*;\npub use kept::K;\n"
        modules = {("tests",), ("kept",)}
        plan = vcs.plan_root_uses(root, {("kept",)}, set(), {"K"}, modules)
        assert len(plan.dropped) == 1
        assert plan.shim_modules == set()
        assert plan.missing == set()  # glob 谈不上名字
        assert vcs.apply_root_plan(root, plan) == "pub use kept::K;\n"
        carried = vcs.plan_root_uses(root, {("kept",)}, set(), {"K"}, modules, {("tests",)})
        assert carried.dropped == []
        assert carried.shim_modules == set()


class TestRootItems:
    def test_attached_attributes_stop_at_their_own_bracket(self) -> None:
        """跨行属性收到它的 `#[` 行为止；上一条语句以 `];` 收尾时不算属性，不吃进来。"""
        array_above = "pub const A: [u8; 2] = [\n    1,\n];\npub mod b;\n"
        assert vcs.mod_decl_spans(array_above)[0].start == 3
        inner_first = "mod a;\n#![feature(x)]\n#[derive(\n    Debug,\n)]\npub struct S;\n"
        assert [(item.start, item.names) for item in vcs.root_items(inner_first)] == [
            (len("mod a;\n#![feature(x)]\n"), ("S",))
        ]
        # 收尾行往上找不到 `#[` 行就到了文件内部属性：这条语句上方什么都不算
        stray = "#![feature(x)]\nfoo]\npub struct S;\n"
        scan_lines, raw_lines = vcs.dec.code_text(stray)[0].split("\n"), stray.split("\n")
        assert vcs._attached(scan_lines, raw_lines, 2) == (2, [])

    def test_root_items_skip_use_and_mod_declarations(self) -> None:
        text = (
            "#![no_std]\nuse std::x;\nmod a;\npub(crate) mod b { fn h() {} }\n"
            "pub type Alias = u8;\nimpl Alias { fn n() {} }\nmacro_rules! m { () => {} }\n"
            '#[deprecated(note = "old")]\npub const OLD: u8 = 1;\n'
        )
        assert [item.names for item in vcs.root_items(text)] == [("b",), ("Alias",), (), ("m",), ("OLD",)]

    def test_dangling_root_items_are_dropped_unless_still_used(self) -> None:
        """悬空项（用到只能靠垫片提供的名字、裸路径指进已裁模块）没人用就删；用到悬空项名字的项跟着悬空；
        保留文件还在用它的名字、留下的 use 语句或项还要用它、就留着。用到保留模块的项编得过，再没人用也不动。"""
        module = vcs.dec.Module
        modules = {path: module(path, (), None, False) for path in ((), ("kept",), ("pruned",), ("orphan",))}
        kept = {(), ("kept",)}
        root = (
            "pub mod kept;\nmod pruned;\npub use kept::Kept;\npub use pruned::Thing;\n"
            "pub fn untouched(x: Kept) {}\npub fn untouched_path() { kept::keeps(); }\n"
            "pub type Legacy = Thing;\npub type Older = Legacy;\npub type Base = Thing;\npub type Shared = Base;\n"
            "pub(crate) mod mentions {\n    pub(crate) use orphan::slug;\n}\n"
            "mod inline {\n    pub(crate) use orphan::slug;\n    pub struct Capture;\n}\n"
            "pub use inline::Capture;\n"
            "pub struct Still(Thing);\n"
        )
        plan = vcs.plan_root_uses(root, kept, set(), {"Shared", "Still", "Capture"}, modules)
        assert plan.missing == set()  # 名字根代码在用：re-export 留着
        out, names = vcs.drop_dead_items(root, plan, kept, modules, {"Shared", "Still", "Capture"})
        assert names == ("Legacy", "Older", "mentions")
        assert out == (
            "pub mod kept;\nmod pruned;\npub use kept::Kept;\npub use pruned::Thing;\n"
            "pub fn untouched(x: Kept) {}\npub fn untouched_path() { kept::keeps(); }\n"
            "pub type Base = Thing;\npub type Shared = Base;\n"
            "mod inline {\n    pub(crate) use orphan::slug;\n    pub struct Capture;\n}\n"
            "pub use inline::Capture;\n"
            "pub struct Still(Thing);\n"
        )
        assert vcs.use_module((), {"kept"}) is None

    def test_derive_root_replans_uses_after_dropping_dead_items(self) -> None:
        """别名删了，原本为它留着的 re-export 就没人用了：跟着删。"""
        module = vcs.dec.Module
        modules = {path: module(path, (), None, False) for path in ((), ("pruned",))}
        root = "mod pruned;\npub use pruned::Thing;\npub type Legacy = Thing;\n"
        text, plan, dead = vcs.derive_root(root, {()}, (), set(), set(), modules)
        assert dead == ["Legacy"]
        assert len(plan.dropped) == 1
        assert vcs.apply_root_plan(text, plan) == "mod pruned;\n"


class TestShims:
    def test_root_only_shims_are_dropped_once_the_root_stops_referencing_them(self) -> None:
        """只有根文件引用的垫片：根派生之后（悬空代码项删了）不再引用就撤；根上还留着的、别的文件还引用的照留。"""
        shim = vcs.ShimTarget
        targets = [
            shim(("gone",), (), ("$root 经 gone::X",)),
            shim(("kept",), (), ("$root 经 kept::X",)),
            shim(("deep", "inner"), (), ("$root 经 crate::deep::inner::g",)),
            shim(("shared",), (), ("$root 经 shared::Z", "a 经 crate::shared::Z")),
        ]
        root = vcs.dec.code_text("pub use kept::Thing;\nfn f() {\n    crate::deep::inner::g();\n}\n")[0]
        assert [target.module for target in vcs.drop_unreferenced_root_shims(targets, root)] == [
            ("kept",),
            ("deep", "inner"),
            ("shared",),
        ]

    def test_plan_shims_ignores_declaration_edges_and_finds_kept_prefix(self) -> None:
        targets = vcs.plan_shims(
            [
                {"from": "c", "to": "c::k", "via": "mod k;"},
                {"from": "a", "to": "c::k", "via": "crate::c::k::f"},
                {"from": "a", "to": "x::y::z", "via": "crate::x::y::z::W"},
                {"from": "a2", "to": "b", "via": "crate::b::B"},
            ],
            {("c",), ("a",), ("a2",)},
        )
        assert [(target.module, target.parent) for target in targets] == [
            (("b",), ()),
            (("c", "k"), ("c",)),
            (("x", "y", "z"), ()),
        ]
        assert targets[1].users == ("a 经 crate::c::k::f",)

    def test_shim_files_lay_out_one_file_per_level_below_kept_prefix(self) -> None:
        files = vcs.shim_files([vcs.ShimTarget(("x", "y", "z"), ()), vcs.ShimTarget(("c", "k"), ("c",))])
        assert files == {
            "src/shim/x.rs": {"y"},
            "src/shim/x/y.rs": {"z"},
            "src/shim/x/y/z.rs": set(),
            "src/shim/c/k.rs": set(),
        }

    def test_shim_text_declares_children_and_lists_users(self) -> None:
        assert vcs.shim_text("c::k", [], ["a 经 crate::c::k::f"]) == (
            "//! 垫片：上游的 `c::k` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。\n"
            "//! - a 经 crate::c::k::f\n\n"
        )
        # `#[path]` 模块的子模块按声明文件所在目录解析：子声明带 #[path]，值相对链文件目录
        assert vcs.shim_text("x::y", ["z"]) == (
            "//! 垫片：上游的 `x::y` 已裁掉，这里承接保留文件对它的引用。上游没有此文件。\n\n"
            '#[path = "y/z.rs"]\npub mod z;\n'
        )


class TestVendor:
    @pytest.mark.parametrize("cut_b", [True, False])
    def test_vendor_materializes_pruned_workspace(self, tmp_path: Path, cut_b: bool) -> None:
        plan, upstream = make_plan(tmp_path, cut_b)
        out = tmp_path / "out"
        counts, _orphans = vcs.vendor(
            plan, upstream, out, "rev123", "https://example.invalid/codex", "2026-12-09", {"tokio-tungstenite"}
        )

        core = out / "core"
        # 保留文件字节不变
        assert (core / "src" / "a.rs").read_bytes() == (upstream / "core" / "src" / "a.rs").read_bytes()
        assert (core / "src" / "c" / "k2.rs").read_bytes() == (upstream / "core" / "src" / "c" / "k2.rs").read_bytes()
        # 嵌套目录的 crate 沿用上游相对工作区根的位置
        assert (out / "utils" / "other" / "src" / "lib.rs").read_bytes() == (
            upstream / "utils" / "other" / "src" / "lib.rs"
        ).read_bytes()
        assert not (out / "unused").exists()
        # 根文件：被裁声明、名字没人用的 re-export 删掉（连同紧贴上方的文档注释）；有人用的留着；接垫片
        root = (core / "src" / "lib.rs").read_text(encoding="utf-8")
        assert "mod orphan;" not in root
        assert "mod posix;" not in root
        assert "orphan::Orphan" not in root
        assert "pub use gone::G;" not in root
        assert "Gone doc" not in root
        assert "mod a;" in root
        assert "pub mod c;" in root
        assert "mod d;" in root
        assert "RootA" not in root
        assert "crate::d::D" not in root
        assert "demo_other::Other" not in root
        assert "crate::b::B as RootB" in root  # 保留文件写了 crate::RootB
        assert "#[cfg(test)]\nmod root_tests;" in root
        assert (core / "src" / "root_tests.rs").is_file()
        # 根上因裁剪而悬空的代码项：没人用它们定义的名字，删；保留文件还在用的留着，名字交给垫片
        assert "mod mentions" not in root  # 内联模块：路径指进已裁的 orphan
        assert "pub type Legacy" not in root  # 类型别名：用到只能靠垫片提供的名字
        assert "pub type Older" not in root  # 用到悬空项的名字的项跟着悬空
        assert "pub type KeptAlias = RootB;" in root
        assert "orphan" not in root  # 悬空项删了之后根上不再引用 orphan：只为它准备的垫片也撤
        assert (core / "src" / "shim" / "orphan.rs").exists() is False
        # 父文件只删被裁子模块声明
        parent = (core / "src" / "c.rs").read_text(encoding="utf-8")
        assert "pub mod k2;" in parent
        assert "pub mod k;\n" not in parent.split(vcs.WIRE_HEAD)[0]
        # c.rs 不是 mod.rs：子模块声明里的 #[path] 相对文件目录，所以不带 ../
        assert '#[path = "shim/c/k.rs"]\npub mod k;' in parent
        assert (core / "src" / "shim" / "c" / "k.rs").is_file()
        # 多级链：父文件只声明下一级、指向链文件；链文件逐级声明到占位（子声明带 #[path]：
        # `#[path]` 模块的子模块按声明文件所在目录解析，不按模块名目录）
        assert root.count("mod x;") == 1
        assert '#[path = "shim/x.rs"]\npub(crate) mod x;' in root
        assert (
            (core / "src" / "shim" / "x.rs")
            .read_text(encoding="utf-8")
            .endswith('\n\n#[path = "x/y.rs"]\npub mod y;\n')
        )
        assert (
            (core / "src" / "shim" / "x" / "y.rs")
            .read_text(encoding="utf-8")
            .endswith('\n\n#[path = "y/z.rs"]\npub mod z;\n')
        )
        assert (core / "src" / "shim" / "x" / "y" / "z.rs").is_file()
        assert (core / "src" / "b.rs").exists() is not cut_b
        assert (core / "src" / "shim" / "b.rs").exists() is cut_b
        assert (root.count('#[path = "shim/b.rs"]') == 1) is cut_b
        # 清单：没被用到的依赖、包元数据、源文件不在闭包里的目标删掉
        manifest = tomllib.loads((core / "Cargo.toml").read_text(encoding="utf-8"))
        assert set(manifest["dependencies"]) == {"serde", "demo-other", "gone"}
        assert set(manifest["target"]["cfg(unix)"]["dependencies"]) == {"demo-other"}
        assert "libc" not in json.dumps(manifest)
        assert "winapi-util" not in json.dumps(manifest)  # 带平台前缀的开发依赖表同样按引用裁
        assert set(manifest["dev-dependencies"]) == {"pretty_assertions"}  # 行内测试块用到的 dev 依赖留着
        assert "package" not in manifest.get("metadata", {})
        assert "bin" not in manifest
        assert "metadata" not in manifest["package"]
        # 工作区根：成员、工作区依赖、补丁只留用到的
        ws = tomllib.loads((out / "Cargo.toml").read_text(encoding="utf-8"))
        assert ws["workspace"]["members"] == ["core", "shim-crates/gone", "utils/other"]
        assert (out / "Cargo.lock").read_bytes() == (upstream / "Cargo.lock").read_bytes()
        assert ws["workspace"]["resolver"] == "3"
        assert set(ws["workspace"]["dependencies"]) == {"serde", "demo-other", "gone", "leftover"}
        # 被整个裁掉却仍被引用的 crate：不落副本，依赖改指垫片 crate，被引用的项给占位
        assert not (out / "gone").exists()
        assert ws["workspace"]["dependencies"]["gone"] == {"path": "shim-crates/gone"}
        stub = (out / "shim-crates" / "gone" / "src" / "lib.rs").read_text(encoding="utf-8")
        assert "pub struct G;" in stub
        assert "pub fn helper() {}" in stub
        assert "demo-core: G、helper" in stub
        assert counts["gone"] == 2
        # 子表写法的依赖（没写 workspace = true 也从工作区继承）留得住
        other_manifest = tomllib.loads((out / "utils" / "other" / "Cargo.toml").read_text(encoding="utf-8"))
        assert other_manifest["dependencies"] == {
            "serde": {"features": ["derive"]},
            "leftover": {"workspace": True},
        }
        assert set(ws["patch"]["crates-io"]) == {"tokio-tungstenite"}
        assert set(ws["patch"]) == {"crates-io"}  # 钉在别的 git 源 URL 上的补丁段整段删
        assert "metadata" not in ws["workspace"]
        assert ws["workspace"]["package"]["version"] == "0.1.0"
        # 登记与清单
        registry = tomllib.loads((out / "UPSTREAM.toml").read_text(encoding="utf-8"))
        assert (registry["rev"], registry["repo"], registry["fetched"]) == (
            "rev123",
            "https://example.invalid/codex",
            "2026-12-09",
        )
        core_files = {
            record["path"]: record
            for record in next(c for c in registry["crates"] if c["package"] == "demo-core")["files"]
        }
        assert core_files["src/a.rs"]["form"] == vcs.VERBATIM
        assert (
            core_files["src/a.rs"]["sha256"]
            == hashlib.sha256(
                b"use crate::b::B;\nuse crate::c::k::f;\nuse crate::d::D;\nuse crate::RootB;\nuse gone::G;\n"
                b"pub fn take(g: G) { gone::helper(); }\n"
            ).hexdigest()
        )
        assert core_files["src/a.rs"]["upstream"] == "core/src/a.rs"
        # 经 #[path] 挂进来的 crate 外文件：落在工作区根下对应位置，登记路径不带 ../
        assert (out / "ext" / "g" / "dep.rs").read_text(encoding="utf-8") == "pub struct Dep;\n"
        assert core_files["../ext/g/dep.rs"]["upstream"] == "ext/g/dep.rs"
        assert core_files["src/lib.rs"]["form"] == vcs.DERIVED
        assert core_files["src/c.rs"]["form"] == vcs.DERIVED
        assert core_files["src/lib.rs"]["sha256"] == hashlib.sha256((core / "src" / "lib.rs").read_bytes()).hexdigest()
        assert core_files["src/shim/c/k.rs"]["form"] == vcs.SHIM
        assert "upstream" not in core_files["src/shim/c/k.rs"]
        assert core_files["src/root_tests.rs"]["form"] == vcs.TEST
        assert core_files["Cargo.toml"]["form"] == vcs.DERIVED
        inventory = (out / "INVENTORY.md").read_text(encoding="utf-8")
        assert "`c::k`" in inventory
        assert "`dependencies.leftover`" in inventory
        assert "垫片 `c::k`（挂在 `c`）" in inventory
        assert "根上删掉的悬空代码项：`Legacy`、`Older`、`mentions`" in inventory
        assert "`shim-crates/gone`：demo-core 引 G、helper" in inventory
        assert counts["demo-other"] == 2

    def test_vendor_keeps_build_script_and_its_dependencies(self, tmp_path: Path) -> None:
        plan, upstream = make_plan(tmp_path, True)
        _write(upstream / "core" / "build.rs", "fn main() {}\n")
        manifest = (upstream / "core" / "Cargo.toml").read_text(encoding="utf-8")
        _write(upstream / "core" / "Cargo.toml", manifest + '[build-dependencies]\ncc = "1"\n')
        vcs.vendor(plan, upstream, tmp_path / "out", "rev", "r", "", set())
        out = tmp_path / "out" / "core"
        assert (out / "build.rs").read_text(encoding="utf-8") == "fn main() {}\n"
        assert set(tomllib.loads((out / "Cargo.toml").read_text(encoding="utf-8"))["build-dependencies"]) == {"cc"}

    def test_build_script_asset_lands_with_the_crate(self, tmp_path: Path) -> None:
        """构建脚本点名的同目录资产随 crate 落盘（MSVC 清单就是这种：只有构建脚本按字面量找它）。"""
        plan, upstream = make_plan(tmp_path, True)
        _write(upstream / "core" / "build.rs", 'const M: &str = "setup.manifest";\nfn main() {}\n')
        _write(upstream / "core" / "setup.manifest", "<assembly/>\n")
        vcs.vendor(plan, upstream, tmp_path / "out", "rev", "r", "", set())
        assert (tmp_path / "out" / "core" / "setup.manifest").read_text(encoding="utf-8") == "<assembly/>\n"
        # 同一资产若已被闭包当保留文件带进来，构建脚本这一路不重复登记
        data = json.loads(plan.read_text(encoding="utf-8"))
        data["crates"]["demo-core"]["kept_files"].append("setup.manifest")
        plan.write_text(json.dumps(data), encoding="utf-8")
        vcs.vendor(plan, upstream, tmp_path / "out2", "rev", "r", "", set())
        assert (tmp_path / "out2" / "core" / "setup.manifest").read_text(encoding="utf-8") == "<assembly/>\n"

    def test_dependency_on_a_crate_left_out_of_the_plan_is_an_error(self, tmp_path: Path) -> None:
        """清单里留着的依赖指向闭包外的 crate（既没落副本也没垫片）：指向不存在的目录，cargo 连清单都加载不了。"""
        plan, upstream = make_plan(tmp_path, True)
        _write(upstream / "helper" / "Cargo.toml", '[package]\nname = "helper"\nversion.workspace = true\n')
        _write(upstream / "helper" / "src" / "lib.rs", "pub fn h() {}\n")
        manifest = (upstream / "core" / "Cargo.toml").read_text(encoding="utf-8")
        _write(
            upstream / "core" / "Cargo.toml",
            manifest.replace(
                "pretty_assertions = { workspace = true }",
                'pretty_assertions = { workspace = true }\nhelper = { path = "../helper" }',
            ),
        )
        _write(upstream / "core" / "src" / "helper_tests.rs", "use helper::h;\nfn t() {\n    h();\n}\n")
        data = json.loads(plan.read_text(encoding="utf-8"))
        data["crates"]["demo-core"]["test_files"].append("src/helper_tests.rs")
        plan.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(vcs.VendorError, match="demo-core 的清单留着指向没搬运 crate 的依赖：helper"):
            vcs.vendor(plan, upstream, tmp_path / "out", "rev", "r", "", set())

    def test_bin_sections_are_judged_one_by_one(self) -> None:
        """同名多段的 [[bin]]：点名的那段留着，其余各删各的（删除表按段认，不按表头一刀切）。"""
        text = (
            '[[bin]]\nname = "kept"\npath = "a.rs"\n\n[[bin]]\nname = "gone"\npath = "b.rs"\n\n'
            '[[bin]]\nname = "later"\npath = "c.rs"\n\n[dependencies]\nanyhow = "1"\n'
        )
        drop = vcs.crate_manifest_plan(text, {"anyhow"}, set(), set(), ["kept"])
        assert drop == {"dependencies": set(), "bin@gone": {"name", "path"}, "bin@later": {"name", "path"}}
        out, dropped = vcs.drop_entries(text, drop)
        assert 'name = "kept"' in out
        assert "gone" not in out
        assert "later" not in out
        assert dropped == ["bin.name", "bin.path", "bin.name", "bin.path"]
        assert vcs.crate_manifest_plan(text, {"anyhow"}, set(), set()) == {
            "dependencies": set(),
            "bin@kept": {"name", "path"},
            "bin@gone": {"name", "path"},
            "bin@later": {"name", "path"},
        }

    def test_included_assets_land_verbatim_even_when_binary(self, tmp_path: Path) -> None:
        """闭包带进来的资产（include_dir! 整目录带的图片、清单）逐字落：二进制的不当文本解。"""
        plan, upstream = make_plan(tmp_path, True)
        logo = b"\x89PNG\r\n\x1a\n\xff\xfe\x00not-utf8"
        (upstream / "core" / "assets").mkdir(parents=True)
        (upstream / "core" / "assets" / "logo.png").write_bytes(logo)
        data = json.loads(plan.read_text(encoding="utf-8"))
        data["crates"]["demo-core"]["kept_files"].append("assets/logo.png")
        plan.write_text(json.dumps(data), encoding="utf-8")
        vcs.vendor(plan, upstream, tmp_path / "out", "rev", "r", "", set())
        assert (tmp_path / "out" / "core" / "assets" / "logo.png").read_bytes() == logo
        registry = tomllib.loads((tmp_path / "out" / "UPSTREAM.toml").read_text(encoding="utf-8"))
        record = next(
            record
            for crate in registry["crates"]
            if crate["package"] == "demo-core"
            for record in crate["files"]
            if record["path"] == "assets/logo.png"
        )
        assert record["sha256"] == hashlib.sha256(logo).hexdigest()

    def test_named_bin_target_stays_in_the_manifest(self, tmp_path: Path) -> None:
        """闭包点了名的 [[bin]]：清单条目留着，源文件照闭包逐字落；没点名的照删（既有行为），
        同一张清单里没带走的 [[bin]] 不牵连它。"""
        plan, upstream = make_plan(tmp_path, True)
        manifest = upstream / "core" / "Cargo.toml"
        _write(
            manifest,
            manifest.read_text(encoding="utf-8").replace(
                "[dependencies]", '[[bin]]\nname = "ghost"\npath = "src/ghost.rs"\n\n[dependencies]'
            ),
        )
        _write(upstream / "core" / "src" / "main.rs", "fn main() {}\n")
        data = json.loads(plan.read_text(encoding="utf-8"))
        data["crates"]["demo-core"]["bins"] = ["demo-cli"]
        data["crates"]["demo-core"]["kept_files"].append("src/main.rs")
        plan.write_text(json.dumps(data), encoding="utf-8")
        vcs.vendor(plan, upstream, tmp_path / "out", "rev", "r", "", set())
        manifest = tomllib.loads((tmp_path / "out" / "core" / "Cargo.toml").read_text(encoding="utf-8"))
        assert manifest["bin"] == [{"name": "demo-cli", "path": "src/main.rs"}]
        assert (tmp_path / "out" / "core" / "src" / "main.rs").is_file()

    def test_revendoring_leaves_shims_alone_and_removes_stale_files(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """垫片是适配层的地盘：落过就不再覆盖，不再引用也不删；上一轮登记的其余产物，这一轮不产出的删掉。"""
        plan, upstream = make_plan(tmp_path, True)
        out = tmp_path / "out"
        vcs.vendor(plan, upstream, out, "rev", "r", "", set())
        shim = out / "core" / "src" / "shim" / "b.rs"
        _write(shim, shim.read_text(encoding="utf-8") + "pub struct AdapterB;\n")
        stub = out / "shim-crates" / "gone" / "src" / "lib.rs"
        _write(stub, "pub struct G {\n    pub real: u8,\n}\n")
        plan, _upstream = make_plan(tmp_path, False)  # 这一轮不裁 b
        args = ["--plan", str(plan), "--out", str(out), "--rev", "rev", "--upstream", str(upstream)]
        assert vcs.main(args) == 0
        assert "不再被引用的垫片（留在原处，人工处置）: core/src/shim/b.rs" in capsys.readouterr().out
        assert (out / "core" / "src" / "b.rs").is_file()
        assert "pub struct AdapterB;" in shim.read_text(encoding="utf-8")
        plan, _upstream = make_plan(tmp_path, True)  # 再裁回去：上一轮的逐字件删掉
        assert vcs.vendor(plan, upstream, out, "rev", "r", "", set())[1] == []
        assert not (out / "core" / "src" / "b.rs").exists()
        assert "pub struct AdapterB;" in shim.read_text(encoding="utf-8")
        assert stub.read_text(encoding="utf-8") == "pub struct G {\n    pub real: u8,\n}\n"
        registry = tomllib.loads((out / "UPSTREAM.toml").read_text(encoding="utf-8"))
        core_files = {
            record["path"]: record
            for record in next(c for c in registry["crates"] if c["package"] == "demo-core")["files"]
        }
        assert core_files["src/shim/b.rs"]["sha256"] == hashlib.sha256(shim.read_bytes()).hexdigest()  # 登记现有内容
        plan, _upstream = make_plan(tmp_path, False)
        vcs.vendor(plan, upstream, out, "rev", "r", "", set())
        (out / "core" / "src" / "b.rs").unlink()  # 登记过但已经不在盘上的：跳过，不报错
        plan, _upstream = make_plan(tmp_path, True)
        assert len(vcs.vendor(plan, upstream, out, "rev", "r", "", set())[0]) == 3

    def test_vendor_rejects_upstream_mismatch(self, tmp_path: Path) -> None:
        plan, _upstream = make_plan(tmp_path, True)
        _write(tmp_path / "elsewhere" / "Cargo.toml", "[workspace]\nmembers = []\n")
        with pytest.raises(vcs.VendorError):
            vcs.vendor(plan, tmp_path / "elsewhere", tmp_path / "out", "rev", "r", "", set())

    def test_cli_reports_counts_and_errors(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        plan, upstream = make_plan(tmp_path, True)
        out = tmp_path / "out"
        args = ["--plan", str(plan), "--out", str(out), "--rev", "rev"]
        assert vcs.main([*args, "--upstream", str(upstream)]) == 0
        assert "落了 3 个 crate" in capsys.readouterr().out
        elsewhere = tmp_path / "elsewhere"
        _write(elsewhere / "Cargo.toml", "[workspace]\nmembers = []\n")
        assert vcs.main([*args, "--upstream", str(elsewhere)]) == 2
        assert "vendor_codex_stack:" in capsys.readouterr().err
