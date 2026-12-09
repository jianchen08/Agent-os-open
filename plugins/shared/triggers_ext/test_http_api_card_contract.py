# @feature: FP-0.2.二 内部模块 manifest 化 | @vision: V3 可嵌入 | @ci: python-coverage
"""回归：触发器卡片化改造的后端契约（列表卡片化 / 排序 / 编辑子页面）。

契约（http_api.py，与前端 triggers_card_list widget 锁步）：

- 列表条目携带派生字段 ``next_fire_time``（ISO 串或 None）——卡片「下次触发」
  展示与排序消费同源；推导规则与 TriggerManager 到期检查一致：
  delay = register_time + delay_seconds；schedule = scheduled_at；
  interval = (last_fire_time ?? register_time) + interval_seconds；
  event/condition 无可推导时刻 → None。
- 列表接口支持 ``sort`` / ``order`` 查询参数：sort 白名单
  (next_fire_time/name/status/trigger_type/fire_count)，order ∈ (asc, desc)；
  非法值 400（fail-visible）；Null 值垫底（任何方向都不排最前）；
  缺省 = next_fire_time asc（管理面主诉求：马上要触发的排前面）。
- PUT /triggers/{id} 编辑扩展：name/message/pipeline_id/delay_seconds/
  schedule_time/interval/event_type/condition/max_count/max_time 可改——
  编辑子页面保存通道；interval/max_time 走 parse_duration 解析（非法 400）；
  schedule_time 走 ISO 解析（非法 400）；message 空串拒绝（触发注入需要非空）；
  trigger_type 不可改（卡片类型只读）；越权 403 语义不变。

测试走 handle_http_dispatch 端到端（同 test_http_api_ownership 风格），
触发器经 TriggerManager 单例直接播种。
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent  # plugins/shared/triggers_ext/
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

from triggers.types import TriggerConfig, TriggerStatus, TriggerType  # noqa: E402


def _load_module(mod_name: str, filename: str) -> Any:
    """按唯一模块名装载插件内模块（逐出同名裸名缓存，防跨插件串扰）。"""
    import importlib.util

    here = str(_PLUGIN_DIR)
    while here in sys.path:
        sys.path.remove(here)
    sys.path.insert(0, here)
    if mod_name in sys.modules:
        del sys.modules[mod_name]
    for bare in ("tool", "http_api", "server"):
        sys.modules.pop(bare, None)
    spec = importlib.util.spec_from_file_location(mod_name, _PLUGIN_DIR / filename)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _decode_http(result: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """解包 http.handle ToolExecutionResult 信封 → (status, json_body)。"""
    assert result["success"], f"协议错误信封必须 success:true：{result}"
    resp = result["data"]
    body = base64.b64decode(resp["body"]).decode("utf-8")
    return resp["status"], json.loads(body)


def _h(tenant: str = "t-a", user: str = "u-a", role: str = "user") -> dict[str, str]:
    return {"x-agentos-tenant": tenant, "x-agentos-user": user, "x-agentos-role": role}


@pytest.fixture
def api() -> Any:
    """装载 http_api 模块 + 清场触发器单例注册表（进程内共享，逐测试隔离）。"""
    module = _load_module("triggers_ext_http_api_card", "http_api.py")
    mgr = module.get_trigger_manager()
    mgr._triggers.clear()
    yield module
    mgr._triggers.clear()


def _seed(
    module: Any,
    trigger_id: str,
    *,
    trigger_type: TriggerType = TriggerType.EVENT,
    name: str = "",
    register_time: str | None = None,
    last_fire_time: str | None = None,
    scheduled_at: datetime.datetime | None = None,
    delay_seconds: float = 0.0,
    interval_seconds: float = 0.0,
    fire_count: int = 0,
    status: TriggerStatus = TriggerStatus.ACTIVE,
    message: str = "seed",
    user_id: str | None = "u-a",
    tenant_id: str | None = "t-a",
) -> TriggerConfig:
    """播种触发器（EVENT 类型默认 + 无事件名：测试窗口零触发）。"""
    cfg = TriggerConfig(
        trigger_id=trigger_id,
        name=name or f"seed-{trigger_id}",
        trigger_type=trigger_type,
        event_name="no_such_event_in_unit_test",
        max_fires=5,
        message=message,
        pipeline_id=f"pipe-{trigger_id}",
        delay_seconds=delay_seconds,
        interval_seconds=interval_seconds,
        scheduled_at=scheduled_at,
        fire_count=fire_count,
    )
    cfg.metadata = {}
    if user_id is not None:
        cfg.metadata["user_id"] = user_id
    if tenant_id is not None:
        cfg.metadata["tenant_id"] = tenant_id
    if register_time is not None:
        cfg.metadata["register_time"] = register_time
    if last_fire_time is not None:
        cfg.metadata["last_fire_time"] = last_fire_time
    mgr = module.get_trigger_manager()
    mgr.register(cfg)
    if status is not TriggerStatus.ACTIVE:
        cfg.status = status
    return cfg


def _dispatch(
    module: Any,
    method: str,
    suffix: str,
    headers: dict[str, str] | None = None,
    raw_body: str = "",
    query: dict[str, str] | None = None,
) -> dict[str, Any]:
    """http.handle 分发入口（端到端路径）。"""
    return _run(
        module.handle_http_dispatch(
            f"{module.PREFIX}{suffix}", method, raw_body, query or {}, headers or {}
        )
    )


def _get_json(module: Any, suffix: str, headers: dict[str, str] | None = None, query: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    return _decode_http(_dispatch(module, "GET", suffix, headers, query=query))


def _put_json(module: Any, suffix: str, body: dict[str, Any], headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    raw = json.dumps(body, ensure_ascii=False)
    return _decode_http(_dispatch(module, "PUT", suffix, headers, raw_body=raw))


class TestNextFireTimeField:
    """列表条目派生字段 next_fire_time（卡片展示与排序同源）。"""

    def test_interval_next_fire_from_last_fire(self, api: Any) -> None:
        """interval：已触发过（fire_count>0 且有 last_fire_time）→ last_fire + interval。

        与 manager._check_interval 同规则：fire_count==0 时基准回落 register_time。
        """
        _seed(
            api, "trigger_interval_abcdef123456",
            trigger_type=TriggerType.INTERVAL,
            register_time="2026-12-01T00:00:00+00:00",
            last_fire_time="2026-12-04T00:00:00+00:00",
            interval_seconds=1800,
            fire_count=1,
        )
        _, body = _get_json(api, "", _h())
        assert body["items"][0]["next_fire_time"] == "2026-12-04T00:30:00+00:00"

    def test_interval_next_fire_first_from_register(self, api: Any) -> None:
        """interval：未触发过 → register_time + interval_seconds（首触发基准）。"""
        _seed(
            api, "trigger_interval_abcdef123457",
            trigger_type=TriggerType.INTERVAL,
            register_time="2026-12-01T00:00:00+00:00",
            interval_seconds=3600,
        )
        _, body = _get_json(api, "", _h())
        assert body["items"][0]["next_fire_time"] == "2026-12-01T01:00:00+00:00"

    def test_delay_next_fire_from_register(self, api: Any) -> None:
        """delay：register_time + delay_seconds。"""
        _seed(
            api, "trigger_delay_abcdef123456",
            trigger_type=TriggerType.DELAY,
            register_time="2026-12-01T00:00:00+00:00",
            delay_seconds=300,
        )
        _, body = _get_json(api, "", _h())
        assert body["items"][0]["next_fire_time"] == "2026-12-01T00:05:00+00:00"

    def test_scheduled_next_fire_is_scheduled_at(self, api: Any) -> None:
        """schedule：next_fire_time = scheduled_at 原值（ISO）。"""
        _seed(
            api, "trigger_schedule_abcdef1234",
            trigger_type=TriggerType.SCHEDULED,
            scheduled_at=datetime.datetime(2026, 12, 25, 8, 0, tzinfo=datetime.UTC),
        )
        _, body = _get_json(api, "", _h())
        assert body["items"][0]["next_fire_time"] == "2026-12-25T08:00:00+00:00"

    def test_event_condition_next_fire_null(self, api: Any) -> None:
        """event/condition：无可推导时刻 → None（不虚报时间）。"""
        _seed(api, "trigger_event_abcdef123456")
        _seed(api, "trigger_condition_abcdef12", trigger_type=TriggerType.CONDITION)
        _, body = _get_json(api, "", _h())
        by_id = {i["trigger_id"]: i for i in body["items"]}
        assert by_id["trigger_event_abcdef123456"]["next_fire_time"] is None
        assert by_id["trigger_condition_abcdef12"]["next_fire_time"] is None

    def test_bad_register_time_yields_null_not_500(self, api: Any) -> None:
        """metadata.register_time 损坏（非 ISO）→ 派生失败落 None，列表不炸。"""
        _seed(
            api, "trigger_interval_abcdef123458",
            trigger_type=TriggerType.INTERVAL,
            register_time="not-a-timestamp",
            interval_seconds=60,
        )
        _, body = _get_json(api, "", _h())
        assert body["items"][0]["next_fire_time"] is None


class TestListSort:
    """GET /triggers 的 sort/order 参数（后端排序，白名单 + Null 垫底）。"""

    def test_default_sort_by_next_fire_time_asc(self, api: Any) -> None:
        """缺省排序 = next_fire_time asc：有时刻的按先后，None 垫底。"""
        _seed(api, "trigger_event_aaaaaaaaaa", register_time=None)  # None 垫底
        _seed(
            api, "trigger_interval_aaaaaaaab",
            trigger_type=TriggerType.INTERVAL,
            register_time="2026-12-01T00:00:00+00:00",
            interval_seconds=86400,  # 12-02
        )
        _seed(
            api, "trigger_schedule_aaaaaaaac",
            trigger_type=TriggerType.SCHEDULED,
            scheduled_at=datetime.datetime(2026, 12, 3, 0, 0, tzinfo=datetime.UTC),
        )
        _seed(
            api, "trigger_interval_aaaaaaaad",
            trigger_type=TriggerType.INTERVAL,
            register_time="2026-12-01T00:00:00+00:00",
            interval_seconds=3600,  # 12-01T01
        )
        _, body = _get_json(api, "", _h())
        ids = [i["trigger_id"] for i in body["items"]]
        assert ids == [
            "trigger_interval_aaaaaaaad",  # 12-01T01
            "trigger_interval_aaaaaaaab",  # 12-02
            "trigger_schedule_aaaaaaaac",  # 12-03
            "trigger_event_aaaaaaaaaa",  # None 垫底
        ]

    def test_sort_by_name_desc(self, api: Any) -> None:
        """显式 sort=name&order=desc 生效（多组有区分度输入）。"""
        _seed(api, "trigger_event_aaaaaaaaaa", name="甲")
        _seed(api, "trigger_event_aaaaaaaaab", name="乙")
        _seed(api, "trigger_event_aaaaaaaaac", name="丙")
        _, body = _get_json(api, "", _h(), query={"sort": "name", "order": "desc"})
        assert [i["name"] for i in body["items"]] == ["甲", "乙", "丙"]

    def test_sort_by_fire_count_desc(self, api: Any) -> None:
        """数值排序：fire_count desc 数值序非字典序。"""
        _seed(api, "trigger_event_aaaaaaaaaa", fire_count=2)
        _seed(api, "trigger_event_aaaaaaaaab", fire_count=10)
        _seed(api, "trigger_event_aaaaaaaaac", fire_count=1)
        _, body = _get_json(api, "", _h(), query={"sort": "fire_count", "order": "desc"})
        assert [i["fire_count"] for i in body["items"]] == [10, 2, 1]

    def test_null_values_last_regardless_of_direction(self, api: Any) -> None:
        """Null 垫底对任何方向成立：next_fire_time desc 时 None 仍在最后。"""
        _seed(api, "trigger_event_aaaaaaaaaa")  # None
        _seed(
            api, "trigger_interval_aaaaaaaab",
            trigger_type=TriggerType.INTERVAL,
            register_time="2026-12-01T00:00:00+00:00",
            interval_seconds=3600,
        )
        _, body = _get_json(api, "", _h(), query={"sort": "next_fire_time", "order": "desc"})
        ids = [i["trigger_id"] for i in body["items"]]
        assert ids == ["trigger_interval_aaaaaaaab", "trigger_event_aaaaaaaaaa"]

    def test_invalid_sort_param_rejected_400(self, api: Any) -> None:
        """非法 sort（不在白名单）→ 400 fail-visible，不静默回缺省。"""
        _seed(api, "trigger_event_aaaaaaaaaa")
        status, _ = _get_json(api, "", _h(), query={"sort": "message; drop table"})
        assert status == 400

    def test_invalid_order_param_rejected_400(self, api: Any) -> None:
        """非法 order（非 asc/desc）→ 400。"""
        _seed(api, "trigger_event_aaaaaaaaaa")
        status, _ = _get_json(api, "", _h(), query={"sort": "name", "order": "sideways"})
        assert status == 400

    def test_sort_scoped_to_visible_set(self, api: Any) -> None:
        """排序只作用于可见集（归属过滤先于排序，不因排序扩大可见面）。"""
        _seed(api, "trigger_event_aaaaaaaaaa", user_id="u-a", tenant_id="t-a", name="甲")
        _seed(api, "trigger_event_aaaaaaaaab", user_id="u-b", tenant_id="t-b", name="乙")
        _, body = _get_json(api, "", _h(tenant="t-a", user="u-a"), query={"sort": "name", "order": "desc"})
        assert [i["name"] for i in body["items"]] == ["甲"]


class TestUpdateEditFields:
    """PUT /triggers/{id} 编辑扩展（编辑子页面保存通道）。"""

    def test_update_message_and_name(self, api: Any) -> None:
        _seed(api, "trigger_event_abcdef123456", message="旧消息")
        status, body = _put_json(
            api, "/trigger_event_abcdef123456",
            {"message": "新消息", "name": "新名字"},
            _h(),
        )
        assert status == 200
        assert body["trigger"]["message"] == "新消息"
        assert body["trigger"]["name"] == "新名字"

    def test_update_interval_string_parsed(self, api: Any) -> None:
        """interval="90m" → interval_seconds=5400（parse_duration 复用）。"""
        cfg = _seed(
            api, "trigger_interval_abcdef123456",
            trigger_type=TriggerType.INTERVAL,
            interval_seconds=1800,
        )
        status, body = _put_json(
            api, "/trigger_interval_abcdef123456", {"interval": "90m"}, _h()
        )
        assert status == 200
        assert body["trigger"]["interval_seconds"] == 5400
        mgr = api.get_trigger_manager()
        assert mgr.get("trigger_interval_abcdef123456") is cfg  # 同对象直改

    def test_update_schedule_time_parsed_to_utc(self, api: Any) -> None:
        """schedule_time ISO 串 → scheduled_at（naive 按本地时区归一 UTC）。"""
        _seed(api, "trigger_schedule_abcdef1234", trigger_type=TriggerType.SCHEDULED)
        status, body = _put_json(
            api, "/trigger_schedule_abcdef1234",
            {"schedule_time": "2026-12-25T18:00:00"},
            _h(),
        )
        assert status == 200
        assert body["trigger"]["scheduled_at"] is not None
        assert "2026-12-25" in body["trigger"]["scheduled_at"]

    def test_update_max_count_maps_max_fires(self, api: Any) -> None:
        """max_count（表单字段名）→ max_fires（数据字段）。"""
        _seed(api, "trigger_event_abcdef123456")
        status, body = _put_json(
            api, "/trigger_event_abcdef123456", {"max_count": 99}, _h()
        )
        assert status == 200
        assert body["trigger"]["max_fires"] == 99

    def test_update_max_time_parsed(self, api: Any) -> None:
        """max_time="2h" → max_time_seconds=7200。"""
        _seed(api, "trigger_event_abcdef123456")
        status, body = _put_json(
            api, "/trigger_event_abcdef123456", {"max_time": "2h"}, _h()
        )
        assert status == 200
        assert body["trigger"]["max_time_seconds"] == 7200.0

    def test_update_event_type_maps_event_name(self, api: Any) -> None:
        """event_type（表单字段名）→ event_name（数据字段）。"""
        _seed(api, "trigger_event_abcdef123456")
        status, body = _put_json(
            api, "/trigger_event_abcdef123456", {"event_type": "task_done"}, _h()
        )
        assert status == 200
        assert body["trigger"]["event_name"] == "task_done"

    def test_update_condition_maps_expression(self, api: Any) -> None:
        """condition（表单字段名）→ condition_expression（数据字段）。"""
        _seed(api, "trigger_condition_abcdef12", trigger_type=TriggerType.CONDITION)
        status, body = _put_json(
            api, "/trigger_condition_abcdef12",
            {"condition": "task.status == 'done'"},
            _h(),
        )
        assert status == 200
        assert body["trigger"]["condition_expression"] == "task.status == 'done'"

    def test_update_delay_seconds(self, api: Any) -> None:
        _seed(
            api, "trigger_delay_abcdef123456",
            trigger_type=TriggerType.DELAY, delay_seconds=300,
        )
        status, body = _put_json(
            api, "/trigger_delay_abcdef123456", {"delay_seconds": 600}, _h()
        )
        assert status == 200
        assert body["trigger"]["delay_seconds"] == 600.0

    def test_update_pipeline_id(self, api: Any) -> None:
        _seed(api, "trigger_event_abcdef123456")
        status, body = _put_json(
            api, "/trigger_event_abcdef123456", {"pipeline_id": "pipe-new"}, _h()
        )
        assert status == 200
        assert body["trigger"]["pipeline_id"] == "pipe-new"

    def test_update_empty_message_rejected_400(self, api: Any) -> None:
        """message 空串拒绝（触发注入需要非空消息，400 不静默收编）。"""
        _seed(api, "trigger_event_abcdef123456", message="旧消息")
        status, _ = _put_json(api, "/trigger_event_abcdef123456", {"message": ""}, _h())
        assert status == 400

    def test_update_invalid_interval_rejected_400(self, api: Any) -> None:
        """interval 非法串 → 400（parse_duration ValueError 翻译为协议错误）。"""
        _seed(
            api, "trigger_interval_abcdef123456",
            trigger_type=TriggerType.INTERVAL, interval_seconds=1800,
        )
        status, _ = _put_json(
            api, "/trigger_interval_abcdef123456", {"interval": "abc"}, _h()
        )
        assert status == 400

    def test_update_invalid_schedule_time_rejected_400(self, api: Any) -> None:
        _seed(api, "trigger_schedule_abcdef1234", trigger_type=TriggerType.SCHEDULED)
        status, _ = _put_json(
            api, "/trigger_schedule_abcdef1234", {"schedule_time": "not-a-time"}, _h()
        )
        assert status == 400

    def test_update_trigger_type_not_editable(self, api: Any) -> None:
        """trigger_type 不可改（卡片类型只读）：入参被忽略，类型保持原值。"""
        _seed(api, "trigger_event_abcdef123456", trigger_type=TriggerType.EVENT)
        status, body = _put_json(
            api, "/trigger_event_abcdef123456", {"trigger_type": "interval"}, _h()
        )
        assert status == 200
        assert body["trigger"]["trigger_type"] == "event"

    def test_update_unknown_id_404(self, api: Any) -> None:
        result = _dispatch(api, "PUT", "/trigger_event_nonexistent00", _h(), json.dumps({"name": "x"}))
        assert result["success"] is False  # 既有 404 走 success:false 信封

    def test_update_non_owner_403(self, api: Any) -> None:
        """越权语义不变（非属主且非 admin 403）。"""
        _seed(api, "trigger_event_abcdef123456", user_id="u-a", tenant_id="t-a")
        status, body = _put_json(
            api, "/trigger_event_abcdef123456",
            {"name": "越权改名"},
            _h(tenant="t-b", user="u-b"),
        )
        assert status == 403
        err = body.get("error")
        err_msg = err.get("message", "") if isinstance(err, dict) else str(err)
        assert "无权" in err_msg

    def test_update_persists_to_storage(self, api: Any) -> None:
        """编辑后 persist（重拉数据落库证据：manager 内对象与返回体一致）。"""
        cfg = _seed(api, "trigger_event_abcdef123456", message="旧")
        _put_json(api, "/trigger_event_abcdef123456", {"message": "新"}, _h())
        assert cfg.message == "新"
