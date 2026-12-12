# @feature: FP-EXEC 命令执行面 | @ci: python-coverage
"""derive_exec_closure 回归：crate 内模块依赖闭包、在无关模块处截断、外部依赖裁剪。

防拟合口径：在合成的迷你 crate 上断行为——闭包随引用图变（子模块声明、use 分组、
super/self 路径、#[path]、平台条件模块），#[cfg(test)] 模块不进闭包，
截断处留下「谁引用了被裁模块」的边，没被入口触达的模块进裁掉清单。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))

import derive_exec_closure as dec  # noqa: E402


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def make_crate(root: Path) -> Path:
    """合成 crate：server 是入口，引到 local 与 remote；posix 是平台条件模块；tests 是测试模块。"""
    src = root / "crate" / "src"
    _write(
        root / "crate" / "Cargo.toml",
        '[package]\nname = "demo"\n\n[dependencies]\nanyhow = "1"\ncodex-foo = { path = "../foo" }\n'
        'tokio = "1"\nrenamed = { package = "under-bar", version = "1" }\n',
    )
    _write(root / "foo" / "Cargo.toml", '[package]\nname = "codex-foo"\n\n[lib]\nname = "foo_lib"\n')
    _write(src / "lib.rs", "pub mod server;\npub mod local;\nmod remote;\n#[cfg(unix)]\nmod posix;\nmod orphan;\n")
    _write(
        src / "server.rs",
        'pub mod transport;\n#[path = "server_extra.rs"]\nmod extra;\n'
        "use crate::local::thing::{Alpha, beta::{Gamma}};\n"
        'fn f() {\n    crate::remote::relay();\n    super::posix::go();\n    anyhow::bail!("x");\n}\n'
        "// 注释里的 crate::remote 不算数\n",
    )
    _write(src / "server" / "transport.rs", "use super::extra;\nuse foo_lib::bar;\n")
    _write(src / "server_extra.rs", "use renamed::thing;\n")
    _write(src / "local.rs", "mod inner;\nuse self::inner::X;\nuse crate::{server, remote};\n")
    _write(src / "local" / "inner.rs", "pub struct X;\n")
    _write(src / "remote.rs", "use crate::local;\nfn relay() {}\n")
    _write(src / "posix.rs", "use crate::local::thing;\nfn go() {}\n")
    _write(src / "orphan.rs", "fn never() {}\n")
    _write(src / "lib_tests.rs", "use crate::server;\n")
    return root / "crate"


@pytest.fixture
def crate(tmp_path: Path) -> Path:
    return make_crate(tmp_path)


def _run(crate: Path, roots: list[str], cuts: list[str] | None = None) -> dec.Closure:
    return dec.compute(crate, roots, cuts or [])


def _rel(files: list[str]) -> list[str]:
    return [Path(f).as_posix() for f in files]


class TestModuleDiscovery:
    def test_finds_declared_path_and_platform_modules_but_not_test_only(self, crate: Path):
        mods = dec.discover(crate)
        paths = {"::".join(m) for m in mods}
        assert {"server", "server::transport", "server::extra", "local", "local::inner", "remote", "posix"} <= paths
        assert dec.is_test_only(mods[()]) is False

    def test_path_attr_pointing_outside_the_crate_is_kept_as_relative_path(self, crate: Path):
        """#[path] 指到 crate 目录外（与别的 crate 共用源码）：位置用 ../ 相对路径表示。"""
        _write(crate.parent / "shared" / "helper.rs", "use crate::remote;\nfn h() {}\n")
        _write(crate / "src" / "server.rs", '#[path = "../../shared/helper.rs"]\nmod helper;\n')
        got = _run(crate, ["server"])
        assert got.kept_modules == ["local", "local::inner", "remote", "server", "server::helper"]
        assert "../shared/helper.rs" in got.kept_files

    def test_path_attr_resolves_relative_to_source_dir(self, crate: Path):
        mods = dec.discover(crate)
        assert mods[("server", "extra")].file == (crate / "src" / "server_extra.rs").resolve()

    def test_test_only_module_is_flagged_and_excluded_from_graph(self, crate: Path):
        lib = crate / "src" / "lib.rs"
        _write(lib, lib.read_text(encoding="utf-8") + '#[cfg(test)]\n#[path = "lib_tests.rs"]\nmod tests;\n')
        mods = dec.discover(crate)
        assert dec.is_test_only(mods[("tests",)]) is True
        assert ("tests",) not in dec.build_edges(mods)

    def test_multiline_test_attribute_is_recognized(self, crate: Path):
        lib = crate / "src" / "lib.rs"
        _write(
            lib,
            lib.read_text(encoding="utf-8")
            + '#[cfg(all(\n    test,\n    unix,\n))]\n#[path = "lib_tests.rs"]\nmod tests;\n',
        )
        assert dec.is_test_only(dec.discover(crate)[("tests",)]) is True

    def test_cfg_that_also_holds_without_test_does_not_make_a_module_test_only(self, crate: Path):
        """`#[cfg(any(windows, test))] mod policy;` 在 Windows 上是正式模块，不能当测试模块。"""
        lib = crate / "src" / "lib.rs"
        _write(lib, lib.read_text(encoding="utf-8") + "#[cfg(any(windows, test))]\nmod policy;\n")
        _write(crate / "src" / "policy.rs", "pub fn build() {}\n")
        assert dec.is_test_only(dec.discover(crate)[("policy",)]) is False

    @pytest.mark.parametrize(
        ("attr", "expected"),
        [
            ("#[cfg(test)]", True),
            ("#[cfg(all(test, unix))]", True),
            ('#[cfg(all(test, target_os = "linux"))]', True),
            ('#[cfg(all(test, not(target_os = "windows")))]', True),
            ("#[cfg(all(\n    test,\n    unix,\n))]", True),
            ("#[cfg(any(windows, test))]", False),
            ('#[cfg(any(target_os = "windows", test))]', False),
            ("#[cfg(not(test))]", False),
            ('#[cfg(not(any(target_os = "windows", test)))]', False),
            ("#[cfg(any(not(debug_assertions), test))]", False),
            ('#[cfg(all(not(target_os = "windows"), not(test)))]', False),
            ("#[cfg(all(not(test)))]", False),
            ('#[path = "lib_tests.rs"]', False),
        ],
    )
    def test_only_a_cfg_that_requires_test_means_test_only(self, attr: str, expected: bool):
        """上游实际出现过的写法：只有 test = false 时不可能成立的 cfg 才算测试专用。"""
        assert dec.implies_test(attr) is expected

    @pytest.mark.parametrize(
        "attr",
        [
            "#[cfg(test test)]",
            "#[cfg((test))]",
            "#[cfg(all test)]",
            "#[cfg(all(test unix))]",
            "#[cfg(not(test, unix))]",
            "#[cfg(test + unix)]",
        ],
    )
    def test_unparseable_cfg_is_an_error(self, attr: str):
        with pytest.raises(dec.ClosureError, match="认不出的 cfg 表达式"):
            dec.implies_test(attr)

    def test_inline_module_block_is_not_a_file_module(self, crate: Path):
        _write(crate / "src" / "local" / "inner.rs", "mod inline { pub fn q() {} }\n")
        assert "local::inner::inline" not in {"::".join(m) for m in dec.discover(crate)}

    def test_platform_variant_files_belong_to_one_module(self, crate: Path):
        _write(
            crate / "src" / "local" / "inner.rs",
            '#[cfg_attr(target_os = "linux", path = "inner_linux.rs")]\n'
            '#[cfg_attr(target_os = "windows", path = "inner_win.rs")]\nmod variant;\n',
        )
        _write(crate / "src" / "local" / "inner_linux.rs", "fn l() {}\n")
        _write(crate / "src" / "local" / "inner_win.rs", "use crate::remote;\nfn w() {}\n")
        got = _run(crate, ["local"])
        assert got.kept_modules == [
            "local",
            "local::inner",
            "local::inner::variant",
            "posix",
            "remote",
            "server",
            "server::extra",
            "server::transport",
        ]
        assert "src/local/inner_linux.rs" in _rel(got.kept_files)
        assert "src/local/inner_win.rs" in _rel(got.kept_files)

    def test_children_declared_inside_each_platform_file_are_collected(self, crate: Path):
        _write(
            crate / "src" / "local" / "inner.rs",
            '#[cfg_attr(target_os = "linux", path = "inner_linux.rs")]\n'
            '#[cfg_attr(target_os = "windows", path = "inner_win.rs")]\nmod variant;\n',
        )
        _write(crate / "src" / "local" / "inner_linux.rs", "mod leaf;\n")
        _write(crate / "src" / "local" / "inner_linux" / "leaf.rs", "use crate::remote;\n")
        _write(crate / "src" / "local" / "inner_win.rs", "mod leaf;\n")
        _write(crate / "src" / "local" / "inner_win" / "leaf.rs", "fn w() {}\n")
        leaf = dec.discover(crate)[("local", "inner", "variant", "leaf")]
        assert leaf.files == (
            (crate / "src" / "local" / "inner_linux" / "leaf.rs").resolve(),
            (crate / "src" / "local" / "inner_win" / "leaf.rs").resolve(),
        )
        got = _run(crate, ["local"])
        assert "local::inner::variant::leaf" in got.kept_modules
        assert {"src/local/inner_linux/leaf.rs", "src/local/inner_win/leaf.rs"} <= set(_rel(got.kept_files))

    def test_file_modules_declared_inside_inline_blocks_follow_rustc_dir_rules(self, crate: Path):
        """目录规则对齐 rustc 实测：块带 #[path] 时相对文件目录；不带时补文件名那一层再加块名。"""
        _write(
            crate / "src" / "server.rs",
            '#[cfg(test)]\n#[path = "server/tests"]\nmod tests {\n'
            '    #[path = "case_tests.rs"]\n    mod case;\n    mod plain;\n'
            "    mod inner {\n        mod deep;\n    }\n}\n"
            "#[cfg(test)]\nmod legacy {\n    mod helper;\n}\n",
        )
        for rel in ("case_tests.rs", "plain.rs", "inner/deep.rs"):
            _write(crate / "src" / "server" / "tests" / rel, "fn t() {}\n")
        _write(crate / "src" / "server" / "legacy" / "helper.rs", "fn t() {}\n")
        mods = dec.discover(crate)
        assert (
            mods[("server", "tests", "case")].file == (crate / "src" / "server" / "tests" / "case_tests.rs").resolve()
        )
        assert mods[("server", "tests", "plain")].file == (crate / "src" / "server" / "tests" / "plain.rs").resolve()
        assert (
            mods[("server", "tests", "inner", "deep")].file
            == (crate / "src" / "server" / "tests" / "inner" / "deep.rs").resolve()
        )
        assert (
            mods[("server", "legacy", "helper")].file == (crate / "src" / "server" / "legacy" / "helper.rs").resolve()
        )
        assert {m for m, mod in mods.items() if dec.is_test_only(mod)} == {
            ("server", "tests", "case"),
            ("server", "tests", "plain"),
            ("server", "tests", "inner", "deep"),
            ("server", "legacy", "helper"),
        }

    def test_unbalanced_brace_in_string_inside_test_block_does_not_leak_scope(self, crate: Path):
        _write(
            crate / "src" / "server.rs",
            '#[cfg(test)]\nmod tests {\n    const OPEN: &str = "{";\n    const RAW: &str = r#"}}"#;\n'
            "    const CH: char = '{';\n    const ESC: &str = \"\\u{1F600} }\";\n}\nmod after;\n",
        )
        _write(crate / "src" / "server" / "after.rs", "use crate::posix;\n")
        mods = dec.discover(crate)
        assert ("server", "after") in mods
        assert ("server", "tests", "after") not in mods
        assert dec.is_test_only(mods[("server", "after")]) is False

    def test_attribute_and_decl_on_one_line_and_pub_before_attribute(self, crate: Path):
        _write(
            crate / "src" / "server.rs",
            '#[cfg(test)] #[path = "one_line.rs"] mod one_line;\npub #[cfg(test)] mod two_line;\n',
        )
        _write(crate / "src" / "one_line.rs", "fn t() {}\n")  # #[path] 相对文件目录
        _write(crate / "src" / "server" / "two_line.rs", "fn t() {}\n")  # 不带 #[path] 补文件名那一层
        mods = dec.discover(crate)
        assert dec.is_test_only(mods[("server", "one_line")]) is True
        assert dec.is_test_only(mods[("server", "two_line")]) is True

    def test_string_literal_mentioning_crate_path_is_not_a_reference(self, crate: Path):
        _write(crate / "src" / "server.rs", 'const TIP: &str = "use crate::remote::relay instead";\nfn f() {}\n')
        assert _run(crate, ["server"]).pruned == ["local", "local::inner", "orphan", "posix", "remote"]


