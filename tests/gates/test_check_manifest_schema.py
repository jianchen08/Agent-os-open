# @feature: FP-0.2.〇 管道引擎与插件执行模型（清单未知字段机械闸） | @ci: python-coverage
"""manifest-schema 闸自测（元任务 2026-12-10，事故样本 `96bed734c`）。

执法器 `scripts/check_manifest_schema.py`：字段集运行时解析 Rust 真源
`kernel/crates/core/src/traits/manifest.rs` 的 `PluginManifest` /
`ManifestCapabilities`（两个 `#[serde(deny_unknown_fields)]` 结构体），
不镜像不漂移。本文件锁四件事：
1. **真源解析**——真实 manifest.rs 解析出完整字段集（含事故键
   `stop_reasons` 的权威位置 capabilities）；
2. **真源 fail-closed**——deny_unknown_fields 缺失 / rename / alias /
   flatten / 括号失衡 / 最小字段集缺失，全部拒绝判定；
3. **扫描正反例**——事故形态（顶层 `stop_reasons` + 能力域 `resources`）
   必红；合法子集/全键绿；JSON 不可解析红；
4. **CLI 退出码**——红=1 / 绿=0 / 真源不可解析=2。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = str(ROOT / "scripts")
for _p in (_SCRIPTS,):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import check_manifest_schema as cms  # noqa: E402

VALID_MANIFEST: dict[str, object] = {
    "id": "fixture_one",
    "name": "夹具一",
    "version": "0.0.1",
    "plugin_type": "tool",
    "language": "python",
    "host_type": "Sidecar",
    "entry": "plugin.py",
    "capabilities": {"tools": []},
}


def _write_manifest(root: Path, plugin_dir: str, data: object) -> Path:
    path = root / plugin_dir / "plugin.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, (dict, list)):
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        path.write_text(str(data), encoding="utf-8")
    return path


def _real_fields() -> tuple[frozenset[str], frozenset[str]]:
    return cms.load_manifest_fields()


class TestTruthParsing:
    def test_real_truth_yields_full_field_sets(self) -> None:
        top, caps = _real_fields()
        assert top >= cms._TOP_INVARIANT
        assert caps >= cms._CAPS_INVARIANT
        # 事故键的权威位置在 capabilities，不在顶层（真源反证）
        assert "stop_reasons" in caps
        assert "stop_reasons" not in top

    def test_truth_rejects_missing_deny_unknown_fields(self, tmp_path: Path) -> None:
        truth = tmp_path / "manifest.rs"
        truth.write_text(
            "#[serde(default)]\npub struct PluginManifest {\n    pub id: String,\n}\n",
            encoding="utf-8",
        )
        with pytest.raises(cms.ManifestTruthError, match="deny_unknown_fields"):
            cms.load_manifest_fields(truth)

    @pytest.mark.parametrize("attr", ["rename", "alias", "flatten"])
    def test_truth_rejects_non_identity_key_mapping(self, tmp_path: Path, attr: str) -> None:
        truth = tmp_path / "manifest.rs"
        truth.write_text(
            "#[serde(deny_unknown_fields)]\n"
            "pub struct PluginManifest {\n"
            f'    #[serde({attr} = "x")]\n'
            "    pub id: String,\n"
            "    pub capabilities: ManifestCapabilities,\n"
            "}\n"
            "#[serde(deny_unknown_fields)]\n"
            "pub struct ManifestCapabilities {\n    pub tools: Vec<String>,\n}\n",
            encoding="utf-8",
        )
        with pytest.raises(cms.ManifestTruthError, match=attr):
            cms.load_manifest_fields(truth)

    def test_truth_rejects_unbalanced_body(self, tmp_path: Path) -> None:
        truth = tmp_path / "manifest.rs"
        truth.write_text(
            "#[serde(deny_unknown_fields)]\npub struct PluginManifest {\n    pub id: String,\n",
            encoding="utf-8",
        )
        # 原子逐结构体处理：PluginManifest 括号失衡先于 ManifestCapabilities 触发
        with pytest.raises(cms.ManifestTruthError, match="失衡"):
            cms.load_manifest_fields(truth)

    def test_truth_rejects_missing_invariant_field(self, tmp_path: Path) -> None:
        truth = tmp_path / "manifest.rs"
        truth.write_text(
            "#[serde(deny_unknown_fields)]\npub struct PluginManifest {\n    pub id: String,\n}\n"
            "#[serde(deny_unknown_fields)]\npub struct ManifestCapabilities {\n    pub tools: Vec<String>,\n}\n",
            encoding="utf-8",
        )
        with pytest.raises(cms.ManifestTruthError, match="最小字段集"):
            cms.load_manifest_fields(truth)


class TestScan:
    def test_valid_subset_is_green(self, tmp_path: Path) -> None:
        top, caps = _real_fields()
        _write_manifest(tmp_path, "good_one", VALID_MANIFEST)
        assert cms.scan_manifests(tmp_path, top, caps) == []

    def test_all_caps_keys_is_green(self, tmp_path: Path) -> None:
        top, caps = _real_fields()
        data = {**VALID_MANIFEST, "capabilities": {key: [] for key in sorted(caps)}}
        _write_manifest(tmp_path, "good_full", data)
        assert cms.scan_manifests(tmp_path, top, caps) == []

    def test_incident_shape_top_level_stop_reasons_is_red(self, tmp_path: Path) -> None:
        # 96bed734c 事故形态：顶层 stop_reasons（权威位置 capabilities.stop_reasons）
        top, caps = _real_fields()
        data = {**VALID_MANIFEST, "stop_reasons": ["x"]}
        _write_manifest(tmp_path, "bad_one", data)
        violations = cms.scan_manifests(tmp_path, top, caps)
        assert [v.kind for v in violations] == ["unknown_top"]
        assert "stop_reasons" in violations[0].detail

    def test_unknown_capabilities_key_is_red(self, tmp_path: Path) -> None:
        top, caps = _real_fields()
        data = {**VALID_MANIFEST, "capabilities": {"tools": [], "resources": []}}
        _write_manifest(tmp_path, "bad_two", data)
        violations = cms.scan_manifests(tmp_path, top, caps)
        assert [v.kind for v in violations] == ["unknown_cap"]
        assert "resources" in violations[0].detail

    def test_two_distinct_unknown_keys_reported_separately(self, tmp_path: Path) -> None:
        top, caps = _real_fields()
        _write_manifest(tmp_path, "bad_a", {**VALID_MANIFEST, "stop_reasons": ["x"]})
        _write_manifest(tmp_path, "bad_b", {**VALID_MANIFEST, "capabilities": {"resources": []}})
        violations = cms.scan_manifests(tmp_path, top, caps)
        kinds = sorted(v.kind for v in violations)
        assert kinds == ["unknown_cap", "unknown_top"]

    def test_invalid_json_is_red_not_crash(self, tmp_path: Path) -> None:
        top, caps = _real_fields()
        _write_manifest(tmp_path, "broken", '{"id": "x",,}')
        violations = cms.scan_manifests(tmp_path, top, caps)
        assert [v.kind for v in violations] == ["json_invalid"]

    def test_non_object_manifest_is_red(self, tmp_path: Path) -> None:
        top, caps = _real_fields()
        _write_manifest(tmp_path, "array_doc", ["not", "an", "object"])
        violations = cms.scan_manifests(tmp_path, top, caps)
        assert [v.kind for v in violations] == ["json_invalid"]

    def test_capabilities_non_object_is_red(self, tmp_path: Path) -> None:
        top, caps = _real_fields()
        _write_manifest(tmp_path, "bad_caps", {**VALID_MANIFEST, "capabilities": "tools"})
        violations = cms.scan_manifests(tmp_path, top, caps)
        assert [v.kind for v in violations] == ["json_invalid"]


class TestMainCli:
    def test_green_real_repo_exits_zero(self) -> None:
        assert cms.main([]) == 0

    def test_red_sample_exits_one_and_lists_field(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        root = tmp_path / "plugins_shared_like"
        _write_manifest(root, "bad_one", {**VALID_MANIFEST, "stop_reasons": ["x"]})
        assert cms.main(["--scan-root", str(root)]) == 1
        out = capsys.readouterr().out
        assert "stop_reasons" in out
        assert "unknown_top" in out

    def test_missing_truth_exits_two(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(cms, "MANIFEST_RS", tmp_path / "no_such_manifest.rs")
        assert cms.main([]) == 2

    def test_missing_scan_root_exits_two(self) -> None:
        assert cms.main(["--scan-root", "Z:/no_such_dir_meta_task"]) == 2
