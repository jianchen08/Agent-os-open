# @feature: FP-DOCS 文档体系 | @ci: python-coverage
"""init.py --adopt 老项目收编测试（AC-10「老项目不阻」）。

契约：--adopt 扫存量、生成基线棘轮、补 frontmatter、装 hook——
存量违例全进基线（只减不增），既有提交不被阻断；新增违例即红。
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

from conftest import (
    CHECKER_SCRIPTS,
    HOOK_TAG,
    commit,
    make_repo,
    run_init,
    run_seed_checker,
)


def _git_date(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")


def make_legacy_project(tmp_path) -> object:
    """典型老项目：无 fm 文档、旧类型 fm、游离散件、records 乱放、working 超期。"""
    root = make_repo(tmp_path, "legacy")
    docs = root / "docs"
    (docs / "adr").mkdir(parents=True)
    (docs / "records").mkdir(parents=True)
    (docs / "working").mkdir(parents=True)
    # ① 无 frontmatter 的存量文档
    (docs / "笔记.md").write_text("# 老笔记\n\n没有 frontmatter。\n", encoding="utf-8")
    # ② 已有 fm 的旧类型文档
    (docs / "adr" / "old-decision.md").write_text(
        "---\ndoc_id: old-decision\ntype: adr\nstatus: draft\n---\n\n# 旧决策\n",
        encoding="utf-8",
    )
    # ③ records 根级散件（布局违例）
    (docs / "records" / "scattered.md").write_text(
        "---\ndoc_id: scattered\ntype: report\nstatus: draft\n---\n\n# 散记录\n",
        encoding="utf-8",
    )
    (root / "scripts").mkdir()
    # ④ working 超期文件（8 天前提交）
    stale = docs / "working" / "old-draft.md"
    stale.write_text("过期草稿", encoding="utf-8")
    commit(root, "legacy state", date=_git_date(int(time.time()) - 8 * 86400))
    return root


def test_adopt_legacy_project_all_green(tmp_path):
    """AC-10 核心：老项目 adopt 后六个检查器全绿（存量全进基线，提交不被阻断）。"""
    root = make_legacy_project(tmp_path)
    proc = run_init("--adopt", cwd=root)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    commit(root, "adopt: baselines + hooks")
    for script in CHECKER_SCRIPTS:
        result = run_seed_checker(root, script)
        assert result.returncode == 0, f"{script} 在收编后应绿：{result.stdout}{result.stderr}"


def test_adopt_generates_baselines(tmp_path):
    """adopt 生成五份基线文件，计数非零（真实存量入账）。"""
    root = make_legacy_project(tmp_path)
    assert run_init("--adopt", cwd=root).returncode == 0
    doc_types = (root / ".github" / "doc-types-baseline.txt").read_text(encoding="utf-8")
    assert "old_types:" in doc_types
    count = int(doc_types.split("old_types:")[1].split()[0])
    assert count >= 1, f"旧类型存量应入账，基线={doc_types}"
    ttl = (root / ".github" / "working-ttl-baseline.txt").read_text(encoding="utf-8")
    assert "docs/working/old-draft.md" in ttl, "working 超期存量应列豁免行"
    layout = (root / ".github" / "record-layout-baseline.txt").read_text(encoding="utf-8")
    assert "layout_violations:" in layout


def test_adopt_new_violation_still_red(tmp_path):
    """棘轮语义：收编后新增同类违例 → 红（只减不增生效）。"""
    root = make_legacy_project(tmp_path)
    assert run_init("--adopt", cwd=root).returncode == 0
    commit(root, "adopt")
    (root / "docs" / "another-legacy.md").write_text(
        "---\ndoc_id: another\ntype: plan\nstatus: draft\n---\n\n# 新增旧类型\n",
        encoding="utf-8",
    )
    result = run_seed_checker(root, "check_doc_types.py")
    assert result.returncode == 1, f"新增旧类型应超基线红：{result.stdout}{result.stderr}"


def test_adopt_backfills_frontmatter_preserving_body(tmp_path):
    """补 frontmatter：无 fm 文件获得 fm 且正文原样保留；已有 fm 文件字节不动。"""
    root = make_legacy_project(tmp_path)
    existing = root / "docs" / "adr" / "old-decision.md"
    before = existing.read_bytes()  # 文本模式写入的行尾随平台（Windows 为 CRLF）：断言字节全等而非字面量
    assert run_init("--adopt", cwd=root).returncode == 0
    text = (root / "docs" / "笔记.md").read_text(encoding="utf-8")
    assert text.startswith("---\n"), "无 fm 存量应补 fm"
    assert "# 老笔记" in text, "原正文必须原样保留"
    assert "type:" in text and "status:" in text and "doc_id:" in text
    assert existing.read_bytes() == before, "已有 fm 的文件不应被改写"


def test_adopt_idempotent(tmp_path):
    """adopt 幂等：跑两遍，无 fm 文件清零后不再变动，基线稳定。"""
    root = make_legacy_project(tmp_path)
    assert run_init("--adopt", cwd=root).returncode == 0
    first = (root / ".github" / "doc-types-baseline.txt").read_bytes()
    assert run_init("--adopt", cwd=root).returncode == 0
    assert (root / ".github" / "doc-types-baseline.txt").read_bytes() == first, "基线应稳定"


def test_adopt_non_git_dir_env_error(tmp_path):
    """非 git 目录 adopt → 环境错 2（TTL 基线依赖 git 提交时间）。"""
    root = tmp_path / "plain"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "a.md").write_text("内容", encoding="utf-8")
    proc = run_init("--adopt", cwd=root)
    assert proc.returncode == 2, f"非 git 目录应退出 2：{proc.stdout}{proc.stderr}"


def test_adopt_installs_hook(tmp_path):
    """adopt 装 pre-commit hook（老项目也要门禁）。"""
    root = make_legacy_project(tmp_path)
    assert run_init("--adopt", cwd=root).returncode == 0
    assert (root / ".git" / "hooks" / "pre-commit").is_file()


def test_adopt_backfills_missing_status(tmp_path):
    """「有 fm 但缺 status」遗留形态：adopt 补 status: draft，收编后门禁绿
    （审查 Must Fix #1 回归——修复前该形态静默跳过 → 后续 block 红阻断提交）。"""
    root = make_repo(tmp_path, "fm-nostatus")
    docs = root / "docs"
    docs.mkdir(parents=True)
    (docs / "half.md").write_text(
        "---\ndoc_id: half\ntype: ledger\n---\n\n# 有 fm 缺 status 的存量\n",
        encoding="utf-8",
    )
    (docs / "notype.md").write_text(
        "---\nstatus: draft\n---\n\n# 有 fm 缺 type 的存量\n",
        encoding="utf-8",
    )
    commit(root, "legacy state", no_verify=True)
    proc = run_init("--adopt", cwd=root)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    half = (docs / "half.md").read_text(encoding="utf-8")
    assert "status: draft" in half, "缺 status 未补"
    notype = (docs / "notype.md").read_text(encoding="utf-8")
    assert "type: record" in notype, "缺 type 未补"
    assert "# 有 fm 缺 status 的存量" in half, "正文被破坏"
    commit(root, "adopt commit")
    for script in CHECKER_SCRIPTS:
        result = run_seed_checker(root, script)
        assert result.returncode == 0, f"{script} 收编后应绿：{result.stdout}{result.stderr}"


