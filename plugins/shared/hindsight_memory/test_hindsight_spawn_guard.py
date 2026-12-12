# @feature: FP-0.2.六 记忆检索 | @vision: V1 可进化 | @audit: T5#4 | @ci: none-local
"""hindsight spawn 守卫四件（方案 P0-3，2026-10-10 commit 爆涨同环修复）。

1. _build_api_env：BLAS/OMP 线程钳制默认注入，外部显式设置保留（setdefault 语义）；
2. _pre_clean_port：孤儿判定收窄（Q6 2026-12-11 用户裁定「只杀自己拉起过的」）——
   占用者进程 env 里的 spawn token 与本安装面注册表命中（spawn_policy 三要件：
   token+端口+api 模块）→ 清掉再起（跨重启自愈保留）；hindsight-api 占用但
   token 无命中/env 不可读=疑似另一安装面 → fail-fast 不跨面清障（装机/开发版
   严禁运行时耦合）；无关活进程占用 → fail-fast 报错含占用者（不静默换端口）；
   无占用 → 放行。
   真机结构（win32）：Popen pid 是 venv 跳板，监听端口的是其子进程真身（base
   解释器，经父子创建原子入 Job）——token 经 Popen env 注入、随父子继承，判定
   读占用者环境对账；本套件桩按该结构建模（监听者 pid ≠ Popen pid、cmdline[0]
   ≠ venv 解释器路径）。
3. _pin_process_to_job：win32 Job Object 钉死（KILL_ON_JOB_CLOSE——宿主无论
   优雅还是崩溃死亡，孙进程整树陪葬，孤儿结构性归零）；句柄存模块级防提前
   关闭；非 Windows no-op；win32 spawn 面 CREATE_SUSPENDED 起停 + 钉后恢复
   （次序契约，真进程车道见 test_hindsight_job_pin_win32.py）；
4. _start_api_server 接线：env 走 _build_api_env + 一次性 spawn token 注入、
   spawn 前 _pre_clean_port、spawn 后 _pin_process_to_job（win32 挂起起停）+
   _record_spawn 落本面 spawn 记录（token+端口，收窄判定的依据面）。

mock 仅限外部依赖（netstat/psutil 子进程面、ctypes、Popen、environ 读取、spawn
记录注册表读面）；判定逻辑走真实实现（纯函数面另见 test_spawn_policy.py）。

[来源: plugins/shared/hindsight_memory/server.py、spawn_policy.py]
"""

from __future__ import annotations

import importlib.util
import subprocess  # noqa: S404
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))


def _load_module() -> object:
    """动态加载 server.py（每次新建，避免模块级状态跨测试污染）。"""
    mod_name = "hindsight_spawn_guard_test"
    path = _PLUGIN_DIR / "server.py"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None, "Cannot load server.py"
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def mod(monkeypatch: pytest.MonkeyPatch):
    """加载模块并隔离外部副作用（不真 spawn/不真杀进程）。"""
    m = _load_module()
    monkeypatch.setattr(m, "kill_process_tree", lambda pid: [f"killed-{pid}"])
    return m


class TestBuildApiEnv:
    def test_default_clamps_blas_and_omp(self, mod, monkeypatch):
        monkeypatch.delenv("OPENBLAS_NUM_THREADS", raising=False)
        monkeypatch.delenv("OMP_NUM_THREADS", raising=False)
        env = mod._build_api_env()
        assert env["OPENBLAS_NUM_THREADS"] == "1"
        assert env["OMP_NUM_THREADS"] == "1"

    def test_default_forces_utf8(self, mod, monkeypatch):
        """PYTHONUTF8 缺省注入 "1"：api 子进程 stdout 非 ctrl 台时按 ANSI 代码页
        编码，zh-CN=GBK 下启动横幅方块字符不可编码即秒死（装机 2026-10-21 实证）。"""
        monkeypatch.delenv("PYTHONUTF8", raising=False)
        env = mod._build_api_env()
        assert env["PYTHONUTF8"] == "1"

    def test_external_setting_wins(self, mod, monkeypatch):
        """外部显式设置优先（部署调优不被插件钳制覆盖）。"""
        monkeypatch.setenv("OPENBLAS_NUM_THREADS", "4")
        monkeypatch.setenv("OMP_NUM_THREADS", "2")
        monkeypatch.setenv("PYTHONUTF8", "0")
        env = mod._build_api_env()
        assert env["OPENBLAS_NUM_THREADS"] == "4"
        assert env["OMP_NUM_THREADS"] == "2"
        assert env["PYTHONUTF8"] == "0"


