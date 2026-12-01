# @feature: FP-0.2.PACK 打包/部署 CI 门 | @ci: python-test
"""check_plugin_runtime_health.py 单测（纯逻辑层 + 注入 runner 的汇总面）。

行为契约（断输入→输出，不起真 venv 不读真日志）：
- .pth 目标解析：路径行提取，import 行/注释/空行剔除；
- editable 越界：简单路径 pth 与 finder MAPPING 两种形态，指向允许根内
  =过、指向外=红（装机 venv SDK editable 指向开发仓第三犯的执法回归）；
- venv 解释器发现：Scripts/python.exe 优先，bin/python 兜底，双缺=None；
- boot 日志签名：命中报「行号: 片段」，干净日志=空；已知设计内降级
  （isolation 合宿进程 ConfigCenter 探测必败→文件回退）豁免，「（文件回退）」
  二级失败仍命中；
- run_checks 汇总：导入金丝雀失败/editable 越界/日志签名 → failures，
  缺 venv 默认警告、--strict 升失败，runner 注入不触真解释器；
- 合宿插件（host_group 声明）跳过插件级 venv 检查（解释器随组宿主 _host），
  计入 checked.cohosted，非合宿缺 venv 仍警告。
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
pytestmark = pytest.mark.unit


def _load():
    spec = importlib.util.spec_from_file_location(
        "check_plugin_runtime_health", SCRIPTS / "check_plugin_runtime_health.py"
    )
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


mod = _load()


class TestParsePthTargets:
    def test_path_lines_extracted(self):
        text = "D:\\some\\src\n\nimport __editable___x_finder; install()\n# comment\nC:/other/src\n"
        assert mod.parse_pth_targets(text) == ["D:\\some\\src", "C:/other/src"]

    def test_empty_text_no_targets(self):
        assert mod.parse_pth_targets("") == []


class TestEditableViolations:
    def _make_site(self, tmp_path: Path, files: dict[str, str]) -> Path:
        site = tmp_path / "site-packages"
        site.mkdir(parents=True)
        for name, content in files.items():
            (site / name).write_text(content, encoding="utf-8")
        return site

    def test_outside_target_flagged(self, tmp_path: Path):
        site = self._make_site(
            tmp_path,
            {"__editable__.agentos_plugin_sdk-0.2.0.pth": "D:\\myproject\\container\\plugins\\sdk\\src\n"},
        )
        violations = mod.editable_violations(site, [tmp_path / "allowed"])
        assert len(violations) == 1
        assert "agentos_plugin_sdk" in violations[0]
        assert "myproject" in violations[0]

    def test_inside_target_passes(self, tmp_path: Path):
        inside = tmp_path / "resources" / "sdk"
        inside.mkdir(parents=True)
        site = self._make_site(tmp_path, {"__editable__.sdk-1.0.pth": f"{inside}\n"})
        assert mod.editable_violations(site, [tmp_path / "resources"]) == []

    def test_relative_line_resolved_against_site_packages(self, tmp_path: Path):
        """相对路径行（relocate 后形态）按 site-packages 解析：指向允许根内=过，
        指向根外=红——不得按 CWD 解析误报。"""
        inside = tmp_path / "resources" / "plugins" / "sdk" / "src"
        inside.mkdir(parents=True)
        relative = os.path.relpath(inside, tmp_path / "site-packages")
        site = self._make_site(tmp_path, {"__editable__.sdk-1.0.pth": f"{relative}\n"})
        assert mod.editable_violations(site, [tmp_path / "resources"]) == []

        site2 = tmp_path / "site2" / "site-packages"
        site2.mkdir(parents=True)
        escapee = os.path.relpath(tmp_path / "outside" / "src", site2)
        (site2 / "__editable__.esc-1.0.pth").write_text(f"{escapee}\n", encoding="utf-8")
        violations = mod.editable_violations(site2, [tmp_path / "resources"])
        assert len(violations) == 1

    def test_finder_mapping_target_flagged(self, tmp_path: Path):
        inside = tmp_path / "resources" / "sdk"
        inside.mkdir(parents=True)
        mapping = {"sdk": str(tmp_path / "elsewhere"), "other": str(inside)}
        site = self._make_site(
            tmp_path,
            {"__editable___sdk_1_0_finder.py": f"MAPPING = {mapping!r}\n"},
        )
        violations = mod.editable_violations(site, [tmp_path / "resources"])
        assert len(violations) == 1
        assert "finder" in violations[0]
        assert "elsewhere" in violations[0]

    def test_regular_pth_ignored(self, tmp_path: Path):
        site = self._make_site(tmp_path, {"tools.pth": "somepkg\n"})
        assert mod.editable_violations(site, [tmp_path / "allowed"]) == []

    def test_missing_site_packages_empty(self, tmp_path: Path):
        assert mod.editable_violations(tmp_path / "nope", [tmp_path]) == []


class TestFindVenvPython:
    def test_scripts_python_preferred(self, tmp_path: Path):
        (tmp_path / ".venv" / "Scripts").mkdir(parents=True)
        exe = tmp_path / ".venv" / "Scripts" / "python.exe"
        exe.write_bytes(b"")
        (tmp_path / ".venv" / "bin").mkdir(parents=True)
        bin_python = tmp_path / ".venv" / "bin" / "python"
        bin_python.write_bytes(b"")
        assert mod.find_venv_python(tmp_path) == exe

    def test_bin_python_fallback(self, tmp_path: Path):
        (tmp_path / ".venv" / "bin").mkdir(parents=True)
        bin_python = tmp_path / ".venv" / "bin" / "python"
        bin_python.write_bytes(b"")
        assert mod.find_venv_python(tmp_path) == bin_python

    def test_missing_returns_none(self, tmp_path: Path):
        assert mod.find_venv_python(tmp_path) is None


class TestScanBootLog:
    def test_hits_with_line_numbers(self):
        log = "ok line\nModuleNotFoundError: No module named 'agentos_plugin_sdk'\nanother ok\n"
        hits = mod.scan_boot_log(log)
        assert len(hits) == 1
        assert hits[0].startswith("行2:")
        assert "agentos_plugin_sdk" in hits[0]

    def test_all_default_signatures_hit(self):
        log = "x has no attribute 'Router'\n插件 venv 解释器缺失（.venv 不存在）\n"
        assert len(mod.scan_boot_log(log)) == 2

    def test_clean_log_empty(self):
        assert mod.scan_boot_log("INFO plugin loaded\nINFO boot done\n") == []

    def test_known_degradation_config_center_exempted(self):
        log = (
            "WARNING | isolation.workspace | 读取 isolation 配置失败（config_center）| error=No module named 'config'\n"
        )
        assert mod.scan_boot_log(log) == []

    def test_file_fallback_failure_still_hits(self):
        log = "WARNING | isolation.workspace | 读取 isolation 配置失败（文件回退）| error=No module named 'yaml'\n"
        hits = mod.scan_boot_log(log)
        assert len(hits) == 1
        assert "文件回退" in hits[0]


class TestRunChecks:
    def _plugins_root(self, tmp_path: Path, name: str = "llm", with_venv: bool = True) -> Path:
        root = tmp_path / "plugins"
        plugin = root / name
        plugin.mkdir(parents=True)
        (plugin / "plugin.json").write_text("{}", encoding="utf-8")
        if with_venv:
            (plugin / ".venv" / "Scripts").mkdir(parents=True)
            (plugin / ".venv" / "Scripts" / "python.exe").write_bytes(b"")
        return root

    @staticmethod
    def _runner_ok(_python, _canaries, _timeout_s=120):
        return True, ""

    def test_sdk_import_failure_reported(self, tmp_path: Path):
        root = self._plugins_root(tmp_path)
        calls: list[list[str]] = []

        def runner(_python, canaries, _timeout_s=120):
            calls.append(list(canaries))
            return False, "ModuleNotFoundError: no module named 'agentos_plugin_sdk'"

        report = mod.run_checks(root, [], [], [root], {}, False, runner=runner)
        assert report["ok"] is False
        assert any("llm" in f and "agentos_plugin_sdk" in f for f in report["failures"])
        assert calls, "runner 未被调用"
        assert calls[0] == ["import agentos_plugin_sdk"]

    def test_plugin_extra_canary_injected(self, tmp_path: Path):
        root = self._plugins_root(tmp_path, name="llm")

        def runner(_python, canaries, _timeout_s=120):
            assert canaries == ["import agentos_plugin_sdk", "import litellm"]
            return True, ""

        report = mod.run_checks(root, [], [], [root], {"llm": "litellm"}, False, runner=runner)
        assert report["ok"] is True

    def test_editable_violation_in_plugin_venv(self, tmp_path: Path):
        root = self._plugins_root(tmp_path)
        site = root / "llm" / ".venv" / "Lib" / "site-packages"
        site.mkdir(parents=True)
        (site / "__editable__.sdk-1.0.pth").write_text("D:\\myproject\\elsewhere\\src\n", encoding="utf-8")

        def runner(python, canaries, timeout_s=120):
            return True, ""

        report = mod.run_checks(root, [], [], [root], {}, False, runner=runner)
        assert report["ok"] is False
        assert any("editable 越界" in f for f in report["failures"])

    def test_missing_venv_warning_by_default_strict_upgrades(self, tmp_path: Path):
        root = self._plugins_root(tmp_path, with_venv=False)
        report = mod.run_checks(root, [], [], [root], {}, False, runner=self._runner_ok)
        assert report["ok"] is True
        assert report["warnings"], "缺 venv 应产生警告"
        assert "缺 venv" in report["warnings"][0]
        strict = mod.run_checks(root, [], [], [root], {}, True, runner=self._runner_ok)
        assert strict["ok"] is False

    def test_boot_log_signature_fails(self, tmp_path: Path):
        log = tmp_path / "kernel.log"
        log.write_text("boot...\nNo module named 'agentos_plugin_sdk'\n", encoding="utf-8")
        report = mod.run_checks(None, [], [log], [], {}, False, runner=self._runner_ok)
        assert report["ok"] is False
        assert any("boot 日志失败签名" in f for f in report["failures"])

    def test_venv_mode_checks_given_dir(self, tmp_path: Path):
        venv = tmp_path / "host" / ".venv"
        (venv / "Scripts").mkdir(parents=True)
        (venv / "Scripts" / "python.exe").write_bytes(b"")
        (venv / "Lib" / "site-packages").mkdir(parents=True)
        report = mod.run_checks(None, [venv.parent], [], [tmp_path], {}, False, runner=self._runner_ok)
        assert report["ok"] is True
        assert report["checked"]["venvs"] == 1

    def test_cohost_plugin_exempt_from_venv_checks(self, tmp_path: Path):
        root = tmp_path / "plugins"
        plugin = root / "workspace"
        plugin.mkdir(parents=True)
        (plugin / "plugin.json").write_text('{"id": "workspace_service", "host_group": "light"}', encoding="utf-8")
        report = mod.run_checks(root, [], [], [root], {}, False, runner=self._runner_ok)
        assert report["ok"] is True
        assert report["warnings"] == [], "合宿插件缺 .venv 不应告警"
        assert report["failures"] == []
        assert report["checked"]["cohosted"] == 1
        assert report["cohosted"] == ["workspace（组 light）"]

    def test_non_cohost_missing_venv_still_warns(self, tmp_path: Path):
        root = self._plugins_root(tmp_path, name="llm", with_venv=False)
        report = mod.run_checks(root, [], [], [root], {}, False, runner=self._runner_ok)
        assert report["warnings"], "非合宿缺 venv 保持警告"
        assert report["checked"]["cohosted"] == 0

    def test_corrupt_manifest_treated_as_non_cohost(self, tmp_path: Path):
        root = tmp_path / "plugins"
        plugin = root / "broken"
        plugin.mkdir(parents=True)
        (plugin / "plugin.json").write_text("{not json", encoding="utf-8")
        report = mod.run_checks(root, [], [], [root], {}, False, runner=self._runner_ok)
        assert report["warnings"], "清单不可解析按非合宿走原检查路径"


class TestProvisionWindowClassification:
    """D5 供给窗分语义（ADR 2026-11-28-plugin-uv-provision-decouple-kernel）。

    真实时间窗构造：boot 起点 07:26:06Z，签名行 +2min（窗内）/ +20min（窗外），
    与 2026-11-28 装机 boot 日志同形态（行首 ISO 时间戳）。
    """

    BOOT_LINE = "2026-11-28T07:26:06.913620Z  INFO kernel boot start\n"
    # 窗内供给期签名（boot+2min；窗 10min）
    VENV_MISSING_IN = (
        "2026-11-28T07:28:06.000000Z  WARN G2 观测失败 plugin=llm error="
        "插件 llm 的 venv 解释器缺失（.venv/Scripts/python.exe 均不存在），"
        "装机态由内核 autoprovision 重建\n"
    )
    # 窗外供给期签名（boot+20min > 窗 10min）
    VENV_MISSING_OUT = (
        "2026-11-28T07:46:06.000000Z  WARN G2 观测失败 plugin=llm error="
        "插件 llm 的 venv 解释器缺失（.venv/Scripts/python.exe 均不存在）\n"
    )
    # 供给类独有签名（不在 DEFAULT_SIGNATURES，现状不可见）
    AWAITING_IN = (
        "2026-11-28T07:27:06.000000Z  INFO plugin-state llm status=awaiting_provision 待复验\n"
    )
    AWAITING_OUT = "2026-11-28T07:47:06.000000Z  INFO plugin-state llm status=awaiting_provision\n"
    # 非供给类失败签名（恒 FAIL）
    NO_MODULE_IN = (
        "2026-11-28T07:27:12.000000Z ERROR sidecar llm ModuleNotFoundError: "
        "No module named 'agentos_plugin_sdk'\n"
    )

    def test_in_window_signature_downgraded_to_pwindow(self):
        failures, pwindow = mod.classify_boot_log(self.BOOT_LINE + self.VENV_MISSING_IN, provision_window_minutes=10)
        assert failures == []
        assert len(pwindow) == 1
        assert "行2" in pwindow[0]
        assert "venv 解释器缺失" in pwindow[0]

    def test_out_window_signature_stays_fail(self):
        failures, pwindow = mod.classify_boot_log(self.BOOT_LINE + self.VENV_MISSING_OUT, provision_window_minutes=10)
        assert pwindow == []
        assert len(failures) == 1
        assert "venv 解释器缺失" in failures[0]

    def test_awaiting_only_signature_invisible_without_window(self):
        """向后兼容：不带窗参数，供给类独有签名维持现状不可见。"""
        failures, pwindow = mod.classify_boot_log(self.BOOT_LINE + self.AWAITING_IN)
        assert not failures
        assert not pwindow
        hits = mod.scan_boot_log(self.BOOT_LINE + self.AWAITING_IN)
        assert not hits

    def test_awaiting_only_in_window_warns_out_window_fails(self):
        failures, pwindow = mod.classify_boot_log(
            self.BOOT_LINE + self.AWAITING_IN + self.AWAITING_OUT, provision_window_minutes=10
        )
        assert pwindow, "窗内 awaiting_provision 应降为 PWINDOW"
        assert "awaiting_provision" in pwindow[0]
        assert failures, "窗外 awaiting_provision 应保持 FAIL"
        assert "awaiting_provision" in failures[0]

    def test_no_module_named_not_downgradable_even_in_window(self):
        failures, pwindow = mod.classify_boot_log(self.BOOT_LINE + self.NO_MODULE_IN, provision_window_minutes=30)
        assert pwindow == []
        assert len(failures) == 1

    def test_untimestamped_provision_line_fails_conservatively(self):
        """带窗参数而签名行无时间戳可归因 → 硬 FAIL（预期窗只收可证实的窗内行）。"""
        failures, pwindow = mod.classify_boot_log(
            self.BOOT_LINE + "WARN G2 观测失败 venv 解释器缺失\n", provision_window_minutes=10
        )
        assert pwindow == []
        assert len(failures) == 1

    def test_window_param_given_but_no_timestamps_at_all_fails(self):
        failures, pwindow = mod.classify_boot_log("venv 解释器缺失（无时间戳日志）\n", provision_window_minutes=10)
        assert pwindow == []
        assert len(failures) == 1

    def test_degradation_marker_still_exempted_in_classify(self):
        log = "2026-11-28T07:28:06.000000Z WARN 读取 isolation 配置失败（config_center）error=No module named 'config'\n"
        failures, pwindow = mod.classify_boot_log(log, provision_window_minutes=10)
        assert failures == []
        assert pwindow == []

    def test_run_checks_provision_window_semantics(self, tmp_path: Path):
        in_log = tmp_path / "kernel.log.in"
        in_log.write_text(self.BOOT_LINE + self.VENV_MISSING_IN, encoding="utf-8")
        out_log = tmp_path / "kernel.log.out"
        out_log.write_text(self.BOOT_LINE + self.VENV_MISSING_OUT, encoding="utf-8")

        with_window = mod.run_checks(
            None, [], [in_log], [], {}, False, provision_window_minutes=10
        )
        assert with_window["ok"] is True
        assert with_window["failures"] == []
        assert len(with_window["provision_warnings"]) == 1
        assert "供给窗签名" in with_window["provision_warnings"][0]

        without_window = mod.run_checks(None, [], [in_log], [], {}, False)
        assert without_window["ok"] is False
        assert len(without_window["failures"]) == 1
        assert without_window["provision_warnings"] == []

        out_report = mod.run_checks(None, [], [out_log], [], {}, False, provision_window_minutes=10)
        assert out_report["ok"] is False
        assert out_report["provision_warnings"] == []

    def test_run_checks_report_shape_backward_compatible(self, tmp_path: Path):
        """不带窗参数时报告新增 provision_warnings 键恒空列表（消费方兼容）。"""
        log = tmp_path / "k.log"
        log.write_text(self.BOOT_LINE + self.VENV_MISSING_IN, encoding="utf-8")
        report = mod.run_checks(None, [], [log], [], {}, False)
        assert report["provision_warnings"] == []
        assert set(report) == {"ok", "failures", "warnings", "provision_warnings", "cohosted", "checked"}