def test_adopt_prepends_block_to_existing_hook(tmp_path):
    """既有 hook 以 exit 0 结尾：检查块前置插入而非追加（审查 Should Fix #6 回归）。"""
    root = make_repo(tmp_path, "hook-exist")
    (root / "docs").mkdir()
    (root / "docs" / "x.md").write_text("# 内容\n", encoding="utf-8")
    commit(root, "legacy", no_verify=True)
    hook = root / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\necho custom\nexit 0\n", encoding="utf-8")
    assert run_init("--adopt", cwd=root).returncode == 0
    text = hook.read_text(encoding="utf-8")
    assert HOOK_TAG in text
    assert text.index(HOOK_TAG) < text.rindex("exit 0"), "检查块被追加在 exit 0 之后（不可达）"


def test_adopt_legalizes_illegal_status(tmp_path):
    """S2 回归：非法 status 存量 adopt 原地 legalization（改写 draft），不阻断提交。"""
    root = make_repo(tmp_path, "illegal-status")
    docs = root / "docs"
    docs.mkdir(parents=True)
    f = docs / "wip.md"
    f.write_text(
        "---\ndoc_id: wip\ntype: record\nstatus: wip\n---\n\n# 非法 status 存量\n",
        encoding="utf-8",
    )
    commit(root, "legacy state", no_verify=True)
    proc = run_init("--adopt", cwd=root)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    text = f.read_text(encoding="utf-8")
    assert "status: draft" in text, "非法 status 未 legalization"
    assert "status: wip" not in text, "非法值未被替换"
    assert "# 非法 status 存量" in text, "正文被破坏"
    commit(root, "adopt commit")
    for script in CHECKER_SCRIPTS:
        result = run_seed_checker(root, script)
        assert result.returncode == 0, f"{script} 收编后应绿：{result.stdout}{result.stderr}"