class TestPreCleanPort:
    """Q6 收窄语义：只清「本安装面自己拉起过的」（spawn token 命中注册表）。

    桩按真机结构建模（win32 跳板/真身分离）：_find_port_listener_pid 返回的是
    监听真身 pid（与 Popen 跳板 pid 无关、与注册表无 pid 概念）；监听者
    cmdline[0] 是 base 解释器路径（≠ venv 跳板解释器路径）；token 经
    _read_process_env_token 桩注入/缺省。注册表读面按外部依赖 mock（文件
    I/O）；判定走真实 spawn_policy 纯函数。
    """

    _OWN_TOKEN = "owntoken-aaaa1111"
    _OTHER_TOKEN = "othertoken-bbbb2222"
    _BASE_PY = "C:/Python312/python.exe"  # 真身 = base 解释器（≠ venv 跳板路径）
    _OWN_CMDLINE = [_BASE_PY, "-m", "hindsight_api.main"]

    def test_clear_when_no_listener(self, mod, monkeypatch):
        monkeypatch.setattr(mod, "_find_port_listener_pid", lambda _port: None)
        assert "clear" in mod._pre_clean_port(8420)

    def test_own_stale_orphan_killed(self, mod, monkeypatch):
        """本面 stale 孤儿（占用者 env token 命中注册表+端口一致）→ 清掉放行（自愈保留）。

        kill 入参 = 监听真身 pid（与改前一致，裁定只收窄「杀别人」面）。
        """
        monkeypatch.setattr(mod, "_find_port_listener_pid", lambda _port: 9001)
        monkeypatch.setattr(mod, "_process_cmdline", lambda _pid: self._OWN_CMDLINE)
        monkeypatch.setattr(mod, "_read_process_env_token", lambda _pid: self._OWN_TOKEN)
        monkeypatch.setattr(
            mod,
            "_load_spawn_records",
            lambda _path: [mod.SpawnRecord(token=self._OWN_TOKEN, port=8420, venv_python="venv-py.exe", spawned_at="t")],
        )
        killed: list[int] = []

        def _fake_kill(target_pid: int) -> list[str]:
            killed.append(target_pid)
            return [f"killed-{target_pid}"]

        monkeypatch.setattr(mod, "kill_process_tree", _fake_kill)
        result = mod._pre_clean_port(8420)
        assert "9001" in result
        assert killed == [9001], "必须清监听真身 pid（跳板/真身分离后唯一有效目标）"

    def test_foreign_hindsight_api_fails_fast(self, mod, monkeypatch):
        """hindsight-api 占用但 env token 与记录不同=另一安装面 → fail-fast 不跨面清障。"""
        monkeypatch.setattr(mod, "_find_port_listener_pid", lambda _port: 777)
        monkeypatch.setattr(mod, "_process_cmdline", lambda _pid: self._OWN_CMDLINE)
        monkeypatch.setattr(mod, "_read_process_env_token", lambda _pid: self._OTHER_TOKEN)
        monkeypatch.setattr(
            mod,
            "_load_spawn_records",
            lambda _path: [mod.SpawnRecord(token=self._OWN_TOKEN, port=8420, venv_python="venv-py.exe", spawned_at="t")],
        )
        with pytest.raises(RuntimeError, match="另一安装面"):
            mod._pre_clean_port(8420)

    def test_environ_unreadable_fails_fast(self, mod, monkeypatch):
        """占用者 env 读不到（AccessDenied/进程消失，token=None）→ 按未知占用者契约 fail-fast 不清。"""
        monkeypatch.setattr(mod, "_find_port_listener_pid", lambda _port: 31337)
        monkeypatch.setattr(mod, "_process_cmdline", lambda _pid: self._OWN_CMDLINE)
        monkeypatch.setattr(mod, "_read_process_env_token", lambda _pid: None)
        monkeypatch.setattr(
            mod,
            "_load_spawn_records",
            lambda _path: [mod.SpawnRecord(token=self._OWN_TOKEN, port=8420, venv_python="venv-py.exe", spawned_at="t")],
        )
        with pytest.raises(RuntimeError, match="另一安装面"):
            mod._pre_clean_port(8420)

    def test_token_hit_but_port_mismatch_not_killed(self, mod, monkeypatch):
        """token 命中但记录端口与清障端口不符（该 token 属别的端口 spawn）→ 不清 fail-fast。"""
        monkeypatch.setattr(mod, "_find_port_listener_pid", lambda _port: 9001)
        monkeypatch.setattr(mod, "_process_cmdline", lambda _pid: self._OWN_CMDLINE)
        monkeypatch.setattr(mod, "_read_process_env_token", lambda _pid: self._OWN_TOKEN)
        monkeypatch.setattr(
            mod,
            "_load_spawn_records",
            lambda _path: [mod.SpawnRecord(token=self._OWN_TOKEN, port=8421, venv_python="venv-py.exe", spawned_at="t")],
        )
        with pytest.raises(RuntimeError, match="另一安装面"):
            mod._pre_clean_port(8420)

    def test_live_foreign_listener_fails_fast(self, mod, monkeypatch):
        """无关活进程占用（PID 复用面：cmdline 无 api 词元）→ fail-fast 报错含占用者。"""
        monkeypatch.setattr(mod, "_find_port_listener_pid", lambda _port: 999)
        monkeypatch.setattr(mod, "_process_cmdline", lambda _pid: ["nginx"])
        monkeypatch.setattr(mod, "_read_process_env_token", lambda _pid: None)
        monkeypatch.setattr(mod, "_load_spawn_records", lambda _path: [])
        with pytest.raises(RuntimeError, match="999"):
            mod._pre_clean_port(8420)

    def test_unknown_occupant_fails_fast_not_killed(self, mod, monkeypatch):
        """占用者信息不可得（cmdline 空表）→ 按未知占用者 fail-fast，不清。"""
        monkeypatch.setattr(mod, "_find_port_listener_pid", lambda _port: 42)
        monkeypatch.setattr(mod, "_process_cmdline", lambda _pid: [])
        monkeypatch.setattr(mod, "_read_process_env_token", lambda _pid: None)
        monkeypatch.setattr(mod, "_load_spawn_records", lambda _path: [])
        with pytest.raises(RuntimeError, match="42"):
            mod._pre_clean_port(8420)