class TestLexing:
    """注释与字面量一次识别：字符串里的 // 不是注释，注释与字面量里的引号、花括号不算数。"""

    def test_url_in_string_is_not_a_comment_so_braces_stay_balanced(self, crate: Path):
        _write(
            crate / "src" / "server.rs",
            "#[cfg(test)]\nmod tests {\n"
            '    let url = format!("ws://{}:{}/exec", "a", 1);\n'
            '    let raw = r#"http://x/{ "#;\n'
            '    let crlf = b"a\\r\\nb";\n'
            "    /* outer { /* inner } */ still } */\n"
            "}\nmod after;\n",
        )
        _write(crate / "src" / "server" / "after.rs", "fn after() {}\n")
        mods = dec.discover(crate)
        assert ("server", "after") in mods
        assert ("server", "tests", "after") not in mods
        assert dec.is_test_only(mods[("server", "after")]) is False

    def test_raw_string_with_trailing_backslash_does_not_desync_later_literals(self, crate: Path):
        """裸字符串里的反斜杠不是转义：按普通字符串扫会把结束引号吃掉，后面的引号全部错位。"""
        rust = r'const DIR: &str = r"C:\";' + '\n#[cfg(test)]\n#[path = "helper_tests.rs"]\nmod helper;\n'
        _write(crate / "src" / "server.rs", rust)
        _write(crate / "src" / "helper_tests.rs", "fn h() {}\n")
        mods = dec.discover(crate)
        assert dec.is_test_only(mods[("server", "helper")]) is True

    def test_scan_view_keeps_length_and_blanks_literal_contents(self):
        raw = 'let s = "a{b"; // tail\nlet c = \'{\';\nlet lt: &\'a str = r#"x"#;\n'
        scan, source = dec.code_text(raw)
        assert len(source) == len(raw)
        assert len(scan) == len(raw)
        assert source.count("\n") == raw.count("\n")
        assert '"a{b"' in source  # 原文保留字面量（属性里的 #[path] 值取自这里）
        assert "tail" not in source
        assert "{" not in scan.split("\n")[0]  # 字面量里的花括号在扫描视图里抹掉
        assert "'a" in scan  # 生命周期不是字符字面量

    def test_missing_module_file_is_an_error(self, crate: Path):
        lib = crate / "src" / "lib.rs"
        _write(lib, lib.read_text(encoding="utf-8") + "mod ghost;\n")
        with pytest.raises(dec.ClosureError, match="ghost"):
            dec.discover(crate)


