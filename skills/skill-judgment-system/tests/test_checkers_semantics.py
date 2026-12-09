# @feature: FP-DOCS 文档体系 | @ci: python-coverage
"""六个检查器的语义测试（AC-1~AC-6 / AC-8）。

每个检查器在隔离临时仓上经裸进程调用（conftest.run_py），断言可观察行为：
退出码三态 + --json 违例内容。同一行为至少两组有区分度输入（parametrize），
基线棘轮行为（存量不阻、新增即红）在 adopt 套件覆盖，这里验单点语义。
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import pytest

from conftest import commit, make_repo, run_init, run_py


def seeded(tmp_path, name="repo"):
    root = make_repo(tmp_path, name)
    assert run_init("--new", "--type", "coding", cwd=root).returncode == 0
    commit(root, "seed")
    return root


def violations_of(proc) -> list[dict]:
    assert proc.returncode != 0, f"预期红但绿了：{proc.stdout}{proc.stderr}"
    payload = json.loads(proc.stdout)
    return payload["violations"]


# ── AC-1 / AC-4：文档类型与状态枚举（check_doc_types）────────────────────


@pytest.mark.parametrize("old_type", ["requirement", "plan", "ledger", "report"])
def test_doc_types_old_type_red(tmp_path, old_type):
    """旧类型新增即红（基线 0）：四种旧值任一出现都超基线。"""
    root = seeded(tmp_path)
    (root / "docs" / "legacy.md").write_text(
        f"---\ndoc_id: legacy\ntype: {old_type}\nstatus: draft\n---\n\n# 旧类型\n",
        encoding="utf-8",
    )
    kinds = {v["kind"] for v in violations_of(run_py("check_doc_types.py", "--json", cwd=root))}
    assert "old_type" in kinds


@pytest.mark.parametrize("status", ["final", "superseded", "archived", "deprecated"])
def test_doc_types_legal_status_green(tmp_path, status):
    """六态枚举内合法：final/superseded/archived/deprecated 均绿。"""
    root = seeded(tmp_path)
    rec_dir = root / "docs" / "records" / "2026-01"
    rec_dir.mkdir(parents=True, exist_ok=True)
    (rec_dir / "done.md").write_text(
        f"---\ndoc_id: done\ntype: record\nstatus: {status}\n---\n\n# 记录\n",
        encoding="utf-8",
    )
    proc = run_py("check_doc_types.py", cwd=root)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_doc_types_illegal_status_red(tmp_path):
    """status 非枚举值 = block（不可入基线），直接红。"""
    root = seeded(tmp_path)
    rec_dir = root / "docs" / "records" / "2026-01"
    rec_dir.mkdir(parents=True, exist_ok=True)
    (rec_dir / "x.md").write_text(
        "---\ndoc_id: x\ntype: record\nstatus: wip\n---\n\n# 记录\n",
        encoding="utf-8",
    )
    kinds = {v["kind"] for v in violations_of(run_py("check_doc_types.py", "--json", cwd=root))}
    assert "bad_status" in kinds


# ── AC-2 / AC-3 / AC-5：功能点文档结构（check_feature_doc_structure）──────


def test_feature_missing_required_section_red(tmp_path):
    """必备节缺失（缺 ## AC）= block 红。"""
    root = seeded(tmp_path)
    d = root / "docs" / "req" / "DEMO"
    d.mkdir(parents=True)
    (d / "DEMO.md").write_text(
        "---\ndoc_id: demo\ntype: feature\nstatus: active\n---\n\n# 演示\n\n## 说明\n\n只有说明。\n",
        encoding="utf-8",
    )
    kinds = {v["kind"] for v in violations_of(run_py("check_feature_doc_structure.py", "--json", cwd=root))}
    assert "missing_section" in kinds


def test_feature_forbidden_section_red_over_baseline(tmp_path):
    """禁设节（## 约束）= warn 棘轮，基线 0 → 出现即红。"""
    root = seeded(tmp_path)
    d = root / "docs" / "req" / "DEMO"
    d.mkdir(parents=True)
    (d / "DEMO.md").write_text(
        "---\ndoc_id: demo\ntype: feature\nstatus: active\n---\n\n# 演示\n\n## 说明\n\nx\n\n## AC\n\n"
        "### AC-1 a\n\n## 约束\n\n不该有\n",
        encoding="utf-8",
    )
    kinds = {v["kind"] for v in violations_of(run_py("check_feature_doc_structure.py", "--json", cwd=root))}
    assert "forbidden_section" in kinds


