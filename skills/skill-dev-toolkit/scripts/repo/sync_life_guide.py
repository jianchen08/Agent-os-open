#!/usr/bin/env python3
"""HowToLiveBetter（高性价比人生指南）→ AgentOS 记忆库 同步脚本。

把上游 github.com/eternity4719/HowToLiveBetter 的 34 章 book/*.md 逐章经
memory 插件导入端点入库（POST /ext/memory_tool/import_text → MemoryTool
import_text → hindsight.import_document；身份取内核注入的 x-agentos-user）。

流程：
  1. 获取上游：--repo-dir 指定既有克隆；否则浅克隆到 --work-dir（缺省
     .zctmp/sync_life_guide/HowToLiveBetter）。克隆失败如实报错退出（禁静默）。
  2. 登录目标内核：POST /api/v1/auth/login（username=admin）换 Bearer。
     口令来源（顺序固定，.env 是真值面优先于环境变量历史快照——
     scripts/health_probe.py 同序同依据）：--password > 用户空间
     %APPDATA%/agentos/.env > 仓根 .env > AGENTOS_ADMIN_PASSWORD。
  3. 预检（只读）：GET /ext/hindsight_memory_service/stats —— 后端未初始化，
     或默认库不是统一记忆库（memory 按会话分库时，导入落调用者身份库、agent
     检索走会话库，两者不相交）即中止。
  4. 逐章导入（追加语义）：台账（--ledger，缺省 data/life_guide_memory_ledger.json）
     记每章 sha256；内容未变的章节跳过，--reimport 强制重导。memory 侧无按名
     删除面，重导 = 新版与旧版并存（报告如实标注）。
  5. 报告落盘 markdown：成功 / 降级 / 失败 / 跳过 四节。

用法：
    python scripts/sync_life_guide.py --dry-run          # 盘点 + 预检，不写库
    python scripts/sync_life_guide.py                    # 全量 34 章（上游克隆）
    python scripts/sync_life_guide.py --only 01,02       # 指定章节
    python scripts/sync_life_guide.py \\
        --repo-dir plugins/shared/mode_personal/skills/life-decision-guide \\
        --base-url http://127.0.0.1:9101                 # 装机实例 + 仓内随包章节

退出码：0 = 全部章节成功（含降级与跳过）；1 = 有失败/环境不可用。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
UPSTREAM_URL = "https://github.com/eternity4719/HowToLiveBetter.git"
DEFAULT_WORK_DIR = ROOT / ".zctmp" / "sync_life_guide" / "HowToLiveBetter"
DEFAULT_BASE_URL = "http://127.0.0.1:9100"
EXPECTED_CHAPTERS = 34
IMPORT_PATH = "/ext/memory_tool/import_text"
STATS_PATH = "/ext/hindsight_memory_service/stats"
DEFAULT_EXPECT_BANK = "agentos-memory"
DEFAULT_LEDGER = ROOT / "data" / "life_guide_memory_ledger.json"
REQUEST_TIMEOUT_S = 60
IMPORT_TIMEOUT_S = 360


# ── 口令面（.env 真值面优先；错误口令触发内核断连非 401，禁历史值）──────────


def _read_env_password(env_path: Path) -> str | None:
    """从 .env 文件读 AGENTOS_ADMIN_PASSWORD（缺文件/缺键 = None）。"""
    try:
        lines = env_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for raw in lines:
        if raw.startswith("AGENTOS_ADMIN_PASSWORD="):
            value = raw.split("=", 1)[1].strip()
            if value:
                return value
    return None


def resolve_password(explicit: str | None) -> tuple[str | None, str]:
    """口令解析（顺序固定）：--password > 用户空间 .env > 仓根 .env > 环境变量。

    返回 (口令, 来源说明)；都缺 = (None, 来源说明)。
    """
    if explicit and explicit.strip():
        return explicit.strip(), "--password 参数"
    appdata = os.environ.get("APPDATA")
    if appdata:
        pw = _read_env_password(Path(appdata) / "agentos" / ".env")
        if pw:
            return pw, "用户空间 .env（%APPDATA%/agentos/.env）"
    pw = _read_env_password(ROOT / ".env")
    if pw:
        return pw, "仓根 .env"
    env_pw = os.environ.get("AGENTOS_ADMIN_PASSWORD")
    if env_pw and env_pw.strip():
        return env_pw.strip(), "环境变量 AGENTOS_ADMIN_PASSWORD（历史快照，可能陈旧）"
    return None, "未找到（--password / .env / 环境变量均无）"


# ── 上游获取 ────────────────────────────────────────────────────────────────


def ensure_upstream(repo_dir: Path, work_dir: Path) -> tuple[Path, str]:
    """上游克隆就位：--repo-dir 优先，否则浅克隆到 work_dir。

    返回 (book 目录, 上游描述)。克隆失败如实抛错（禁静默跳过）。
    """
    if repo_dir is not None:
        book = repo_dir / "book"
        if not book.is_dir():
            raise SystemExit(f"[sync] --repo-dir 下无 book/ 目录: {repo_dir}")
        return book, f"既有克隆 {repo_dir}"
    if not (work_dir / ".git").is_dir():
        work_dir.mkdir(parents=True, exist_ok=True)
        print(f"[sync] 浅克隆上游 → {work_dir} ...")
        proc = subprocess.run(  # noqa: S603 — 固定参数列表，无 shell
            ["git", "clone", "--depth", "1", UPSTREAM_URL, str(work_dir)],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        if proc.returncode != 0:
            raise SystemExit(
                f"[sync] 上游克隆失败（网络不可达/仓库不存在，如实报错不静默）:"
                f" git exit {proc.returncode}\n{proc.stderr.strip()}"
            )
    book = work_dir / "book"
    if not book.is_dir():
        raise SystemExit(f"[sync] 克隆完成但 book/ 缺失: {book}")
    return book, f"浅克隆 {work_dir}"


def list_chapters(book_dir: Path, only: list[str] | None) -> list[Path]:
    """book/*.md 章节清单（文件名排序）；--only 按文件名前缀过滤。"""
    chapters = sorted(p for p in book_dir.glob("*.md") if p.is_file())
    if only:
        chapters = [p for p in chapters if any(p.name.startswith(o) for o in only)]
    return chapters


# ── 内核 REST（登录换 Bearer + memory 端点）────────────────────────────────


def _http(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = REQUEST_TIMEOUT_S,
) -> tuple[int, dict[str, Any]]:
    """一次 HTTP 请求 → (status, json dict)；非 JSON 响应体落 {"raw": ...}。"""
    req_headers = dict(headers or {})
    if token:
        req_headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        body = exc.read()
        status = exc.code
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError(f"请求失败 {method} {url}: {exc}") from exc
    try:
        return status, json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return status, {"raw": body[:500].decode("utf-8", errors="replace")}


def login(base_url: str, password: str, username: str) -> str:
    """登录换 access_token；失败如实抛错（口令面故障不静默）。"""
    status, payload = _http(
        f"{base_url}/api/v1/auth/login",
        method="POST",
        data=json.dumps({"username": username, "password": password}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if status != 200 or not token:
        raise SystemExit(
            f"[sync] 登录失败: HTTP {status}（口令不匹配或用户不存在；口令面检查 --password 与 .env 真值面）"
        )
    return str(token)


# ── 预检 / 台账 / 导入 ──────────────────────────────────────────────────────


def preflight(base_url: str, token: str, expect_bank: str) -> str:
    """只读预检：后端已初始化且 memory 域收敛到统一库；返回 bank_id。

    默认库不是统一库 = memory 按会话/身份分库：导入落调用者身份库，agent 检索
    走会话库，两者不相交——此时导入等于写进读不到的地方，故中止。
    """
    status, payload = _http(f"{base_url}{STATS_PATH}", token=token)
    if status != 200 or not isinstance(payload, dict):
        raise SystemExit(f"[sync] 预检失败: stats HTTP {status} {payload}")
    if not payload.get("initialized"):
        raise SystemExit(
            "[sync] 预检失败: hindsight 后端未初始化（memory 不可用）——先恢复后端再同步"
        )
    bank = str(payload.get("bank_id") or "")
    if bank != expect_bank:
        raise SystemExit(
            f"[sync] 预检失败: 默认库 = {bank!r}，不是统一记忆库 {expect_bank!r}——"
            "memory 按会话分库时导入内容 agent 检索不到；恢复统一库后再同步"
            "（确属预期可改 --expect-bank）"
        )
    return bank


def load_ledger(path: Path) -> dict[str, dict[str, Any]]:
    """已导入章节台账 {章节文件名: {sha256, imported_at, chunks_imported}}。"""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"[sync] 台账读取失败 {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise SystemExit(f"[sync] 台账格式错（应为 object）: {path}")
    return data


def save_ledger(path: Path, ledger: dict[str, dict[str, Any]]) -> None:
    """台账落盘（每章成功后即写，中途崩溃不丢已完成进度）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(ledger, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def import_chapter(base_url: str, token: str, chapter: Path) -> tuple[bool, dict[str, Any]]:
    """单章经 memory 插件导入；返回 (成功?, 响应/错误 dict)。降级（degraded=true）算成功。"""
    try:
        content = chapter.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return False, {"http": 0, "error": f"读取失败: {exc}"}
    status, payload = _http(
        f"{base_url}{IMPORT_PATH}",
        method="POST",
        token=token,
        data=json.dumps({"name": chapter.name, "content": content}, ensure_ascii=False).encode(
            "utf-8"
        ),
        headers={"Content-Type": "application/json"},
        timeout=IMPORT_TIMEOUT_S,
    )
    if not isinstance(payload, dict):
        payload = {"error": str(payload)}
    ok = status == 200 and payload.get("success") is True
    return ok, {"http": status, **payload}


def write_report(
    report_path: Path,
    upstream_desc: str,
    base_url: str,
    bank: str,
    chapters: list[Path],
    uploaded: list[dict[str, Any]],
    degraded: list[dict[str, Any]],
    failed: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
) -> None:
    """同步报告落盘（成功/降级/失败/跳过 四节）。"""
    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    lines = [
        "# HowToLiveBetter → 记忆库 同步报告",
        "",
        f"- 时间：{now}",
        f"- 上游：{UPSTREAM_URL}（{upstream_desc}）",
        f"- 目标内核：{base_url}（记忆库 {bank}）",
        f"- 章节面：本轮 {len(chapters)} 章（book/ 全书应为 {EXPECTED_CHAPTERS} 章）",
        f"- 结果：成功 {len(uploaded)} / 降级 {len(degraded)} / 失败 {len(failed)} / 跳过 {len(skipped)}",
        "",
    ]
    lines += ["## 成功清单", ""]
    if uploaded:
        lines += ["| 章节 | chunks_imported | knowledge_name | 旧版 |", "|---|---|---|---|"]
        lines += [
            f"| {r['chapter']} | {r.get('chunks_imported', '')} | {r.get('knowledge_name', '')}"
            f" | {'并存' if r.get('had_previous') else ''} |"
            for r in uploaded
        ]
    else:
        lines += ["（无）"]
    lines += [
        "",
        "## 降级清单（degraded=true：部分分块导入成功，error 带根因，如实标注禁静默）",
        "",
    ]
    if degraded:
        lines += ["| 章节 | chunks_imported | error |", "|---|---|---|"]
        lines += [
            f"| {r['chapter']} | {r.get('chunks_imported', '')} | {r.get('error', '')} |"
            for r in degraded
        ]
    else:
        lines += ["（无）"]
    lines += ["", "## 失败清单", ""]
    if failed:
        lines += ["| 章节 | HTTP | 错误 |", "|---|---|---|"]
        lines += [
            f"| {r['chapter']} | {r.get('http', '')} | {r.get('error', json.dumps(r, ensure_ascii=False)[:200])} |"
            for r in failed
        ]
    else:
        lines += ["（无）"]
    lines += ["", "## 跳过清单（台账内容未变）", ""]
    if skipped:
        lines += ["| 章节 | 上次导入 |", "|---|---|"]
        lines += [f"| {r['chapter']} | {r.get('imported_at', '')} |" for r in skipped]
    else:
        lines += ["（无——首次同步或全部章节有变更）"]
    lines += [
        "",
        "---",
        "",
        "报告生成：scripts/sync_life_guide.py（幂等 = 台账按章节 sha256 跳过；重导为追加语义，旧版并存）",
        "",
    ]
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(lines), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="HowToLiveBetter 34 章 → AgentOS 记忆库同步（memory 插件导入端点）"
    )
    parser.add_argument("--repo-dir", type=Path, default=None, help="既有上游克隆根（含 book/）")
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK_DIR, help="浅克隆目标目录")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="内核基址（默认 dev 9100；装机 9101）")
    parser.add_argument("--username", default="admin", help="登录用户名（默认 admin）")
    parser.add_argument("--password", default=None, help="登录口令（缺省按 .env 优先链解析）")
    parser.add_argument("--only", default=None, help="只同步指定章节（逗号分隔文件名前缀，如 01,02）")
    parser.add_argument(
        "--expect-bank",
        default=DEFAULT_EXPECT_BANK,
        help=f"预检要求的统一记忆库 id（默认 {DEFAULT_EXPECT_BANK}）",
    )
    parser.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER, help="已导入章节台账路径")
    parser.add_argument(
        "--reimport", action="store_true", help="忽略台账强制重导（追加语义：旧版并存）"
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="报告路径（缺省 reports/life_guide_sync_报告_<时间戳>.md）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只盘点章节、登录与预检，不写库")
    args = parser.parse_args(argv)

    book_dir, upstream_desc = ensure_upstream(args.repo_dir, args.work_dir)
    only = [s.strip() for s in args.only.split(",")] if args.only else None
    chapters = list_chapters(book_dir, only)
    if len(list(book_dir.glob("*.md"))) != EXPECTED_CHAPTERS:
        print(
            f"[sync][warn] 上游 book/ 章节数 {len(list(book_dir.glob('*.md')))}"
            f" != 预期 {EXPECTED_CHAPTERS}（上游可能增删章节，如实继续）"
        )
    if not chapters:
        raise SystemExit("[sync] 无可同步章节（--only 过滤后为空或 book/ 为空）")
    print(f"[sync] 上游就绪：{upstream_desc}；本轮同步 {len(chapters)} 章")

    password, pw_source = resolve_password(args.password)
    if not password:
        raise SystemExit(
            f"[sync] 登录口令缺失（{pw_source}）——口令恒读 .env（AGENTS.md 铁律），"
            "或用 --password 显式传入（scratch 实例验证场景）"
        )
    token = login(args.base_url, password, args.username)
    print(f"[sync] 登录成功（口令来源：{pw_source}）")

    bank = preflight(args.base_url, token, args.expect_bank)
    print(f"[sync] 预检通过：hindsight 已初始化，记忆库 = {bank}")

    ledger = load_ledger(args.ledger)

    def _pending(chapter: Path) -> bool:
        prev = ledger.get(chapter.name)
        return args.reimport or not prev or prev.get("sha256") != _sha256(chapter)

    if args.dry_run:
        for ch in chapters:
            state = "重导（旧版并存）" if ledger.get(ch.name) and _pending(ch) else (
                "导入" if _pending(ch) else "跳过（台账未变）"
            )
            print(f"  [dry-run] {ch.name}（{ch.stat().st_size} bytes）→ {state}")
        print(f"[sync] dry-run 完成，未写库；待导入 {sum(_pending(c) for c in chapters)} / {len(chapters)} 章")
        return 0

    uploaded: list[dict[str, Any]] = []
    degraded: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for chapter in chapters:
        prev = ledger.get(chapter.name)
        try:
            digest = _sha256(chapter)
        except OSError as exc:
            failed.append({"chapter": chapter.name, "http": 0, "error": f"读取失败: {exc}"})
            print(f"  [sync][fail] {chapter.name} 读取失败：{exc}")
            continue
        if not args.reimport and prev and prev.get("sha256") == digest:
            skipped.append({"chapter": chapter.name, "imported_at": prev.get("imported_at", "")})
            print(f"  [sync][skip] {chapter.name}（台账内容未变）")
            continue
        ok, payload = import_chapter(args.base_url, token, chapter)
        record = {"chapter": chapter.name, "had_previous": bool(prev), **payload}
        if ok:
            ledger[chapter.name] = {
                "sha256": digest,
                "imported_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "chunks_imported": payload.get("chunks_imported"),
            }
            save_ledger(args.ledger, ledger)
            if payload.get("degraded"):
                degraded.append(record)
                print(f"  [sync][degraded] {chapter.name}：{payload.get('error', '')}")
            else:
                uploaded.append(record)
                print(
                    f"  [sync] {chapter.name} → chunks_imported={payload.get('chunks_imported')}"
                    f"{'（旧版并存）' if prev else ''}"
                )
        else:
            failed.append(record)
            print(f"  [sync][fail] {chapter.name}: HTTP {payload.get('http')} {payload.get('error', payload)}")

    report_path = args.report or (
        ROOT / "reports" / ("life_guide_sync_报告_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".md")
    )
    write_report(
        report_path,
        upstream_desc,
        args.base_url,
        bank,
        chapters,
        uploaded,
        degraded,
        failed,
        skipped,
    )
    print(
        f"[sync] 完成：成功 {len(uploaded)} / 降级 {len(degraded)} / 失败 {len(failed)}"
        f" / 跳过 {len(skipped)}；报告 → {report_path}"
    )
    return 1 if failed else 0


def _sha256(path: Path) -> str:
    """章节内容摘要（台账幂等判据）。"""
    return hashlib.sha256(path.read_bytes()).hexdigest()


if __name__ == "__main__":
    sys.exit(main())