class TestClosure:
    def test_reachable_set_from_entry(self, crate: Path):
        got = _run(crate, ["server"])
        assert _rel(got.kept_files) == [
            "src/local.rs",
            "src/local/inner.rs",
            "src/posix.rs",
            "src/remote.rs",
            "src/server.rs",
            "src/server/transport.rs",
            "src/server_extra.rs",
        ]
        assert got.cut_edges == []

    def test_unreached_modules_are_pruned(self, crate: Path):
        assert _run(crate, ["server"]).pruned == ["orphan"]

    def test_root_entry_follows_bare_paths_to_declared_children(self, tmp_path: Path):
        """根文件里不带 crate:: 前缀、直接指名子模块的引用要成边：use 进来的与裸调用都算。"""
        _write(tmp_path / "Cargo.toml", '[package]\nname = "bare"\n')
        _write(
            tmp_path / "src" / "lib.rs",
            "mod used;\nmod unused;\nmod aliased;\nuse aliased::one as first;\npub fn f() -> u8 {\n    used::helper() + first()\n}\n",
        )
        _write(tmp_path / "src" / "used.rs", "pub fn helper() -> u8 {\n    1\n}\n")
        _write(tmp_path / "src" / "aliased.rs", "pub fn one() -> u8 {\n    1\n}\n")
        _write(tmp_path / "src" / "unused.rs", "")
        got = dec.compute(tmp_path, [dec.ROOT_PSEUDO])
        assert got.kept_modules == ["$root", "aliased", "used"]
        assert got.pruned == ["unused"]
        assert got.reasons["used"] == "$root ← used::helper"

    def test_root_names_that_are_not_declared_modules_pull_nothing(self, tmp_path: Path):
        """同名但不是根上声明的模块的东西（外部 crate、类型）不算边；impl 块里的裸路径照样算。"""
        _write(tmp_path / "Cargo.toml", '[package]\nname = "bare"\n\n[dependencies]\nanyhow = "1"\n')
        _write(
            tmp_path / "src" / "lib.rs",
            "mod kid;\npub struct Wrapper;\nimpl Wrapper {\n    fn go() -> u8 {\n        kid::v()\n    }\n}\n"
            "fn h() -> anyhow::Result<()> {\n    Ok(())\n}\n",
        )
        _write(tmp_path / "src" / "kid.rs", "pub fn v() -> u8 {\n    1\n}\n")
        got = dec.compute(tmp_path, [dec.ROOT_PSEUDO])
        assert got.kept_modules == ["$root", "kid"]
        assert got.externs_used == ["anyhow"]

    def test_reference_inside_inline_test_block_does_not_pull_module(self, crate: Path):
        server = crate / "src" / "server.rs"
        _write(
            server, server.read_text(encoding="utf-8") + "#[cfg(test)]\nmod tests {\n    use crate::orphan::never;\n}\n"
        )
        assert _run(crate, ["server"]).pruned == ["orphan"]

    def test_each_kept_module_records_what_pulled_it_in(self, crate: Path):
        reasons = _run(crate, ["server"]).reasons
        assert reasons["server"] == "入口"
        assert reasons["remote"] == "server ← crate::remote::relay"
        assert reasons["posix"] == "server ← super::posix::go"
        assert reasons["local::inner"] == "local ← mod inner;"
        assert reasons["server::extra"] == "server ← mod extra;"
        assert set(reasons) == {
            "server",
            "server::extra",
            "server::transport",
            "local",
            "local::inner",
            "remote",
            "posix",
        }

    def test_cut_stops_traversal_and_records_the_edge(self, crate: Path):
        got = _run(crate, ["server"], ["remote"])
        files = _rel(got.kept_files)
        assert "src/remote.rs" not in files
        assert "src/posix.rs" in files
        assert got.pruned == ["orphan", "remote"]
        assert [(e["from"], e["to"]) for e in got.cut_edges] == [("local", "remote"), ("server", "remote")]

    def test_cut_applies_to_submodules(self, crate: Path):
        got = _run(crate, ["local", "server"], ["local::inner"])
        assert "src/local/inner.rs" not in _rel(got.kept_files)
        assert [(e["from"], e["to"]) for e in got.cut_edges] == [("local", "local::inner")]

    def test_multiple_roots_union(self, crate: Path):
        _write(crate / "src" / "posix.rs", "fn go() {}\n")
        got = _run(crate, ["orphan", "posix"])
        assert got.kept_modules == ["orphan", "posix"]
        assert _rel(got.kept_files) == ["src/orphan.rs", "src/posix.rs"]
        assert got.reasons == {"orphan": "入口", "posix": "入口"}

    def test_reaching_a_deep_module_keeps_its_parent_files(self, crate: Path):
        _write(crate / "src" / "server.rs", "use crate::local::inner::X;\n")
        _write(crate / "src" / "local.rs", "mod inner;\nuse crate::remote;\n")
        got = _run(crate, ["server"])
        assert got.kept_modules == ["local", "local::inner", "remote", "server"]
        assert got.reasons["local"] == "local::inner 的父模块"
        assert {"src/local.rs", "src/local/inner.rs"} <= set(_rel(got.kept_files))
        assert "src/lib.rs" not in _rel(got.kept_files)  # crate 根另行派生

    def test_module_under_test_only_parent_is_test_only(self, crate: Path):
        _write(crate / "src" / "server.rs", "#[cfg(test)]\nmod tests;\nuse crate::posix;\n")
        _write(crate / "src" / "server" / "tests.rs", "mod helper;\n")
        _write(crate / "src" / "server" / "tests" / "helper.rs", "fn h() {}\n")
        mods = dec.discover(crate)
        assert dec.is_test_only(mods[("server", "tests", "helper")]) is True
        assert _run(crate, ["server"]).test_files == ["src/server/tests.rs", "src/server/tests/helper.rs"]

    def test_only_tests_that_stay_within_the_kept_modules_travel(self, crate: Path):
        """带走的上游测试：声明在保留模块里（或根上）、引用面不超出保留集；其余带过来也编不了。"""
        lib = crate / "src" / "lib.rs"
        _write(lib, lib.read_text(encoding="utf-8") + '#[cfg(test)]\n#[path = "lib_tests.rs"]\nmod tests;\n')
        server = crate / "src" / "server.rs"
        _write(server, server.read_text(encoding="utf-8") + '#[cfg(test)]\n#[path = "server_tests.rs"]\nmod tests;\n')
        _write(crate / "src" / "server_tests.rs", "use super::transport;\nuse crate::local::thing::Alpha;\nfn t() {}\n")
        assert _run(crate, ["orphan"]).test_files == []  # server 没保留，它的测试与引用它的根上测试都不带
        assert _run(crate, ["server"]).test_files == ["src/lib_tests.rs", "src/server_tests.rs"]
        _write(crate / "src" / "server_tests.rs", "use crate::orphan::never;\nfn t() {}\n")  # 引用面出了保留集
        assert _run(crate, ["server"]).test_files == ["src/lib_tests.rs"]

    def test_test_host_survives_when_only_a_sibling_test_is_dropped(self, crate: Path):
        """根上的测试模块是宿主：它声明的一个子测试引用面出了界被去掉，宿主与别的子测试照带
        （没带走的子模块，声明落副本时删）。"""
        lib = crate / "src" / "lib.rs"
        _write(lib, lib.read_text(encoding="utf-8") + "#[cfg(test)]\nmod tests;\n")
        _write(crate / "src" / "tests" / "mod.rs", '#[path = "wide_tests.rs"]\nmod wide;\nmod narrow;\n')
        _write(crate / "src" / "tests" / "wide_tests.rs", "use crate::orphan::never;\n")
        _write(crate / "src" / "tests" / "narrow.rs", "use crate::server;\n")
        assert _run(crate, ["server"]).test_files == ["src/tests/mod.rs", "src/tests/narrow.rs"]

    def test_module_gated_by_a_cfg_that_includes_test_stays_in_the_closure(self, crate: Path):
        """`#[cfg(any(windows, test))] mod policy;` 被正式代码引用就进闭包，不进测试文件清单。"""
        _write(crate / "src" / "lib.rs", "mod server;\n#[cfg(any(windows, test))]\nmod policy;\n")
        _write(crate / "src" / "policy.rs", "pub fn build() {}\n")
        _write(crate / "src" / "server.rs", "fn f() {\n    crate::policy::build();\n}\n")
        got = _run(crate, ["server"])
        assert got.kept_modules == ["policy", "server"]
        assert got.test_files == []

    def test_beyond_predicate_drops_tests_whatever_they_reference(self, crate: Path):
        lib = crate / "src" / "lib.rs"
        _write(lib, lib.read_text(encoding="utf-8") + "#[cfg(test)]\nmod tests;\n")
        _write(crate / "src" / "tests.rs", "fn t() {}\n")
        mods = dec.discover(crate)
        assert dec.carried_tests(mods, set()) == {("tests",)}
        assert dec.carried_tests(mods, set(), lambda path: path == ("tests",)) == set()

    def test_include_dir_embeds_the_whole_directory(self, crate: Path):
        """include_dir! 嵌的是整个目录：目录下的文件（不限 .rs）跟着保留文件带进来；
        $CARGO_MANIFEST_DIR 开头的路径相对 crate 根。"""
        _write(crate / "src" / "samples" / "a" / "SKILL.md", "# a\n")
        _write(crate / "src" / "samples" / "b.txt", "b\n")
        server = crate / "src" / "server.rs"
        _write(
            server,
            server.read_text(encoding="utf-8")
            + 'static ASSETS: include_dir::Dir = include_dir::include_dir!("$CARGO_MANIFEST_DIR/src/samples");\n',
        )
        got = _run(crate, ["server"])
        assert "src/samples/a/SKILL.md" in got.kept_files
        assert "src/samples/b.txt" in got.kept_files
        assert "src/lib_tests.rs" not in got.kept_files  # 嵌目录不等于嵌 src 下别的文件

    def test_tests_bring_their_fixture_files(self, crate: Path):
        """随测试带走的测试文件 include 的夹具资产也带，记在测试文件清单里。"""
        _write(crate / "tests" / "fixtures" / "ca.pem", "PEM\n")
        lib = crate / "src" / "lib.rs"
        _write(lib, lib.read_text(encoding="utf-8") + "#[cfg(test)]\nmod server_tests;\n")
        _write(
            crate / "src" / "server_tests.rs",
            'const CA: &[u8] = include_bytes!("../tests/fixtures/ca.pem");\nfn t() {}\n',
        )
        assert "tests/fixtures/ca.pem" in _run(crate, ["server"]).test_files

    def test_unknown_root_or_cut_is_an_error(self, crate: Path):
        with pytest.raises(dec.ClosureError, match="入口模块不存在: nope"):
            _run(crate, ["nope"])
        with pytest.raises(dec.ClosureError, match="截断模块不存在: nope"):
            _run(crate, ["server"], ["nope"])

    def test_bin_target_is_carried_only_when_named(self, crate: Path):
        """[[bin]] 是独立目标：不点名不搬；点名（`$bin:名字`）后它的根文件与它声明的子模块进闭包，
        子模块相对目标根文件自己的目录解析。"""
        manifest = (crate / "Cargo.toml").read_text(encoding="utf-8")
        _write(
            crate / "Cargo.toml",
            manifest + '\n[[bin]]\nname = "tool"\npath = "src/bin/tool/main.rs"\n\n[[bin]]\nname = "ghost"\n',
        )
        _write(crate / "src" / "bin" / "tool" / "main.rs", "mod helper;\nfn main() {\n    helper::go();\n}\n")
        _write(crate / "src" / "bin" / "tool" / "helper.rs", "pub fn go() {}\n")
        assert dec.bin_roots(crate) == {
            "tool": (crate / "src" / "bin" / "tool" / "main.rs").resolve()
        }  # ghost 没有源文件
        got = _run(crate, ["server"])
        assert "src/bin/tool/main.rs" not in got.kept_files
        assert got.bins == []
        got = dec.compute(crate, ["$bin:tool"], [])
        assert got.bins == ["tool"]
        assert got.kept_files == ["src/bin/tool/helper.rs", "src/bin/tool/main.rs"]
        assert got.kept_modules == ["$bin::tool", "$bin::tool::helper"]

    def test_bin_targets_without_manifest_sections_follow_cargo_autodiscovery(self, crate: Path):
        _write(crate / "src" / "bin" / "auto.rs", "fn main() {}\n")
        _write(crate / "src" / "bin" / "nested" / "main.rs", "fn main() {}\n")
        _write(crate / "src" / "main.rs", "fn main() {}\n")  # 与 lib 并存：自动成为一个 bin，名字是包名
        assert set(dec.bin_roots(crate)) == {"auto", "nested", "demo"}

    def test_a_named_bin_resolves_its_own_lib_by_crate_name(self, tmp_path: Path):
        """独立二进制目标引用自己包的 lib：crate 标识名当 lib 根解析，根上 re-export 的名字顺 use 链
        找到定义它的模块（含先 use 进根、再 `pub use 名字::…` 的两跳形态），模块跟着进闭包；
        根上直接定义的条目不需要为此拉模块。"""
        _write(tmp_path / "Cargo.toml", '[package]\nname = "win-sbx"\n')
        _write(
            tmp_path / "src" / "lib.rs",
            "mod elevated;\npub(crate) use elevated::ipc;\npub use ipc::Payload;\n"
            "pub use serde::Deserialize;\npub fn helper() {}\n",
        )
        _write(tmp_path / "src" / "elevated" / "mod.rs", "pub mod ipc;\n")
        _write(tmp_path / "src" / "elevated" / "ipc.rs", "pub struct Payload;\n")
        _write(
            tmp_path / "src" / "bin" / "setup" / "main.rs",
            "use win_sbx::{Payload, helper};\nuse win_sbx::Deserialize;\nfn main() { helper(); }\n",
        )
        got = dec.compute(tmp_path, ["$bin:setup"], [])
        assert got.kept_modules == ["$bin::setup", "elevated", "elevated::ipc"]
        assert got.kept_files == [
            "src/bin/setup/main.rs",
            "src/elevated/ipc.rs",
            "src/elevated/mod.rs",
        ]
        assert got.extern_names == ["Deserialize", "Payload", "helper"]

    def test_a_bin_import_of_another_crate_is_not_the_lib(self, tmp_path: Path):
        """只有本包的 lib 标识名按 lib 根解析；别的 crate 的名字照旧当外部引用，不拉模块。"""
        _write(tmp_path / "Cargo.toml", '[package]\nname = "win-sbx"\n')
        _write(tmp_path / "src" / "lib.rs", "mod ipc;\npub use ipc::Payload;\n")
        _write(tmp_path / "src" / "ipc.rs", "pub struct Payload;\n")
        _write(tmp_path / "src" / "bin" / "setup" / "main.rs", "use other_sbx::Payload;\nfn main() {}\n")
        got = dec.compute(tmp_path, ["$bin:setup"], [])
        assert got.kept_modules == ["$bin::setup"]
        assert "ipc" in got.pruned