class TestSpawnRegistry:
    """spawn 记录注册表 I/O 面（真实实现走 tmp_path 文件，不 mock 注册表本体）。

    收窄判定的依据面：落盘→回读同形、安装面（data_dir）隔离、损坏/脏条目
    容错、容量截尾。判定纯函数面另见 test_spawn_policy.py。
    """

    def test_record_spawn_then_load_roundtrip(self, mod, tmp_path):
        """spawn 记录落盘 → 回读同形（token/端口/解释器保真）。"""
        mod._record_spawn("tok-abc123", 8420, "C:/own/py.exe", str(tmp_path))
        records = mod._load_spawn_records(str(tmp_path / mod._SPAWN_REGISTRY_FILENAME))
        assert len(records) == 1
        assert records[0].token == "tok-abc123"
        assert records[0].venv_python == "C:/own/py.exe"
        assert records[0].port == 8420

    def test_face_isolation_distinct_data_dirs(self, mod, tmp_path):
        """不同安装面（不同 data_dir）注册表互不可见——dev 与装机判定面天然隔离。"""
        dev_dir = tmp_path / "dev"
        installed_dir = tmp_path / "installed"
        mod._record_spawn("dev-token", 8420, "dev-py.exe", str(dev_dir))
        assert mod._load_spawn_records(str(installed_dir / mod._SPAWN_REGISTRY_FILENAME)) == []
        assert mod._load_spawn_records(str(dev_dir / mod._SPAWN_REGISTRY_FILENAME)) != []

    def test_missing_registry_reads_empty(self, mod, tmp_path):
        assert mod._load_spawn_records(str(tmp_path / mod._SPAWN_REGISTRY_FILENAME)) == []

    def test_corrupt_registry_reads_empty(self, mod, tmp_path):
        """损坏注册表按无记录处理（保守：不清任何占用者）。"""
        path = tmp_path / mod._SPAWN_REGISTRY_FILENAME
        path.write_text("{not json", encoding="utf-8")
        assert mod._load_spawn_records(str(path)) == []

    def test_legacy_entries_without_token_skipped(self, mod, tmp_path):
        """升级过渡期口径：旧形态条目（有 pid 无 token）读入即跳过=无记录 → 占用者 fail-fast。"""
        import json as _json

        path = tmp_path / mod._SPAWN_REGISTRY_FILENAME
        path.write_text(
            _json.dumps({"records": [{"pid": 3176, "venv_python": "old.exe", "port": 8420, "spawned_at": "t"}]}),
            encoding="utf-8",
        )
        assert mod._load_spawn_records(str(path)) == []

    def test_invalid_entries_skipped(self, mod, tmp_path):
        """脏条目跳过不抛：坏条目（token 空）不遮蔽同批好条目。"""
        import json as _json

        path = tmp_path / mod._SPAWN_REGISTRY_FILENAME
        path.write_text(
            _json.dumps(
                {"records": [{"token": "", "port": 8420}, {"token": "ok-tok", "port": 8420, "venv_python": "ok.exe"}]}
            ),
            encoding="utf-8",
        )
        records = mod._load_spawn_records(str(path))
        assert len(records) == 1
        assert records[0].token == "ok-tok"

    def test_record_spawn_prunes_to_cap(self, mod, tmp_path):
        """累计 spawn 超容量 → 截尾保留最近 16 条。"""
        for i in range(17):
            mod._record_spawn(f"tok-{i:04d}", 8420, "py.exe", str(tmp_path))
        records = mod._load_spawn_records(str(tmp_path / mod._SPAWN_REGISTRY_FILENAME))
        assert len(records) == 16
        assert [r.token for r in records] == [f"tok-{i:04d}" for i in range(1, 17)]

    def test_resolve_data_dir_config_wins(self, mod, tmp_path, monkeypatch):
        """数据目录解析优先级：config > env > 插件目录兜底（与 on_load 原链同序）。"""
        monkeypatch.setattr(mod, "plugin", SimpleNamespace(get_config=lambda: {"data_dir": str(tmp_path)}))
        monkeypatch.setenv("HINDSIGHT_DATA_DIR", "env-dir")
        assert mod._resolve_data_dir() == str(tmp_path)

    def test_resolve_data_dir_env_fallback(self, mod, tmp_path, monkeypatch):
        monkeypatch.setattr(mod, "plugin", SimpleNamespace(get_config=lambda: {}))
        monkeypatch.setenv("HINDSIGHT_DATA_DIR", str(tmp_path))
        assert mod._resolve_data_dir() == str(tmp_path)

    def test_spawn_registry_path_follows_data_dir(self, mod, tmp_path, monkeypatch):
        monkeypatch.setattr(mod, "plugin", SimpleNamespace(get_config=lambda: {"data_dir": str(tmp_path)}))
        assert mod._spawn_registry_path() == str(tmp_path / mod._SPAWN_REGISTRY_FILENAME)


