# @feature: FP-0.2.dev_toolkit | @vision: V3 可嵌入 | @ci: python-coverage
"""frontend-lint 两层化契约锁（ADR 2026-11-30-frontend-lint-two-tier-fast-lane）。

意图（任务书「提交只跑快车道、不许降低检查强度换速度」）：分层必须同时满足
（1）快车道无 project——TS Program 固定开销 ~86-112s/次是 lint 无法增量的根因；
（2）慢车道 type-aware 全量执法一条不删（recommendedTypeChecked 叠加 +
eslint_type_errors 独立棘轮键）；（3）三配置规则面单源——多份拷贝必然漂移
（主配置加规则忘同步快车道 = 快车道静默变弱），结构上锁死引用关系。

防拟合：结构断言锁引用关系（单源 import / project 有无 / 预设作用面限定），
行为断言锁提交面分流语义（面选择 / 全量退出码 / 比较键隔离红绿持平三态），
≥2 组有区分度输入（跟踪面 / 未跟踪 / 暂存删除 / 非 lint 面；type 键增/平/缺）。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

FAST_CONFIG = ROOT / "frontend" / "eslint.config.fast.js"
TYPE_CONFIG = ROOT / "frontend" / "eslint.config.type.js"
MAIN_CONFIG = ROOT / "frontend" / "eslint.config.js"
RULE_SETS = ROOT / "frontend" / "eslint-rules" / "rule-sets.mjs"

pytestmark = pytest.mark.unit


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def cfb():
    return _load("check_frontend_baseline")


class TestConfigLayeringStructure:
    """配置分层结构契约：project 有无 / 预设作用面 / 规则单源引用。"""

    def test_fast_lane_has_no_ts_program_and_single_source_rules(self):
        text = FAST_CONFIG.read_text(encoding="utf-8")
        # 无 parserOptions.project = 不构建 TS Program（秒级契约的机械保证）；
        # 断言代码构造形态（注释文本提及 parserOptions.project 不算命中）
        assert "parserOptions: {" not in text
        assert "tsconfigRootDir" not in text
        assert "eslint-rules/rule-sets.mjs" in text  # 规则单源引用（防拷贝漂移）
        # alias 归组依赖 resolver（main.tsx 误报实证：缺 settings 时 @/ 归错组）
        assert "import-x/resolver" in text

    def test_main_config_keeps_project_with_single_source_rules(self):
        text = MAIN_CONFIG.read_text(encoding="utf-8")
        assert "parserOptions" in text
        assert "'./tsconfig.eslint.json'" in text
        assert "eslint-rules/rule-sets.mjs" in text

    def test_slow_lane_scopes_typechecked_preset_to_src(self):
        text = TYPE_CONFIG.read_text(encoding="utf-8")
        assert "recommendedTypeChecked" in text  # type-aware 升档（no-floating-promises 等）
        # 预设作用面限定 src/**（裸铺开时 project 外文件拿不到 parserServices 崩溃，exit 2 实证）
        assert "files: ['src/**/*.{ts,tsx}']" in text
        assert "eslint-rules/rule-sets.mjs" in text

    def test_rule_sets_exports_shared_sets(self):
        text = RULE_SETS.read_text(encoding="utf-8")
        for key in ("GLOBAL_IGNORES", "SRC_RULES", "PAGES_RULES", "WIDGETS_RULES", "TEST_RULES"):
            assert f"export const {key}" in text


class TestCommitFaceSemantics:
    """eslint_commit_face 提交面分流：面选择映射 / 全量退出码 / 空面直通。"""

    def test_full_mode_exits_3_without_resolving_eslint(self, monkeypatch):
        mod = _load("eslint_commit_face")
        monkeypatch.delenv(mod.gn.CHECK_SET_ENV, raising=False)

        def _boom():
            raise AssertionError("full 模式在检查集分流处就应返回，不应解析 eslint 入口")

        monkeypatch.setattr(mod, "_eslint_argv", _boom)
        assert mod.main() == mod.FULL_MODE_EXIT

    def test_select_targets_maps_faces(self, monkeypatch):
        mod = _load("eslint_commit_face")
        # 索引存在性探测统一桩为命中；暂存删除路径单独用真索引测（下方）
        monkeypatch.setattr(mod, "_git_bytes", lambda *_args: b"")
        check_set = frozenset(
            {
                "frontend/src/tracked.tsx",  # 索引面且磁盘一致 → 磁盘批
                "frontend/src/dirty.mjs",  # 未暂存改动 → stdin 面（按索引内容）
                "frontend/src/untracked.tsx",  # 未跟踪 → 跳过（不属任何提交）
                "frontend/src/gone.tsx",  # 桩下索引命中 → 磁盘批（真删除语义见下测）
                "frontend/pkg.json",  # 非 lint 扩展名 → 跳过
                "docs/x.md",  # 非 frontend 面 → 直接过滤，不进 skipped
            }
        )
        clean, stdin_face, skipped = mod.select_targets(
            check_set,
            excluded={"frontend/src/untracked.tsx"},
            dirty={"frontend/src/dirty.mjs"},
        )
        assert clean == ["src/gone.tsx", "src/tracked.tsx"]  # sorted 序
        assert stdin_face == ["src/dirty.mjs"]
        assert any("untracked" in s for s in skipped)
        # 非 lint 扩展名（pkg.json）与非 frontend 面（docs/x.md）在 skipped 之前被静默过滤
        assert not any("pkg.json" in s for s in skipped)
        assert not any("docs/x.md" in s for s in skipped)

    def test_staged_deleted_file_is_skipped_via_real_index_lookup(self):
        mod = _load("eslint_commit_face")
        clean, stdin_face, skipped = mod.select_targets(
            frozenset({"frontend/src/__definitely_not_in_index__.tsx"}), set(), set()
        )
        assert clean == []
        assert stdin_face == []
        assert any("暂存区已删除" in s for s in skipped)

    def test_empty_frontend_face_passes_without_eslint(self, tmp_path, monkeypatch):
        mod = _load("eslint_commit_face")
        cs = tmp_path / "cs.txt"
        cs.write_text("docs/a.md\nkernel/b.rs\n", encoding="utf-8")
        monkeypatch.setenv(mod.gn.CHECK_SET_ENV, str(cs))
        monkeypatch.setattr(mod, "_git_bytes", lambda *_args: b"")
        # 隔离 node/eslint 环境解析：argv 入口存在但不被消费（本用例钉的是
        # 「空 lint 面 → EXIT_CLEAN 且零进程」语义，不钉 node 安装面——
        # CI Python coverage 车道无 node，未隔离时 EXIT_FATAL 假红）。
        monkeypatch.setattr(mod, "_eslint_argv", lambda: ["node", "eslint.js"])

        def _boom(*args, **kwargs):
            raise AssertionError("无 lint 面时不应起 eslint 进程")

        monkeypatch.setattr(mod, "_run_batch", _boom)
        assert mod.main() == mod.EXIT_CLEAN


class TestSlowLaneComparator:
    """--eslint-type-file 模式：比较键 = eslint_type_errors（独立棘轮，键隔离）。"""

    def _run(self, mod, monkeypatch, tmp_path, baseline_text, artifact_text, *extra):
        baseline = tmp_path / "frontend-baseline.txt"
        baseline.write_text(baseline_text, encoding="utf-8")
        monkeypatch.setattr(mod, "BASELINE_FILE", baseline)
        artifact = tmp_path / "type_lint.out"
        artifact.write_text(artifact_text, encoding="utf-8")
        monkeypatch.setattr(
            sys, "argv", ["check_frontend_baseline.py", "--eslint-type-file", str(artifact), *extra]
        )
        return mod.main()

    def test_type_key_ratchet_red_on_increase(self, cfb, tmp_path, monkeypatch):
        # 键隔离语义双证：全量键 684 远大于当前 5（误用全量键会恒绿），
        # 类型键 4 → 5 即红——增/平两态由下一测补齐
        rc = self._run(
            cfb, monkeypatch, tmp_path,
            "vitest_failures=0\neslint_errors=684\nvitest_coverage_pct=99.20\neslint_warnings=0\neslint_type_errors=4\n",
            "✖ 5 problems (5 errors, 0 warnings)\nESLINT_EXIT=1\n",
        )
        assert rc == 1

    def test_type_key_flat_green(self, cfb, tmp_path, monkeypatch):
        rc = self._run(
            cfb, monkeypatch, tmp_path,
            "eslint_type_errors=5\nvitest_failures=0\neslint_errors=684\nvitest_coverage_pct=99.20\neslint_warnings=0\n",
            "✖ 5 problems (5 errors, 0 warnings)\nESLINT_EXIT=1\n",
        )
        assert rc == 0

    def test_type_key_missing_baseline_is_zero_tolerance(self, cfb, tmp_path, monkeypatch):
        # 无 eslint_type_errors 键 = 慢车道未校准 → fail-loud 不放行（不退化为 0 基线假绿）
        rc = self._run(
            cfb, monkeypatch, tmp_path,
            "vitest_failures=0\neslint_errors=0\nvitest_coverage_pct=99.20\n",
            "✖ 2 problems (2 errors, 0 warnings)\nESLINT_EXIT=1\n",
        )
        assert rc == 1

    def test_init_rejected_in_slow_lane_mode(self, cfb, tmp_path, monkeypatch):
        # --init 会把 type 数写进 eslint_errors 污染全量基线（write_baseline 只管三键）→ 拒绝
        baseline_text = (
            "vitest_failures=0\neslint_errors=684\nvitest_coverage_pct=99.20\n"
            "eslint_warnings=0\neslint_type_errors=5\n"
        )
        rc = self._run(
            cfb, monkeypatch, tmp_path, baseline_text,
            "✖ 5 problems (5 errors, 0 warnings)\nESLINT_EXIT=1\n", "--init",
        )
        assert rc == 1
        assert "eslint_errors=684" in (tmp_path / "frontend-baseline.txt").read_text(encoding="utf-8")
