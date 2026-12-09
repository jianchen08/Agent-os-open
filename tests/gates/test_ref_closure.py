# @feature: FP-GATE 引用闭包门禁 | @ci: python-coverage
"""引用闭包门禁行为测试：R1/R2 孤儿、R3 决策点声明唯一、R4 需求→测试硬阻断。

意图（编码 WHY）：门禁的有效性 = 「注入违规必红、清理后恢复绿」——本文件用 tmp
真实 git 仓库（真实链路，非 mock）锁定四条规则的判别力合同。用户口径：每个文件
至少被一个其他文件引用（入边），无人引用即孤儿；锚点/豁免是仅有的出海口。
全部断言可观察行为（退出码/清单内容），不碰内部实现。

CLI 合同（通用规则 §四锁定）：--scan [--json] / 默认门禁 / --init-baseline。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_scripts = str(ROOT / "scripts")
if _scripts not in sys.path:
    sys.path.insert(0, _scripts)

import check_ref_closure as crc  # noqa: E402


def _cfg(include: str = "docs/", decision_roots: str = "docs/decisions/", req_root: str = "docs/req/") -> str:
    """最小合法配置文本（全部路径可配置——通用性合同的一部分）。"""
    return f"""version: 1
managed:
  include:
    - {include}
  exclude: []
classes:
  {include}: doc
decision_doc_roots:
  - {decision_roots}
decision_types: [feature, record]
declare_relations: [归属, 真值, 验收]
requirements:
  root: {req_root}
  skip_stem_endswith: ["TEMPLATE"]
  skip_stems: ["README"]
