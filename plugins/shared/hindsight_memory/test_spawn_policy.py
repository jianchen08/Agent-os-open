# @feature: FP-0.2.六 记忆检索 | @vision: V1 可进化 | @audit: T5#4 | @ci: none-local
"""spawn_policy 纯函数面单测（Q6 2026-12-11 孤儿判定收窄，token 判据）。

覆盖三要件匹配谓词（token+端口+api 模块）、三值判定（own-orphan /
foreign-hindsight / unrelated）、fail-fast 文案区分面、spawn 记录解析与截尾。
桩输入按真机结构建模：win32 上监听真身是 venv 跳板的子进程，pid/cmdline[0]
（base 解释器路径）均不可作判据，token 经 env 父子继承——本套件不含任何
pid/解释器路径判据用例（那正是 v1 被退回的致命缺陷形态）。
判定逻辑走真实实现；零 I/O 契约（不 import subprocess/psutil/socket）由 AST
静态断言执法。

防拟合：合格/不合格输入各 ≥2 组（命中/不命中 × token 不同/env 不可读/端口
不符/无 token/无 api 词元/空 cmdline），字面值配性质断言（判定值域收敛、
文案含定位信息），不硬编码期望值刷绿。

[来源: plugins/shared/hindsight_memory/spawn_policy.py]
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

from spawn_policy import (  # noqa: E402 — 插件目录入 sys.path 后裸名导入（win_job 同款约定）
    VERDICT_FOREIGN_HINDSIGHT,
    VERDICT_OWN_ORPHAN,
    VERDICT_UNRELATED,
    SpawnRecord,
    classify_port_occupant,
    fail_fast_reason,
    prune_spawn_records,
    record_matches_occupant,
)

_VERDICTS = {VERDICT_OWN_ORPHAN, VERDICT_FOREIGN_HINDSIGHT, VERDICT_UNRELATED}
_BASE_PY = "C:/Python312/python.exe"  # 真身 cmdline[0]（base 解释器，≠ venv 跳板路径）
_API_CMDLINE = [_BASE_PY, "-m", "hindsight_api.main"]


def _rec(token: str, port: int = 8420) -> SpawnRecord:
    """测试记录工厂（venv_python/spawned_at 不参与判定，恒定值）。"""
    return SpawnRecord(token=token, port=port, venv_python="C:/own/.venv-hindsight/Scripts/python.exe", spawned_at="2026-12-11T00:00:00Z")


class TestSpawnRecordParse:
    def test_from_dict_full_roundtrip(self):
        raw = {"token": "tok-abc123", "port": 8420, "venv_python": "py.exe", "spawned_at": "t1"}
        rec = SpawnRecord.from_dict(raw)
        assert rec is not None
        assert rec.token == "tok-abc123"
        assert rec.port == 8420
        assert rec.to_dict() == raw, "to_dict ↔ from_dict 全字段保真（注册表回读同形）"

    def test_from_dict_optional_fields_default(self):
        rec = SpawnRecord.from_dict({"token": "tok-x", "port": 8420})
        assert rec is not None
        assert rec.venv_python == ""
        assert rec.spawned_at == ""

    def test_from_dict_rejects_missing_or_empty_token(self):
        """token 是唯一判定键：缺失/空 → None（调用方跳过该条不抛）。"""
        assert SpawnRecord.from_dict({"port": 8420}) is None  # 缺 token
        assert SpawnRecord.from_dict({"token": "", "port": 8420}) is None  # 空 token

    def test_from_dict_rejects_legacy_pid_entries(self):
        """升级过渡期：旧形态条目（有 pid 无 token）读入即跳过=无记录。"""
        assert SpawnRecord.from_dict({"pid": 3176, "venv_python": "old.exe", "port": 8420}) is None

    def test_from_dict_rejects_bad_shapes(self):
        """port 非数 / 缺 port / port=0 → None（port 参与判定，须有效）。"""
        assert SpawnRecord.from_dict({"token": "t", "port": "abc"}) is None  # port 非数
        assert SpawnRecord.from_dict({"token": "t"}) is None  # 缺 port
        assert SpawnRecord.from_dict({"token": "t", "port": 0}) is None  # port 无效


class TestRecordMatchesOccupant:
    _OWN_TOKEN = "owntoken-aaaa1111"

    def test_full_three_requirement_match(self):
        """三要件全过（token+端口+api 模块）→ 命中。"""
        assert record_matches_occupant(_rec(self._OWN_TOKEN), _API_CMDLINE, self._OWN_TOKEN, 8420)

    def test_token_mismatch_no_match(self):
        assert not record_matches_occupant(_rec(self._OWN_TOKEN), _API_CMDLINE, "othertoken-bbbb2222", 8420)

    def test_missing_token_no_match(self):
        """占用者 env 读不到（None）→ 不命中（按未知占用者契约 fail-fast）。"""
        assert not record_matches_occupant(_rec(self._OWN_TOKEN), _API_CMDLINE, None, 8420)

    def test_port_mismatch_no_match(self):
        """token 是别的端口 spawn 的 → 与本端口占用者不命中。"""
        assert not record_matches_occupant(_rec(self._OWN_TOKEN, port=8421), _API_CMDLINE, self._OWN_TOKEN, 8420)

    def test_missing_api_token_no_match(self):
        """token+端口都对但 cmdline 无 hindsight_api.main（进程已换身）→ 纵深防御不命中。"""
        assert not record_matches_occupant(_rec(self._OWN_TOKEN), [_BASE_PY, "--serve"], self._OWN_TOKEN, 8420)

    def test_empty_cmdline_no_match(self):
        assert not record_matches_occupant(_rec(self._OWN_TOKEN), [], self._OWN_TOKEN, 8420)

    def test_match_independent_of_pid_and_interpreter_path(self):
        """判据不含 pid 与解释器路径（跳板/真身分离：pid 无关，cmdline[0] 是 base 解释器）。"""
        assert record_matches_occupant(
            _rec(self._OWN_TOKEN),
            [r"D:\完全不同\的解释器\python.exe", "-m", "hindsight_api.main"],
            self._OWN_TOKEN,
            8420,
        )


class TestClassifyPortOccupant:
    _OWN_TOKEN = "owntoken-aaaa1111"

    def test_own_orphan_when_record_hits(self):
        verdict = classify_port_occupant(_API_CMDLINE, self._OWN_TOKEN, 8420, [_rec(self._OWN_TOKEN)])
        assert verdict == VERDICT_OWN_ORPHAN

    def test_any_record_hit_suffices(self):
        """多条记录（历史 spawn 累计）任一命中即 own-orphan。"""
        records = [_rec("tok-1"), _rec(self._OWN_TOKEN), _rec("tok-3")]
        verdict = classify_port_occupant(_API_CMDLINE, self._OWN_TOKEN, 8420, records)
        assert verdict == VERDICT_OWN_ORPHAN

    def test_foreign_hindsight_when_token_differs(self):
        """hindsight-api 占用但 token 不同 → foreign-hindsight（疑似另一安装面）。"""
        verdict = classify_port_occupant(_API_CMDLINE, "othertoken-bbbb2222", 8420, [_rec(self._OWN_TOKEN)])
        assert verdict == VERDICT_FOREIGN_HINDSIGHT

    def test_foreign_hindsight_when_environ_unreadable(self):
        """env 读不到（None）但进程形态是 hindsight-api → foreign（不清，fail-fast）。"""
        verdict = classify_port_occupant(_API_CMDLINE, None, 8420, [_rec(self._OWN_TOKEN)])
        assert verdict == VERDICT_FOREIGN_HINDSIGHT

    def test_foreign_when_no_records_at_all(self):
        verdict = classify_port_occupant(_API_CMDLINE, self._OWN_TOKEN, 8420, [])
        assert verdict == VERDICT_FOREIGN_HINDSIGHT

    def test_reused_pid_without_token_classifies_by_cmdline(self):
        """PID 复用面：pid 与记录无关，只看 env token 与 cmdline 形态——无 token 的
        hindsight-api 形态复用者 → foreign 不清；无 api 词元的普通复用者 → unrelated。"""
        assert classify_port_occupant(_API_CMDLINE, None, 8420, [_rec(self._OWN_TOKEN)]) == VERDICT_FOREIGN_HINDSIGHT
        assert classify_port_occupant(["nginx"], None, 8420, [_rec(self._OWN_TOKEN)]) == VERDICT_UNRELATED

    def test_unrelated_process(self):
        verdict = classify_port_occupant(["nginx"], None, 8420, [])
        assert verdict == VERDICT_UNRELATED

    def test_unknown_occupant_empty_cmdline(self):
        """cmdline 空表（占用者信息不可得）→ unrelated（既有契约：按无关占用 fail-fast）。"""
        verdict = classify_port_occupant([], self._OWN_TOKEN, 8420, [_rec(self._OWN_TOKEN)])
        assert verdict == VERDICT_UNRELATED

    def test_verdict_domain_closed(self):
        """判定值域收敛：所有输出 ∈ 三值集合（消费方 switch 面可穷举）。"""
        inputs = [
            (_API_CMDLINE, self._OWN_TOKEN, 8420, [_rec(self._OWN_TOKEN)]),
            (_API_CMDLINE, "othertoken-bbbb2222", 8420, []),
            (_API_CMDLINE, None, 8420, []),
            (["nginx"], None, 8420, []),
            ([], self._OWN_TOKEN, 8420, []),
        ]
        for cmdline, token, port, records in inputs:
            assert classify_port_occupant(cmdline, token, port, records) in _VERDICTS


class TestFailFastReason:
    def test_foreign_reason_names_cross_install_face(self):
        """foreign 文案必须一眼点名「另一安装面」+ 定位信息（port/pid/cmdline/token 面）。"""
        msg = fail_fast_reason(VERDICT_FOREIGN_HINDSIGHT, 8420, 777, _API_CMDLINE)
        assert "另一安装面" in msg
        assert "8420" in msg
        assert "777" in msg
        assert "hindsight_api.main" in msg
        assert "token" in msg, "须点明 token 判据面（env 不可读/无记录命中同一文案）"

    def test_unrelated_reason_keeps_occupant_visibility(self):
        """unrelated 文案沿用既有契约：含 pid 与 cmdline，不静默换端口语义在场。"""
        msg = fail_fast_reason(VERDICT_UNRELATED, 8420, 999, ["nginx"])
        assert "999" in msg
        assert "nginx" in msg
        assert "fail-fast" in msg

    def test_unknown_occupant_shows_empty_cmdline(self):
        msg = fail_fast_reason(VERDICT_UNRELATED, 8420, 42, [])
        assert "42" in msg
        assert "[]" in msg


class TestPruneSpawnRecords:
    def test_keeps_latest_tail(self):
        records = [_rec(f"tok-{i:04d}") for i in range(20)]
        pruned = prune_spawn_records(records, cap=16)
        assert len(pruned) == 16
        assert [r.token for r in pruned] == [f"tok-{i:04d}" for i in range(4, 20)], "截尾保留最近写入（追加序即时间序）"

    def test_cap_above_len_unchanged(self):
        records = [_rec("tok-a"), _rec("tok-b")]
        assert prune_spawn_records(records, cap=16) == records

    def test_non_positive_cap_keeps_all(self):
        """cap 非正值防御：不改写（调用方恒传正常量，此为纯函数边界完备性）。"""
        records = [_rec("tok-a")]
        assert prune_spawn_records(records, cap=0) == records


class TestZeroIoCharter:
    def test_no_forbidden_imports(self):
        """零 I/O 契约执法：模块源码 AST 层禁 subprocess/psutil/socket 导入。"""
        source = (_PLUGIN_DIR / "spawn_policy.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        forbidden = {"subprocess", "psutil", "socket"}
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        assert not imported & forbidden, f"spawn_policy 必须保持零 I/O：禁导入 {imported & forbidden}"