def test_feature_forbidden_in_code_fence_green(tmp_path):
    """写法示例：围栏内的 ## 范围 不算节标题。"""
    root = seeded(tmp_path)
    d = root / "docs" / "req" / "DEMO"
    d.mkdir(parents=True)
    (d / "DEMO.md").write_text(
        "---\ndoc_id: demo\ntype: feature\nstatus: active\n---\n\n# 演示\n\n## 说明\n\n"
        "```markdown\n## 范围\n```\n\n## AC\n\n### AC-1 a\n",
        encoding="utf-8",
    )
    assert run_py("check_feature_doc_structure.py", cwd=root).returncode == 0


def test_feature_zero_supplement_green(tmp_path):
    """AC-3：文件夹只有主文件也算完整（零补充说明合法）。"""
    root = seeded(tmp_path)
    d = root / "docs" / "req" / "SOLO"
    d.mkdir(parents=True)
    (d / "SOLO.md").write_text(
        "---\ndoc_id: solo\ntype: feature\nstatus: active\n---\n\n# 独苗\n\n## 说明\n\nx\n\n## AC\n\n### AC-1 a\n",
        encoding="utf-8",
    )
    assert run_py("check_feature_doc_structure.py", cwd=root).returncode == 0


def test_feature_supplement_free_name_green(tmp_path):
    """AC-3：补充说明文件名不限（任意名字不报）。"""
    root = seeded(tmp_path)
    d = root / "docs" / "req" / "DEMO"
    d.mkdir(parents=True)
    (d / "DEMO.md").write_text(
        "---\ndoc_id: demo\ntype: feature\nstatus: active\n---\n\n# 演示\n\n## 说明\n\nx\n\n## AC\n\n### AC-1 a\n",
        encoding="utf-8",
    )
    (d / "灵感草稿笔记.md").write_text(
        "---\ndoc_id: demo-note\ntype: record\nstatus: draft\n---\n\n# 补充说明\n",
        encoding="utf-8",
    )
    assert run_py("check_feature_doc_structure.py", cwd=root).returncode == 0


@pytest.mark.parametrize("layout_case", ["root_loose", "missing_main"])
def test_feature_folder_layout_red(tmp_path, layout_case):
    """AC-5 布局两态：根级散件 / 文件夹缺主件 → warn 棘轮红。"""
    root = seeded(tmp_path)
    if layout_case == "root_loose":
        (root / "docs" / "req" / "loose.md").write_text(
            "---\ndoc_id: loose\ntype: feature\nstatus: active\n---\n\n# 散件\n\n## 说明\n\nx\n\n## AC\n",
            encoding="utf-8",
        )
    else:
        d = root / "docs" / "req" / "NOMAIN"
        d.mkdir(parents=True)
        (d / "other.md").write_text(
            "---\ndoc_id: other\ntype: feature\nstatus: active\n---\n\n# 无主件\n\n## 说明\n\nx\n\n## AC\n",
            encoding="utf-8",
        )
    kinds = {v["kind"] for v in violations_of(run_py("check_feature_doc_structure.py", "--json", cwd=root))}
    expected = "folder_mismatch" if layout_case == "root_loose" else "missing_main_doc"
    assert expected in kinds


# ── AC-4：记录布局与 final 不可改（check_record_layout）──────────────────


@pytest.mark.parametrize("bad_rel", ["loose.md", "draft/x.md", "2026-13/x.md", "deep/2026-01/x.md"])
def test_record_layout_bad_paths_red(tmp_path, bad_rel):
    """一层年月分组：根级散件 / 状态目录 / 非法年月 / 更深嵌套均违例。"""
    root = seeded(tmp_path)
    target = root / "docs" / "records" / bad_rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("---\ndoc_id: r\ntype: record\nstatus: draft\n---\n\n# 记录\n", encoding="utf-8")
    kinds = {v["kind"] for v in violations_of(run_py("check_record_layout.py", "--json", cwd=root))}
    assert "layout" in kinds


def test_record_layout_valid_green(tmp_path):
    """合法布局（YYYY-MM 一层）绿。"""
    root = seeded(tmp_path)
    d = root / "docs" / "records" / "2026-12"
    d.mkdir(parents=True, exist_ok=True)
    (d / "ok.md").write_text("---\ndoc_id: ok\ntype: record\nstatus: draft\n---\n\n# 记录\n", encoding="utf-8")
    assert run_py("check_record_layout.py", cwd=root).returncode == 0