anchors: []
exemptions_file: exemptions.txt
baseline_file: baseline.txt
"""


def make_repo(
    tmp_path: Path,
    files: dict[str, str],
    cfg: str | None = None,
    baseline: str | None = None,
    exemptions: str | None = None,
) -> Path:
    """构建 tmp 真实 git 仓库：写文件 + git add（ls-files 面 = 暂存面，无需 commit）。"""
    for rel, content in files.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    (tmp_path / "closure.yaml").write_text(cfg or _cfg(), encoding="utf-8")
    if baseline is not None:
        (tmp_path / "baseline.txt").write_text(baseline, encoding="utf-8")
    if exemptions is not None:
        (tmp_path / "exemptions.txt").write_text(exemptions, encoding="utf-8")
    for argv in (["git", "init"], ["git", "add", "-A"]):
        subprocess.run(argv, cwd=tmp_path, capture_output=True, check=True)
    return tmp_path


def run(tmp_path: Path, *extra: str) -> int:
    return crc.main(["--root", str(tmp_path), "--config", "closure.yaml", *extra])


def scan_json(tmp_path: Path) -> dict:
    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        code = run(tmp_path, "--scan", "--json")
    assert code == 0
    return json.loads(buf.getvalue())


# ── 配置解析（mini YAML 子集）────────────────────────────────────────────


def test_parse_config_subset() -> None:
    """嵌套映射/块列表/行内列表/注释剥离——配置面合同。"""
    raw = crc.parse_config_text(_cfg() + "nonsense line without colon\n# 全行注释\n")
    assert raw["managed"]["include"] == ["docs/"]
    assert raw["decision_types"] == ["feature", "record"]
    assert raw["anchors"] == []
    assert raw["requirements"]["skip_stems"] == ["README"]
    assert raw["classes"]["docs/"] == "doc"


def test_load_config_missing_required_key_fails_closed(tmp_path: Path) -> None:
    """缺 managed.include 的配置 = 环境错误（退出 2），不静默按空集放行。"""
    (tmp_path / "closure.yaml").write_text("version: 1\n", encoding="utf-8")
    assert crc.main(["--root", str(tmp_path), "--config", "closure.yaml"]) == 2


# ── R1/R2 孤儿判定（用户口径：至少被一个其他文件引用）────────────────────


def test_orphan_detected_and_reference_frees(tmp_path: Path) -> None:
    """两组输入：被引用者不红；引用了别人但自己无人引用也是孤儿（入边口径）。"""
    with_ref = make_repo(
        tmp_path / "a",
        {
            "docs/a.md": "见 docs/b.md 实现与 docs/c.md。",
            "docs/b.md": "b",
            "docs/c.md": "c",
        },
    )
    data = scan_json(with_ref)
    assert [o["path"] for o in data["orphans"]] == ["docs/a.md"]
    assert data["orphan_count_by_class"] == {"doc": 1}

    no_ref = make_repo(
        tmp_path / "b",
        {"docs/a.md": "a", "docs/b.md": "b"},
    )
    assert len(scan_json(no_ref)["orphans"]) == 2


def test_tail_reference_and_ambiguity(tmp_path: Path) -> None:
    """尾段唯一性：唯一尾段可作定位符；同名歧义尾段不引用任何一个（防假绿）。"""
    unique = make_repo(
        tmp_path / "u",
        {"docs/x.md": "实现见 only/deep.py", "docs/src/only/deep.py": "# 设计见 docs/x.md\nx = 1"},
    )
    assert scan_json(unique)["orphans"] == []

    ambiguous = make_repo(
        tmp_path / "m",
        {
            "docs/p1/same.py": "a = 1",
            "docs/p2/same.py": "b = 2",
            "docs/x.md": "见 same.py",
        },
    )
    assert len(scan_json(ambiguous)["orphans"]) == 3  # 歧义裸名谁也不救

    disambiguated = make_repo(
        tmp_path / "d",
        {
            "docs/p1/same.py": "a = 1",
            "docs/p2/same.py": "b = 2",
            "docs/x.md": "见 p1/same.py",
        },
    )
    assert {o["path"] for o in scan_json(disambiguated)["orphans"]} == {"docs/p2/same.py", "docs/x.md"}


def test_cjk_path_reference(tmp_path: Path) -> None:
    """中文命名文件的路径引用可抽取（CJK 字符类回归锁）：中文路径引用生效，引用者自身仍按入边口径判定。"""
    repo = make_repo(
        tmp_path,
        {
            "docs/中文实现.md": "设计依据见 设计/组件规范.md",
            "docs/设计/组件规范.md": "规范正文",
        },
    )
    paths = {o["path"] for o in scan_json(repo)["orphans"]}
    assert "docs/设计/组件规范.md" not in paths  # 中文路径尾段引用被识别
    assert "docs/中文实现.md" in paths  # 引用他人不豁免自身无入边


def test_lockfile_not_managed(tmp_path: Path) -> None:
    """锁文件 = 包管理器管辖面（第三方依赖判据），不入受管面。"""
    repo = make_repo(tmp_path, {"docs/x.md": "x", "plugins/lib/uv.lock": "[package]\n"})
    assert [o["path"] for o in scan_json(repo)["orphans"]] == ["docs/x.md"]


def test_binary_asset_not_managed(tmp_path: Path) -> None:
    """二进制资产默认不受管（通用规则 §1.1）：png 等非文本格式不入孤儿计数。"""
    repo = make_repo(tmp_path, {"docs/x.md": "x", "docs/shot.png": "\x89PNG\r\n"})
    assert [o["path"] for o in scan_json(repo)["orphans"]] == ["docs/x.md"]


def test_import_alias_resolution(tmp_path: Path) -> None:
    """import 省略扩展名：唯一命中算引用（bell→bell.tsx）；双扩展名并存=歧义不算。"""
    unique = make_repo(
        tmp_path / "u",
        {"docs/app.ts": "import { Bell } from './assets/bell'", "docs/assets/bell.tsx": "export const Bell = 1"},
    )
    # bell.tsx 被 import 别名解救；app.ts 自身无入边仍按孤儿口径上报（入边口径一致性）
    assert [o["path"] for o in scan_json(unique)["orphans"]] == ["docs/app.ts"]

    ambiguous = make_repo(
        tmp_path / "m",
        {
            "docs/app.ts": "import { Bell } from './assets/bell'",
            "docs/assets/bell.tsx": "export const Bell = 1",
            "docs/assets/bell.ts": "export const Bell = 2",
        },
    )
    assert len(scan_json(ambiguous)["orphans"]) == 3  # 歧义谁也不救


def test_hub_target_exempt_from_duplicate(tmp_path: Path) -> None:
    """功能点枢纽：多份决策文档声明指向同一份 feature 不是决策点重复（扇入常态）。"""
    fm = "---\ndoc_id: {did}\ntype: {typ}\nstatus: active\n---\n\n{body}\n"
    repo = make_repo(tmp_path, {
        "docs/req/RQ-HUB.md": fm.format(did="20260101-hub", typ="feature", body="需求枢纽"),
        "docs/decisions/d1.md": fm.format(did="20260101-d1", typ="record", body="[[20260101-hub|归属|服务该需求]]"),
        "docs/decisions/d2.md": fm.format(did="20260101-d2", typ="record", body="[[20260101-hub|真值|另一决策点]]"),
    })
    assert scan_json(repo)["duplicate_decl_groups"] == []


def test_sources_beyond_managed_face(tmp_path: Path) -> None:
    """受管面外文件（根 README）的提及同样赋予有位置——受管面约束入边，不约束出处。"""
    cfg = _cfg().replace("managed:\n  include:\n    - docs/\n", "managed:\n  include:\n    - docs/deep/\n")
    repo = make_repo(tmp_path, {
        "README.md": "详见 docs/deep/hidden.md",
        "docs/deep/hidden.md": "被根 README 引用",
    }, cfg=cfg)
    assert scan_json(repo)["orphans"] == []


def test_self_mention_is_not_reference(tmp_path: Path) -> None:
    """文件只提自身路径 = 仍孤儿（自引用剔除）。"""
    repo = make_repo(tmp_path, {"docs/d.md": "本文件 docs/d.md 说明自身"})
    assert [o["path"] for o in scan_json(repo)["orphans"]] == ["docs/d.md"]


def test_anchor_and_exemption_remove_orphans(tmp_path: Path) -> None:
    """锚点与豁免都不计入孤儿：锚点走配置，豁免走账本文件（逐行 # 归因）。"""
    cfg = _cfg().replace("anchors: []", 'anchors:\n  - "docs/root.md"')
    repo = make_repo(
        tmp_path,
        {"docs/root.md": "根", "docs/ex.md": "被豁免（另见 docs/x.md）", "docs/x.md": "见 docs/root.md 与 docs/ex.md"},
        cfg=cfg,
        exemptions="docs/ex.md  # 归因：历史件待收敛\n",
    )
    assert scan_json(repo)["orphans"] == []


