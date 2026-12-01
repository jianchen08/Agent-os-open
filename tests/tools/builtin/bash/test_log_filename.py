# @feature: FP-0.2.spill_guard bash 工具面 | @ci: python-coverage
"""日志文件名的命令身份测试（ADR 2026-11-25）。

旧契约「文件名固定为 bash_<pid>.log，read_log 凭 pid 即可定位」已退役：宿主 pid
会被复用，只凭 pid 派生会让先后两条命令共写同一个文件。现行契约：文件名 =
bash_<宿主pid>_<run_id>.log，run_id 是每条命令独占新建日志时分配的全局唯一身份。
"""

from __future__ import annotations

import pytest
from agentos_plugin_sdk.process_runtime import ProcessManager

pytestmark = pytest.mark.unit


def test_filename_carries_pid_and_command_identity(tmp_path):
    """文件名 = bash_<pid>_<run_id>.log：pid 前缀可读，命令身份在文件名里（可定位）。"""
    pm = ProcessManager(log_dir=tmp_path / "logs")
    name = pm._log_filename(12345, "run-abc")
    assert name == "bash_12345_run-abc.log"


def test_same_pid_different_command_identity_different_files(tmp_path):
    """复用同一 pid 的两条命令必须得到不同文件名（身份只靠 run_id 区分）。"""
    pm = ProcessManager(log_dir=tmp_path / "logs")
    first = pm._log_filename(100, "run-1")
    second = pm._log_filename(100, "run-2")
    assert first != second, "同 pid 两条命令共用一个日志文件名"
    # 不同 pid 亦不同（pid 前缀仍参与文件名）
    assert pm._log_filename(100, "run-1") != pm._log_filename(200, "run-1")


def test_filename_cannot_be_derived_from_pid_alone(tmp_path):
    """性质：仅凭 pid 推不出文件名——两条命令 pid 相同而文件名不同。

    旧契约下文件名只由 pid 决定（与命令无关），这正是输出串扰的根源；现行
    契约下决定文件名的是命令身份，同 pid 的两条命令各自独占一份日志。
    """
    pm = ProcessManager(log_dir=tmp_path / "logs")
    name_a = pm._log_filename(999, "run-a")
    name_b = pm._log_filename(999, "run-b")
    assert name_a != name_b
    assert name_a.startswith("bash_999_")
    assert name_b.startswith("bash_999_")


def test_every_spawn_gets_its_own_log_file(tmp_path):
    """每条命令独占新建日志：同目录内先后多条命令的日志路径两两不同。"""
    pm = ProcessManager(log_dir=tmp_path / "logs")

    paths = [pm._create_log(pm.log_dir, 4242, "echo x", "sess-1")[1] for _ in range(12)]

    assert len(set(paths)) == len(paths), "出现了重复的日志路径"
    assert all(path.exists() for path in paths)
    assert all(path.parent == pm.log_dir for path in paths)
