# @feature: FP-0.2.二 内部模块统一 manifest 化 | @ci: python-coverage
"""fs_tools 换行保真、insert 计数、相对路径返回与容器分支对齐契约测试。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agentos_builtin_tools import fs_tools

pytestmark = pytest.mark.unit


class TestNewlineFidelityAndInsertCount:
    @pytest.mark.asyncio
    async def test_all_five_write_actions_preserve_crlf_and_lf(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()

        crlf_file = ws / "win.txt"
        w_res = await fs_tools.file_write(
            path="win.txt",
            action="write",
            content="a\r\nb\r\n",
            workspace=str(ws),
        )
        assert w_res.success is True
        assert crlf_file.read_bytes() == b"a\r\nb\r\n"

        a_res = await fs_tools.file_write(
            path="win.txt",
            action="append",
            content="c\r\n",
            workspace=str(ws),
        )
        assert a_res.success is True
        assert crlf_file.read_bytes() == b"a\r\nb\r\nc\r\n"

        sr_res = await fs_tools.file_write(
            path="win.txt",
            action="search_replace",
            old_str="b\r\n",
            new_str="B\r\n",
            workspace=str(ws),
        )
        assert sr_res.success is True
        assert crlf_file.read_bytes() == b"a\r\nB\r\nc\r\n"

        ins_res = await fs_tools.file_write(
            path="win.txt",
            action="insert",
            line=1,
            content="X\r",
            workspace=str(ws),
        )
        assert ins_res.success is True
        assert crlf_file.read_bytes() == b"a\r\nX\r\nB\r\nc\r\n"

        del_res = await fs_tools.file_write(
            path="win.txt",
            action="delete_lines",
            start_line=2,
            end_line=2,
            workspace=str(ws),
        )
        assert del_res.success is True
        assert crlf_file.read_bytes() == b"a\r\nB\r\nc\r\n"

        lf_file = ws / "unix.txt"
        lf_res = await fs_tools.file_write(
            path="unix.txt",
            action="write",
            content="l1\nl2\n",
            workspace=str(ws),
        )
        assert lf_res.success is True
        assert lf_file.read_bytes() == b"l1\nl2\n"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("content", "expected_added"),
        [
            ("", 1),
            ("single", 1),
            ("one\ntwo", 2),
            ("trailing\n", 2),
        ],
    )
    async def test_insert_added_matches_actual_new_lines(
        self, tmp_path: Path, content: str, expected_added: int
    ) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        target = ws / "lines.txt"
        target.write_bytes(b"first\nlast")
        before_count = len(target.read_bytes().decode("utf-8").split("\n"))

        res = await fs_tools.file_write(
            path="lines.txt",
            action="insert",
            line=1,
            content=content,
            workspace=str(ws),
        )
        assert res.success is True
        after_count = len(target.read_bytes().decode("utf-8").split("\n"))
        assert res.output["added"] == expected_added
        assert after_count - before_count == expected_added


class TestCopyMoveDeleteContracts:
    @pytest.mark.asyncio
    async def test_copy_and_move_preserve_relative_paths_and_success(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "a.txt").write_text("hello", encoding="utf-8")

        cp_res = await fs_tools.copy_file(
            source="a.txt", destination="b.txt", workspace=str(ws)
        )
        assert cp_res.success is True
        assert cp_res.output == {"source": "a.txt", "destination": "b.txt", "success": True}

        mv_res = await fs_tools.move_file(
            source="b.txt", destination="c.txt", workspace=str(ws)
        )
        assert mv_res.success is True
        assert mv_res.output == {"source": "b.txt", "destination": "c.txt", "success": True}

        async def _fake_exec(
            _cid: str, script: str, *, args: list[str] | None = None, **_kw: Any
        ) -> tuple[int, str, str]:
            if script.startswith("test -e"):
                return 1, "", ""
            return 0, "", ""

        monkeypatch.setattr(fs_tools, "_container_exec", _fake_exec)
        cp_c = await fs_tools.copy_file(
            source="rel/src.txt",
            destination="rel/dst.txt",
            _container_id="cid-1",
            _container_workdir="/workspace",
        )
        assert cp_c.success is True
        assert cp_c.output == {
            "source": "rel/src.txt",
            "destination": "rel/dst.txt",
            "success": True,
            "container": "cid-1",
        }

        mv_c = await fs_tools.move_file(
            source="rel/dst.txt",
            destination="rel/final.txt",
            _container_id="cid-1",
            _container_workdir="/workspace",
        )
        assert mv_c.success is True
        assert mv_c.output == {
            "source": "rel/dst.txt",
            "destination": "rel/final.txt",
            "success": True,
            "container": "cid-1",
        }

    @pytest.mark.asyncio
    async def test_delete_file_partial_failure_and_container_success_shape(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "exists.txt").write_text("ok", encoding="utf-8")

        host_res = await fs_tools.delete_file(
            paths=["exists.txt", "missing.txt"], workspace=str(ws)
        )
        assert host_res.success is False
        assert "部分删除失败（1/2）" in (host_res.error or "")
        assert "missing.txt" in (host_res.error or "")

        async def _fake_exec_partial(
            _cid: str, _script: str, *, args: list[str] | None = None, **_kw: Any
        ) -> tuple[int, str, str]:
            target = (args or [""])[0]
            if target.endswith("bad.txt"):
                return 1, "", "permission denied"
            return 0, "", ""

        monkeypatch.setattr(fs_tools, "_container_exec", _fake_exec_partial)
        c_fail = await fs_tools.delete_file(
            paths=["ok.txt", "bad.txt"],
            _container_id="cid-1",
            _container_workdir="/workspace",
        )
        assert c_fail.success is False
        assert "部分删除失败（1/2）" in (c_fail.error or "")
        assert "bad.txt" in (c_fail.error or "")

        c_ok = await fs_tools.delete_file(
            paths=["ok.txt"],
            _container_id="cid-1",
            _container_workdir="/workspace",
        )
        assert c_ok.success is True
        assert c_ok.output == {"results": [{"path": "/workspace/ok.txt", "deleted": True}]}