@pytest.fixture
def hosts(tmp_path: Path) -> Path:
    """impl 面的合成 crate：根上定义 Thing 与 trait Shape；各模块给它们写 impl，或只给自己模块的类型写。"""
    _write(tmp_path / "Cargo.toml", '[package]\nname = "hosts"\n')
    _write(
        tmp_path / "src" / "lib.rs",
        "pub struct Thing {\n    pub size: u32,\n}\npub trait Shape {\n    fn area(&self) -> u32;\n}\n"
        "mod inherent;\nmod foreign;\nmod tricky;\nmod inline;\nmod sync;\n#[cfg(test)]\nmod helpers;\n"
        "mod shaped;\nmod bounded;\nmod lone;\nmod local_only;\n",
    )
    # 固有方法写在别的模块里：没有任何路径引用到这个文件
    _write(
        tmp_path / "src" / "inherent.rs",
        "impl Thing {\n    pub fn double(&self) -> u32 {\n        self.size * 2\n    }\n}\n",
    )
    _write(tmp_path / "src" / "sync.rs", "unsafe impl Send for Thing {}\n")
    # 外部 trait 的 impl；另一个的 trait 泛型参数里点名了 Thing
    _write(
        tmp_path / "src" / "foreign.rs",
        "pub struct Wrap(String);\n"
        "impl std::fmt::Display for Thing {\n"
        "    fn fmt(&self, _formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {\n"
        "        Ok(())\n    }\n}\n"
        "impl From<Thing> for Wrap {\n"
        "    fn from(_value: Thing) -> Self {\n        Wrap(String::new())\n    }\n}\n",
    )
    # 头里有 -> 与 where
    _write(
        tmp_path / "src" / "tricky.rs",
        "pub struct Wrapper<T>(T);\n"
        "impl<T: Fn() -> u8> From<Thing> for Wrapper<T>\nwhere\n    T: Copy,\n{\n"
        "    fn from(_value: Thing) -> Self {\n        unimplemented!()\n    }\n}\n",
    )
    # 行内 mod 块里的 impl 同样算这个文件的
    _write(
        tmp_path / "src" / "inline.rs",
        "mod inner {\n    impl Thing {\n        pub fn triple(&self) -> u32 {\n            self.size * 3\n        }\n    }\n}\n",
    )
    _write(tmp_path / "src" / "helpers.rs", "impl Thing {\n    fn helper(&self) {}\n}\n")
    # 实现根上定义的 trait、自类型是本模块的：不算
    _write(
        tmp_path / "src" / "shaped.rs",
        "pub struct Square;\nimpl Shape for Square {\n    fn area(&self) -> u32 {\n        1\n    }\n}\n",
    )
    # 泛型声明的约束里点名根上的 trait、自类型是本模块的：不算
    _write(
        tmp_path / "src" / "bounded.rs",
        "pub struct Boxed<T>(T);\nimpl<T: Shape> Boxed<T> {\n    pub fn total(&self) -> u32 {\n        0\n    }\n}\n",
    )
    _write(tmp_path / "src" / "lone.rs", "pub struct Lone;\nimpl Lone {\n    pub fn go() {}\n}\n")
    # 函数体里的 impl、参数与返回位置上的 impl Trait：都不是 impl 块
    _write(
        tmp_path / "src" / "local_only.rs",
        "pub fn make() {\n    struct Hidden;\n    impl Hidden {}\n}\n"
        "pub fn draw(_shape: impl Shape) {}\npub fn parse() -> impl Shape {\n    unimplemented!()\n}\n"
        "pub fn boxed() -> Box<dyn Shape> {\n    unimplemented!()\n}\n",
    )
    return tmp_path


class TestImplAttachment:
    """impl 块跟着类型走、不经路径引用——按路径算的闭包看不见它（上游协议 crate 的
    `impl Serialize for CodexErrorInfo` 就住在没有任何路径引用的文件里）。给保留模块里定义的类型写 impl
    的模块随类型一起保留；只给自己模块的类型写的、函数体里的，不带。"""

    def test_impls_written_elsewhere_travel_with_their_type(self, hosts: Path):
        got = dec.compute(hosts, [dec.ROOT_PSEUDO], [])
        assert got.kept_modules == ["$root", "foreign", "inherent", "inline", "sync", "tricky"]
        assert got.pruned == ["bounded", "local_only", "lone", "shaped"]
        assert got.reasons["inherent"] == "$root 里定义的 Thing 的 impl"
        assert "src/helpers.rs" in got.test_files  # 测试模块照测试的规矩带，不算正式代码

    def test_the_type_may_live_in_any_kept_module(self, hosts: Path):
        lib = hosts / "src" / "lib.rs"
        _write(lib, lib.read_text(encoding="utf-8").replace("mod inherent;", "mod base;\nmod inherent;"))
        _write(hosts / "src" / "base.rs", "pub struct Base;\n")
        _write(hosts / "src" / "inherent.rs", "impl Base {\n    pub fn nothing() {}\n}\n")
        got = dec.compute(hosts, ["base"], [])
        assert got.kept_modules == ["base", "inherent"]
        assert got.reasons["inherent"] == "base 里定义的 Base 的 impl"
        assert dec.compute(hosts, ["lone"], []).kept_modules == ["lone"]  # 类型所在的模块没保留，impl 也不跟

    def test_an_explicit_cut_beats_the_attachment(self, hosts: Path):
        got = dec.compute(hosts, [dec.ROOT_PSEUDO], ["inherent"])
        assert "inherent" in got.pruned
        assert got.cut_edges == []  # 不是路径引用，没有边可记

    @pytest.mark.parametrize(
        ("header", "names"),
        [
            ("impl crate::deep::Thing", {"Thing"}),
            ("impl std::fmt::Display for Thing", {"Thing"}),  # 被实现的 trait 自己不算
            ("impl<'de> serde::Deserialize<'de> for Thing", {"Thing"}),
            ("impl<T: Shape> Wrapper<T> where T: Copy", {"Wrapper", "T", "Copy"}),  # 泛型声明里的约束不算
            ("impl<T: Fn() -> u8> From<Thing> for Wrapper<T> where T: Copy", {"Thing", "Wrapper", "T", "Copy"}),
            ("impl Thing where T: for<'a> Fn(&'a str)", {"Thing", "T", "Fn", "str"}),  # for<'a> 不是 trait 分隔
            ("impl<const N: usize", set()),  # 头在泛型里被截断：认不出就不点名
        ],
    )
    def test_which_names_an_impl_header_counts(self, header: str, names: set[str]):
        assert dec.impl_names(header) == names

    def test_impl_views_are_cached_per_file_content(self, hosts: Path, monkeypatch: pytest.MonkeyPatch):
        """工作区模式对同一个 crate 反复算闭包：同一份文件的 impl 视图不重扫，内容变了才重扫。"""
        scans: list[str] = []
        original = dec._impl_view
        monkeypatch.setattr(dec, "_impl_view", lambda scan: (scans.append(scan), original(scan))[1])
        file = (hosts / "src" / "inherent.rs").resolve()
        first = dec._impl_view_of(file)
        assert first == (set(), {"Thing"})
        assert dec._impl_view_of(file) is first
        assert len(scans) == 1
        _write(file, file.read_text(encoding="utf-8").replace("double", "triple"))  # 长度没变，内容变了
        assert dec._impl_view_of(file) is not first
        assert len(scans) == 2
        assert dec._impl_view_of(file) == (set(), {"Thing"})

    def test_a_bin_target_is_another_crate_so_its_impls_do_not_attach(self, tmp_path: Path):
        """独立二进制目标是另一个 crate：它的文件里给同名类型写的 impl，不跟库里的那个类型走；
        库这个 crate 里的类型，bin 的文件也无从给它写 impl。"""
        _write(
            tmp_path / "Cargo.toml",
            '[package]\nname = "twin"\n\n[[bin]]\nname = "tool"\npath = "src/bin/tool/main.rs"\n',
        )
        _write(tmp_path / "src" / "lib.rs", "pub struct Args;\n")
        _write(
            tmp_path / "src" / "bin" / "tool" / "main.rs",
            "struct Args;\nimpl Args {\n    fn go() {}\n}\nfn main() {}\n",
        )
        got = dec.compute(tmp_path, [dec.ROOT_PSEUDO], [])
        assert got.kept_modules == ["$root"]
        assert got.bins == []
        _write(
            tmp_path / "src" / "bin" / "tool" / "main.rs",
            "use twin::Args;\nimpl Args {\n    fn go() {}\n}\nfn main() {}\n",
        )
        assert dec.compute(tmp_path, [dec.ROOT_PSEUDO], []).kept_modules == [
            "$root"
        ]  # 另一个 crate 写不了它的固有 impl
        got = dec.compute(tmp_path, ["$bin:tool"], [])  # bin 自己这棵树里，impl 照样跟着类型走
        assert got.kept_modules == ["$bin::tool"]
        assert got.bins == ["tool"]


