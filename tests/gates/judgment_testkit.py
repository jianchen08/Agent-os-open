# -*- coding: utf-8 -*-
# @feature: FP-DOCS 文档体系
"""judgment_gate 测试基建：文档夹具构造器与基线写入辅助。

零 AgentOS 依赖口径的镜像：本测试基建只依赖标准库（夹具 `repo` 在
tests/gates/conftest.py 注册）。全部夹具落独立临时 git 仓，不碰本仓跟踪面。
"""

from __future__ import annotations

from pathlib import Path

# 夹具正文模板 -----------------------------------------------------------

FEATURE_TMPL = """---
doc_id: 20990101-fp-x
type: feature
status: active
---

# FP-X

## 说明

测试用功能点。

## AC

### AC-1 示例
**需求描述**
示例需求。
**判定条件**
| 维度 | 契约 | 执行者 | 载体 | 阻断 |
|---|---|---|---|---|
| 渲染 | 行数=数据行数 | 代码 | {carrier} | block |
"""

RECORD_TMPL = """---
doc_id: 20990101-rec-x
type: record
status: {status}
---

# 记录 X

正文。
"""

OLD_TYPE_TMPL = """---
doc_id: 20990101-old-x
type: {old_type}
status: active
---

# 旧类型文档
"""


def make_feature_doc(carrier: str = "tests/test_x.py::test_y") -> str:
    return FEATURE_TMPL.format(carrier=carrier)


def make_record_doc(status: str = "active") -> str:
    return RECORD_TMPL.format(status=status)


def make_old_type_doc(old_type: str = "report") -> str:
    return OLD_TYPE_TMPL.format(old_type=old_type)


def write_base_baseline(repo_root: Path, name: str, counts: dict[str, int], exempt: set[str] | None = None) -> str:
    """在临时仓写基线文件（.github/<name>），返回仓库相对路径。"""
    gh = repo_root / ".github"
    gh.mkdir(exist_ok=True)
    lines = [f"{k}: {v}" for k, v in counts.items()]
    lines += [f"{p}  # 测试豁免" for p in (exempt or set())]
    rel = f".github/{name}"
    (repo_root / rel).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return rel
