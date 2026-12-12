# @feature: FP-DOCS 文档体系 | @ci: python-coverage
"""--staged 暂存面契约测试（审查修复轮补齐：Must Fix #2 行为缺陷回归）。

修复的缺陷：门禁默认扫全工作树 + 默认装 pre-commit → 未跟踪散件阻断一切
提交。修复后：检查器提供 --staged 档（git index 面=提交后将被存在的文件
集，内容读暂存 blob），hook 以 --staged 运行——未跟踪/未暂存内容不进判定。
R2 回归补齐：final 漂移的暂存面执法（S1）与非 sh hook 不改写（S4）。
"""

from __future__ import annotations

import json

from conftest import CHECKER_SCRIPTS, HOOK_TAG, commit, run_git, run_init, run_py, run_seed_checker


def test_staged_ignores_untracked_files(tmp_path):
    """核心回归：未跟踪散件不进暂存面，不阻断与 docs 无关的提交。"""
    root = tmp_path / "untracked"
    root.mkdir()
    assert run_init("--new", "--type", "coding", cwd=root).returncode == 0
    commit(root, "seed")
    # 三种未跟踪形态：无 fm / 旧类型 fm / 布局违例——全树档全会红，暂存面须全绿
    (root / "docs" / "scratch-nofm.md").write_text("# 无 fm 散件\n", encoding="utf-8")
    (root / "docs" / "scratch-old.md").write_text(
        "---\ndoc_id: s\ntype: ledger\nstatus: draft\n---\n\n# 旧类型\n", encoding="utf-8"
    )
    stray = root / "docs" / "records" / "loose.md"
    stray.parent.mkdir(exist_ok=True)
    stray.write_text("---\ndoc_id: l\ntype: record\nstatus: draft\n---\n\n# 布局违例\n", encoding="utf-8")
    for script in CHECKER_SCRIPTS:
        proc = run_seed_checker(root, script, "--staged")
        assert proc.returncode == 0, f"{script} --staged 不该被未跟踪文件阻断：{proc.stdout}{proc.stderr}"


def test_staged_flags_new_violation(tmp_path):
    """暂存区新增违例即红：git add 旧类型文档（未提交）→ --staged 红。"""
    root = tmp_path / "flagnew"
    root.mkdir()
    assert run_init("--new", "--type", "coding", cwd=root).returncode == 0
    commit(root, "seed")
    bad = root / "docs" / "new-legacy.md"
    bad.write_text("---\ndoc_id: nl\ntype: plan\nstatus: draft\n---\n\n# 暂存的旧类型\n", encoding="utf-8")
    assert run_git(root, "add", "-A").returncode == 0
    proc = run_seed_checker(root, "check_doc_types.py", "--staged")
    assert proc.returncode == 1, f"暂存违例应红：{proc.stdout}{proc.stderr}"


def test_staged_judges_index_not_worktree(tmp_path):
    """判定源=暂存内容：工作区改坏但未暂存 → --staged 仍绿。"""
    root = tmp_path / "idxsrc"
    root.mkdir()
    assert run_init("--new", "--type", "coding", cwd=root).returncode == 0
    commit(root, "seed")
    good = root / "docs" / "records" / "2026-04" / "ok.md"
    good.parent.mkdir(parents=True, exist_ok=True)
    good.write_text("---\ndoc_id: ok\ntype: record\nstatus: draft\n---\n\n# 合法\n", encoding="utf-8")
    assert run_git(root, "add", "-A").returncode == 0  # 暂存合法版本
    good.write_text("---\ndoc_id: ok\ntype: record\nstatus: wip\n---\n\n# 工作区改坏未暂存\n", encoding="utf-8")
    proc = run_seed_checker(root, "check_doc_types.py", "--staged")
    assert proc.returncode == 0, f"未暂存的改坏不应进判定：{proc.stdout}{proc.stderr}"