class TestExterns:
    def test_used_and_unused_dependency_names(self, crate: Path):
        got = _run(crate, ["server"], ["remote"])
        assert got.externs_used == ["anyhow", "codex-foo", "renamed"]
        assert got.externs_unused == ["tokio"]

    def test_string_dependency_entry_is_supported(self, crate: Path):
        _write(crate / "src" / "orphan.rs", "fn never() { tokio::spawn(async {}); }\n")
        got = _run(crate, ["orphan"])
        assert got.externs_used == ["tokio"]

    def test_reference_inside_test_block_does_not_count_as_used_dependency(self, crate: Path):
        server = crate / "src" / "server.rs"
        _write(server, server.read_text(encoding="utf-8") + "#[cfg(test)]\nmod tests {\n    use tokio::spawn;\n}\n")
        got = _run(crate, ["server"])
        assert got.externs_used == ["anyhow", "codex-foo", "renamed"]
        assert got.externs_unused == ["tokio"]

    def test_target_specific_dependency_tables_are_recognized(self, crate: Path):
        """平台子表里的依赖（[target.'cfg(windows)'.dependencies]）同样认：Windows 专属代码用到了就得进清单。"""
        manifest = (crate / "Cargo.toml").read_text(encoding="utf-8")
        _write(crate / "Cargo.toml", manifest + "\n[target.'cfg(windows)'.dependencies]\nwinapi-util = \"0.1\"\n")
        _write(crate / "src" / "server.rs", "pub mod transport;\nfn f() {\n    winapi_util::tick();\n}\n")
        got = _run(crate, ["server"])
        assert got.externs_used == ["codex-foo", "winapi-util"]  # transport 还引着 codex-foo
        assert got.externs_unused == ["anyhow", "renamed", "tokio"]

    def test_paths_written_in_string_literals_are_references(self, crate: Path):
        """`#[serde(with = "crate::x::y")]`、`#[serde(with = "serde_with::…")]`：写在字符串里的路径同样算引用。"""
        lib = crate / "src" / "lib.rs"
        _write(lib, lib.read_text(encoding="utf-8") + "mod quoted;\npub use posix::Marker;\n")
        _write(
            crate / "src" / "quoted.rs",
            '#[serde(with = "crate::local::thing::Alpha")]\nstruct S;\n'
            'const VIA_ROOT: &str = "crate::Marker";\n'
            'const OTHER: &str = "renamed::thing::x";\n'
            '// 注释里的 "tokio::spawn" 不算\n',
        )
        got = _run(crate, ["quoted"])
        assert {"local", "posix"} <= set(
            got.kept_modules
        )  # 字符串里的 crate 内路径：直接指名模块的，与经根上 re-export 的
        assert got.reasons["posix"] == 'quoted ← "crate::Marker"'
        assert "renamed" in got.externs_used  # 字符串里的依赖路径；注释里的不算
        assert "tokio" not in got.externs_used

    def test_bare_paths_in_path_valued_attribute_arguments_are_references(self, tmp_path: Path):
        """`#[serde(with = "模块")]` 这类取路径的属性参数，值是不经 use 的裸路径：指名的模块也是引用。
        裸路径相对当前模块解析（根上的相对根）；`rename = "…"` 这类不是路径的参数不算。"""
        _write(tmp_path / "Cargo.toml", '[package]\nname = "attrs"\n')
        _write(
            tmp_path / "src" / "lib.rs",
            'mod records;\nmod root_ser;\nmod orphan;\n#[serde(with = "root_ser")]\nstruct Root;\n',
        )
        _write(
            tmp_path / "src" / "records.rs",
            'mod inner_ser;\n#[serde(with = "inner_ser")]\nstruct A;\n#[serde(rename = "orphan")]\nstruct C;\n',
        )
        _write(tmp_path / "src" / "root_ser.rs", "pub fn ser() {}\n")
        _write(tmp_path / "src" / "records" / "inner_ser.rs", "pub fn ser() {}\n")
        _write(tmp_path / "src" / "orphan.rs", "pub fn decoy() {}\n")
        got = dec.compute(tmp_path, [dec.ROOT_PSEUDO, "records"], [])
        assert got.kept_modules == ["$root", "records", "records::inner_ser", "root_ser"]
        assert got.pruned == ["orphan"]
        assert got.reasons["root_ser"] == '$root ← "root_ser"'
        assert got.reasons["records::inner_ser"] == 'records ← "inner_ser"'

    def test_dependencies_marked_used_without_a_literal_reference_stay(self, crate: Path):
        """上游清单自注的 cargo-shear ignored（派生宏生成的代码会引用、只为特性统一而声明）：没有字面引用也算用到。"""
        manifest = (crate / "Cargo.toml").read_text(encoding="utf-8")
        _write(
            crate / "Cargo.toml", manifest + '\n[package.metadata.cargo-shear]\nignored = ["tokio", "never-declared"]\n'
        )
        got = _run(crate, ["server"])
        assert "tokio" in got.externs_used
        assert got.externs_unused == []  # never-declared 不是依赖，不进「没用到」清单

    def test_dev_dependency_idents_are_recognized_separately(self, crate: Path):
        """测试专用的 dev 依赖（含平台子表里的）有自己的标识名表：算测试代码要的依赖时用。"""
        manifest = (crate / "Cargo.toml").read_text(encoding="utf-8")
        _write(
            crate / "Cargo.toml",
            manifest
            + '\n[dev-dependencies]\npretty_assertions = "1"\n\n[target.\'cfg(windows)\'.dev-dependencies]\nwinapi-util = "0.1"\n',
        )
        idents = dec.dependency_idents(crate, "dev-dependencies")
        assert idents == {"pretty_assertions": "pretty_assertions", "winapi_util": "winapi-util"}
        assert "pretty_assertions" not in dec.dependency_idents(crate)

    def test_unused_root_reexport_of_an_external_crate_is_not_a_dependency(self, crate: Path):
        """根上没人用的 `pub use tokio::X;` 不算依赖（use 行落副本时会删）；根代码用到了才算。"""
        lib = crate / "src" / "lib.rs"
        _write(lib, lib.read_text(encoding="utf-8") + "pub use tokio::sync::Mutex;\n")
        assert "tokio" not in _run(crate, [dec.ROOT_PSEUDO]).externs_used
        _write(lib, lib.read_text(encoding="utf-8") + "pub fn m() -> Mutex {\n    unimplemented!()\n}\n")
        assert "tokio" in _run(crate, [dec.ROOT_PSEUDO]).externs_used

    def test_dependency_reached_through_a_root_reexport_counts(self, crate: Path):
        """保留文件写 `crate::名字`，名字是根上从依赖 re-export 出来的：顺过去，这个依赖算用到了。"""
        _write(
            crate / "src" / "lib.rs",
            "pub mod server;\npub mod local;\nmod remote;\nmod orphan;\npub use anyhow::Error as AnyError;\n",
        )
        _write(
            crate / "src" / "server.rs", "pub mod transport;\nfn f() -> crate::AnyError {\n    unimplemented!()\n}\n"
        )
        got = _run(crate, ["server"])
        assert got.externs_used == ["anyhow", "codex-foo"]  # codex-foo 是 transport 引的

    def test_included_files_follow_the_including_file(self, crate: Path):
        _write(crate / "rules" / "default.rules", "allow\n")
        _write(crate / "rules" / "fixture.json", "{}\n")
        _write(
            crate / "src" / "server.rs",
            'const RULES: &str = include_str!("../rules/default.rules");\n'
            '#[cfg(test)]\nmod tests {\n    const FIX: &str = include_str!("../rules/fixture.json");\n}\n',
        )
        assert _run(crate, ["server"]).kept_files == ["rules/default.rules", "src/server.rs"]

    def test_root_entry_follows_references_but_not_declared_children(self, crate: Path):
        _write(
            crate / "src" / "lib.rs",
            "mod server;\nmod posix;\npub const LIMIT: usize = 8;\nuse crate::posix::Marker;\npub fn m() -> Marker {\n    Marker\n}\n",
        )
        got = _run(crate, [dec.ROOT_PSEUDO])
        assert got.kept_modules == [dec.ROOT_PSEUDO, "posix"]
        assert got.kept_files == ["src/lib.rs", "src/posix.rs"]
        assert got.pruned == ["server", "server::extra", "server::transport"]  # 声明了但根文件没引用的子模块不拉入

    def test_root_reexport_is_followed_to_the_defining_module(self, crate: Path):
        """保留文件写 `crate::名字`，名字是根上 re-export 出来的：顺过去把定义它的模块拉进来。"""
        _write(crate / "src" / "remote.rs", "pub fn relay() {}\n")
        _write(crate / "src" / "server.rs", "pub mod transport;\nfn f() {\n    crate::relay();\n}\n")
        _write(crate / "src" / "lib.rs", "pub mod server;\npub mod local;\nmod remote;\npub use remote::relay;\n")
        got = _run(crate, ["server"])
        assert "remote" in got.kept_modules
        assert got.reasons["remote"] == "server ← crate::relay"

    def test_root_reexport_names_a_module_that_reexports_further(self, crate: Path):
        """根上 `pub use bridge::Handle;`、bridge 再从别的 crate 转出：保留文件写 `crate::Handle`，
        边记到根上这条 use 指名的 bridge 头上（副本根上 use 留着，bridge 就得在），依赖照样算数。"""
        _write(crate / "src" / "bridge.rs", "pub use anyhow::Error as Handle;\n")
        _write(crate / "src" / "lib.rs", "mod server;\nmod bridge;\npub use bridge::Handle;\n")
        _write(crate / "src" / "server.rs", "use crate::Handle;\nfn f(_h: Handle) {}\n")
        assert _run(crate, ["server"]).reasons["bridge"] == "server ← crate::Handle"
        got = _run(crate, ["server"], ["bridge"])
        assert got.cut_edges == [{"from": "server", "to": "bridge", "via": "crate::Handle"}]
        assert "anyhow" in got.externs_used  # bridge 不保留，`crate::Handle` 顺着根上的 use 落到 anyhow

    def test_unresolved_root_name_is_sought_in_glob_reexports(self, crate: Path):
        _write(crate / "src" / "lib.rs", "mod server;\nmod tools;\npub use tools::*;\n")
        _write(crate / "src" / "tools.rs", "pub struct Thing;\n")
        _write(crate / "src" / "server.rs", "use crate::Thing;\n")
        assert _run(crate, ["server"]).reasons["tools"] == "server ← crate::Thing"

    def test_whole_file_scan_also_sees_references_inside_test_blocks(self, crate: Path):
        """行内测试块里的依赖引用只在 whole 扫描里算数（测试要的 dev 依赖）。"""
        server = crate / "src" / "server.rs"
        _write(
            server,
            server.read_text(encoding="utf-8")
            + "#[cfg(test)]\nmod tests {\n    #[tokio::test]\n    async fn t() {}\n}\n",
        )
        idents = dec.dependency_idents(crate)
        assert {key for key, _ref in dec.crate_refs(crate, ["src/server.rs"], idents)} == {"anyhow"}
        assert {key for key, _ref in dec.crate_refs(crate, ["src/server.rs"], idents, whole=True)} == {
            "anyhow",
            "tokio",
        }

    def test_root_use_is_followed_only_when_root_code_uses_the_name(self, tmp_path: Path):
        """根上的 pub use 是可删的 re-export：名字有人用才跟着走；非 pub 的 use 留着（看着没用的导入可能在给
        方法调用提供 trait）；glob 看不出用到谁，照跟。"""
        _write(tmp_path / "Cargo.toml", '[package]\nname = "soft"\n')
        _write(
            tmp_path / "src" / "lib.rs",
            "mod used;\nmod globbed;\nmod imported;\nmod unused;\nmod whole;\nmod dead;\nmod ext;\n"
            "pub use used::helper;\npub use globbed::*;\nuse imported::Value;\npub use unused::gone;\n"
            "pub use whole::self;\npub use dead::thing;\nuse ext::Ext;\n"
            "pub fn g() -> u32 {\n    helper() + Value::K + whole::tick()\n}\n",
        )
        for name in ("used", "globbed", "imported", "unused", "whole", "dead", "ext"):
            _write(tmp_path / "src" / f"{name}.rs", "")
        got = dec.compute(tmp_path, [dec.ROOT_PSEUDO], [])
        assert got.kept_modules == [dec.ROOT_PSEUDO, "ext", "globbed", "imported", "used", "whole"]
        assert got.pruned == ["dead", "unused"]

    def test_root_that_is_also_cut_is_a_usage_error(self, crate: Path):
        with pytest.raises(dec.ClosureError, match="入口模块同时被截断: server"):
            _run(crate, ["server"], ["server"])
        with pytest.raises(dec.ClosureError, match="入口模块同时被截断: server::transport"):
            _run(crate, ["server::transport"], ["server"])