def test_record_final_immutable_uncommitted_drift_red(tmp_path):
    """final 后内容漂移（未提交改动）= block 红。"""
    root = seeded(tmp_path)
    d = root / "docs" / "records" / "2026-01"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "sealed.md"
    f.write_text("---\ndoc_id: sealed\ntype: record\nstatus: final\n---\n\n# 结论 A\n", encoding="utf-8")
    commit(root, "seal final", no_verify=True)
    f.write_text("---\ndoc_id: sealed\ntype: record\nstatus: final\n---\n\n# 结论 B（改了）\n", encoding="utf-8")
    kinds = {v["kind"] for v in violations_of(run_py("check_record_layout.py", "--json", cwd=root))}
    assert "final_drift" in kinds


def test_record_final_committed_drift_red(tmp_path):
    """final 后提交改动同样红（重出须新文件 + supersedes）。"""
    root = seeded(tmp_path)
    d = root / "docs" / "records" / "2026-01"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "sealed.md"
    f.write_text("---\ndoc_id: sealed\ntype: record\nstatus: final\n---\n\n# 结论 A\n", encoding="utf-8")
    commit(root, "seal final", no_verify=True)
    f.write_text("---\ndoc_id: sealed\ntype: record\nstatus: final\n---\n\n# 结论 B\n", encoding="utf-8")
    commit(root, "mutate final", no_verify=True)
    kinds = {v["kind"] for v in violations_of(run_py("check_record_layout.py", "--json", cwd=root))}
    assert "final_drift" in kinds


# ── AC-7：文件归属（check_file_belonging）───────────────────────────────


def test_belonging_classified_green(tmp_path):
    """五类归位路径全部绿：req / PROJECT / guides / records。"""
    root = seeded(tmp_path)
    (root / "docs" / "guides").mkdir(parents=True, exist_ok=True)
    (root / "docs" / "guides" / "howto.md").write_text(
        "---\ndoc_id: howto\ntype: record\nstatus: active\n---\n\n# 指南\n", encoding="utf-8"
    )
    d = root / "docs" / "PROJECT" / "VISION"
    d.mkdir(parents=True, exist_ok=True)
    (d / "VISION.md").write_text(
        "---\ndoc_id: vision\ntype: feature\nstatus: active\n---\n\n# 愿景\n\n## 说明\n\nx\n\n## AC\n",
        encoding="utf-8",
    )
    assert run_py("check_file_belonging.py", cwd=root).returncode == 0


@pytest.mark.parametrize("stray_rel", ["stray.md", "decisions/old-adr.md", "archive/misc.md"])
def test_belonging_unclassified_red(tmp_path, stray_rel):
    """未归五类的散件（docs 根级 / decisions / 遗留子目录）→ warn 棘轮红。"""
    root = seeded(tmp_path)
    target = root / "docs" / stray_rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("---\ndoc_id: stray\ntype: record\nstatus: draft\n---\n\n# 游离\n", encoding="utf-8")
    commit(root, "add stray", no_verify=True)  # 归属检查扫 git 跟踪面，须先提交
    kinds = {v["kind"] for v in violations_of(run_py("check_file_belonging.py", "--json", cwd=root))}
    assert "unclassified" in kinds


def test_belonging_index_exempt(tmp_path):
    """生成物 docs/INDEX.md 豁免（不入归属判定）。"""
    root = seeded(tmp_path)
    assert (root / "docs" / "INDEX.md").is_file()
    assert run_py("check_file_belonging.py", cwd=root).returncode == 0


# ── AC-8：临时区 TTL（check_working_ttl）────────────────────────────────