def test_git_fallback_inventory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """git 不可用时回退磁盘枚举（同一判据，清单来源降级不静默失败）。"""
    repo = make_repo(tmp_path, {"docs/a.md": "a", "docs/b.md": "依赖 docs/a.md"})
    monkeypatch.setattr(crc, "git_ls_files", lambda _root: (_ for _ in ()).throw(RuntimeError("no git")))
    data = scan_json(repo)
    assert [o["path"] for o in data["orphans"]] == ["docs/b.md"]


def test_exclude_prefix_removes_subtree(tmp_path: Path) -> None:
    """排除前缀的子树不入受管面（素材池/副本场景）。"""
    cfg = _cfg().replace("  exclude: []", "  exclude:\n    - docs/material/")
    repo = make_repo(
        tmp_path,
        {"docs/x.md": "x", "docs/material/m.md": "m"},
        cfg=cfg,
    )
    data = scan_json(repo)
    assert [o["path"] for o in data["orphans"]] == ["docs/x.md"]


# ── R3 决策点声明唯一 ────────────────────────────────────────────────────


def test_wikilink_docid_resolution_and_single_declaration(tmp_path: Path) -> None:
    """doc_id 双链解析成引用（互指双方均有入边）；单份声明不构成重复组。"""
    fm = "---\ndoc_id: {did}\ntype: record\nstatus: active\n---\n\n{body}\n"
    repo = make_repo(
        tmp_path,
        {
            "docs/decisions/d1.md": fm.format(did="20260101-aa", body="决策：[[20260101-bb|归属|该决策点的唯一文档]]"),
            "docs/decisions/d2.md": fm.format(did="20260101-bb", body="[[20260101-aa|依据|互指解析]]"),
        },
    )
    data = scan_json(repo)
    assert data["orphans"] == []  # doc_id 双链若未解析，双方都是孤儿
    assert data["duplicate_decl_groups"] == []