def make_workspace(root: Path) -> Path:
    """合成工作区：a 是入口，引 b（lib 改名）与 c（工作区依赖）；d 被声明但没人引用。"""
    ws = root / "ws"
    _write(
        ws / "Cargo.toml",
        '[workspace]\nmembers = ["a", "b", "c", "d"]\n\n[workspace.dependencies]\npkg-c = { path = "c" }\n',
    )
    _write(
        ws / "a" / "Cargo.toml",
        '[package]\nname = "pkg-a"\n\n[dependencies]\nanyhow = "1"\nb = { path = "../b" }\n'
        'pkg-c = { workspace = true }\nd = { path = "../d" }\n',
    )
    _write(ws / "a" / "src" / "lib.rs", "mod main;\nmod junk;\n")
    _write(
        ws / "a" / "src" / "main.rs",
        "use anyhow::Result;\nuse b_lib::Thing;\nuse b_lib::inner::Helper;\nfn go() { c_lib::util::f(); }\n"
        "fn go2() { c_lib::other::g(); }\n",
    )
    _write(ws / "a" / "src" / "junk.rs", "use c_lib::extra::h;\nuse b_lib::misc::m;\nfn junk() {}\n")
    _write(ws / "b" / "Cargo.toml", '[package]\nname = "pkg-b"\n\n[lib]\nname = "b_lib"\n')
    _write(ws / "b" / "src" / "lib.rs", "pub mod inner;\nmod misc;\npub use inner::deep::Thing;\n")
    _write(ws / "b" / "src" / "inner.rs", "pub mod deep;\npub fn helper() {}\n")
    _write(ws / "b" / "src" / "inner" / "deep.rs", "pub struct Thing;\n")
    _write(ws / "b" / "src" / "misc.rs", "pub fn m() {}\n")
    _write(ws / "c" / "Cargo.toml", '[package]\nname = "pkg-c"\n\n[lib]\nname = "c_lib"\n')
    _write(ws / "c" / "src" / "lib.rs", "pub mod util;\npub mod other;\npub mod extra;\n")
    _write(ws / "c" / "src" / "util.rs", "pub fn f() {}\n")
    _write(ws / "c" / "src" / "other.rs", "pub fn g() {}\n")
    _write(ws / "c" / "src" / "extra.rs", "pub fn h() {}\n")
    _write(ws / "d" / "Cargo.toml", '[package]\nname = "pkg-d"\n')
    _write(ws / "d" / "src" / "lib.rs", "pub fn d() {}\n")
    return ws


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    return make_workspace(tmp_path)


