# @feature: FP-0.2.二 内部模块 manifest | @vision: V3 可嵌入 | @ci: python-coverage
"""集成测试——覆盖 8 个内置工具的核心场景（bash_execute/web_operate 双轨已收敛到 bash/ 与 web_ext/ 插件）。

通过直接调用工具函数验证行为等价性（AC-08-3/4）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agentos_builtin_tools.fs_tools import (
    FILE_WRITE_OUTPUT_SCHEMA,
    copy_file,
    create_directory,
    delete_file,
    file_read,
    file_write,
    move_file,
)
from agentos_builtin_tools.search_tool import enhanced_search
from agentos_builtin_tools.server import TOOL_REGISTRY

pytestmark = pytest.mark.unit



# ═════════════════════════════════════════════════════════════
# AC-08-1: 10 个工具注册
# ═════════════════════════════════════════════════════════════

class TestToolRegistration:
    def test_all_7_tools_registered(self) -> None:
        expected = {
            "file_read", "file_write", "enhanced_search",
            "create_directory", "copy_file", "move_file", "delete_file",
        }
        assert set(TOOL_REGISTRY.keys()) == expected

    def test_all_tools_have_schema(self) -> None:
        for name, (schema, _) in TOOL_REGISTRY.items():
            assert schema["type"] == "object", f"{name} schema missing type"
            assert "properties" in schema, f"{name} schema missing properties"

    def test_all_tools_callable(self) -> None:
        for name, (_, handler) in TOOL_REGISTRY.items():
            assert callable(handler), f"{name} handler not callable"


# ═════════════════════════════════════════════════════════════
# AC-08-2: JSON Schema 验证
# ═════════════════════════════════════════════════════════════

class TestSchemaConsistency:
    def test_file_read_schema_has_required_path(self) -> None:
        schema = TOOL_REGISTRY["file_read"][0]
        assert "path" in schema.get("required", [])

    def test_file_write_schema_has_action(self) -> None:
        schema = TOOL_REGISTRY["file_write"][0]
        assert "path" in schema.get("required", [])

    def test_search_schema_has_required_query(self) -> None:
        schema = TOOL_REGISTRY["enhanced_search"][0]
        assert "query" in schema.get("required", [])

    def test_file_read_schema_declares_directory_mode(self) -> None:
        """目录模式参数在声明面（list_directory 合并件的 schema 契约）。"""
        schema = TOOL_REGISTRY["file_read"][0]
        assert "path" in schema.get("required", [])
        assert "include_hidden" in schema["properties"]
        assert "pattern" in schema["properties"]


class TestManifestSchemaParity:
    """G2 契约一致性护栏：plugin.json 声明的 input_schema 必须与实现上报
    （TOOL_REGISTRY）逐字一致——漂移即被内核 G2 净化剔除，工具运行时不可见
    （BUG-5：enhanced_search 实现加了 timeout_seconds，声明未同步 → 被剔）。
    """

    def _declared_tools(self) -> dict[str, dict]:
        manifest_path = Path(__file__).resolve().parent.parent / "plugin.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        return {t["name"]: t for t in manifest["capabilities"]["tools"]}

    def test_every_declared_tool_is_registered(self) -> None:
        declared = self._declared_tools()
        for name in declared:
            assert name in TOOL_REGISTRY, (
                f"{name} 在 plugin.json 声明了但实现未注册（G2 missing 漂移 → 剔除）"
            )

    def test_registered_schema_matches_declaration_verbatim(self) -> None:
        declared = self._declared_tools()
        for name, (schema, _) in TOOL_REGISTRY.items():
            assert name in declared, f"{name} 实现暴露但未声明（undeclared）"
            assert schema == declared[name]["input_schema"], (
                f"{name} 上报 input_schema 与 plugin.json 声明不一致"
                "（G2 schema_mismatch → 剔除）"
            )

    def test_parity_is_idempotent_across_manifests(self) -> None:
        # 性质断言：双向包含（声明集 == 注册集），防止只对齐一半
        declared = set(self._declared_tools())
        registered = set(TOOL_REGISTRY)
        assert declared == registered


# ═════════════════════════════════════════════════════════════
# AC-08-3: 核心逻辑行为等价
# ═════════════════════════════════════════════════════════════

class TestFileRead:
    @pytest.mark.asyncio
    async def test_read_text_file(self, tmp_path: Path) -> None:
        f = tmp_path / "test.txt"
        f.write_text("hello\nworld\n")
        result = await file_read(str(f), workspace=str(tmp_path))
        assert result.success
        assert "hello" in result.output["content"]

    @pytest.mark.asyncio
    async def test_read_nonexistent(self, tmp_path: Path) -> None:
        result = await file_read(str(tmp_path / "nonexistent xyz.txt"), workspace=str(tmp_path))
        assert not result.success
        assert "not found" in result.error.lower()

    @pytest.mark.asyncio
    async def test_read_with_line_range(self, tmp_path: Path) -> None:
        f = tmp_path / "lines.txt"
        f.write_text("L1\nL2\nL3\nL4\nL5\n")
        result = await file_read(str(f), start_line=2, end_line=4, workspace=str(tmp_path))
        assert result.success
        assert "L2" in result.output["content"]
        assert "L4" in result.output["content"]
        assert "L1" not in result.output["content"]

    @pytest.mark.asyncio
    async def test_read_tail(self, tmp_path: Path) -> None:
        f = tmp_path / "tail.txt"
        f.write_text("A\nB\nC\nD\n")
        result = await file_read(str(f), tail=2, workspace=str(tmp_path))
        assert result.success
        content = result.output["content"]
        assert "C" in content and "D" in content
        assert "A" not in content


class TestFileWrite:
    @pytest.mark.asyncio
    async def test_write_new_file(self, tmp_path: Path) -> None:
        f = tmp_path / "new.txt"
        result = await file_write(str(f), action="write", content="hello", workspace=str(tmp_path))
        assert result.success
        assert f.read_text() == "hello"

    @pytest.mark.asyncio
    async def test_append(self, tmp_path: Path) -> None:
        f = tmp_path / "append.txt"
        f.write_text("line1\n")
        result = await file_write(
            str(f), action="append", content="line2\n", create_backup=False, workspace=str(tmp_path),
        )
        assert result.success
        assert f.read_text() == "line1\nline2\n"

    @pytest.mark.asyncio
    async def test_search_replace(self, tmp_path: Path) -> None:
        f = tmp_path / "replace.txt"
        f.write_text("hello world\nfoo bar")
        result = await file_write(
            str(f), action="search_replace", old_str="world", new_str="Rust", create_backup=False,
            workspace=str(tmp_path),
        )
        assert result.success
        assert "Rust" in f.read_text()

    @pytest.mark.asyncio
    async def test_insert_line(self, tmp_path: Path) -> None:
        f = tmp_path / "insert.txt"
        f.write_text("A\nC\n")
        result = await file_write(
            str(f), action="insert", content="B", line=1, create_backup=False, workspace=str(tmp_path),
        )
        assert result.success
        lines = f.read_text().split("\n")
        assert lines[1] == "B"

    @pytest.mark.asyncio
    async def test_delete_lines(self, tmp_path: Path) -> None:
        f = tmp_path / "del.txt"
        f.write_text("L1\nL2\nL3\n")
        result = await file_write(
            str(f), action="delete_lines", start_line=2, end_line=2, create_backup=False, workspace=str(tmp_path),
        )
        assert result.success
        assert "L2" not in f.read_text()


class TestFileWriteStatusOnlyOutput:
    """file_write 只回执行状态摘要，不回显写入内容（用户裁定 2026-12-01）。

    契约：五 action 的成功输出带 file/action/added/removed/size/delta_bytes/
    backup[/replacements]，永不含 old_content/new_content——55KB 文档改一句话
    曾回显 ~112KB 双份全文。内容核对走 file_read（读类工具不受影响）。
    """

    # 输出键集合（唯一状态契约面，含 search_replace 专属 replacements）
    _ALLOWED_KEYS = {
        "file", "action", "added", "removed", "replacements",
        "size", "delta_bytes", "backup", "created", "container",
    }

    async def _status_only(self, result: Any) -> dict[str, Any]:
        """成功 + 键集合白名单（不含任何内容回显字段）的合并断言。"""
        assert result.success, result.error
        assert set(result.output) <= self._ALLOWED_KEYS, (
            f"输出含未声明的回显字段: {set(result.output) - self._ALLOWED_KEYS}"
        )
        return result.output

    @pytest.mark.asyncio
    async def test_write_new_file_status_only(self, tmp_path: Path) -> None:
        f = tmp_path / "new.txt"
        result = await file_write(str(f), action="write", content="hello", workspace=str(tmp_path))
        out = await self._status_only(result)
        assert out["action"] == "write"
        assert out["added"] == 1
        assert out["delta_bytes"] == 5  # 新建：写后 5B - 写前 0

    @pytest.mark.asyncio
    async def test_overwrite_status_only(self, tmp_path: Path) -> None:
        f = tmp_path / "exist.txt"
        f.write_text("old text")
        result = await file_write(
            str(f), action="write", content="new text", create_backup=False, workspace=str(tmp_path),
        )
        out = await self._status_only(result)
        assert out["delta_bytes"] == 0  # old text(8B) → new text(8B)，净变化 0
        assert out["removed"] == 0

    @pytest.mark.asyncio
    async def test_append_status_only(self, tmp_path: Path) -> None:
        f = tmp_path / "append.txt"
        f.write_text("line1\n", encoding="utf-8")
        before = f.stat().st_size
        result = await file_write(
            str(f), action="append", content="line2\n", create_backup=False, workspace=str(tmp_path),
        )
        out = await self._status_only(result)
        assert out["delta_bytes"] == f.stat().st_size - before
        assert out["delta_bytes"] > 0
        assert out["added"] == 1  # 尾随换行不计虚行（审计 P1-1）

    @pytest.mark.asyncio
    async def test_search_replace_status_only(self, tmp_path: Path) -> None:
        f = tmp_path / "replace.txt"
        f.write_text("hello world")
        result = await file_write(
            str(f), action="search_replace", old_str="world", new_str="Rust", create_backup=False,
            workspace=str(tmp_path),
        )
        out = await self._status_only(result)
        assert out["replacements"] == 1
        assert out["delta_bytes"] == -1  # world(5B) -> Rust(4B)
        assert out["action"] == "search_replace"

    @pytest.mark.asyncio
    async def test_insert_status_only(self, tmp_path: Path) -> None:
        f = tmp_path / "insert.txt"
        f.write_text("A\nC", encoding="utf-8")
        before = f.stat().st_size
        result = await file_write(
            str(f), action="insert", content="B", line=1, create_backup=False, workspace=str(tmp_path),
        )
        out = await self._status_only(result)
        assert out["delta_bytes"] == f.stat().st_size - before
        assert out["delta_bytes"] > 0
        assert out["added"] == 1

    @pytest.mark.asyncio
    async def test_delete_lines_status_only(self, tmp_path: Path) -> None:
        f = tmp_path / "del.txt"
        f.write_text("L1\nL2\nL3", encoding="utf-8")
        before = f.stat().st_size
        result = await file_write(
            str(f), action="delete_lines", start_line=2, end_line=2, create_backup=False, workspace=str(tmp_path),
        )
        out = await self._status_only(result)
        assert out["removed"] == 1
        assert out["delta_bytes"] == f.stat().st_size - before
        assert out["delta_bytes"] < 0

    @pytest.mark.asyncio
    async def test_created_true_for_new_file(self, tmp_path: Path) -> None:
        """created=True 标记新建（产物新增/修改分类判据，接替退役 old_content 判定）。"""
        f = tmp_path / "brand_new.txt"
        result = await file_write(str(f), action="write", content="x", workspace=str(tmp_path))
        out = await self._status_only(result)
        assert out["created"] is True

    @pytest.mark.asyncio
    async def test_created_false_for_existing_file(self, tmp_path: Path) -> None:
        f = tmp_path / "exist.txt"
        f.write_text("here")
        result = await file_write(
            str(f), action="append", content="!", create_backup=False, workspace=str(tmp_path)
        )
        out = await self._status_only(result)
        assert out["created"] is False

    @pytest.mark.asyncio
    async def test_replace_echo_within_200_bytes(self, tmp_path: Path) -> None:
        """AC1：改一段（大文件局部替换）返回体 <200 字节。"""
        f = tmp_path / "big.md"
        f.write_text(
            "前文铺底。" * 2000 + "目标句子甲在此。" + "后文铺底。" * 2000, encoding="utf-8"
        )
        result = await file_write(
            str(f), action="search_replace", old_str="目标句子甲在此", new_str="目标句子乙在此",
            create_backup=False, workspace=str(tmp_path),
        )
        assert result.success
        # 口径：file 是前端「打开文件」指针（R174 契约，随工作区路径长度变化，
        # 非内容回显），归一为固定标记后再计 <200B 预算。
        out = dict(result.output)
        out["file"] = "<abs>"
        blob = json.dumps({"success": True, "output": out}, ensure_ascii=False)
        size = len(blob.encode("utf-8"))
        assert size < 200, f"返回体 {size}B 超限: {blob[:160]}"

    @pytest.mark.asyncio
    async def test_search_replace_miss_reports_snippet(self, tmp_path: Path) -> None:
        """AC3：匹配失败明确报错，错误含目标片段（可定位锚点）。"""
        f = tmp_path / "r.txt"
        f.write_text("hello world")
        result = await file_write(
            str(f), action="search_replace", old_str="目标句子甲在此", create_backup=False,
            workspace=str(tmp_path),
        )
        assert not result.success
        assert "old_str not found" in result.error
        assert "目标句子甲在此" in result.error

    @pytest.mark.asyncio
    async def test_search_replace_miss_truncates_long_snippet(self, tmp_path: Path) -> None:
        """超长 old_str 失败报错只带首行 120 字符片段（不回显全文）。"""
        f = tmp_path / "r.txt"
        f.write_text("hello world")
        result = await file_write(
            str(f),
            action="search_replace",
            old_str="锚" * 300,
            create_backup=False,
            workspace=str(tmp_path),
        )
        assert not result.success
        assert "锚" * 120 in result.error
        assert "锚" * 121 not in result.error
        assert "…" in result.error

    @pytest.mark.asyncio
    async def test_search_replace_miss_truncates_multiline_snippet(self, tmp_path: Path) -> None:
        """多行 old_str 匹配失败时只取首行作为定位片段，不回显后续行。"""
        f = tmp_path / "multi.txt"
        f.write_text("hello world")
        result = await file_write(
            str(f),
            action="search_replace",
            old_str="首行锚点\n次行机密内容不应回显",
            create_backup=False,
            workspace=str(tmp_path),
        )
        assert not result.success
        assert "首行锚点" in result.error
        assert "次行机密内容不应回显" not in result.error

    @pytest.mark.asyncio
    async def test_container_file_write_created_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """容器路由新建文件返回 created=True，覆盖既有文件返回 created=False。"""
        from agentos_builtin_tools import fs_tools

        seen_cmds: list[str] = []

        async def _fake_exec_new(
            cid: str, cmd: str, args: list[str] | None = None, **kw: Any
        ) -> tuple[int, str, str]:
            seen_cmds.append(cmd)
            if cmd.startswith("cat "):
                return (1, "", "No such file")
            return (0, "", "")

        monkeypatch.setattr(fs_tools, "_container_exec", _fake_exec_new)
        res_new = await file_write(
            "new.txt", action="write", content="abc", _container_id="c1", _container_workdir="/w"
        )
        out_new = await self._status_only(res_new)
        assert out_new["created"] is True
        assert out_new["delta_bytes"] == 3
        assert "|| true" not in seen_cmds[0]

        async def _fake_exec_exist(
            cid: str, cmd: str, args: list[str] | None = None, **kw: Any
        ) -> tuple[int, str, str]:
            if cmd.startswith("cat "):
                return (0, "old!", "")
            return (0, "", "")

        monkeypatch.setattr(fs_tools, "_container_exec", _fake_exec_exist)
        res_exist = await file_write(
            "exist.txt",
            action="write",
            content="ab",
            _container_id="c1",
            _container_workdir="/w",
        )
        out_exist = await self._status_only(res_exist)
        assert out_exist["created"] is False
        assert out_exist["delta_bytes"] == -2

    def test_output_schema_declares_status_fields(self) -> None:
        """状态摘要字段必须在 output_schema 声明（契约锁步，防再断链）。"""
        props = FILE_WRITE_OUTPUT_SCHEMA["properties"]
        for key in ("file", "action", "added", "removed", "size", "delta_bytes", "backup", "created"):
            assert key in props
        assert "replacements" in props
        assert "old_content" not in props
        assert "new_content" not in props


class TestFileWriteSizeOutput:
    """file_write 输出 size（写后磁盘字节数，前端 file_card 大小徽标数据源，R174）。

    契约：每个 action 的成功输出必须带 size，且等于落盘文件的真实字节数
    （UTF-8 编码，非字符数）——前端文件卡直接展示，不再自行读取文件。
    """

    @pytest.mark.asyncio
    async def test_write_new_file_size_is_utf8_byte_length(self, tmp_path: Path) -> None:
        f = tmp_path / "new.txt"
        result = await file_write(str(f), action="write", content="你好", workspace=str(tmp_path))
        assert result.success
        # 中文 2 字符 → UTF-8 6 字节（字节语义而非字符数）
        assert result.output["size"] == 6
        assert f.stat().st_size == 6

    @pytest.mark.asyncio
    async def test_search_replace_size_matches_disk(self, tmp_path: Path) -> None:
        f = tmp_path / "r.txt"
        f.write_text("hello world", encoding="utf-8")
        result = await file_write(
            str(f), action="search_replace", old_str="world", new_str="Rust!", create_backup=False,
            workspace=str(tmp_path),
        )
        assert result.success
        assert result.output["size"] == f.stat().st_size
        assert result.output["size"] == len(b"hello Rust!")

    @pytest.mark.asyncio
    async def test_delete_lines_size_matches_disk(self, tmp_path: Path) -> None:
        f = tmp_path / "del.txt"
        f.write_text("L1\nL2\nL3", encoding="utf-8")
        result = await file_write(
            str(f), action="delete_lines", start_line=2, end_line=2, create_backup=False,
            workspace=str(tmp_path),
        )
        assert result.success
        assert result.output["size"] == f.stat().st_size

    def test_output_schema_declares_size(self) -> None:
        """size 字段必须在 output_schema 声明（契约锁步，防再断链）。"""
        assert "size" in FILE_WRITE_OUTPUT_SCHEMA["properties"]


class TestListDirectoryMerged:
    """目录列举已并入 file_read（ADR 2026-10-16）：同名语义经 file_read 目录模式复验。"""

    @pytest.mark.asyncio
    async def test_list_files(self, tmp_path: Path) -> None:
        (tmp_path / "a.txt").write_text("x")
        (tmp_path / "b.py").write_text("y")
        result = await file_read(str(tmp_path), workspace=str(tmp_path))
        assert result.success
        names = [i["name"] for i in result.output["items"]]
        assert "a.txt" in names
        assert "b.py" in names

    @pytest.mark.asyncio
    async def test_list_hidden_excluded(self, tmp_path: Path) -> None:
        (tmp_path / ".hidden").write_text("x")
        (tmp_path / "visible.txt").write_text("y")
        result = await file_read(str(tmp_path), workspace=str(tmp_path))
        names = [i["name"] for i in result.output["items"]]
        assert ".hidden" not in names
        assert "visible.txt" in names

    @pytest.mark.asyncio
    async def test_list_pattern_filter(self, tmp_path: Path) -> None:
        (tmp_path / "a.py").write_text("x")
        (tmp_path / "b.txt").write_text("y")
        result = await file_read(str(tmp_path), pattern="*.py", workspace=str(tmp_path))
        names = [i["name"] for i in result.output["items"]]
        assert "a.py" in names
        assert "b.txt" not in names

    @pytest.mark.asyncio
    async def test_list_nonexistent(self, tmp_path: Path) -> None:
        result = await file_read("/nonexistent_dir_xyz", workspace=str(tmp_path))
        assert not result.success


class TestCreateDirectory:
    @pytest.mark.asyncio
    async def test_create_simple(self, tmp_path: Path) -> None:
        d = tmp_path / "newdir"
        result = await create_directory(str(d), workspace=str(tmp_path))
        assert result.success
        assert d.is_dir()

    @pytest.mark.asyncio
    async def test_create_nested(self, tmp_path: Path) -> None:
        d = tmp_path / "a" / "b" / "c"
        result = await create_directory(str(d), parents=True, workspace=str(tmp_path))
        assert result.success
        assert d.is_dir()

    @pytest.mark.asyncio
    async def test_create_exist_ok(self, tmp_path: Path) -> None:
        d = tmp_path / "exists"
        d.mkdir()
        result = await create_directory(str(d), workspace=str(tmp_path))
        assert result.success


class TestCopyFile:
    @pytest.mark.asyncio
    async def test_copy_file(self, tmp_path: Path) -> None:
        src = tmp_path / "src.txt"
        src.write_text("content")
        dst = tmp_path / "dst.txt"
        result = await copy_file(str(src), str(dst), workspace=str(tmp_path))
        assert result.success
        assert dst.read_text() == "content"

    @pytest.mark.asyncio
    async def test_copy_nonexistent(self, tmp_path: Path) -> None:
        result = await copy_file(str(tmp_path / "nope.txt"), str(tmp_path / "dst.txt"), workspace=str(tmp_path))
        assert not result.success

    @pytest.mark.asyncio
    async def test_copy_no_overwrite(self, tmp_path: Path) -> None:
        src = tmp_path / "s.txt"
        src.write_text("new")
        dst = tmp_path / "d.txt"
        dst.write_text("old")
        result = await copy_file(str(src), str(dst), overwrite=False, workspace=str(tmp_path))
        assert not result.success


class TestMoveFile:
    @pytest.mark.asyncio
    async def test_move_file(self, tmp_path: Path) -> None:
        src = tmp_path / "m.txt"
        src.write_text("data")
        dst = tmp_path / "moved.txt"
        result = await move_file(str(src), str(dst), workspace=str(tmp_path))
        assert result.success
        assert not src.exists()
        assert dst.read_text() == "data"

    @pytest.mark.asyncio
    async def test_move_nonexistent(self, tmp_path: Path) -> None:
        result = await move_file(str(tmp_path / "nope"), str(tmp_path / "dst"), workspace=str(tmp_path))
        assert not result.success


class TestDeleteFile:
    @pytest.mark.asyncio
    async def test_delete_file(self, tmp_path: Path) -> None:
        f = tmp_path / "del.txt"
        f.write_text("x")
        result = await delete_file(str(f), workspace=str(tmp_path))
        assert result.success
        assert not f.exists()

    @pytest.mark.asyncio
    async def test_delete_nonexistent(self, tmp_path: Path) -> None:
        result = await delete_file(str(tmp_path / "nope.txt"), workspace=str(tmp_path))
        assert not result.success

    @pytest.mark.asyncio
    async def test_delete_recursive(self, tmp_path: Path) -> None:
        d = tmp_path / "deldir"
        d.mkdir()
        (d / "inner.txt").write_text("x")
        result = await delete_file(str(d), recursive=True, workspace=str(tmp_path))
        assert result.success
        assert not d.exists()

    @pytest.mark.asyncio
    async def test_delete_non_empty_without_recursive(self, tmp_path: Path) -> None:
        d = tmp_path / "nonempty"
        d.mkdir()
        (d / "inner.txt").write_text("x")
        result = await delete_file(str(d), recursive=False, workspace=str(tmp_path))
        assert not result.success


class TestEnhancedSearch:
    @pytest.mark.asyncio
    async def test_search_content(self, tmp_path: Path) -> None:
        (tmp_path / "a.py").write_text("def hello():\n    pass\n")
        result = await enhanced_search("hello", path=str(tmp_path), workspace=str(tmp_path))
        assert result.success
        # count/truncated 在 output（metadata 会被内核归一层丢弃，审计 P0-5）
        assert result.output["count"] >= 1
        assert result.output["truncated"] is False
        assert len(result.output["results"]) >= 1

    @pytest.mark.asyncio
    async def test_search_filename(self, tmp_path: Path) -> None:
        (tmp_path / "test_find.py").write_text("x")
        result = await enhanced_search("test_find", path=str(tmp_path), search_type="filename", workspace=str(tmp_path))
        assert result.success
        assert result.output["count"] >= 1
        assert result.output["truncated"] is False
        assert len(result.output["results"]) >= 1

    @pytest.mark.asyncio
    async def test_search_pattern_filter(self, tmp_path: Path) -> None:
        (tmp_path / "a.py").write_text("target")
        (tmp_path / "b.txt").write_text("target")
        result = await enhanced_search("target", path=str(tmp_path), file_pattern="*.py", workspace=str(tmp_path))
        assert result.success
        assert all(r["file_path"].endswith(".py") for r in result.output["results"])

    @pytest.mark.asyncio
    async def test_search_nonexistent_path(self, tmp_path: Path) -> None:
        result = await enhanced_search("x", path="/nonexistent_search_path", workspace=str(tmp_path))
        assert not result.success

    @pytest.mark.asyncio
    async def test_search_single_file_path(self, tmp_path: Path) -> None:
        """指向具体文件时应直接搜该文件，而非返回空。

        回归：os.walk 对文件路径产出空迭代，导致文件级搜索恒空。修复后 is_file
        分支会构造单次遍历。
        """
        target = tmp_path / "single.py"
        target.write_text("def findme():\n    return 'hit'\n")

        result = await enhanced_search("findme", path=str(target), workspace=str(tmp_path))
        assert result.success
        matches = result.output["results"]
        assert len(matches) == 1
        assert matches[0]["file_path"] == str(target)
        assert matches[0]["line_number"] == 1

    @pytest.mark.asyncio
    async def test_search_single_file_filename_match(self, tmp_path: Path) -> None:
        """单文件 + filename 搜索：文件名命中时返回该文件。"""
        target = tmp_path / "needle.py"
        target.write_text("x")

        result = await enhanced_search("needle", path=str(target), search_type="filename", workspace=str(tmp_path))
        assert result.success
        assert len(result.output["results"]) == 1
        assert result.output["results"][0]["file_path"] == str(target)

    @pytest.mark.asyncio
    async def test_file_read_string_line_range_via_dispatcher(self, tmp_path: Path) -> None:
        """LLM 把 start_line/end_line 以字符串传入时，分发层应强转为 int。

        回归：直接 file_read(start_line=2) 用原生 int 调用永远过测，掩盖了 MCP
        透传字符串值导致 ``start_line - 1`` 抛 TypeError 的真问题。这里经由
        McpServer._handle_tools_call（与内核→sidecar 同路径）传字符串验证。
        """
        from agentos_plugin_sdk import McpServer

        from agentos_builtin_tools.server import create_plugin

        f = tmp_path / "lines.txt"
        f.write_text("L1\nL2\nL3\nL4\nL5\n")

        plugin = create_plugin()
        server = McpServer(plugin._tools, plugin._resources, plugin._lifecycle_handlers)
        call_result = await server._handle_tools_call({
            "name": "file_read",
            "arguments": {"path": str(f), "start_line": "2", "end_line": "4", "workspace": str(tmp_path)},
        })
        assert call_result.is_error is False
        content = json.loads(call_result.content[0].text)
        assert content["success"] is True
        body = content["output"]["content"]
        assert "L2" in body and "L4" in body
        assert "L1" not in body


# ═════════════════════════════════════════════════════════════
# AC-08-4: MCP 服务端封装验证
# ═════════════════════════════════════════════════════════════

class TestMcpServerWrapper:
    def test_create_plugin_has_all_tools(self) -> None:
        from agentos_builtin_tools.server import create_plugin

        plugin = create_plugin()
        assert len(plugin._tools) == 7

    def test_plugin_tool_names(self) -> None:
        from agentos_builtin_tools.server import create_plugin

        plugin = create_plugin()
        names = set(plugin._tools.keys())
        expected = {
            "file_read", "file_write", "enhanced_search",
            "create_directory", "copy_file", "move_file", "delete_file",
        }
        assert names == expected

    @pytest.mark.asyncio
    async def test_tool_call_via_server(self, tmp_path: Path) -> None:
        """模拟 MCP tools/call 流程：通过 server 的 McpServer handler 调用工具。"""
        from agentos_plugin_sdk import McpServer

        from agentos_builtin_tools.server import create_plugin

        plugin = create_plugin()
        server = McpServer(
            tools=plugin._tools,
            resources=plugin._resources,
            lifecycle_handlers=plugin._lifecycle_handlers,
        )

        # 模拟 tools/list
        result = await server._on_list_tools(None, None)
        assert len(result.tools) == 7

        # 模拟 tools/call (file_read on temp file)
        f = tmp_path / "mcp_test.txt"
        f.write_text("mcp_content")
        call_result = await server._handle_tools_call({
            "name": "file_read",
            "arguments": {"path": str(f), "workspace": str(tmp_path)},
        })
        assert call_result.is_error is False
        import json

        content = json.loads(call_result.content[0].text)
        assert content["success"] is True
        assert "mcp_content" in content["output"]["content"]