def test_duplicate_declaration_group(tmp_path: Path) -> None:
    """两份决策文档以声明类关系指向同一目标 → 重复组；事实提及（报告类/无关类）不算。"""
    fm = "---\ndoc_id: {did}\ntype: {typ}\nstatus: active\n---\n\n{body}\n"
    base = {
        "docs/decisions/target.md": fm.format(did="20260101-tt", typ="record", body="目标"),
        "docs/decisions/d1.md": fm.format(did="20260101-d1", typ="record", body="[[20260101-tt|归属|唯一]]"),
    }
    dup = make_repo(tmp_path / "dup", {
        **base,
        "docs/decisions/d2.md": fm.format(did="20260101-d2", typ="record", body="[[20260101-tt|真值|第二份声明]]"),
    })
    groups = scan_json(dup)["duplicate_decl_groups"]
    assert len(groups) == 1
    assert groups[0]["target"] == "docs/decisions/target.md"
    assert groups[0]["docs"] == ["docs/decisions/d1.md", "docs/decisions/d2.md"]

    single = make_repo(tmp_path / "single", base)
    assert scan_json(single)["duplicate_decl_groups"] == []

    fact = make_repo(tmp_path / "fact", {
        **base,
        "docs/reports/r.md": fm.format(did="20260101-r1", typ="record", body="[[20260101-tt|依赖|事实性提及不算声明]]"),
    })
    assert scan_json(fact)["duplicate_decl_groups"] == []


# ── R4 需求引用测试（硬阻断 + 豁免）──────────────────────────────────────


def test_req_test_carrier_rules(tmp_path: Path) -> None:
    """四组输入：active 有真实载体=过；active 零载体=红；active 载体文件不存在=红；draft 无载体=过。"""
    req_fm = "---\ndoc_id: {did}\ntype: feature\nstatus: {status}\n---\n\n{body}\n"
    good = make_repo(tmp_path / "g", {
        "docs/req/RQ-1.md": req_fm.format(did="20260101-rq1", status="active", body="载体：docs/test_ok.py::test_x"),
        "docs/test_ok.py": "def test_x():\n    assert True\n",
        "docs/req/README.md": "方法论文档（skip_stems）",
        "docs/req/RQ-T-TEMPLATE.md": "模板（skip_stem_endswith）",
    }, baseline="orphans: 99\nduplicate_decl_groups: 9\n")
    assert run(good) == 0

    missing = make_repo(
        tmp_path / "m",
        {"docs/req/RQ-2.md": req_fm.format(did="20260101-rq2", status="active", body="无任何载体")},
        baseline="orphans: 9\nduplicate_decl_groups: 9\n",
    )
    assert run(missing) == 1

    dangling = make_repo(tmp_path / "d", {
        "docs/req/RQ-3.md": req_fm.format(did="20260101-rq3", status="active", body="载体：docs/test_ghost.py（不存在）"),
    }, baseline="orphans: 9\nduplicate_decl_groups: 9\n")
    assert run(dangling) == 1

    draft_req = make_repo(tmp_path / "dr", {
        "docs/req/RQ-4.md": req_fm.format(did="20260101-rq4", status="draft", body="草案阶段尚无载体"),
    }, baseline="orphans: 9\nduplicate_decl_groups: 9\n")
    assert run(draft_req) == 0


def test_req_exemption_registry(tmp_path: Path) -> None:
    """R4 豁免登记后硬阻断放行（收敛路径：修一件撤一条）。"""
    active_missing = "---\ndoc_id: 20260101-rq2\ntype: feature\nstatus: active\n---\n\n无任何载体\n"
    repo = make_repo(tmp_path, {
        "docs/req/RQ-2.md": active_missing,
    }, baseline="orphans: 9\nduplicate_decl_groups: 9\n", exemptions="docs/req/RQ-2.md  # 归因：载体待补\n")
    assert run(repo) == 0


