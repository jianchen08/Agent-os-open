# -*- coding: utf-8 -*-
"""统一判断体系检查器测试的共享夹具（tests/gates 局部，不外溢）。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
_scripts = str(REPO_ROOT / "scripts")
if _scripts not in sys.path:
    sys.path.insert(0, _scripts)

import judgment_gate as jg  # noqa: E402
from tests.gates.judgment_testkit import make_feature_doc  # noqa: E402


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """独立临时 git 仓（含一次初始提交，保证跟踪面非空）。"""
    root = jg.init_temp_repo(tmp_path)
    (root / "docs").mkdir()
    (root / "docs" / "req").mkdir()
    (root / "docs" / "req" / "FP-X").mkdir()
    (root / "docs" / "req" / "FP-X" / "FP-X.md").write_text(make_feature_doc(), encoding="utf-8")
    jg.commit_all(root, "init")
    return root