@pytest.mark.skipif(sys.platform != "win32", reason="Job Object / CREATE_SUSPENDED 是 win32 语义，POSIX 车道跳过")
class TestPinProcessToJob:
    def test_win32_pins_with_kill_on_job_close(self, mod, monkeypatch):
        """win32：CreateJobObject→SetInformation(KILL_ON_JOB_CLOSE)→Assign，
        句柄存模块级防提前关闭。ctypes 经 sys.modules 注入（实现为函数内 import），
        Structure/基础类型用真 ctypes（winstruct 布局不被 fake 漂移）。"""
        import ctypes as real_ctypes

        calls: list[str | tuple[str, object, object]] = []

        class FakeKernel32:
            def CreateJobObjectW(self, attrs, name):
                calls.append("create")
                return 4242

            def SetInformationJobObject(self, job, cls, info, size):
                real = getattr(info, "_obj", info)  # byref → CArgObject._obj
                flags = real.BasicLimitInformation.LimitFlags
                calls.append(("set", job, flags))
                return 1

            def AssignProcessToJobObject(self, job, proc):
                calls.append(("assign", job, proc))
                return 1

        class _FakeWinDLL:
            kernel32 = FakeKernel32()

        fake_ctypes = types.ModuleType("ctypes_fake_pin")
        fake_ctypes.WinDLL = lambda _name, **_kw: _FakeWinDLL().kernel32
        fake_ctypes.get_last_error = lambda: 0
        for name in ("Structure", "c_int64", "c_uint32", "c_uint64", "c_size_t", "byref", "sizeof"):
            setattr(fake_ctypes, name, getattr(real_ctypes, name))
        monkeypatch.setitem(sys.modules, "ctypes", fake_ctypes)
        fake_proc = SimpleNamespace(_handle=777, pid=123)
        mod._pin_process_to_job(fake_proc)
        assert calls[0] == "create"
        sets = [c for c in calls if isinstance(c, tuple) and c[0] == "set"]
        assert sets and sets[0][1] == 4242
        assert sets and isinstance(sets[0][2], int) and sets[0][2] & 0x2000, "LimitFlags 必须带 KILL_ON_JOB_CLOSE"
        assigns = [c for c in calls if isinstance(c, tuple) and c[0] == "assign"]
        assert assigns and assigns[0][2] == 777
        assert 4242 in getattr(mod, "_JOB_HANDLES", []), "句柄必须存模块级防提前关闭"

    def test_non_win_noop(self, mod, monkeypatch):
        monkeypatch.setattr(mod, "sys", SimpleNamespace(platform="linux"), raising=False)
        mod._pin_process_to_job(SimpleNamespace(_handle=1, pid=1))  # 不抛即 no-op