def test_hook_prepend_before_existing_exit(tmp_path):
    """既有 sh hook 以 exit 0 结尾时检查块前置插入（追加在 exit 后=永不可达）。"""
    root = tmp_path / "hookpre"
    root.mkdir()
    assert run_init("--new", "--type", "coding", cwd=root).returncode == 0
    commit(root, "seed")
    hook = root / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho custom-hook\nexit 0\n", encoding="utf-8")
    assert run_init("--adopt", cwd=root).returncode == 0
    text = hook.read_text(encoding="utf-8")
    assert HOOK_TAG in text, "检查块未插入"
    assert text.index(HOOK_TAG) < text.rindex("exit 0"), "检查块在既有 exit 0 之后（永不可达）"
    assert text.startswith("#!/bin/sh"), "shebang 须保留"


def test_hook_skips_non_sh_existing(tmp_path):
    """S4 回归：既有 python hook 不被改写（跳过自动集成），adopt 仍成功且显式告警。"""
    root = tmp_path / "s4hook"
    root.mkdir()
    assert run_init("--new", "--type", "coding", cwd=root).returncode == 0
    commit(root, "seed")
    hook = root / ".git" / "hooks" / "pre-commit"
    custom = "#!/usr/bin/env python3\nprint('custom')\n"
    hook.write_text(custom, encoding="utf-8")
    proc = run_init("--adopt", cwd=root)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert hook.read_text(encoding="utf-8") == custom, "非 sh hook 被改写"
    assert "未自动集成" in proc.stderr, "跳过安装须显式告警"


def test_staged_final_drift_red(tmp_path):
    """S1 回归：HEAD 已 final 的记录，暂存 blob 漂移 → --staged 红（提交前拦截）。"""
    root = tmp_path / "s1drift"
    root.mkdir()
    assert run_init("--new", "--type", "coding", cwd=root).returncode == 0
    commit(root, "seed")
    d = root / "docs" / "records" / "2026-06"
    d.mkdir(parents=True)
    f = d / "sealed.md"
    f.write_text(
        "---\ndoc_id: sealed\ntype: record\nstatus: final\n---\n\n# 定稿\n\n结论：A\n",
        encoding="utf-8",
    )
    assert run_seed_checker(root, "gen_doc_index.py", "--write").returncode == 0
    commit(root, "seal final")  # HEAD 无此文件 → 首次入库，暂存面不报
    f.write_text(
        "---\ndoc_id: sealed\ntype: record\nstatus: final\n---\n\n# 定稿\n\n结论：B（漂移）\n",
        encoding="utf-8",
    )
    assert run_git(root, "add", "-A").returncode == 0
    proc = run_seed_checker(root, "check_record_layout.py", "--staged", "--json")
    assert proc.returncode == 1, f"暂存的 final 漂移应红：{proc.stdout}{proc.stderr}"
    payload = json.loads(proc.stdout)
    assert "final_drift" in {v["kind"] for v in payload["violations"]}
    # 全树档同场景同样红（双档一致）
    assert run_seed_checker(root, "check_record_layout.py").returncode == 1


def test_staged_final_first_promotion_green(tmp_path):
    """首次转正（HEAD 为 draft → 暂存 final）合法：--staged 绿（S1 修复不误伤）。"""
    root = tmp_path / "s1promo"
    root.mkdir()
    assert run_init("--new", "--type", "coding", cwd=root).returncode == 0
    commit(root, "seed")
    d = root / "docs" / "records" / "2026-07"
    d.mkdir(parents=True)
    f = d / "drafted.md"
    f.write_text("---\ndoc_id: drafted\ntype: record\nstatus: draft\n---\n\n# 草稿\n", encoding="utf-8")
    assert run_seed_checker(root, "gen_doc_index.py", "--write").returncode == 0  # 新文档先入索引再提交（hook 暂存面索引闸）
    commit(root, "add draft")
    f.write_text("---\ndoc_id: drafted\ntype: record\nstatus: final\n---\n\n# 定稿\n", encoding="utf-8")
    assert run_git(root, "add", "-A").returncode == 0
    proc = run_seed_checker(root, "check_record_layout.py", "--staged")
    assert proc.returncode == 0, f"首次转正应绿：{proc.stdout}{proc.stderr}"


