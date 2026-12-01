# @feature: FP-0.2.五 审批闭环 | @vision: V2 全能闭环 | @ci: python-coverage
"""审批决策契约测试（ADR 2026-10-01）：semantics 封闭枚举 + 交互错误码。

断行为：枚举成员稳定、校验函数对未知词形拒绝（fail-closed 方向）、
错误码三值齐备。枚举是 ADR 级契约——成员集合变化必须伴随 ADR 修订，
本测试即「枚举不许静默长成员」的看门断言。
"""

from __future__ import annotations

import pytest

from agentos_plugin_sdk.approval_contract import (
    InteractionErrorCode,
    OptionSemantics,
    derive_blocking,
    is_valid_semantics,
    semantics_values,
)

pytestmark = pytest.mark.unit

# ADR 2026-10-01 决策 2 拍板的封闭集合（+grant 永久/会话两轴）。
# 2026-11-12 增补（ADR 2026-10-01 附录 A）：approve_pipeline_scope /
# approve_permanent_whitelist（管道级免审批与永久白名单，设计稿 v2）。
# 新增成员 = 修订 ADR + 同步改本断言（防枚举变第二张别名表）。
_ADR_SEMANTICS = frozenset(
    {
        "approve_once",
        "approve_and_remember",
        "approve_pipeline_scope",
        "approve_permanent_whitelist",
        "deny",
        "grant_write",
        "grant_write_permanent",
        "grant_read",
        "grant_read_permanent",
        "cancel",
    }
)


def test_semantics_enum_is_exactly_the_adr_closed_set() -> None:
    """枚举成员与 ADR 拍板集合精确相等：多一个成员（未修 ADR）即红。"""
    assert semantics_values() == _ADR_SEMANTICS
    assert {s.value for s in OptionSemantics} == _ADR_SEMANTICS


@pytest.mark.parametrize(
    ("raw", "expect"),
    [
        ("approve_once", True),
        ("deny", True),
        ("grant_write_permanent", True),
        ("cancel", True),
        ("approved", False),  # 历史别名不是语义——归一前一律非法
        ("approve", False),
        ("仅本次执行", False),  # label 不是语义
        ("", False),
        ("APPROVE_ONCE", False),  # 大小写敏感（词形精确）
        (None, False),
        (123, False),
    ],
)
def test_is_valid_semantics_rejects_unknown_word_forms(raw: object, expect: bool) -> None:
    """声明校验：枚举成员放行；别名/label/空值/非字符串一律拒（fail-closed）。"""
    assert is_valid_semantics(raw) is expect


def test_interaction_error_codes_complete() -> None:
    """错误码三值齐备：超时/拒绝/取消（消费方按码分类，不再嗅探消息子串）。"""
    assert {c.value for c in InteractionErrorCode} == {
        "INTERACTION_TIMEOUT",
        "INTERACTION_DENIED",
        "INTERACTION_CANCELLED",
    }


class TestDeriveBlocking:
    """blocking 派生单点（统一交互入口 2026-12-01 用户裁定）。

    全仓唯一派生站点（SDK approval_contract.derive_blocking）的契约表：
    permission 阻塞当场作答；decision/generic/缺省入非阻塞队列；未知词形
    fail-open 到非阻塞（不得把未知分类静默升级为阻塞卡死工具调用）。
    """

    @pytest.mark.parametrize(
        ("category", "expected"),
        [
            ("permission", True),
            ("decision", False),
            ("generic", False),
            (None, False),
            ("", False),
            ("unknown_kind", False),
        ],
    )
    def test_derive_blocking_by_category(self, category: str | None, expected: bool) -> None:
        assert derive_blocking(category) is expected
