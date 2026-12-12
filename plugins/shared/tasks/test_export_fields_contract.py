# @feature: FP-0.2.〇 管道引擎与插件执行模型 | @ci: python-coverage
"""生产 tasks manifest 出口声明契约锁（lineage.origin_session_id 漏声明修复）。

断链实况（2026-12-11，KE-6 裁决）：``0bde65c20``（2026-08-28 出口声明化）把
lineage 键迁出内核基线时只声明进了 Rust 测试 manifest，生产
``tasks/plugin.json`` 的 ``export_fields`` 漏了 lineage 键——前端三处消费面
（PipelineManagerFilterBar 会话筛选 / PipelineManagerEntryOpen 归属会话判定 /
pipelineNavigator 归属提示）从声明化起读 ``lineage.origin_session_id`` 恒空。

本测试用与内核 ``ExportFields::contains``（api/routes.rs）同一套判定——精确键
命中，或 ``前缀.*`` 去尾星后 ``starts_with`` 覆盖——锁生产 manifest：正面键必须
被出口集覆盖；另给前缀正对照与声明外负对照防判定退化成 ``in list`` 字面断言
（真值漂移时报假绿）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_DIR = Path(__file__).resolve().parent
_MANIFEST_PATH = _DIR / "plugin.json"


def _export_fields() -> list[str]:
    manifest = json.loads(_MANIFEST_PATH.read_text(encoding="utf-8"))
    return list(manifest.get("export_fields") or [])


def _covers(export_fields: list[str], key: str) -> bool:
    """与内核 ``ExportFields::contains`` 同构的出口覆盖判定。"""
    for declared in export_fields:
        if declared.endswith(".*"):
            if key.startswith(declared[: -len(".*")]):
                return True
        elif declared == key:
            return True
    return False


class TestTasksExportFieldsContract:
    def test_production_manifest_is_tasks_service(self) -> None:
        """绑定生产文件本体（防测试读到副本/漂移件）。"""
        manifest = json.loads(_MANIFEST_PATH.read_text(encoding="utf-8"))
        assert manifest.get("id") == "task_service"

    def test_lineage_origin_session_id_covered_by_export_fields(self) -> None:
        """正面：前端消费键被出口集覆盖（漏声明即前端三处消费面读空）。"""
        assert _covers(_export_fields(), "lineage.origin_session_id")

    def test_prefix_wildcard_declaration_covers_children(self) -> None:
        """正对照：``task.owned.*`` 通配覆盖其子键——判定面真的实现了前缀
        覆盖，不是只剩精确命中。"""
        assert _covers(_export_fields(), "task.owned.p1.status")

    def test_undeclared_keys_not_covered(self) -> None:
        """负对照：声明外键不被覆盖（含前端不消费的其余 lineage 键——按
        2026-12-11 裁定保持最小声明面，只声明前端实际消费的一键）。"""
        export = _export_fields()
        assert not _covers(export, "lineage.root")
        assert not _covers(export, "lineage.parent_pipeline_id")
        assert not _covers(export, "no.such.key")
