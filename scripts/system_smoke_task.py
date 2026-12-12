#!/usr/bin/env python3
"""系统冒烟任务：一条短任务覆盖任务链 + 前端渲染（可重复执行）。

流程（默认全跑，约 1~2 分钟）：
1. 登录开发内核，建一个独立会话；
2. 经 /ext/task_service/tasks/root 派发短任务：隔离工作区里生成 CSV、
   写统计脚本、bash 运行、产出 JSON + report.md，并走 task_evaluate；
3. 轮询任务终态，读 task.evaluation 取证，校验工作区文件与统计值；
4. 用 Playwright 打开开发前端：登录 → 任务管理 → 任务行「已完成」→
   打开对话，核对工具卡（写入/执行命令/读取文件/Task Evaluate）与报告渲染；
5. 结果与截图落 reports/system_smoke/<run>/，任何一步失败退出非零。

前置：开发内核与 Vite 已启动（默认 9100 / 6390），AGENTOS_ADMIN_PASSWORD
已设置；不负责拉起/重启内核（内核生命周期归 Electron/运维侧）。

用法：
    python scripts/system_smoke_task.py
    python scripts/system_smoke_task.py --skip-frontend
    python scripts/system_smoke_task.py --title "系统冒烟·回归" --timeout 240
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_KERNEL = "http://127.0.0.1:9100"
DEFAULT_FRONTEND = "http://127.0.0.1:6390"
MAIN_AGENT_HEADER = {"X-Main-Agent-Request": "true"}
TERMINAL = {"completed", "failed", "cancelled", "stopped", "timeout"}


def _request(
    base: str,
    path: str,
    payload: dict[str, Any] | None,
    token: str | None = None,
    method: str = "POST",
    timeout: int = 30,
) -> dict[str, Any]:
    data = json.dumps(payload or {}).encode("utf-8")
    headers = {"Content-Type": "application/json", **MAIN_AGENT_HEADER}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def login(base: str) -> str:
    password = os.environ.get("AGENTOS_ADMIN_PASSWORD")
    if not password:
        raise SystemExit(
            "[error] AGENTOS_ADMIN_PASSWORD 未设置：内核口令无默认值，"
            "请从运行环境注入后再跑（不要把口令写进仓库）"
        )
    data = _request(
        base, "/api/v1/auth/login", {"username": "admin", "password": password}
    )
    token = data.get("access_token")
    if not token:
        raise SystemExit("[error] 登录响应无 access_token")
    return str(token)


def create_session(base: str, token: str, title: str) -> str:
    data = _request(base, "/api/v1/sessions", {"title": title, "intent": title}, token)
    thread_id = data.get("thread_id") or (data.get("data") or {}).get("thread_id")
    if not thread_id:
        raise SystemExit(f"[error] 建会话响应无 thread_id: {json.dumps(data)[:300]}")
    return str(thread_id)


def build_task_text(marker: str) -> str:
    return f"""# 系统冒烟任务：CSV 统计 + 报告

你在隔离工作空间中执行一个短任务，必须用工具完成，不要只回复文本。
所有文件路径使用相对路径，禁止使用宿主机绝对路径。

步骤：
1. 用 file_write 创建 input.csv（UTF-8，含表头）：
name,score
Alice,82
Bob,91
Carol,77
Dave,88
Eve,95
2. 用 file_write 创建 summarize.sh：用 POSIX shell + awk 读取同目录 input.csv，计算人数、平均分（保留 1 位小数）、最高分与最低分姓名，写入 summary.json（键：count, average, top, bottom），并 print 同一 JSON。不要依赖 Python/Node，不要安装任何依赖。
3. 用 bash 执行 `sh summarize.sh`，确认退出码 0 且输出 JSON。
4. 用 file_read 读取 summary.json，核对 count=5、average=86.6、top=Eve、bottom=Carol。
5. 用 file_write 创建 report.md（工作空间根目录），内容至少包含：
   - 标题「系统冒烟任务报告」
   - 运行标记 {marker}
   - 统计结果四项
   - 执行命令与输出摘要