# ── 基线棘轮 ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("baseline", "expected"), [("orphans: 1\nduplicate_decl_groups: 0\n", 0), ("orphans: 0\nduplicate_decl_groups: 0\n", 1)])
def test_baseline_ratchet(tmp_path: Path, baseline: str, expected: int) -> None:
    """计算违例 ≤ 基线过，> 基线红（只减不增）。"""
    repo = make_repo(tmp_path, {"docs/a.md": "a", "docs/b.md": "依赖 docs/a.md"}, baseline=baseline)
    assert run(repo) == expected


def test_missing_or_malformed_baseline_fails_closed(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, {"docs/a.md": "a"})
    assert run(repo) == 2  # 无基线文件 → fail-closed
    (tmp_path / "baseline.txt").write_text("orphans: abc\n", encoding="utf-8")
    assert run(repo) == 2  # 基线值非法 → fail-closed


# ── 判别力端到端（门禁有效性合同）────────────────────────────────────────


def test_gate_end_to_end_red_green(tmp_path: Path) -> None:
    """注入违规必红、清理后恢复绿——三类违例各验一次（CI 常驻的判别力证据）。"""
    fm = "---\ndoc_id: {did}\ntype: record\nstatus: active\n---\n\n{body}\n"
    req_fm = "---\ndoc_id: {did}\ntype: feature\nstatus: active\n---\n\n{body}\n"
    files = {
        "docs/a.md": "见 docs/b.md",
        "docs/b.md": "依赖 docs/a.md",
        "docs/req/RQ-9.md": req_fm.format(did="20260101-rq9", body="载体：docs/test_r9.py"),
        "docs/test_r9.py": "def test_r9():\n    assert True\n",
        "docs/decisions/t.md": fm.format(did="20260101-t1", body="目标"),
    }
    cfg = _cfg().replace("anchors: []", 'anchors:\n  - "docs/req/RQ-9.md"\n  - "docs/decisions/t.md"')
    repo = make_repo(tmp_path, files, cfg=cfg, baseline="orphans: 0\nduplicate_decl_groups: 0\n")
    assert run(repo) == 0  # 全绿起点

    # 注入零引用文件 → 必红
    (tmp_path / "docs" / "orphan.md").write_text("孤儿", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, capture_output=True, check=True)
    assert run(repo) == 1
    (tmp_path / "docs" / "orphan.md").unlink()
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, capture_output=True, check=True)
    assert run(repo) == 0

    # 注入不引用测试的 active 需求 → 必红（R4 硬阻断；其孤儿入边违例同时成立）
    (tmp_path / "docs" / "req" / "RQ-BAD.md").write_text(
        req_fm.format(did="20260101-rqbad", body="无载体"), encoding="utf-8"
    )
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, capture_output=True, check=True)
    assert run(repo) == 1
    (tmp_path / "docs" / "req" / "RQ-BAD.md").unlink()
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, capture_output=True, check=True)

    # 注入指向既有决策点的第二份决策文档 → 必红（t2 无入边；重复组判定另有专项用例）
    (tmp_path / "docs" / "decisions" / "t2.md").write_text(
        fm.format(did="20260101-t2", body="[[20260101-t1|归属|重复声明]]"), encoding="utf-8"
    )
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, capture_output=True, check=True)
    assert run(repo) == 1
    (tmp_path / "docs" / "decisions" / "t2.md").unlink()
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, capture_output=True, check=True)
    assert run(repo) == 0


# ── CLI 合同 ─────────────────────────────────────────────────────────────


def test_init_baseline_prints_counts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = make_repo(tmp_path, {"docs/a.md": "a", "docs/b.md": "依赖 docs/a.md"})
    assert run(repo, "--init-baseline") == 0
    out = capsys.readouterr().out
    assert "orphans: 1" in out
    assert "duplicate_decl_groups: 0" in out


def test_missing_config_fails_closed(tmp_path: Path) -> None:
    assert crc.main(["--root", str(tmp_path), "--config", "nope.yaml"]) == 2