class TestWorkspace:
    """防拟合口径：被引用 crate 的入口随引用变（直接路径 / 根上 re-export / glob / 转自别的 crate），
    声明了但没人引用的 crate 不进闭包。"""

    def test_tests_that_reach_a_crate_outside_the_closure_are_not_carried(self, ws: Path):
        """随测试带走的上游测试：引用到闭包之外工作区 crate 的（多是指定为 dev 依赖的测试辅助 crate）
        也带不过来；那个 crate 在闭包里就照带；第三方 dev 依赖不碍事。"""
        manifest = (ws / "a" / "Cargo.toml").read_text(encoding="utf-8")
        _write(
            ws / "a" / "Cargo.toml", manifest + '\n[dev-dependencies]\nd = { path = "../d" }\npretty_assertions = "1"\n'
        )
        lib = ws / "a" / "src" / "lib.rs"
        _write(
            lib, lib.read_text(encoding="utf-8") + "#[cfg(test)]\nmod helper_tests;\n#[cfg(test)]\nmod plain_tests;\n"
        )
        _write(ws / "a" / "src" / "helper_tests.rs", "use d::d;\nfn t() {\n    d();\n}\n")
        _write(
            ws / "a" / "src" / "plain_tests.rs",
            "use pretty_assertions::assert_eq;\nfn t() {\n    assert_eq!(1, 1);\n}\n",
        )
        got = dec.workspace(ws, {"pkg-a": (["main"], [])}).crates["pkg-a"]
        assert got.test_files == ["src/plain_tests.rs"]
        main = ws / "a" / "src" / "main.rs"
        _write(main, main.read_text(encoding="utf-8") + "fn go3() {\n    d::d();\n}\n")  # d 进了闭包
        got = dec.workspace(ws, {"pkg-a": (["main"], [])}).crates["pkg-a"]
        assert got.test_files == ["src/helper_tests.rs", "src/plain_tests.rs"]

    def test_named_bin_targets_travel_with_their_crate(self, ws: Path, tmp_path: Path):
        """点名（bins）的独立二进制目标随 crate 搬：它的根文件进闭包；名字对不上直接报错。"""
        _write(ws / "d" / "src" / "main.rs", "fn main() {\n    pkg_d::d();\n}\n")  # 与 lib 并存的自动 bin
        result = dec.workspace(ws, {"pkg-a": (["main"], [])}, {"pkg-d": ["pkg-d"]})
        assert result.crates["pkg-d"].bins == ["pkg-d"]
        assert "src/main.rs" in result.crates["pkg-d"].kept_files
        out = tmp_path / "ws.json"
        assert (
            dec.main(["--workspace", str(ws), "--entry", "pkg-a=main", "--bin", "pkg-d=pkg-d", "--json", str(out)]) == 0
        )
        assert json.loads(out.read_text(encoding="utf-8"))["crates"]["pkg-d"]["bins"] == ["pkg-d"]
        assert "pkg-d" not in dec.workspace(ws, {"pkg-a": (["main"], [])}).crates  # 不点名就不搬
        with pytest.raises(dec.ClosureError, match="pkg-b 没有这些二进制目标: nope"):
            dec.workspace(ws, {"pkg-a": (["main"], [])}, {"pkg-b": ["nope"]})
        with pytest.raises(dec.ClosureError, match="ghost 没有这些二进制目标: （工作区里没有这个 crate）"):
            dec.workspace(ws, {"pkg-a": (["main"], [])}, {"ghost": ["x"]})

    def test_impl_hosts_travel_with_their_type_across_crates(self, ws: Path):
        """别的 crate 经路径引用到 Thing：根上声明的模块给 Thing 写了 impl、没有路径引用到它，
        也随 inner::deep 一起保留。"""
        lib = ws / "b" / "src" / "lib.rs"
        _write(lib, lib.read_text(encoding="utf-8") + "mod thing_impl;\n")
        _write(
            ws / "b" / "src" / "thing_impl.rs",
            "use crate::inner::deep::Thing;\nimpl Thing {\n    pub fn size(&self) -> u32 {\n        1\n    }\n}\n",
        )
        b = dec.workspace(ws, {"pkg-a": (["main"], [])}).crates["pkg-b"]
        assert "src/thing_impl.rs" in b.kept_files
        assert b.reasons["thing_impl"] == "inner::deep 里定义的 Thing 的 impl"

    def test_root_glob_reexport_of_another_crate_is_followed(self, ws: Path):
        """a 引 `c_lib::NAME`，c 的根上 `pub use pkg_d::*;` 转出 d 的根：名字在 d 的哪个模块，
        那个模块就是 d 的入口；c 的清单留 d 这条依赖。名字定义在 c 自己的根上时不跟。"""
        _write(
            ws / "c" / "Cargo.toml",
            '[package]\nname = "pkg-c"\n\n[lib]\nname = "c_lib"\n\n[dependencies]\nd = { path = "../d" }\n',
        )
        _write(ws / "c" / "src" / "lib.rs", "pub use pkg_d::*;\n")
        _write(ws / "d" / "src" / "lib.rs", "mod headers;\npub use headers::*;\n")
        _write(ws / "d" / "src" / "headers.rs", 'pub const NAME: &str = "x";\n')
        _write(ws / "a" / "src" / "main.rs", "use c_lib::NAME;\n")
        result = dec.workspace(ws, {"pkg-a": (["main"], [])})
        assert result.crates["pkg-d"].kept_modules == ["$root", "headers"]
        assert result.crates["pkg-d"].reasons["headers"] == "入口"
        assert result.refs["pkg-d"] == {"pkg-c": {"NAME"}}
        assert "d" in result.crates["pkg-c"].externs_used
        assert result.crates["pkg-c"].extern_names == ["NAME"]
        _write(ws / "c" / "src" / "lib.rs", 'pub use pkg_d::*;\npub const NAME: &str = "local";\n')
        result = dec.workspace(ws, {"pkg-a": (["main"], [])})
        assert "pkg-d" not in result.crates  # 名字在 c 自己的根上，不往 glob 那边找
        _write(
            ws / "c" / "Cargo.toml",
            '[package]\nname = "pkg-c"\n\n[lib]\nname = "c_lib"\n\n[dependencies]\nd = { path = "../d" }\nanyhow = "1"\n',
        )
        _write(ws / "c" / "src" / "lib.rs", "pub use anyhow::*;\npub use pkg_d::*;\n")
        result = dec.workspace(ws, {"pkg-a": (["main"], [])})
        assert result.crates["pkg-d"].kept_modules == ["$root", "headers"]  # glob 转出第三方 crate 的没有可跟的
        _write(ws / "d" / "src" / "lib.rs", "mod headers;\nmod extra;\npub use headers::*;\n")
        _write(ws / "d" / "src" / "extra.rs", 'pub const OTHER: &str = "y";\n')
        result = dec.workspace(ws, {"pkg-a": (["main"], []), "pkg-d": (["extra"], ["headers"])})
        assert result.cross_cuts == {("pkg-d", "headers", "pkg-c", "NAME")}  # 落到被截断的模块：记截断边
        _write(ws / "d" / "src" / "lib.rs", "pub use anyhow::NAME;\n")
        result = dec.workspace(ws, {"pkg-a": (["main"], [])})
        assert "pkg-d" not in result.crates  # 那边又是从第三方 crate 具名转出的：到第三方为止，不进闭包
        assert result.refs["pkg-d"] == {"pkg-c": {"NAME"}}

    def test_roots_follow_references_including_root_reexports(self, ws: Path):
        result = dec.workspace(ws, {"pkg-a": (["main"], [])})
        assert set(result.crates) == {"pkg-a", "pkg-b", "pkg-c"}
        a = result.crates["pkg-a"]
        assert a.kept_files == ["src/lib.rs", "src/main.rs"]  # 根文件总是落盘
        assert a.pruned == ["junk"]
        assert a.externs_unused == ["d"]
        b = result.crates["pkg-b"]
        assert b.roots == ("$root", "inner", "inner::deep")  # 根 + Thing 在 inner::deep，Helper 在 inner
        assert b.kept_files == ["src/inner.rs", "src/inner/deep.rs", "src/lib.rs"]
        assert b.pruned == ["misc"]
        assert result.crates["pkg-c"].kept_files == ["src/lib.rs", "src/other.rs", "src/util.rs"]
        assert result.crates["pkg-c"].pruned == ["extra"]
        assert result.refs["pkg-b"] == {"pkg-a": {"Thing", "inner::Helper"}}
        assert result.third_party() == ["anyhow"]

    def test_glob_reexport_is_followed_to_the_defining_module(self, ws: Path):
        _write(ws / "b" / "src" / "lib.rs", "pub mod inner;\nmod misc;\npub use inner::*;\n")
        _write(ws / "b" / "src" / "inner.rs", "pub mod deep;\npub use deep::*;\npub fn helper() {}\n")
        b = dec.workspace(ws, {"pkg-a": (["main"], [])}).crates["pkg-b"]
        assert b.kept_files == ["src/inner.rs", "src/inner/deep.rs", "src/lib.rs"]

    def test_reexport_from_another_workspace_crate_is_followed(self, ws: Path):
        _write(
            ws / "b" / "Cargo.toml",
            '[package]\nname = "pkg-b"\n\n[lib]\nname = "b_lib"\n\n[dependencies]\npkg-c = { path = "../c" }\n',
        )
        _write(ws / "b" / "src" / "lib.rs", "pub mod inner;\nmod misc;\npub use c_lib::util::f as run;\n")
        _write(ws / "a" / "src" / "main.rs", "use b_lib::Thing;\nfn go() { b_lib::run(); }\n")
        result = dec.workspace(ws, {"pkg-a": (["main"], [])})
        assert result.crates["pkg-c"].kept_files == ["src/lib.rs", "src/util.rs"]
        assert result.refs["pkg-c"] == {"pkg-b": {"util::f"}}  # pkg-c 是被 pkg-b 的 re-export 引用的
        assert result.refs["pkg-b"] == {"pkg-a": {"Thing", "run"}}

    def test_reference_to_a_root_item_keeps_only_the_root_file(self, ws: Path):
        _write(ws / "c" / "src" / "lib.rs", "pub mod util;\npub const LIMIT: usize = 8;\n")
        _write(ws / "a" / "src" / "main.rs", "const N: usize = c_lib::LIMIT;\n")
        c = dec.workspace(ws, {"pkg-a": (["main"], [])}).crates["pkg-c"]
        assert c.roots == (dec.ROOT_PSEUDO,)
        assert c.kept_files == ["src/lib.rs"]
        assert c.pruned == ["util"]

    def test_cut_applies_to_a_transitive_crate(self, ws: Path):
        result = dec.workspace(ws, {"pkg-a": (["main"], []), "pkg-c": ([], ["other"])})
        c = result.crates["pkg-c"]
        assert c.pruned == ["extra", "other"]
        assert c.cut_edges == []  # 引用来自别的 crate，不在这个 crate 自己的模块图里
        assert result.cross_cuts == {("pkg-c", "other", "pkg-a", "other::g")}
        assert result.third_party() == ["anyhow"]  # pkg-c 被引用到，不算第三方

    def test_crate_whose_references_all_land_on_cuts_is_absent(self, ws: Path):
        result = dec.workspace(ws, {"pkg-a": (["main"], []), "pkg-c": ([], ["other", "util"])})
        assert "pkg-c" not in result.crates
        assert "pkg-c" not in result.third_party()
        assert sorted(result.cross_cuts) == [
            ("pkg-c", "other", "pkg-a", "other::g"),
            ("pkg-c", "util", "pkg-a", "util::f"),
        ]

    def test_unused_root_reexport_does_not_pull_a_third_party_crate(self, ws: Path):
        """根上没人用的 `pub use anyhow::Error;` 不把 anyhow 算成这个 crate 的依赖。"""
        _write(ws / "c" / "src" / "lib.rs", "pub mod util;\npub mod other;\npub mod extra;\npub use anyhow::Error;\n")
        _write(ws / "a" / "src" / "main.rs", "fn go() {\n    c_lib::util::f();\n}\n")
        result = dec.workspace(ws, {"pkg-a": (["main"], [])})
        assert result.crates["pkg-c"].externs_used == []
        assert result.third_party() == []

    def test_dependency_reached_through_a_root_reexport_from_another_crate_counts(self, ws: Path):
        """别的 crate 经根上 re-export 用到名字：被引用 crate 的清单要留那条依赖，根上那行 re-export 也要留。"""
        _write(
            ws / "b" / "Cargo.toml",
            '[package]\nname = "pkg-b"\n\n[lib]\nname = "b_lib"\n\n[dependencies]\nanyhow = "1"\n',
        )
        _write(
            ws / "b" / "src" / "lib.rs",
            "pub mod inner;\nmod misc;\npub use inner::deep::Thing;\npub use anyhow::Error as BError;\n",
        )
        _write(
            ws / "a" / "src" / "main.rs",
            "use b_lib::BError;\nuse b_lib::Thing;\nfn go() -> Result<Thing, BError> {\n    unimplemented!()\n}\n",
        )
        b = dec.workspace(ws, {"pkg-a": (["main"], [])}).crates["pkg-b"]
        assert b.externs_used == ["anyhow"]
        assert b.extern_names == ["BError", "Thing"]

    def test_unknown_crate_is_an_error(self, ws: Path):
        with pytest.raises(dec.ClosureError, match="工作区里没有这些 crate: pkg-zzz"):
            dec.workspace(ws, {"pkg-zzz": (["main"], [])})

    def test_entry_root_under_the_same_crate_cut_is_a_usage_error(self, ws: Path):
        with pytest.raises(dec.ClosureError, match="pkg-c 的入口模块同时被截断: other"):
            dec.workspace(ws, {"pkg-a": (["main"], []), "pkg-c": (["other"], ["other"])})

    def test_cli_summary_and_json(self, ws: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        out = tmp_path / "ws.json"
        rc = dec.main(["--workspace", str(ws), "--entry", "pkg-a=main", "--wcut", "pkg-c=other", "--json", str(out)])
        assert rc == 0
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["totals"] == {"crates": 3, "files": 7, "third_party": 1}
        assert data["third_party"] == ["anyhow"]
        assert data["cross_cuts"] == [{"crate": "pkg-c", "module": "other", "from": "pkg-a", "via": "other::g"}]
        assert "工作区闭包 3 个 crate，保留 7 个文件" in capsys.readouterr().out

    def test_cli_usage_errors(self, ws: Path):
        assert dec.main(["--workspace", str(ws)]) == 2  # 没给 --entry
        assert dec.main(["--entry", "pkg-a=main"]) == 2  # 没给 --workspace
        assert dec.main(["--workspace", str(ws), "--entry", "bad"]) == 2  # 不是 包名=模块 的形式

    def test_cross_crate_cut_is_recorded_with_its_referencer(self, ws: Path):
        """被引用 crate 的入口落在截断模块上：记成跨 crate 截断边，带上引用方与引用路径。"""
        _write(
            ws / "a" / "src" / "main.rs",
            "use b_lib::Thing;\nuse b_lib::misc::m;\nfn go() {\n    let _ = m();\n}\n",
        )
        result = dec.workspace(ws, {"pkg-a": (["main"], []), "pkg-b": ((), ["misc"])})
        assert result.cross_cuts == {("pkg-b", "misc", "pkg-a", "misc::m")}
        assert result.crates["pkg-b"].kept_modules == ["$root", "inner", "inner::deep"]  # 没落在截断上的引用照常保留
        assert result.crates["pkg-b"].pruned == ["misc"]

    def test_reexport_chain_too_deep_is_an_error(self, tmp_path: Path):
        ws = tmp_path / "chain"
        count = 20  # 越过 16 跳护栏
        _write(ws / "Cargo.toml", "[workspace]\nmembers = [" + ", ".join(f'"c{i}"' for i in range(count)) + "]\n")
        for index in range(count):
            _write(
                ws / f"c{index}" / "Cargo.toml",
                f'[package]\nname = "pkg-c{index}"\n\n[lib]\nname = "c{index}_lib"\n'
                + (f'[dependencies]\npkg-c{index + 1} = {{ path = "../c{index + 1}" }}\n' if index + 1 < count else ""),
            )
            body = f"pub use c{index + 1}_lib::Thing;\n" if index + 1 < count else "pub struct Thing;\n"
            _write(ws / f"c{index}" / "src" / "lib.rs", body)
        _write(ws / "c0" / "src" / "lib.rs", "mod main;\n" + "pub use c1_lib::Thing;\n")
        _write(ws / "c0" / "src" / "main.rs", "use c1_lib::Thing;\nfn go() {}\n")
        with pytest.raises(dec.ClosureError, match="链过深"):
            dec.workspace(ws, {"pkg-c0": (["main"], [])})


class TestBranches:
    """零散分支：词法的边角、属性与声明分离、use 树、清单容错、引用链收口。"""

    def test_lexer_edge_cases(self):
        scan, source = dec.code_text('let a = b / c;\nlet r: &\'a str = "x";\n')
        assert "b / c" in scan
        assert "&'a str" in source
        assert dec.code_text('let s = r"abc\ndef')[1].endswith("def")  # 没收尾的原始字符串
        assert dec.code_text("/* /* open") == (" " * 10, " " * 10)  # 没收尾的块注释：吞到文件尾
        assert dec.code_text("/* a /* b */ c */ d")[1].endswith(" d")  # 块注释嵌套：里层收尾不结束
        assert dec.code_text('"open') == (" " * 5, '"open')  # 没收尾的普通字符串
        assert dec.code_text("let c = 'x'; z")[0] == "let c =    ; z"  # 字符字面量
        assert dec.code_text("let c = 'static; z") == ("let c = 'static; z",) * 2  # 生命周期不是字面量
        assert dec._attr_end("#[cfg(x", 0) == len("#[cfg(x")  # 没收尾的属性括号：吞到文件尾
        assert dec._comment_or_literal_end('x"y', 1) == -1  # 引号前紧贴标识符字符：不是字面量起点

    def test_mod_followed_by_a_non_identifier_is_not_a_declaration(self):
        """宏体里拼出来的 `mod #name;` 不是模块声明。"""
        scan, source = dec.code_text("quote! { mod #name; }\nmod ok;\n")
        assert [decl.name for decl in dec.parse_mod_decls(scan, source, ((),))[0]] == ["ok"]

    def test_attribute_attached_to_another_item_is_dropped(self):
        scan, source = dec.code_text("#[cfg(test)]\nstruct S {\n    x: u8,\n}\nmod a;\n")
        decls, _spans = dec.parse_mod_decls(scan, source, ((),))
        assert [(decl.name, decl.attrs) for decl in decls] == [("a", ())]

    def test_use_trees_and_unterminated_brace(self):
        assert dec.use_items("a::{b::{c, d}, e}") == [
            (("a", "b", "c"), None),
            (("a", "b", "d"), None),
            (("a", "e"), None),
        ]
        assert list(dec.iter_ref_paths("crate::{a")) == []

    def test_dependency_tree_references(self, tmp_path: Path):
        _write(
            tmp_path / "Cargo.toml",
            '[package]\nname = "t"\n\n[dependencies]\nanyhow = "1"\nrenamed = { lib = "under", version = "1" }\n',
        )
        _write(tmp_path / "src" / "lib.rs", "use anyhow::{Error, Result};\n")
        idents = dec.dependency_idents(tmp_path)
        assert idents["under"] == "renamed"
        assert dec.crate_refs(tmp_path, ["src/lib.rs"], idents) == {("anyhow", ("Error",)), ("anyhow", ("Result",))}

    def test_use_index_normalizes_paths(self, tmp_path: Path):
        _write(tmp_path / "Cargo.toml", '[package]\nname = "t"\n')
        _write(tmp_path / "src" / "lib.rs", "mod foo;\npub use foo as alias;\nuse crate::foo::self;\nuse self;\n")
        _write(tmp_path / "src" / "foo.rs", "")
        modules = dec.discover(tmp_path)
        index = dec.use_index(modules)
        assert index[()] == {"alias": [("crate", "foo")], "foo": [("crate", "foo")]}
        assert dec.module_roots(("alias",), modules, index) == (["foo"], None)
        assert dec._through(("crate", "nope"), modules, index, 0) == ()
        assert dec._follow((), "x", modules, index, 9) == ()
        assert dec._absolute_use(["crate", "a"], (), modules) == ("crate", "a")
        assert dec._absolute_use(["super", "x"], ("p", "q"), modules) == ("crate", "p", "x")
        assert dec._absolute_use(["self", "y"], ("p",), modules) == ("crate", "p", "y")

    def test_workspace_packages_skip_target_and_broken_manifests(self, tmp_path: Path):
        _write(tmp_path / "Cargo.toml", "[workspace]\nmembers = []\n")
        _write(tmp_path / "target" / "x" / "Cargo.toml", "[package")
        _write(tmp_path / "broken" / "Cargo.toml", "[package")
        _write(tmp_path / "ok" / "Cargo.toml", '[package]\nname = "ok"\n')
        _write(tmp_path / "nomani" / "src" / "lib.rs", "")
        packages, _root = dec.workspace_packages(tmp_path)
        assert set(packages) == {"ok"}
        assert dec._package_at(tmp_path / "nomani") is None
        _write(
            tmp_path / "user" / "Cargo.toml",
            '[package]\nname = "user"\n\n[dependencies]\nalias = { package = "ok", path = "../ok" }\n',
        )
        assert dec.workspace_deps(tmp_path / "user", tmp_path, packages, {}) == {"alias": "ok"}

    def test_reach_stops_when_reexport_leaves_the_workspace(self, ws: Path):
        _write(ws / "b" / "src" / "lib.rs", "pub mod inner;\npub use anyhow::Error;\n")
        packages, root_deps = dec.workspace_packages(ws)
        # 第一跳落在 pkg-b，根上转给第三方 anyhow：放弃，但把走过的这一跳带回来
        assert dec._reach("pkg-b", ("Error",), ws, packages, root_deps, {}) == (None, [], [("pkg-b", ("Error",))])
        _write(ws / "a" / "src" / "main.rs", "use b_lib::Error;\nfn go() {}\n")
        result = dec.workspace(ws, {"pkg-a": (["main"], [])})
        assert result.refs["pkg-b"] == {"pkg-a": {"Error"}}  # 引用记在转手的 crate 上
        assert set(result.crates) == {"pkg-a"}  # 没有落下来的入口模块，转手的 crate 不进闭包
        assert result.third_party() == []  # 它声明的 anyhow 没人用，不算第三方

    def test_cli_without_root_is_a_usage_error(self, crate: Path):
        assert dec.main(["--crate", str(crate)]) == 2


class TestCli:
    def test_json_output_and_summary(self, crate: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        out = tmp_path / "closure.json"
        rc = dec.main(["--crate", str(crate), "--root", "server", "--cut", "remote", "--json", str(out)])
        assert rc == 0
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["kept_count"] == 6
        assert [e["to"] for e in data["cut_edges"]] == ["remote", "remote"]
        assert "保留 6 个文件" in capsys.readouterr().out

    def test_crate_without_sources_is_environment_error(self, tmp_path: Path):
        assert dec.main(["--crate", str(tmp_path), "--root", "server"]) == 2