6. 调用 task_evaluate，验收标准已在任务中给出，直接评估并确保 overall_passed=true。

约束：约 2 分钟内完成；不要安装依赖，不要访问网络，不要修改工作空间外文件。
"""


def create_root_task(
    base: str,
    token: str,
    title: str,
    description: str,
    thread_id: str,
    target: str,
    marker: str,
) -> str:
    payload = {
        "title": title,
        "description": description,
        "target_id": target,
        "thread_id": thread_id,
        "acceptance_criteria": {
            "file_check": {
                "input_params": {
                    "path": "report.md",
                    "check": "contains",
                    "pattern": marker,
                }
            }
        },
    }
    data = _request(base, "/ext/task_service/tasks/root", payload, token, timeout=60)
    task_id = str(data.get("id") or (data.get("data") or {}).get("id") or "")
    if not task_id:
        raise SystemExit(f"[error] 派发响应无任务 id: {json.dumps(data)[:500]}")
    return task_id


def get_task(base: str, token: str, task_id: str) -> dict[str, Any]:
    return _request(base, f"/ext/task_service/tasks/{task_id}", None, token, method="GET")


def cancel_task(base: str, token: str, task_id: str, reason: str) -> None:
    try:
        _request(
            base,
            f"/ext/task_service/tasks/{task_id}/cancel",
            {"reason": reason},
            token,
        )
    except Exception as exc:  # noqa: BLE001 - 取消失败只留痕，不覆盖原始超时
        print(f"[warn] 取消失败: {exc}")


def read_evaluation(task_id: str) -> dict[str, Any] | None:
    if not re.fullmatch(r"[A-Za-z0-9]+", task_id):
        raise SystemExit(f"[error] 非法任务 id: {task_id!r}")
    sql = (
        "select value from pipeline_state where pipeline_id="
        f"'{task_id}' and field_key='task.evaluation'"
    )
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "kernel_db_query.py"), "--json", sql],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=ROOT,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        print(f"[warn] 评估查询失败: {proc.stderr.strip()[:300]}")
        return None
    try:
        rows = json.loads(proc.stdout).get("rows") or []
        raw = rows[0][0] if rows else None
        return json.loads(raw) if isinstance(raw, str) else None
    except (ValueError, TypeError, IndexError) as exc:
        print(f"[warn] 评估结果解析失败: {exc}")
        return None


def verify_workspace(workspace: str, marker: str) -> dict[str, Any]:
    ws = Path(workspace)
    report = ws / "report.md"
    summary_path = ws / "summary.json"
    result: dict[str, Any] = {
        "workspace": str(ws),
        "report_exists": report.is_file(),
        "summary_exists": summary_path.is_file(),
        "marker_found": False,
        "summary": None,
    }
    if report.is_file():
        result["marker_found"] = marker in report.read_text(encoding="utf-8", errors="replace")
    if summary_path.is_file():
        try:
            result["summary"] = json.loads(summary_path.read_text(encoding="utf-8"))
        except ValueError:
            result["summary"] = {"parse_error": True}
    expected = {"count": 5, "average": 86.6, "top": "Eve", "bottom": "Carol"}
    result["summary_ok"] = result["summary"] == expected
    return result


def _login_ui(page: Any, frontend_url: str, password: str) -> None:
    page.goto(frontend_url, wait_until="domcontentloaded")
    page.wait_for_timeout(1200)
    sidebar = page.get_by_test_id("sidebar-menu-tasks")
    # Vite 冷启动时首屏脚本/事件绑定可能晚于 domcontentloaded，早点击会丢；
    # 轮询等待侧栏同时按需补交表单，30s 内仍未登录再失败。
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if sidebar.is_visible():
            return
        if page.get_by_label("用户名").count():
            page.get_by_label("用户名").fill("admin")
            page.get_by_label("密码").fill(password)
            page.get_by_role("button", name="登录", exact=True).click()
        page.wait_for_timeout(1000)
    raise AssertionError("前端登录后 30s 内未出现侧栏")


def frontend_check(
    frontend_url: str,
    password: str,
    title: str,
    task_id: str,
    marker: str,
    out_dir: Path,
) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    out_dir.mkdir(parents=True, exist_ok=True)
    result: dict[str, Any] = {"ok": False, "notes": [], "screenshots": []}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1600, "height": 1000})
        page = context.new_page()
        try:
            _login_ui(page, frontend_url, password)
            # 会话列表选中本次冒烟会话，任务面板的会话筛选才会命中
            session = page.get_by_text(title, exact=True).first
            session.click()
            page.wait_for_timeout(800)
            page.get_by_test_id("sidebar-menu-tasks").click()
            page.wait_for_timeout(2500)

            # 实测发现：面板在无活跃会话时挂载会把默认筛选钉在「运行中」，
            # 登录后已完成任务被隐藏——这里主动取消该筛选再找行。
            running = page.get_by_role("button", name="状态：运行中")
            if running.count() and running.get_attribute("aria-pressed") == "true":
                running.click()
                result["notes"].append("默认状态筛选为运行中，已取消以显示已完成任务")
                page.wait_for_timeout(1200)

            row = page.locator('[data-testid="pipeline-entry-title"]', has_text=title)
            if row.count() == 0:
                completed = page.get_by_role("button", name="状态：已完成")
                if completed.count():
                    completed.click()
                    page.wait_for_timeout(1200)
                row = page.locator('[data-testid="pipeline-entry-title"]', has_text=title)
            if row.count() == 0:
                raise AssertionError("任务管理页找不到冒烟任务行")
            row.first.wait_for(state="visible", timeout=15_000)
            row_text = row.first.locator("xpath=ancestor::*[@data-entry-key][1]").inner_text()
            result["task_row_text"] = row_text
            result["task_row_completed"] = "已完成" in row_text
            tasks_png = out_dir / "tasks.png"
            page.screenshot(path=str(tasks_png), full_page=True)
            result["screenshots"].append(str(tasks_png))

            page.get_by_test_id(f"pipeline-entry-message-{task_id}").click()
            page.wait_for_timeout(3000)
            page.get_by_text("Task Evaluate", exact=False).first.wait_for(
                state="visible", timeout=30_000
            )
            body = page.locator("body").inner_text()
            result["marker_visible"] = marker in body
            result["tool_cards_visible"] = all(
                token in body for token in ("写入", "执行命令", "读取文件", "Task Evaluate")
            )
            result["task_scene_visible"] = "任务现场" in body
            result["task_title_visible"] = title in body
            chat_png = out_dir / "conversation.png"
            page.screenshot(path=str(chat_png), full_page=True)
            result["screenshots"].append(str(chat_png))
            result["ok"] = all(
                (
                    result["task_row_completed"],
                    result["marker_visible"],
                    result["tool_cards_visible"],
                    result["task_scene_visible"],
                    result["task_title_visible"],
                )
            )
        finally:
            context.close()
            browser.close()
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="系统冒烟任务：任务链 + 前端渲染")
    parser.add_argument("--kernel", default=os.environ.get("AGENTOS_KERNEL_URL", DEFAULT_KERNEL))
    parser.add_argument(
        "--frontend", default=os.environ.get("AGENTOS_FRONTEND_URL", DEFAULT_FRONTEND)
    )
    parser.add_argument("--title", default="", help="会话/任务标题（缺省带时间戳）")
    parser.add_argument("--target", default="general_agent", help="执行 agent id")
    parser.add_argument("--timeout", type=int, default=240, help="任务等待上限（秒）")
    parser.add_argument("--skip-frontend", action="store_true", help="只跑后端任务链")
    args = parser.parse_args()

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    title = args.title.strip() or f"系统冒烟·CSV统计 {stamp}"
    marker = f"SYSTEM_SMOKE_OK_{stamp}"
    out_dir = ROOT / "reports" / "system_smoke" / stamp
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"[1/5] 登录内核 {args.kernel}")
    token = login(args.kernel)
    print(f"[2/5] 建会话并派发任务 | title={title}")
    thread_id = create_session(args.kernel, token, title)
    task_id = create_root_task(
        args.kernel,
        token,
        title,
        build_task_text(marker),
        thread_id,
        args.target,
        marker,
    )
    print(f"[ok] thread_id={thread_id} task_id={task_id}")

    print(f"[3/5] 轮询任务终态（上限 {args.timeout}s）")
    deadline = time.time() + args.timeout
    detail: dict[str, Any] = {}
    while time.time() < deadline:
        detail = get_task(args.kernel, token, task_id)
        status = str(detail.get("status") or "")
        print(f"  [{datetime.now().strftime('%H:%M:%S')}] status={status}")
        if status in TERMINAL:
            break
        time.sleep(3)
    else:
        cancel_task(args.kernel, token, task_id, "system smoke timeout")
        raise SystemExit(f"[error] 任务 {task_id} 超时未终态")

    status = str(detail.get("status") or "")
    metadata = detail.get("metadata") or {}
    workspace = str(metadata.get("workspace") or "")
    if status != "completed":
        raise SystemExit(f"[error] 任务终态非 completed: {status}")
    if not workspace:
        raise SystemExit("[error] 任务详情缺工作空间路径")

    print("[4/5] 校验评估与工作区产物")
    evaluation: dict[str, Any] | None = None
    for _ in range(15):
        evaluation = read_evaluation(task_id)
        if evaluation and evaluation.get("overall_passed") is True:
            break
        time.sleep(2)
    if not evaluation or evaluation.get("overall_passed") is not True:
        raise SystemExit(f"[error] 评估未通过或缺失: {evaluation}")
    files = verify_workspace(workspace, marker)
    if not all((files["report_exists"], files["summary_exists"], files["marker_found"])):
        raise SystemExit(f"[error] 工作区产物缺失: {files}")
    if not files.get("summary_ok"):
        raise SystemExit(f"[error] 统计结果不符: {files.get('summary')}")

    frontend: dict[str, Any] = {"ok": True, "skipped": True}
    if not args.skip_frontend:
        print("[5/5] 前端渲染核对（登录/任务行/对话工具卡）")
        password = os.environ.get("AGENTOS_ADMIN_PASSWORD")
        if not password:
            raise SystemExit("[error] 前端核对需要 AGENTOS_ADMIN_PASSWORD")
        frontend = frontend_check(
            args.frontend, password, title, task_id, marker, out_dir
        )
        if not frontend.get("ok"):
            raise SystemExit(f"[error] 前端核对失败: {json.dumps(frontend, ensure_ascii=False)}")
    else:
        print("[5/5] 前端核对已跳过（--skip-frontend）")

    summary = {
        "run": stamp,
        "title": title,
        "task_id": task_id,
        "thread_id": thread_id,
        "status": status,
        "workspace": workspace,
        "marker": marker,
        "evaluation": evaluation,
        "files": files,
        "frontend": frontend,
        "duration_s": None,
    }
    created = detail.get("created_at")
    ended = detail.get("ended_at")
    if created and ended:
        try:
            summary["duration_s"] = round(
                (
                    datetime.fromisoformat(ended) - datetime.fromisoformat(created)
                ).total_seconds(),
                1,
            )
        except ValueError:
            pass
    result_path = out_dir / "result.json"
    result_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[PASS] task={task_id} status={status} duration={summary['duration_s']}s")
    print(f"[PASS] evaluation.overall_passed=true | report={workspace}\\report.md")
    if not args.skip_frontend:
        print(f"[PASS] frontend ok | screenshots={out_dir}")
    print(f"[artifact] {result_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
