# @feature: FP-GATE 无意义回退链机械闸 | @vision: V1 可进化 | @ci: python-coverage
"""无意义回退链机械闸自测（scripts/check_fallback_chain.py）。

行为契约（断输入 → 输出，不钉实现；规则真值 =
docs/working/统一判断与验证体系_设计草案_20261201.md §3.5，单源）：

- 判定：二元 or/|| 表达式中，数据路径（属性访问/下标）操作数 ≥2 且根域不同 → 违规；
  含字面量/常量 → 放行（默认值不是回退）；涉及外部域
  （os.environ / process.env / import.meta.env / http / client / resp / request）
  → 放行（外部依赖降级合法）。
- 面：plugin.json 声明面（字符串表达式）、Python（AST 精确，最内层语句首行锚定）、
  TS/TSX 与 Rust（引号感知行级链提取近似法）。
- 豁免：注释段标记 ``no-fallback-exempt: <理由>`` 就地放行（绑定所在行，字符串字面量
  不生效）；空理由 / 缺冒号 = 标记语法错误，fail-closed 报错（exit 2）。
- 基线：违规基线棘轮只减不增；非相对路径键或格式错误拒判（exit 2）。
- 负控制（防恒绿）：真实仓子进程实跑退出 0（独立 integration 标记，不拖慢 unit 套件）。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(REPO_ROOT / "scripts"),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import check_fallback_chain as gate  # noqa: E402

# 跨三数据域声明面回退链正例（args / output / result）
INCIDENT_EXPR = "args.old_str || output.old_content || result.old_content"


@pytest.mark.unit
class TestVerdict:
    """判定口径：跨数据域多源回退违规；字面量/外部域/同域放行。"""

    def test_three_domain_chain_is_violation(self) -> None:
        assert gate.is_violation(["args.old_str", "output.old_content", "result.old_content"]) is True

    @pytest.mark.parametrize(
        ("left", "right"),
        [
            ("a.b", "c.d"),
            ("result['x']", "output['y']"),
            ("nullable.x", "other.y"),
            ("trueFlag.val", "NonePolicy.id"),
        ],
        ids=["attr", "subscript", "null-prefix-ident", "bool-none-prefix-ident"],
    )
    def test_cross_domain_pairs_are_symmetric_violations(self, left: str, right: str) -> None:
        # 性质断言：跨域判定满足操作数交换对称性，且前缀含字面量词的合法标识符不误判为字面量
        assert gate.is_violation([left, right]) is True
        assert gate.is_violation([right, left]) is True

    def test_same_root_chain_passes(self) -> None:
        assert gate.is_violation(["args.old_str", "args.new_str"]) is False
        assert gate.is_violation(["cfg.a", "cfg.b", "cfg.c"]) is False

    @pytest.mark.parametrize(
        "operands",
        [
            ["config.port", "8080"],
            ["config.retries", "-1"],
            ["name", "'default'"],
            ["msg", "`fallback ${x}`"],
            ["items", "[]"],
            ["items", "[1]"],
            ["mapping", "{'k': 1}"],
            ["os.environ.get('X')", "'fallback'"],
            ["process.env.KEY", "'d'"],
            ["state.auth", "import.meta.env.DEV"],
            ["value", "fallback"],
        ],
        ids=[
            "num-default",
            "neg-num-default",
            "str-default",
            "template-literal",
            "empty-list",
            "nonempty-list",
            "nonempty-dict",
            "py-external",
            "ts-external",
            "vite-external",
            "bare-idents",
        ],
    )
    def test_legal_defaults_and_externals_pass(self, operands: list[str]) -> None:
        assert gate.is_violation(operands) is False


@pytest.mark.unit
class TestDeclarationFace:
    """声明面：plugin.json 字符串表达式按 || 切分判定。"""

    def test_incident_binding_detected(self) -> None:
        findings = gate.scan_declaration_value(INCIDENT_EXPR)
        assert len(findings) == 1
        assert sorted(findings[0].roots) == ["args", "output", "result"]

    def test_mixed_chain_with_literal_passes(self) -> None:
        assert gate.scan_declaration_value("args.x || result.y || 8080") == []

    def test_declaration_face_has_no_exempt_channel(self) -> None:
        findings = gate.scan_declaration_value(
            "args.x || result.y  // no-fallback-exempt: 试图豁免"
        )
        assert len(findings) == 1

    def test_single_source_passes(self) -> None:
        assert gate.scan_declaration_value("args.old_str") == []


@pytest.mark.unit
class TestPythonFace:
    """Python 面：ast.BoolOp(op=Or) 精确分析与最内层语句首行锚定。"""

    def test_attribute_chain_detected(self) -> None:
        src = "value = args.old_str or output.old_content\n"
        findings = gate.scan_python_source(src, "impl.py")
        assert len(findings) == 1
        assert findings[0].line == 1
        assert findings[0].roots == ["args", "output"]

    def test_subscript_chain_detected(self) -> None:
        findings = gate.scan_python_source("v = result['k'] or output['j']\n", "impl.py")
        assert len(findings) == 1
        assert findings[0].roots == ["output", "result"]

    def test_multiline_chain_reports_first_line(self) -> None:
        src = "value = (\n    args.old_str\n    or output.old_content\n)\n"
        findings = gate.scan_python_source(src, "impl.py")
        assert len(findings) == 1
        assert findings[0].line == 1

    def test_nested_class_def_if_anchors_innermost_stmt_line(self) -> None:
        """嵌套在 class/def/if 内的违规必须锚定到直接所属简单语句首行，禁止爬升到外层 class/def。"""
        src = (
            "class Svc:\n"
            "    def run(self, a, b):\n"
            "        if True:\n"
            "            v = (\n"
            "                a.x\n"
            "                or b.y\n"
            "            )\n"
            "            return v\n"
        )
        findings = gate.scan_python_source(src, "nested.py")
        assert len(findings) == 1
        assert findings[0].line == 4

    def test_class_header_exempt_cannot_exempt_inner_statements(self) -> None:
        """位置绑定不变量：class 首行豁免不得放行类内部语句，仅违规语句首行注释生效。"""
        class_exempt = (
            "class Svc:  # no-fallback-exempt: 试图整类豁免\n"
            "    def run(self, a, b):\n"
            "        return a.x or b.y\n"
        )
        assert len(gate.scan_python_source(class_exempt, "c.py")) == 1

        line_exempt = (
            "class Svc:\n"
            "    def run(self, a, b):\n"
            "        return a.x or b.y  # no-fallback-exempt: 外部协议兼容\n"
        )
        assert gate.scan_python_source(line_exempt, "c.py") == []

    def test_and_op_not_flagged(self) -> None:
        assert gate.scan_python_source("ok = a.b and c.d\n", "impl.py") == []

    @pytest.mark.parametrize(
        "src",
        [
            "port = config.port or 8080\n",
            "n = a.b or c.d or -1\n",
            "items = a.b or c.d or [1]\n",
            "msg = a.b or c.d or f'fallback-{x}'\n",
            "items = items or []\n",
            "val = os.environ.get('X') or 'fallback'\n",
            "x = args.old_str or args.new_str\n",
            "ok = is_active or is_admin\n",
            "name = name or 'default'\n",
        ],
        ids=[
            "num-default",
            "neg-num-default",
            "nonempty-list-default",
            "fstring-default",
            "container-default",
            "external",
            "same-root",
            "bare-idents",
            "str-default",
        ],
    )
    def test_legal_writes_not_flagged(self, src: str) -> None:
        assert gate.scan_python_source(src, "impl.py") == []

    def test_syntax_error_recorded_fail_closed(self) -> None:
        errs: list[str] = []
        assert gate.scan_python_source("def broken(:\n", "bad.py", scan_errors=errs) == []
        assert len(errs) == 1
        assert "bad.py" in errs[0]


@pytest.mark.unit
class TestTsFace:
    """TS/TSX 面：引号感知行级链提取。"""

    def test_cross_domain_chain_detected(self) -> None:
        findings = gate.scan_ts_text("const v = a.b || c.d;\n", "a.ts")
        assert len(findings) == 1
        assert findings[0].roots == ["a", "c"]

    def test_three_operand_chain_detected(self) -> None:
        findings = gate.scan_ts_text("const v = x.y || z.w || q.r;\n", "a.ts")
        assert len(findings) == 1
        assert findings[0].roots == ["q", "x", "z"]

    @pytest.mark.parametrize(
        "line",
        [
            "const port = config.port || 8080;",
            "const k = process.env.KEY || 'd';",
            "const dev = auth.ok || import.meta.env.DEV;",
            "const n = props.name || fallback;",
            "const t = (f.type || 'string') as UIInputFormField['type'];",
            "const s = (backendMessage.status || 'completed') as Message['status'];",
            "const nm = (tc.toolName || fn.name || '') as string;",
            "const cur = queue.find((i) => !i.status || i.status === 'pending') ?? queue[0];",
            "const msg = result.message || `打开来源文档失败: ${entry.path}`;",
            "const title = resolver.sessionTitle(all[0]) || truncateKey(acc.key);",
            "const ws = a.b || c.d || 'ws://host:9100';",
            "if (prev.type !== next.type || prev.key !== next.key) return;",
        ],
        ids=[
            "num-default",
            "external",
            "vite-env",
            "one-data-path",
            "ts-as-cast-field",
            "ts-as-cast-status",
            "ts-as-cast-empty-str",
            "predicate-same-root-nullish",
            "template-literal-rhs",
            "method-call-args",
            "ws-url-literal",
            "comparison-guard",
        ],
    )
    def test_legal_lines_not_flagged(self, line: str) -> None:
        assert gate.scan_ts_text(line + "\n", "a.ts") == []


@pytest.mark.unit
class TestRustFace:
    """Rust 面：引号感知行级链提取。"""

    def test_cross_domain_chain_detected(self) -> None:
        assert len(gate.scan_rust_text("let v = a.b || c.d;\n", "lib.rs")) == 1
        assert len(gate.scan_rust_text("if a.b || c.d { }\n", "lib.rs")) == 1

    def test_legal_lines_not_flagged(self) -> None:
        assert gate.scan_rust_text("let p = cfg.port || 8080;\n", "lib.rs") == []
        assert gate.scan_rust_text("let v = self.a || self.b;\n", "lib.rs") == []

    def test_boolean_guards_with_method_calls_not_flagged(self) -> None:
        assert gate.scan_rust_text("if a.is_empty() || b.is_empty() { }\n", "lib.rs") == []
        assert gate.scan_ts_text("const ok = isValid(x) || check(y);\n", "a.ts") == []

    def test_string_literal_pipe_not_flagged(self) -> None:
        assert (
            gate.scan_ts_text(
                "for (const alt of path.split('||').map((s) => s.trim())) {\n", "a.ts"
            )
            == []
        )


@pytest.mark.unit
class TestExemptMarker:
    """豁免标记：仅注释段生效；带理由就地放行；空理由/缺冒号 fail-closed 报错。"""

    def test_marked_violation_passes(self) -> None:
        src = "v = a.b or c.d  # no-fallback-exempt: 外部响应防御，非内部数据回退\n"
        assert gate.scan_python_source(src, "impl.py") == []

    def test_marker_on_other_line_does_not_exempt(self) -> None:
        src = "# no-fallback-exempt: 理由\nv = a.b or c.d\n"
        assert len(gate.scan_python_source(src, "impl.py")) == 1

    def test_marker_inside_string_literal_ignored(self) -> None:
        """字符串字面量里的标记串既不触发语法错误，也不能豁免所在行违规。"""
        assert gate.marker_errors('MSG = "see no-fallback-exempt"\n', mode="py") == []
        assert gate.marker_errors('const s = "see no-fallback-exempt";\n', mode="line") == []
        src = 'v = a.b or c.d; tag = "no-fallback-exempt: fake"\n'
        assert len(gate.scan_python_source(src, "impl.py")) == 1

    def test_ts_marked_line_passes(self) -> None:
        line = "const v = a.b || c.d; // no-fallback-exempt: 外部域降级，规则允许\n"
        assert gate.scan_ts_text(line, "a.ts") == []

    def test_empty_reason_is_error(self) -> None:
        assert gate.marker_errors("v = a.b or c.d  # no-fallback-exempt:\n", mode="py") == [1]

    def test_missing_colon_is_error(self) -> None:
        assert gate.marker_errors("// no-fallback-exempt 外部降级\n", mode="line") == [1]

    def test_reasoned_marker_is_not_error(self) -> None:
        assert gate.marker_errors("# no-fallback-exempt: 外部响应防御\n", mode="py") == []


@pytest.mark.unit
class TestBaselineRatchet:
    """基线棘轮：只减不增；非相对路径键或格式错误 fail-closed 拒判。"""

    def test_in_baseline_passes(self) -> None:
        new, shrink = gate.diff_baseline({"a.py": 2, "b.py": 1}, {"a.py": 2, "b.py": 1})
        assert new == {}
        assert shrink == []

    def test_count_growth_is_new_violation(self) -> None:
        new, _ = gate.diff_baseline({"a.py": 3}, {"a.py": 2})
        assert new == {"a.py": 3}

    def test_new_file_is_new_violation(self) -> None:
        new, _ = gate.diff_baseline({"c.py": 1}, {"a.py": 1})
        assert new == {"c.py": 1}

    def test_shrink_detected(self) -> None:
        _, shrink = gate.diff_baseline({"a.py": 1}, {"a.py": 2})
        assert shrink == ["a.py"]

    @pytest.mark.parametrize(
        "bad_line",
        [
            "/abs/path/a.py: 1\n",
            "C:\\abs\\a.py: 1\n",
            "D:/abs/a.py: 1\n",
            "C:: 1\n",
            "123\n",
            ": 2\n",
        ],
        ids=["unix-abs", "win-backslash", "win-slash", "win-drive-2char", "no-colon", "empty-path"],
    )
    def test_invalid_baseline_keys_rejected(self, tmp_path: Path, bad_line: str) -> None:
        bp = tmp_path / "baseline.txt"
        bp.write_text(bad_line, encoding="utf-8")
        with pytest.raises(ValueError):
            gate.load_baseline(bp)


@pytest.mark.unit
class TestTreeScanAndCli:
    """树扫描与 main() CLI 退出码契约（真实临时目录）。"""

    def test_scan_tree_finds_and_skips(self, tmp_path: Path) -> None:
        decl = tmp_path / "plugins" / "shared" / "foo" / "plugin.json"
        decl.parent.mkdir(parents=True)
        decl.write_text('{"render": {"diffOldSource": "' + INCIDENT_EXPR + '"}}', encoding="utf-8")
        impl = tmp_path / "plugins" / "shared" / "foo" / "impl.py"
        impl.write_text("v = args.x or result.y\n", encoding="utf-8")
        ts = tmp_path / "frontend" / "src" / "a.ts"
        ts.parent.mkdir(parents=True)
        ts.write_text("const v = a.b || c.d;\n", encoding="utf-8")
        rs = tmp_path / "kernel" / "crates" / "foo" / "src" / "lib.rs"
        rs.parent.mkdir(parents=True)
        rs.write_text("let v = a.b || c.d;\n", encoding="utf-8")
        skip = tmp_path / "plugins" / "shared" / "foo" / "tests" / "test_x.py"
        skip.parent.mkdir(parents=True)
        skip.write_text("v = args.x or result.y\n", encoding="utf-8")

        found = gate.scan_tree(tmp_path)
        assert set(found) == {
            "plugins/shared/foo/plugin.json",
            "plugins/shared/foo/impl.py",
            "frontend/src/a.ts",
            "kernel/crates/foo/src/lib.rs",
        }
        assert len(found["plugins/shared/foo/plugin.json"]) == 1

    def test_main_exit_codes_contract(self, tmp_path: Path) -> None:
        """main() 退出码全覆盖：基线外新增→1，可收缩→0，标记语法错→2，基线非法→2，语法错源码→2。"""
        py = tmp_path / "plugins" / "shared" / "p" / "impl.py"
        py.parent.mkdir(parents=True)
        py.write_text("v = args.x or result.y\n", encoding="utf-8")
        bp = tmp_path / "baseline.txt"

        # 1) 基线外新增 → exit 1
        bp.write_text("", encoding="utf-8")
        assert gate.main(root=tmp_path, baseline_path=bp) == 1

        # 2) 基线匹配与可收缩 → exit 0
        bp.write_text("plugins/shared/p/impl.py: 2\n", encoding="utf-8")
        assert gate.main(root=tmp_path, baseline_path=bp) == 0

        # 3) 基线非法 → exit 2
        bp.write_text("/abs/bad.py: 1\n", encoding="utf-8")
        assert gate.main(root=tmp_path, baseline_path=bp) == 2

        # 4) 豁免标记语法错 → exit 2
        bp.write_text("", encoding="utf-8")
        py.write_text("v = args.x or result.y  # no-fallback-exempt:\n", encoding="utf-8")
        assert gate.main(root=tmp_path, baseline_path=bp) == 2

        # 5) Python 语法错文件 fail-closed → exit 2
        py.write_text("def broken(:\n", encoding="utf-8")
        assert gate.main(root=tmp_path, baseline_path=bp) == 2


@pytest.mark.integration
class TestRealRepoNegativeControl:
    """负控制（防恒绿/恒红）：真实仓子进程实跑，仓内现状与基线一致 → 退出 0。"""

    def test_real_repo_gate_passes(self) -> None:
        proc = subprocess.run(
            [sys.executable, "scripts/check_fallback_chain.py"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=900,
            check=False,
        )
        assert proc.returncode == 0, f"实跑失败：\n{proc.stdout}\n{proc.stderr}"
