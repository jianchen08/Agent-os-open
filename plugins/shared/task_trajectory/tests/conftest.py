"""task_trajectory 测试共享夹具：按内核 DDL 建的临时库与契约同式的 db-read 替身。

本插件只读内核库，所以夹具只建 traces 与 pipeline_state 两张表，建表语句取自
kernel/crates/engine/src/store/schema.rs（真的 SQLite 是这里唯一的外部依赖）。
db-read 替身复用共享测试基建 ``_libs.testing.db_read_fake.FakeDbRead``：真 SQL 落
临时库，按契约把 SQL 包成 ``SELECT * FROM (<sql>) AS _scoped WHERE tenant_id =
:__tenant__`` 再执行。
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import pytest

_PLUGIN_DIR = Path(__file__).resolve().parent.parent  # 插件目录（tests/ 的上一级）
for _path in (str(_PLUGIN_DIR), str(_PLUGIN_DIR.parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from _libs.testing.db_read_fake import FakeDbRead  # noqa: E402 — 共享测试基建

_REPO_ROOT = _PLUGIN_DIR.parents[2]
_SCHEMA_RS = _REPO_ROOT / "kernel" / "crates" / "engine" / "src" / "store" / "schema.rs"
T0 = 1_760_000_000_000
TENANT = "default"
OTHER_TENANT = "tenant-b"

DbRead = Callable[..., Any]
Step = tuple[str, dict[str, Any], int]


def ts(ms: int, digits: int = 9) -> str:
    """epoch 毫秒转 traces.created_at 的形态；digits 取 3、6、9。"""
    stamp = datetime.fromtimestamp(ms // 1000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{stamp}.{ms % 1000:03d}{'0' * (digits - 3)}+00:00"


def kernel_ddl(const: str) -> str:
    """取内核建表语句原文。"""
    found = re.search(
        r"\bconst\s+" + const + r"\s*:\s*&str\s*=\s*\"(.*?)\"\s*;", _SCHEMA_RS.read_text(encoding="utf-8"), re.S
    )
    assert found is not None, f"schema.rs 里找不到 const {const}: &str"
    return found.group(1).replace('\\"', '"')


class KernelDb:
    """测试自有的临时库：只建 traces 与 pipeline_state，读面不写库。"""

    T0 = T0
    ts = staticmethod(ts)

    def __init__(self, path: Path) -> None:
        # 自动提交：替身用别的连接读；同步关掉只为测试库建得快（每个用例建一次库）。
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.execute("PRAGMA synchronous = OFF")
        self.conn.executescript(kernel_ddl("TRACES_DDL") + kernel_ddl("PIPELINE_STATE_DDL"))
        self._next_seq: Counter[str] = Counter()

    def pipeline(
        self,
        pipeline_id: str,
        *,
        task_id: str | None = None,
        parent: str | None = None,
        agent_id: str = "agent/main",
        task_status: str = "completed",
        run_status: str = "completed",
        created_at_ms: int | None = None,
        tenant: str = TENANT,
    ) -> None:
        """写一个管道的标量键；传 None 的键不落。"""
        scalars: list[tuple[str, str]] = [
            ("agent.id", agent_id),
            ("task.status", task_status),
            ("run_status", run_status),
        ]
        if task_id is not None:
            scalars.append(("task.id", task_id))
        if parent is not None:
            scalars.append(("lineage.parent_pipeline_id", parent))
        if created_at_ms is not None:
            scalars.append(("task.created_at", ts(created_at_ms, 6)))
        self.conn.executemany(
            "INSERT INTO pipeline_state(pipeline_id, field_key, value, value_kind, tenant_id, updated_at) VALUES(?,?,?,?,?,?)",
            [(pipeline_id, key, value, "str", tenant, ts(T0, 3)) for key, value in scalars],
        )

    def traces(
        self, pipeline_id: str, steps: Sequence[Step], *, scale: int = 1, base: int = T0, tenant: str = TENANT
    ) -> list[tuple[int, str, int]]:
        """按 steps 顺序落 trace；每条的时刻 = 前一条 + 间隔 × scale。返回 [(seq, plugin_id, 时刻)]。"""
        laid: list[tuple[int, str, int]] = []
        moment = base
        for plugin_id, patch, gap in steps:
            moment += gap * scale
            seq = self._next_seq[pipeline_id]
            self._next_seq[pipeline_id] += 1
            self.conn.execute(
                "INSERT INTO traces(trace_id, pipeline_id, seq, plugin_id, patch_type, patch_data, tenant_id, created_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (
                    f"t_{pipeline_id}_{seq}",
                    pipeline_id,
                    seq,
                    plugin_id,
                    "set",
                    json.dumps(patch, ensure_ascii=False),
                    tenant,
                    ts(moment),
                ),
            )
            laid.append((seq, plugin_id, moment))
        return laid

    def set_run_status(self, pipeline_id: str, run_status: str, *, tenant: str = TENANT) -> None:
        self.conn.execute(
            "UPDATE pipeline_state SET value = ? WHERE pipeline_id = ? AND field_key = 'run_status' AND tenant_id = ?",
            (run_status, pipeline_id, tenant),
        )


class Harness:
    """临时库 + 按租户出 db-read 替身。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.db = KernelDb(path)

    def read(self, tenant: str = TENANT, **fake_kwargs: Any) -> tuple[DbRead, FakeDbRead]:
        """(可调用对象, 替身本体)。可调用对象形如 (face, sql, params) -> 信封，身份已绑定到 tenant。"""
        token = f"Bearer tok-{tenant}"
        fake = FakeDbRead(self.path, {token: tenant}, **fake_kwargs)
        return partial(fake.provider, authorization=token), fake

    def unmapped(self) -> DbRead:
        """没有任何身份映射的替身：契约回 403 信封（非 200）。"""
        return FakeDbRead(self.path, {}).provider


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    instance = Harness(tmp_path / "kernel.db")
    yield instance
    instance.db.conn.close()