def test_hook_blocks_staged_violation(tmp_path):
    """端到端：暂存违例文档 → 检查器红（hook 同路径会阻断）；清暂存后未跟踪
    散件不进暂存面——六检查器全绿（对照面）。"""
    root = tmp_path / "hookblock"
    root.mkdir()
    assert run_init("--new", "--type", "coding", cwd=root).returncode == 0
    commit(root, "seed")
    bad = root / "docs" / "hook-legacy.md"
    bad.write_text("---\ndoc_id: hl\ntype: report\nstatus: draft\n---\n\n# hook 应拦住我\n", encoding="utf-8")
    assert run_git(root, "add", "-A").returncode == 0
    proc = run_seed_checker(root, "check_doc_types.py", "--staged")
    assert proc.returncode == 1, f"暂存违例应红：{proc.stdout}{proc.stderr}"
    # 撤销暂存（文件留工作区=未跟踪），恢复种子索引作对照面
    assert run_git(root, "reset", "-q").returncode == 0
    (root / "docs" / "loose-untracked.md").write_text("# 游离未跟踪\n", encoding="utf-8")
    for script in CHECKER_SCRIPTS:
        r = run_py(script, "--staged", cwd=root)
        assert r.returncode == 0, f"{script} --staged 被未跟踪文件阻断：{r.stdout}{r.stderr}"


def test_staged_index_gate_and_write(tmp_path):
    """索引闸暂存面：暂存新文档未重生成索引 → 红；--write 后重新暂存 → 绿。"""
    root = tmp_path / "idxgate"
    root.mkdir()
    assert run_init("--new", "--type", "coding", cwd=root).returncode == 0
    commit(root, "seed")
    rec = root / "docs" / "records" / "2026-05" / "late.md"
    rec.parent.mkdir(parents=True, exist_ok=True)
    rec.write_text("---\ndoc_id: late\ntype: record\nstatus: draft\n---\n\n# 迟到\n", encoding="utf-8")
    assert run_git(root, "add", "-A").returncode == 0
    proc = run_seed_checker(root, "gen_doc_index.py", "--staged")
    assert proc.returncode == 1, f"暂存面索引应判 stale：{proc.stdout}{proc.stderr}"
    assert run_seed_checker(root, "gen_doc_index.py", "--write").returncode == 0
    assert run_git(root, "add", "-A").returncode == 0  # 重生成后重新暂存
    assert run_seed_checker(root, "gen_doc_index.py", "--staged").returncode == 0


def test_staged_index_compares_staged_blob_not_worktree(tmp_path):
    """源与比对对象同为暂存面（共享工作树口径）：别人改脏了工作区 INDEX 但没暂存，
    不阻断本次提交；只在工作区重生成、没暂存 → 仍红（提交里的 INDEX 确实过期）。"""
    root = tmp_path / "idxwt"
    root.mkdir()
    assert run_init("--new", "--type", "coding", cwd=root).returncode == 0
    commit(root, "seed")
    (root / "docs" / "INDEX.md").write_text("别人的未暂存改动\n", encoding="utf-8")
    proc = run_seed_checker(root, "gen_doc_index.py", "--staged")
    assert proc.returncode == 0, f"工作区 INDEX 的未暂存改动不应进判定：{proc.stdout}{proc.stderr}"
    # 对照：全树档读工作区 INDEX，同一场景红——判定源确实换成了暂存 blob
    assert run_seed_checker(root, "gen_doc_index.py").returncode == 1
    rec = root / "docs" / "records" / "2026-08" / "late.md"
    rec.parent.mkdir(parents=True, exist_ok=True)
    rec.write_text("---\ndoc_id: late2\ntype: record\nstatus: draft\n---\n\n# 迟到二\n", encoding="utf-8")
    assert run_git(root, "add", str(rec)).returncode == 0
    assert run_seed_checker(root, "gen_doc_index.py", "--write").returncode == 0  # 只写工作区
    assert run_seed_checker(root, "gen_doc_index.py", "--staged").returncode == 1  # 没暂存 = 提交里仍过期
    assert run_git(root, "add", "docs/INDEX.md").returncode == 0
    assert run_seed_checker(root, "gen_doc_index.py", "--staged").returncode == 0
