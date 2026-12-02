# @feature: FP-0.2.spill_guard bash 工具面 | @ci: python-coverage
"""_compact_result_data 一致性测试。

验证 result data 字段的保留策略：
- handle/output/status/exit_code 始终保留
- summary 不透传进返回体（避免与 output/warnings/errors 重复）
- warnings/errors 仅非空时保留
"""

from __future__ import annotations

import pytest
from tool import BashTool

pytestmark = pytest.mark.unit


def test_short_output_no_summary_field():
    """短输出（<10 行）不带 summary 字段。"""
    output = "line1\nline2\nline3"
    data = BashTool._compact_result_data(
        handle="bs1.x.1234",
        output=output,
        summary_obj={"warnings": [], "errors": []},
        exit_code=0,
    )

    assert data["handle"] == "bs1.x.1234"
    assert data["output"] == "line1\nline2\nline3"
    assert data["status"] == "completed"
    assert data["exit_code"] == 0
    assert "summary" not in data, "短输出不应有 summary"


def test_long_output_omits_summary_field():
    """长输出同样不透传 summary 字段（仅保留 handle/output/status/exit_code 与非空语义提取）。"""
    output = "x" * (BashTool.SHORT_OUTPUT_CHAR_THRESHOLD + 100)
    data = BashTool._compact_result_data(
        handle='bs1.y.5678',
        output=output,
        summary_obj={
            "warnings": [],
            "errors": [],
            "summary": ["[长输出]", "类型: 通用命令", "警告: 0, 错误: 0"],
        },
        exit_code=0,
    )

    assert "summary" not in data
    assert data["output"] == output


def test_empty_warnings_errors_omitted():
    """空 warnings/errors 不应出现在 data 中。"""
    data = BashTool._compact_result_data(
        handle='bs1.a.1111',
        output="x",
        summary_obj={"warnings": [], "errors": []},
        exit_code=0,
    )
    assert "warnings" not in data
    assert "errors" not in data


def test_nonempty_warnings_included():
    """非空 warnings 应保留。"""
    data = BashTool._compact_result_data(
        handle='bs1.b.2222',
        output="x",
        summary_obj={"warnings": ["caution: rm "], "errors": []},
        exit_code=0,
    )
    assert data["warnings"] == ["caution: rm "]
    assert "errors" not in data


def test_nonempty_errors_included():
    """非空 errors 应保留。"""
    data = BashTool._compact_result_data(
        handle='bs1.c.3333',
        output="x",
        summary_obj={"warnings": [], "errors": ["error: fail"]},
        exit_code=1,
    )
    assert data["errors"] == ["error: fail"]
    assert data["exit_code"] == 1


def test_none_output_handled():
    """output 为 None 时不应报错（get_output 在某些场景可能返回 None）。"""
    data = BashTool._compact_result_data(
        handle='bs1.d.4444',
        output=None,
        summary_obj={"warnings": [], "errors": []},
        exit_code=0,
    )
    assert data["output"] is None