class TestStartApiServerWiring:
    def test_popen_env_and_pin_wired(self, mod, monkeypatch, tmp_path):
        """接线：Popen 收钳制 env + spawn 前 _pre_clean_port + spawn 后钉 job
        （win32 挂起起停 creationflags=CREATE_SUSPENDED，POSIX 0）。"""
        venv_dir = tmp_path / ".venv-hindsight"
        venv_dir.mkdir()
        py_name = "python.exe" if sys.platform == "win32" else "python"
        (venv_dir / py_name).write_bytes(b"")
        monkeypatch.setattr(mod, "_aux_venv_python", lambda _d: str(venv_dir / py_name))
        monkeypatch.delenv("OPENBLAS_NUM_THREADS", raising=False)
        monkeypatch.delenv("OMP_NUM_THREADS", raising=False)
        clean_calls: list[object] = []

        def _record_clean(port: object) -> str:
            clean_calls.append(port)
            return "clear"

        monkeypatch.setattr(mod, "_pre_clean_port", _record_clean)
        pinned: list[object] = []
        monkeypatch.setattr(
            mod,
            "_pin_process_to_job",
            lambda p, suspended=False: pinned.append((p.pid, suspended)),
        )
        fake_proc = SimpleNamespace(pid=555, _handle=1)
        captured: dict = {}
        fake_subprocess = types.ModuleType("subprocess_fake_guard")
        fake_subprocess.DEVNULL = -3
        fake_subprocess.PIPE = -1
        fake_subprocess.Popen = (
            lambda argv, stdout, stderr, env, creationflags: captured.update(
                argv=argv, env=env, creationflags=creationflags
            )
            or fake_proc
        )
        monkeypatch.setitem(sys.modules, "subprocess", fake_subprocess)
        monkeypatch.setattr(mod, "_spawn_stream_drain", lambda p, stream, path: None)
        mod._start_api_server(8420, str(tmp_path))
        assert clean_calls == [8420], "spawn 前必须端口清障"
        expected_flags = 0x4 if sys.platform == "win32" else 0
        assert pinned == [(555, sys.platform == "win32")], (
            "spawn 后必须钉 Job Object（win32 挂起起停语义）；pid=555 是 venv 跳板"
        )
        assert captured["creationflags"] == expected_flags, (
            "win32 必须 CREATE_SUSPENDED 起停（真身原子入 Job），POSIX 0"
        )
        assert captured["env"]["OPENBLAS_NUM_THREADS"] == "1"
        assert captured["env"]["OMP_NUM_THREADS"] == "1"
        assert captured["env"]["PYTHONUTF8"] == "1", (
            "Popen env 必须带 PYTHONUTF8 钳制（GBK 代码页下 api 横幅秒死）"
        )
        spawn_token = captured["env"].get(mod._SPAWN_TOKEN_ENV_KEY)
        assert spawn_token, "Popen env 必须带一次性 spawn token（真身继承后凭它对账）"
        records = mod._load_spawn_records(str(tmp_path / mod._SPAWN_REGISTRY_FILENAME))
        assert len(records) == 1
        assert records[0].token == spawn_token, (
            "注册表条目 token 必须与 Popen env 注入值一致（跳板 pid 不入册）"
        )
        assert records[0].port == 8420