def _git_date(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")


def test_working_ttl_overdue_red(tmp_path):
    """超 7 天未动的 working 文件进待归位清单（红 + JSON 带路径 + 基线清单含它）。"""
    root = seeded(tmp_path)
    old = int(time.time()) - 8 * 86400
    f = root / "docs" / "working" / "stale.md"
    f.write_text("---\ndoc_id: stale\ntype: record\nstatus: draft\n---\n\n# 旧工作物\n", encoding="utf-8")
    commit(root, "add stale", date=_git_date(old))
    kinds = {v["kind"] for v in violations_of(run_py("check_working_ttl.py", "--json", cwd=root))}
    assert "overdue" in kinds
    base = run_py("check_working_ttl.py", "--init-baseline", cwd=root)
    assert base.returncode == 0
    assert "docs/working/stale.md" in base.stdout, base.stdout


def test_working_ttl_fresh_green(tmp_path):
    """新提交的 working 文件不判龄（无提交史跳过 + 新鲜提交绿）。"""
    root = seeded(tmp_path)
    f = root / "docs" / "working" / "fresh.md"
    f.write_text("---\ndoc_id: fresh\ntype: record\nstatus: draft\n---\n\n# 新工作物\n", encoding="utf-8")
    commit(root, "add fresh")
    assert run_py("check_working_ttl.py", cwd=root).returncode == 0


def test_working_ttl_boundary_exactly_limit_green(tmp_path):
    """TTL 边界内侧不列：限额内文件（限内 1 小时余量，容忍跨进程时钟推进）绿。

    边界外侧（超期即红）由 test_working_ttl_overdue_red（8 天）覆盖；
    真实墙钟在测试与检查器进程间会推进，「恰好等于 7 天」不可稳定表达。"""
    root = seeded(tmp_path)
    near_limit = int(time.time()) - 7 * 86400 + 3600
    f = root / "docs" / "working" / "edge.md"
    f.write_text("---\ndoc_id: edge\ntype: record\nstatus: draft\n---\n\n# 边界内侧\n", encoding="utf-8")
    commit(root, "add edge", date=_git_date(near_limit))
    assert run_py("check_working_ttl.py", cwd=root).returncode == 0


def test_working_ttl_env_override(tmp_path):
    """TTL 天数经环境变量可调（100 天 → 8 天旧文件不再超期）。"""
    root = seeded(tmp_path)
    old = int(time.time()) - 8 * 86400
    f = root / "docs" / "working" / "stale.md"
    f.write_text("---\ndoc_id: stale\ntype: record\nstatus: draft\n---\n\n# 旧工作物\n", encoding="utf-8")
    commit(root, "add stale", date=_git_date(old))
    import os
    import subprocess
    import sys
    from conftest import CHECKERS_DIR

    env = dict(os.environ)
    env["AGENTOS_WORKING_TTL_DAYS"] = "100"
    proc = subprocess.run(
        [sys.executable, str(CHECKERS_DIR / "check_working_ttl.py")],
        cwd=str(root), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


# ── AC-6：索引生成（gen_doc_index）──────────────────────────────────────


def test_doc_index_fresh_green(shell_repo):
    """播种后 INDEX 与源一致 → 绿。"""
    assert run_py("gen_doc_index.py", cwd=shell_repo).returncode == 0


def test_doc_index_stale_red_then_write_green(tmp_path):
    """AC-6 核心语义：改文档没重跑生成 → 红；--write 重生成 → 绿；重复生成幂等。"""
    root = seeded(tmp_path)
    rec_dir = root / "docs" / "records" / "2026-02"
    rec_dir.mkdir(parents=True, exist_ok=True)
    (rec_dir / "new.md").write_text(
        "---\ndoc_id: new\ntype: record\nstatus: draft\n---\n\n# 新记录\n", encoding="utf-8"
    )
    proc = run_py("gen_doc_index.py", "--json", cwd=root)
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["extra"]["stale"] is True
    assert any(v["path"] == "docs/INDEX.md" for v in payload["violations"])
    assert run_py("gen_doc_index.py", "--write", cwd=root).returncode == 0
    first = (root / "docs" / "INDEX.md").read_bytes()
    assert run_py("gen_doc_index.py", "--write", cwd=root).returncode == 0
    assert (root / "docs" / "INDEX.md").read_bytes() == first, "重复生成必须字节级一致（幂等）"
    assert run_py("gen_doc_index.py", cwd=root).returncode == 0


def test_doc_index_contains_sections(tmp_path):
    """索引三类分节且含播种条目（feature / record / INDEX 自身除外）。"""
    root = seeded(tmp_path)
    text = (root / "docs" / "INDEX.md").read_text(encoding="utf-8")
    assert "## 功能点文档" in text
    assert "## 记录" in text
    assert "docs/req/_FEATURE/_FEATURE.md" in text
    assert "docs/PROJECT/coding/coding.md" in text

