# @feature: FP-0.2.四 模式体系 mode.list 模式目录缓存 | @vision: V1 可进化 | @ci: none-local
"""mode.list 模式目录缓存测试（PL-5）——按注册表内容指纹缓存、变更即失效。

覆盖：
1. 两次连续调用：第二次命中缓存（现算体不执行）且载荷与现算逐字段相等；
   返回值为独立副本（调用方改动不回污缓存）；服务面信封同源。
2. 注册表变更即失效：mode.yaml 内容改写（mtime+size 保持，仅内容哈希可变）、
   SKILL.md description 改写、新包增删——每类变更后重算并反映新值。
3. 缓存键含模式包根：切换根目录不串用另一根的载荷。
4. 并发直调（多线程）：所有返回载荷完整且等于期望值，无半成品/交错。
5. 交错改写注册表（原子替换）并发读：每次返回必为某一完整版本，无混拼。
6. 指纹边界：根缺失、mode.yaml 不可读、skills 非目录、技能目录缺/坏
   SKILL.md——取数面 fail-closed 同口径且缓存稳定。

mock 仅用于目录根注入（monkeypatch _factory_modes_dir）；文件 IO 一律真实。
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

_MODULE_NAME = "agent_manager_mode_list_cache"


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, str(_PLUGIN_DIR / "server.py"))
    assert spec
    assert spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_pkg(root: Path, dirname: str, decl: dict[str, Any] | str, skills: dict[str, str] | None = None) -> Path:
    pkg = root / dirname
    pkg.mkdir(parents=True)
    text = decl if isinstance(decl, str) else yaml.safe_dump(decl, allow_unicode=True)
    (pkg / "mode.yaml").write_text(text, encoding="utf-8")
    for name, description in (skills or {}).items():
        skill_dir = pkg / "skills" / name
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {description}\n---\n", encoding="utf-8")
    return pkg


def _atomic_write(path: Path, text: str) -> None:
    """原子替换写入（交错测试保证读方只见完整版本；Windows 打开中文件重命名重试）。"""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    for _ in range(200):
        try:
            tmp.replace(path)
            return
        except PermissionError:  # 读方短暂持有句柄（Windows 不允许替换打开中的文件）
            time.sleep(0.005)
    tmp.replace(path)


# ── 1. 命中与等价 ─────────────────────────────────────────────────────────


def test_second_call_hits_cache_and_payload_equal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_module()
    _write_pkg(
        tmp_path,
        "mode_alpha",
        {"mode": "alpha", "name": "甲", "description": "甲类任务"},
        {"alpha-flow": "甲做法"},
    )
    _write_pkg(tmp_path, "mode_beta", {"mode": "beta", "name": "乙"})
    monkeypatch.setattr(mod, "_factory_modes_dir", lambda: tmp_path)

    calls = {"compute": 0}
    original = mod._compute_mode_list

    def counting_compute(root: Path) -> list[dict[str, Any]]:
        calls["compute"] += 1
        return original(root)

    monkeypatch.setattr(mod, "_compute_mode_list", counting_compute)

    first = mod.list_modes()
    second = mod.list_modes()

    assert calls["compute"] == 1, "第二次调用必须命中缓存（现算体不再执行）"
    assert second == first
    assert second == original(tmp_path), "缓存载荷必须与现算逐字段相等"
    # 服务面信封同源（mode.list = list_modes 的 {"modes", "total"} 包装）
    assert asyncio.run(mod.mode_list()) == {"modes": second, "total": 2}
    assert calls["compute"] == 1

    # 返回值为独立副本：调用方改动不回污缓存
    first[0]["name"] = "被调用方改写"
    first[0]["skills"].append({"name": "注入", "description": None})
    assert mod.list_modes() == second
    assert calls["compute"] == 1


# ── 2. 注册表变更失效 ─────────────────────────────────────────────────────


def test_registry_content_change_invalidates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """mode.yaml 同 mtime+size 改写（仅内容哈希可判别）+ SKILL.md 改写 + 增删包。"""
    mod = _load_module()
    yaml_v1 = "mode: alpha\nname: 甲\ndescription: AAAAA\n"
    yaml_v2 = "mode: alpha\nname: 甲\ndescription: BBBBB\n"  # 等长，仅内容不同
    pkg = _write_pkg(tmp_path, "mode_alpha", yaml_v1, {"alpha-flow": "做法一"})
    monkeypatch.setattr(mod, "_factory_modes_dir", lambda: tmp_path)

    calls = {"compute": 0}
    original = mod._compute_mode_list

    def counting_compute(root: Path) -> list[dict[str, Any]]:
        calls["compute"] += 1
        return original(root)

    monkeypatch.setattr(mod, "_compute_mode_list", counting_compute)

    assert mod.list_modes()[0]["description"] == "AAAAA"
    assert calls["compute"] == 1

    # ① mode.yaml 等长改写 + 还原 mtime（size+mtime 组合判不出，内容哈希必须判出）
    decl_path = pkg / "mode.yaml"
    stat_before = decl_path.stat()
    decl_path.write_text(yaml_v2, encoding="utf-8")
    os.utime(decl_path, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
    after = decl_path.stat()
    assert (after.st_size, after.st_mtime_ns) == (stat_before.st_size, stat_before.st_mtime_ns)
    entries = mod.list_modes()
    assert entries[0]["description"] == "BBBBB"
    assert calls["compute"] == 2

    # ② 技能 description 改写
    skill_md = pkg / "skills" / "alpha-flow" / "SKILL.md"
    skill_md.write_text("---\nname: alpha-flow\ndescription: 做法二\n---\n", encoding="utf-8")
    entries = mod.list_modes()
    assert entries[0]["skills"] == [{"name": "alpha-flow", "description": "做法二"}]
    assert calls["compute"] == 3

    # ③ 新包出现 / 旧包删除
    _write_pkg(tmp_path, "mode_gamma", {"mode": "gamma", "name": "丙"})
    assert [e["mode"] for e in mod.list_modes()] == ["alpha", "gamma"]
    assert calls["compute"] == 4
    (pkg / "mode.yaml").unlink()
    assert [e["mode"] for e in mod.list_modes()] == ["gamma"]
    assert calls["compute"] == 5


def test_cache_key_includes_mode_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_module()
    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    _write_pkg(root_a, "mode_alpha", {"mode": "alpha", "name": "甲"})
    _write_pkg(root_b, "mode_beta", {"mode": "beta", "name": "乙"})
    holder = {"root": root_a}
    monkeypatch.setattr(mod, "_factory_modes_dir", lambda: holder["root"])

    assert [e["mode"] for e in mod.list_modes()] == ["alpha"]
    holder["root"] = root_b
    assert [e["mode"] for e in mod.list_modes()] == ["beta"], "缓存键必须含根，不串用"
    holder["root"] = root_a
    assert [e["mode"] for e in mod.list_modes()] == ["alpha"]


# ── 3. 并发与交错 ─────────────────────────────────────────────────────────


def test_concurrent_calls_all_equal_expected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_module()
    for index in range(3):
        _write_pkg(
            tmp_path,
            f"mode_p{index}",
            {"mode": f"p{index}", "name": f"包{index}"},
            {f"skill-{index}": f"做法{index}"},
        )
    monkeypatch.setattr(mod, "_factory_modes_dir", lambda: tmp_path)
    expected = mod._compute_mode_list(tmp_path)

    failures: list[BaseException] = []
    results: list[list[dict[str, Any]]] = []
    barrier = threading.Barrier(8)

    def worker() -> None:
        try:
            barrier.wait()
            for _ in range(20):
                results.append(mod.list_modes())
        except BaseException as exc:  # noqa: BLE001 — 测试收集线程异常
            failures.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not failures
    assert len(results) == 160
    assert all(payload == expected for payload in results)


def test_interleaved_refresh_returns_complete_versions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """读线程与注册表改写交错：每次返回必为某一完整版本（无字段混拼）。"""
    mod = _load_module()
    yaml_v1 = "mode: alpha\nname: 甲\ndescription: AAAAA\n"
    yaml_v2 = "mode: alpha\nname: 甲\ndescription: BBBBB\n"
    pkg = _write_pkg(tmp_path, "mode_alpha", yaml_v1, {"alpha-flow": "做法一"})
    decl_path = pkg / "mode.yaml"
    monkeypatch.setattr(mod, "_factory_modes_dir", lambda: tmp_path)
    expected_v1 = mod._compute_mode_list(tmp_path)
    _atomic_write(decl_path, yaml_v2)
    expected_v2 = mod._compute_mode_list(tmp_path)
    assert expected_v1 != expected_v2
    _atomic_write(decl_path, yaml_v1)

    stop = threading.Event()
    failures: list[BaseException] = []
    results: list[list[dict[str, Any]]] = []

    def worker() -> None:
        try:
            while not stop.is_set():
                results.append(mod.list_modes())
                time.sleep(0.001)
        except BaseException as exc:  # noqa: BLE001 — 测试收集线程异常
            failures.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    try:
        for index in range(10):
            _atomic_write(decl_path, yaml_v2 if index % 2 == 0 else yaml_v1)
            time.sleep(0.01)
    finally:
        stop.set()
        for thread in threads:
            thread.join()

    assert not failures
    assert results, "交错窗口内应有并发读结果"
    for payload in results:
        assert payload in (expected_v1, expected_v2), payload


# ── 4. 指纹边界（与取数面 fail-closed 同口径） ───────────────────────────


def test_missing_root_is_empty_and_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_module()
    missing = tmp_path / "absent"
    monkeypatch.setattr(mod, "_factory_modes_dir", lambda: missing)
    calls = {"compute": 0}
    original = mod._compute_mode_list

    def counting_compute(root: Path) -> list[dict[str, Any]]:
        calls["compute"] += 1
        return original(root)

    monkeypatch.setattr(mod, "_compute_mode_list", counting_compute)

    assert mod.list_modes() == []
    assert mod.list_modes() == []
    assert calls["compute"] == 1, "根缺失也是稳定状态，空结果同样缓存"


def test_bad_registry_entries_fail_closed_like_compute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """mode.yaml 不可读 / skills 非目录 / 缺 SKILL.md / SKILL.md 非文件：
    指纹与取数面同口径 fail-closed，好包照常且缓存稳定。"""
    mod = _load_module()
    weird = tmp_path / "mode_weird"
    weird.mkdir()
    (weird / "mode.yaml").mkdir()  # mode.yaml 不可读（目录）→ 该包缺位
    odd = _write_pkg(tmp_path, "mode_odd", {"mode": "odd", "name": "怪"})
    (odd / "skills").write_text("not a directory", encoding="utf-8")  # skills 非目录
    good = _write_pkg(tmp_path, "mode_good", {"mode": "good", "name": "好"})
    (good / "skills" / "missing").mkdir(parents=True)  # 技能目录无 SKILL.md
    (good / "skills" / "broken" / "SKILL.md").mkdir(parents=True)  # SKILL.md 非文件
    monkeypatch.setattr(mod, "_factory_modes_dir", lambda: tmp_path)

    first = mod.list_modes()
    second = mod.list_modes()
    assert first == second
    assert [e["mode"] for e in first] == ["good", "odd"]
    assert all(e["skills"] == [] for e in first)
