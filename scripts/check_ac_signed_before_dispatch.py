"""AC-8 签发闸检查器（FP-JUDGMENT AC-8「AC 须签发才可驱动执行」载体）。

任务书引用的 AC，其所属功能点文档 ``status`` 必须为 ``active``（已签发）；
``draft`` 文档里的 AC 不得出现在任务书的 goal / acceptance_criteria。

设计真值：docs/req/M-ENGINE/FP-JUDGMENT/FP-JUDGMENT.md AC-8（P4 建，2026-12-10）。

引用解析口径（FP-JUDGMENT AC-7 引用写法）：
- 双链 + AC 编号：``[[docs/req/<FP>/<FP>.md]] AC-n``（可靠归属，主检测面）
- 双链 + AC + 声明面：``[[docs/req/...]] AC-18（9 个 service）``（同上，括注剥离）

CLI 契约（judgment_gate 统一契约，check_cli_contract.py 审计）：
    python scripts/check_ac_signed_before_dispatch.py --task-file <path>
        # 门禁：任务书内全部 AC 引用的文档 status=active → 0，否则 1
    python scripts/check_ac_signed_before_dispatch.py --task-file <path> --json
        # 机器可读结果（违例列表 + 引用清单）
    python scripts/check_ac_signed_before_dispatch.py --query "<双链或路径> AC-n"
        # 查询面：该 AC 所属文档当前签发状态与签发时间（AC-8「状态可查」）
    python scripts/check_ac_signed_before_dispatch.py --audit [--root docs/req]
        # 审计面：全量功能点文档的签发状态清单（AC-8「签发留痕」）

三态退出码：绿=0 / 红=1 / 环境错=2；基线缺位 fail-closed（与既有检查器同口径）。

棘轮模型：签发闸是「新增引用即执法」的闸——draft 引用任何存量都不该存在，
不设计数棘轮（无基线文件，违例永远阻断）。豁免走 ``--task-file`` 调用方裁剪，
不在本闸开豁免口（签发闸被豁免 = AC 未定稿施工，正是本闸要拦的事）。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import judgment_gate as jg  # noqa: E402

ROOT = jg.ROOT

# 双链 + AC 编号（含括注声明面）：[[docs/req/.../FP-X.md]] AC-5（…）
_REF_RE = re.compile(
    r"\[\[([^\]\[\|]+\.md)\]\]\s*AC[-_ ]?(\d+)",
)


class RefViolation:
    """一条 draft 引用或不可解析引用。"""

    def __init__(self, path: str, ac_id: str, kind: str, detail: str) -> None:
        self.path = path
        self.ac_id = ac_id
        self.kind = kind  # draft_ref | unresolvable_ref
        self.detail = detail

    def format(self) -> str:
        return f"{self.kind}: [[{self.path}]] AC-{self.ac_id} — {self.detail}"


def extract_ac_refs(text: str) -> list[tuple[str, str]]:
    """从任务书文本提取全部（文档路径, AC 编号）双链引用。

    双链路径剥 ``#锚`` 与括注；AC 编号归一为 ``AC-n``（剥 AC[-_ ] 前缀变体）。
    """
    refs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for m in _REF_RE.finditer(text):
        raw_path = m.group(1).split("#")[0].strip()
        ac_id = f"AC-{int(m.group(2))}"
        key = (raw_path, ac_id)
        if key not in seen:
            seen.add(key)
            refs.append(key)
    return refs


def _read_doc_status(root: Path, rel: str) -> dict[str, str] | None:
    """读功能点文档 frontmatter；文件不存在 → None。"""
    full = root / rel
    if not full.is_file():
        return None
    try:
        text = full.read_text(encoding="utf-8")
    except OSError:
        return None
    return jg.parse_frontmatter(text)


def _sign_time_of(root: Path, rel: str) -> str | None:
    """签发时间 = 该文档 frontmatter ``status: active`` 首次出现的 commit 时间。

    查不到（未签发 / git 不可用）→ None。
    """
    full = root / rel
    if not full.is_file():
        return None
    try:
        out = subprocess.run(
            ["git", "log", "--follow", "--format=%aI", "-S", "status: active", "--", rel],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    lines = [ln.strip() for ln in out.stdout.splitlines() if ln.strip()]
    return lines[-1] if lines else None  # 最早一次 = 首次签发


def check_task_text(text: str, root: Path) -> list[RefViolation]:
    """检查任务书文本内全部 AC 引用的文档签发状态。"""
    violations: list[RefViolation] = []
    for rel, ac_id in extract_ac_refs(text):
        fm = _read_doc_status(root, rel)
        if fm is None:
            violations.append(
                RefViolation(rel, ac_id, "unresolvable_ref", f"引用目标不存在: {rel}")
            )
            continue
        if fm.get("status") != "active":
            violations.append(
                RefViolation(
                    rel,
                    ac_id,
                    "draft_ref",
                    f"所属文档 status={fm.get('status', '缺省')}，draft AC 不得驱动执行",
                )
            )
    return violations


# 裸查询形态（--query 入参）：path AC-n（无双链包装）
_BARE_REF_RE = re.compile(r"^([^\s]+\.md)\s+AC[-_ ]?(\d+)$")


def query_ac(ref: str, root: Path) -> dict[str, object]:
    """查询面：单个引用的签发状态与签发时间。

    支持两种输入形态：``[[path]] AC-n``（双链）与 ``path AC-n``（裸路径）。
    """
    refs = extract_ac_refs(ref) if "[[" in ref else []
    if not refs:
        m = _BARE_REF_RE.match(ref.strip())
        if m:
            refs = [(m.group(1).split("#")[0].strip(), f"AC-{int(m.group(2))}")]
    if not refs:
        return {"error": "引用格式无法解析", "input": ref}
    rel, ac_id = refs[0]
    fm = _read_doc_status(root, rel)
    if fm is None:
        return {"error": "文档不存在", "path": rel, "ac_id": ac_id}
    return {
        "path": rel,
        "ac_id": ac_id,
        "status": fm.get("status", "缺省"),
        "signed_at": _sign_time_of(root, rel),
    }


def audit(root: Path, feature_root: str) -> dict[str, object]:
    """审计面：全量功能点文档签发状态清单（AC-8「签发留痕」）。"""
    entries: list[dict[str, object]] = []
    base = root / feature_root
    if base.is_dir():
        for full in sorted(base.rglob("*.md")):
            rel = full.relative_to(root).as_posix()
            fm = jg.parse_frontmatter(full.read_text(encoding="utf-8"))
            if not fm or fm.get("type") not in ("feature", "design"):
                continue
            entries.append(
                {
                    "path": rel,
                    "status": fm.get("status", "缺省"),
                    "signed_at": _sign_time_of(root, rel)
                    if fm.get("status") == "active"
                    else None,
                }
            )
    return {"feature_root": feature_root, "total": len(entries), "entries": entries}


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    root = root or ROOT
    parser = argparse.ArgumentParser(description="AC-8 签发闸：任务书 AC 引用须出自 active 文档")
    parser.add_argument("--task-file", help="任务书文件路径（必填，除 --query/--audit 外）")
    parser.add_argument("--json", action="store_true", help="机器可读 JSON 输出")
    parser.add_argument("--query", help="查询面：查单个 AC 引用的签发状态")
    parser.add_argument("--audit", action="store_true", help="审计面：全量功能点签发清单")
    parser.add_argument("--root", default="docs/req", help="审计面功能点根目录")
    parser.add_argument("--baseline", help=argparse.SUPPRESS)  # 契约兼容占位，本闸无棘轮
    parser.add_argument(
        "--init-baseline",
        action="store_true",
        help="打印当前基线值（本闸无棘轮：新增引用即执法，基线恒 0）",
    )
    args = parser.parse_args(argv)

    if args.init_baseline:
        print("unresolvable_refs: 0\ndraft_refs: 0")
        return 0

    if args.query:
        print(json.dumps(query_ac(args.query, root), ensure_ascii=False, indent=2))
        return 0
    if args.audit:
        print(json.dumps(audit(root, args.root), ensure_ascii=False, indent=2))
        return 0

    if not args.task_file:
        print("错误：需要 --task-file（或 --query / --audit）", file=sys.stderr)
        return 2
    tf = Path(args.task_file)
    if not tf.is_file():
        print(f"错误：任务书不存在: {args.task_file}", file=sys.stderr)
        return 2

    try:
        text = tf.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"错误：任务书不可读: {exc}", file=sys.stderr)
        return 2

    violations = check_task_text(text, root)
    if args.json:
        print(
            json.dumps(
                {
                    "checker": "ac-signed-before-dispatch",
                    "ok": not violations,
                    "refs": [
                        {"path": rel, "ac_id": ac_id} for rel, ac_id in extract_ac_refs(text)
                    ],
                    "violations": [
                        {"kind": v.kind, "path": v.path, "ac_id": v.ac_id, "detail": v.detail}
                        for v in violations
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        for v in violations:
            print(v.format())
        print(
            f"AC-8 签发闸：{len(violations)} 条违例"
            + ("" if violations else "（全部引用出自 active 文档）")
        )
    return 0 if not violations else 1


if __name__ == "__main__":
    sys.exit(main())
