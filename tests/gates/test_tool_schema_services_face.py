# @feature: FP-0.2.二 工具 schema 契约对齐 | @ci: python-coverage
"""tool-schema-contract 闸 2026-12-04 三补盲回归锁（工单 4ae21449 isolation 事故）。

盲区真源：内核 G2 经 ``declared_with_services`` 把 ``capabilities.services``
并入对照集（verify.rs），本闸此前只收 tools 面——isolation.create_env 服务
声明漂移（829d1018e 改码未随迁声明）带病进包两周，装机 G2 复验才炸。
同刀补第三种锚形态：位置注册 ``plugin.register_tool(<"name">, <schema>,
handler, desc)``（SDK plugin.py L73；builtin_tools/file_viewer_table 批量
使用）——无关键字 name=，此前对本闸不可见。

行为契约（断输入→输出，不钉实现）：
- services 声明面结构性漂移（缺 required / 多属性）→ VIOLATION 红（内核
  SchemaMismatch 拒注册）；
- services 声明面仅 description/title 文本差异 → NOTE 留痕不阻断（内核
  DescriptiveDrift 只记录不拒绝，ADR 2026-11-18-g2-tiered-drift-severity；
  剥键口径与 verify.rs hard_contract_view 同构，数组序差属硬契约）；
- register_tool 位置形态的 Name 引用 schema 进比对面（漂移红 / 对齐绿）；
- ``--plugin`` 过滤：开发期单插件随手验，无命中 fail-closed exit 2。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import check_tool_schema_contracts as ctsc  # noqa: E402

pytestmark = pytest.mark.unit

_MANIFEST_ID = "svc_probe"

_SVC_SCHEMA = {
    "type": "object",
    "properties": {"task_id": {"type": "string"}},
    "required": ["task_id"],
}
# 漂移面 A（结构性）：代码面缺 required——内核 SchemaMismatch，必拒
_SVC_SCHEMA_HARD_DRIFT = {
    "type": "object",
    "properties": {"task_id": {"type": "string"}},
}
# 漂移面 B（描述性）：仅 description 文本差异——内核 DescriptiveDrift，不拒
_SVC_SCHEMA_SOFT_DRIFT = {
    "type": "object",
    "properties": {"task_id": {"type": "string", "description": "任务标识"}},
    "required": ["task_id"],
}


def _make_plugin(root: Path, *, manifest_schema: dict, code_schema: dict) -> Path:
    """迷你插件：manifest services 声明 + register_tool 位置注册同名服务。"""
    pdir = root / "shared" / _MANIFEST_ID
    pdir.mkdir(parents=True)
    manifest = {
        "id": _MANIFEST_ID,
        "capabilities": {
            "tools": [],
            "services": [
                {"name": "svc.create", "input_schema": manifest_schema, "type": "object"}
            ],
        },
    }
    (pdir / "plugin.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    (pdir / "server.py").write_text(
        f'_SVC_SCHEMA = {json.dumps(code_schema)}\n\n'
        'def create_plugin():\n'
        '    plugin.register_tool("svc.create", _SVC_SCHEMA, lambda **k: {}, "探针")\n'
        '    return plugin\n',
        encoding="utf-8",
    )
    return root


def _run_gate(scan_root: Path, *extra: str) -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_tool_schema_contracts.py"),
         "--scan-root", str(scan_root), *extra],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    return proc.returncode, proc.stdout + proc.stderr


class TestServicesFace:
    """services 声明面进比对面：结构性红 / 描述性 NOTE。"""

    def test_hard_drift_red(self, tmp_path):
        root = _make_plugin(
            tmp_path, manifest_schema=_SVC_SCHEMA, code_schema=_SVC_SCHEMA_HARD_DRIFT
        )
        rc, out = _run_gate(root)
        assert rc == 1, "services 结构性漂移（缺 required）必须 exit 1"
        assert f"VIOLATION: plugin={_MANIFEST_ID} svc.create 双源漂移" in out, "机器归因行必须现形"
        assert "services 声明面" in out, "必须标注漂移在 services 声明面"

    def test_soft_drift_note_not_blocking(self, tmp_path):
        root = _make_plugin(
            tmp_path, manifest_schema=_SVC_SCHEMA_SOFT_DRIFT, code_schema=_SVC_SCHEMA
        )
        rc, out = _run_gate(root)
        assert rc == 0, f"description 文本差异不得阻断（内核软漂移只记录不拒绝）：{out}"
        assert "NOTE:" in out, "软漂移必须 NOTE 留痕（禁静默）"
        assert "描述性漂移" in out, "NOTE 行必须标注漂移类型"
        assert "descriptive_notes=1" in out

    def test_aligned_green(self, tmp_path):
        root = _make_plugin(tmp_path, manifest_schema=_SVC_SCHEMA, code_schema=_SVC_SCHEMA)
        rc, out = _run_gate(root)
        assert rc == 0, f"两面全等不得误红：{out}"
        assert "violations=0" in out
        assert "descriptive_notes=0" in out


class TestRegisterToolPositionalForm:
    """位置注册形态（SDK plugin.py L73）进锚提取面。"""

    def test_name_ref_resolved(self, tmp_path):
        pdir = tmp_path / "shared" / _MANIFEST_ID
        pdir.mkdir(parents=True)
        (pdir / "server.py").write_text(
            f'_S = {json.dumps(_SVC_SCHEMA)}\n\n'
            'def create_plugin():\n'
            '    plugin.register_tool("svc.create", _S, lambda **k: {}, "探针")\n',
            encoding="utf-8",
        )
        schemas, skipped = ctsc._inline_tool_schemas(pdir)
        assert schemas.get("svc.create") == _SVC_SCHEMA, "位置形态 Name 引用必须被提取"
        assert skipped == 0

    def test_dynamic_schema_counted(self, tmp_path):
        pdir = tmp_path / "shared" / _MANIFEST_ID
        pdir.mkdir(parents=True)
        (pdir / "server.py").write_text(
            'def _build():\n'
            f'    return {json.dumps(_SVC_SCHEMA)}\n\n'
            'def create_plugin():\n'
            '    plugin.register_tool("svc.create", _build(), lambda **k: {}, "探针")\n',
            encoding="utf-8",
        )
        schemas, skipped = ctsc._inline_tool_schemas(pdir)
        assert "svc.create" not in schemas, "动态构造不可静态提取，不得入比对面"
        assert skipped == 1, "不可执法锚必须计数留痕（禁静默）"


class TestPluginFilter:
    """--plugin 开发期单插件过滤：只扫命中目录；无命中 fail-closed。"""

    def test_filter_scans_only_target(self, tmp_path):
        _make_plugin(tmp_path, manifest_schema=_SVC_SCHEMA, code_schema=_SVC_SCHEMA)
        other = tmp_path / "shared" / "other_probe"
        other.mkdir()
        (other / "plugin.json").write_text(
            json.dumps({"id": "other_probe", "capabilities": {"tools": [], "services": []}}),
            encoding="utf-8",
        )
        rc, out = _run_gate(tmp_path, "--plugin", _MANIFEST_ID)
        assert rc == 0
        assert "plugins=1" in out, "过滤后只扫命中插件"

    def test_filter_no_hit_fail_closed(self, tmp_path):
        _make_plugin(tmp_path, manifest_schema=_SVC_SCHEMA, code_schema=_SVC_SCHEMA)
        rc, out = _run_gate(tmp_path, "--plugin", "no_such_plugin")
        assert rc == 2, "过滤无命中必须 fail-closed（防误判空扫为绿）"
