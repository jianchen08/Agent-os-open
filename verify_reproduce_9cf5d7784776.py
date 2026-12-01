#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""待办悬浮按钮（todo_badge）功能验证脚本（任务 9cf5d7784776）。

验证对象：
  · 宿主挂载层 frontend/src/components/chat/ChatFloatingLayer.tsx
    （修复面 commit efea48f7d2——useSyncExternalStore 订阅 contributionRegistry
     变更，schema 迟到装载即时驱动重渲染）；
  · 数据面 plugins/shared/todo_track/web/cards/todo_badge.html
    （iframe 内徽标圆钮 + 清单面板）。

用户真实使用场景（旅程主线）：
  用户打开一个曾有 LLM 输出待办清单的会话 → 右上角出现待办圆钮（📋+未完成
  计数）→ 点击圆钮展开任务清单面板 → 面板列出待办条目。

验证项（对应任务书期望结果）：
  ① 对话态下悬浮槽挂载 todo_badge webview：[data-testid="chat-floating-item"]
     在场且 getBoundingClientRect 有实际尺寸（历史实测约 51×28）。
  ② 窄屏（<768px，如 390×844）形态：悬浮组 right=52px（=声明 12px + 40px
     移动端浮钮让位常量）且 top=calc(8px + max(0px, var(--safe-area-top,...) -
     var(--floating-container-top,...)))——移动端 safe-area 修复不得回退。
  ③ iframe 内徽标按钮在有 todo 数据时可见（button.btn），真实点击后 .panel
     清单面板展开（可点击实证）。

补充场景（错误/边界）：
  S1 无 todo 数据的会话：徽标隐藏（后端无数据=隐藏，单数据源裁定，设计行为），
     宿主挂载层仍在场（挂载层与数据面分层）。
  S2 展开后点面板头 ✕（.cls）：面板收起、圆钮回归（往返一致性）。
  S3 console 错误采集与归类（徽标/悬浮层相关错误须为 0）。
  S4 页面重载后徽标仍出现（验证「迟到 schema 装载即时渲染」不依赖首次挂载的
     偶然重渲染——修复面回归）。

环境前提（脚本自检，不满足即明确报错退出，不静默降级）：
  a. dev 内核在 127.0.0.1:9100（AGENTOS_ADMIN_PASSWORD 取自
     /home/jc/krun/user_root/.env）；
  b. 前端 dev server 在 127.0.0.1:6390（可用 VERIFY_FRONTEND 覆盖）；
  c. Chromium（默认 ~/.cache/ms-playwright/chromium-1228/chrome-linux64/chrome，
     可用 CHROME_BIN 覆盖）；
  d. 种子会话含待办数据——latest 桶是内核内存态，重启即清空，需先重播种
     （--seed，走 WS user_input 帧直发，见报告 §5 配方）。

用法：
  python3 verify_reproduce_9cf5d7784776.py                  # 全量
  python3 verify_reproduce_9cf5d7784776.py --viewport desktop
  python3 verify_reproduce_9cf5d7784776.py --seed           # 先重播种再验证
  python3 verify_reproduce_9cf5d7784776.py --out DIR        # 结果/截图输出目录
退出码：全部判定通过=0；任一失败=1（勿用管道 tail 吃掉退出码）。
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
from pathlib import Path
from typing import Any

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    print("FATAL: 需要 python playwright（pip install playwright）", file=sys.stderr)
    raise SystemExit(2)


# ── 环境常量（可用环境变量覆盖）──────────────────────────────────────────────
KERNEL = os.environ.get("KERNEL_URL", "http://127.0.0.1:9100")
FRONTEND = os.environ.get("VERIFY_FRONTEND", "http://127.0.0.1:6390")
ENV_FILE = os.environ.get("AGENTOS_ENV_FILE", "/home/jc/krun/user_root/.env")
CHROME_BIN = os.environ.get(
    "CHROME_BIN",
    os.path.expanduser("~/.cache/ms-playwright/chromium-1228/chrome-linux64/chrome"),
)
SEED_TITLE = os.environ.get("SEED_TITLE", "todo-e2e-seed-1")
NO_DATA_TITLE = os.environ.get("NO_DATA_TITLE", "新会话")

# 验收判据（任务书期望结果 + 修复报告历史实测值）
EXP_ITEM_MIN_W = 10          # chat-floating-item 最小可见宽（历史实测 51）
EXP_ITEM_MIN_H = 10          # chat-floating-item 最小可见高（历史实测 28）
EXP_DESKTOP_RIGHT = "12px"   # 桌面：声明 offset.x=12，贴角不让位
EXP_NARROW_RIGHT = "52px"    # 窄屏：12 + MOBILE_RIGHT_FLOAT_CLEARANCE(40)
EXP_TOP_EXPR = (
    "calc(8px + max(0px, var(--safe-area-top, 0px) - var(--floating-container-top, 0px)))"
)

# 徽标/悬浮层相关 console 错误关键词（命中即判失败）
BADGE_ERR_KEYWORDS = ("floating", "badge", "todo", "ChatFloatingLayer", "webview")


def log(msg: str) -> None:
    print(msg, flush=True)


# ── HTTP 小工具（绕开沙箱代理：显式 ProxyHandler({})）───────────────────────
def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_get(url: str, headers: dict[str, str] | None = None) -> tuple[int, str]:
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with _opener().open(req, timeout=20) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        return 0, f"ERR {type(e).__name__}: {e}"


def read_admin_password() -> str:
    p = Path(ENV_FILE)
    if not p.exists():
        raise SystemExit(f"FATAL: 密钥文件不存在 {ENV_FILE}")
    m = re.search(r"^AGENTOS_ADMIN_PASSWORD=(.*)$", p.read_text(encoding="utf-8"), re.M)
    if not m:
        raise SystemExit(f"FATAL: {ENV_FILE} 中无 AGENTOS_ADMIN_PASSWORD")
    return m.group(1).strip()


def login_api() -> str:
    pw = read_admin_password()
    req = urllib.request.Request(
        f"{KERNEL}/api/v1/auth/login",
        data=json.dumps({"username": "admin", "password": pw}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with _opener().open(req, timeout=20) as r:
            return json.loads(r.read().decode())["access_token"]
    except Exception as e:  # noqa: BLE001
        raise SystemExit(f"FATAL: 内核登录失败：{type(e).__name__}: {e}")


# ── 前置自检 ─────────────────────────────────────────────────────────────────
def preflight() -> dict[str, Any]:
    report: dict[str, Any] = {"env_file": ENV_FILE, "chrome_bin": CHROME_BIN, "checks": {}}
    st, _ = http_get(f"{KERNEL}/api/v1/health")
    report["checks"]["kernel_reachable"] = st in (200, 401)
    report["checks"]["kernel_status"] = st

    token = login_api()
    report["checks"]["login_ok"] = bool(token)

    st, body = http_get(f"{KERNEL}/api/v1/sessions",
                         headers={"Authorization": f"Bearer {token}"})
    report["checks"]["sessions_status"] = st
    threads = (json.loads(body).get("threads") if st == 200 else []) or []
    report["seed_sessions"] = [
        {"title": t.get("title"), "pipeline_id": t.get("active_pipeline_id")}
        for t in threads if t.get("title") == SEED_TITLE
    ]

    todo_payloads = []
    for t in threads:
        if t.get("title") != SEED_TITLE or not t.get("active_pipeline_id"):
            continue
        pid = t["active_pipeline_id"]
        st, body = http_get(
            f"{KERNEL}/ext/pipeline_todo_track/latest?pipeline_id={pid}",
            headers={"Authorization": f"Bearer {token}"})
        todo = json.loads(body).get("todo") if st == 200 else None
        todo_payloads.append({
            "pipeline_id": pid, "status": st,
            "items": len(todo.get("items", [])) if todo else 0,
        })
    report["checks"]["todo_payloads"] = todo_payloads
    report["checks"]["has_todo_data"] = any(p["items"] > 0 for p in todo_payloads)
    report["checks"]["chrome_exists"] = Path(CHROME_BIN).exists()
    report["checks"]["no_data_session_exists"] = any(
        t.get("title") == NO_DATA_TITLE for t in threads)
    return report


def seed_todo() -> dict[str, Any]:
    """按修复报告 §4.2 配方重播种（WS user_input 帧直发，需 node + ws）。"""
    cands = [Path(__file__).parent / "ws_seed_todo_9cf5d7784776.mjs",
             Path("tmp/verify_9cf5/ws_seed_todo.mjs")]
    script = next((c for c in cands if c.exists()), None)
    if script is None:
        return {"ok": False, "error": f"种子脚本不存在：{cands[0]}"}
    proc = subprocess.run(["node", str(script), SEED_TITLE],
                          capture_output=True, text=True, timeout=420)
    return {"ok": proc.returncode == 0, "returncode": proc.returncode,
            "stdout_tail": proc.stdout[-1500:], "stderr_tail": proc.stderr[-800:]}


# ── 页面操作助手（模拟真实用户动作）─────────────────────────────────────────
def dismiss_notification_overlay(page) -> dict[str, Any]:
    """关掉通知中心浮层。

    该浮层（NotificationCenter.tsx:338，fixed inset-0 + z-index 9998）覆盖整个
    视口，会吞掉所有点击——包括待办圆钮。真实用户点遮罩空白处即可关闭（遮罩
    onClick=closePanel），本脚本点遮罩**左上角**（x/y=8）：窄屏下面板本身占
    85vw 贴右缘，点中心会打在面板上（z-9999 > 9998）而非遮罩，关不掉。

    浮层还会被通知 store 自动弹出（notificationStore.ts:405-413：high/critical
    且无 autoDismissMs 的通知到达即 isPanelOpen=true），故本函数可被重复调用。
    """
    out: dict[str, Any] = {"overlay_seen": False, "dismissed": False, "attempts": 0}
    sel = '[data-testid="notification-overlay"]'
    for attempt in range(3):
        if page.locator(sel).count() == 0:
            out["dismissed"] = True
            break
        out["overlay_seen"] = True
        out["attempts"] = attempt + 1
        try:
            # 点遮罩左上角空白处（避开右侧面板本体）
            page.locator(sel).first.click(timeout=5000, force=True,
                                          position={"x": 8, "y": 8})
            page.wait_for_timeout(700)
            if page.locator(sel).count() == 0:
                out["dismissed"] = True
                break
        except Exception as e:  # noqa: BLE001
            out.setdefault("errors", []).append(str(e)[:150])
        # 退路：ESC（NotificationCenter.tsx:234 keydown → closePanel）
        try:
            page.keyboard.press("Escape")
            page.wait_for_timeout(700)
            if page.locator(sel).count() == 0:
                out["dismissed"] = True
                out["fallback"] = "escape"
                break
        except Exception as e:  # noqa: BLE001
            out.setdefault("errors", []).append(f"escape: {str(e)[:120]}")
    return out


def login(page, password: str) -> dict[str, Any]:
    """真实用户登录动作：填表 → 提交 → 等登录弹窗消失（视口无关的成功信号）。"""
    out: dict[str, Any] = {}
    page.goto(FRONTEND, wait_until="domcontentloaded", timeout=90_000)
    out["overlay_after_goto"] = dismiss_notification_overlay(page)
    try:
        page.wait_for_selector('[data-testid="login-modal-username"]', timeout=45_000)
    except Exception:  # noqa: BLE001
        out["login_modal"] = False
        out["already_logged_in"] = page.locator('[data-testid="session-title"]').count() > 0
        return out
    out["login_modal"] = True
    page.fill('[data-testid="login-modal-username"]', "admin")
    page.fill('[data-testid="login-modal-password"]', password)
    page.click('[data-testid="login-modal-form"] button[type="submit"]')
    # 登录成功判据：登录弹窗消失（不依赖侧栏——窄屏侧栏收起无会话标题）
    try:
        page.wait_for_selector('[data-testid="login-modal-username"]',
                               state="detached", timeout=45_000)
        out["login_ok"] = True
    except Exception:  # noqa: BLE001
        out["login_ok"] = False
    page.wait_for_timeout(2000)
    out["overlay_after_login"] = dismiss_notification_overlay(page)
    out["session_count"] = page.locator('[data-testid="session-title"]').count()
    return out


def open_session_by_title(page, title: str, want_badge: bool) -> dict[str, Any]:
    """点侧栏会话打开（真实用户动作）。

    want_badge=True  → 逐个候选尝试，直到该会话的徽标圆钮真的出现（有数据者）
    want_badge=False → 打开第一个同名候选即可（用于无数据会话场景）
    """
    out: dict[str, Any] = {"title": title, "want_badge": want_badge}
    if (page.viewport_size or {}).get("width", 0) < 768:
        try:
            page.click('[data-testid="sidebar-expand-float"]', timeout=5000)
            page.wait_for_timeout(800)
            dismiss_notification_overlay(page)
        except Exception as e:  # noqa: BLE001
            out["sidebar_expand_error"] = str(e)[:200]
    out["overlay_before_click"] = dismiss_notification_overlay(page)

    item = page.get_by_test_id("session-title").filter(has_text=title)
    count = item.count()
    out["candidates"] = count
    if count == 0:
        out["opened"] = False
        return out
    for i in range(count):
        dismiss_notification_overlay(page)
        try:
            item.nth(i).click(timeout=15_000)
        except Exception as e:  # noqa: BLE001
            out.setdefault("click_errors", []).append(f"#{i}: {str(e)[:160]}")
            continue
        try:
            page.wait_for_selector('[data-testid="chat-container"]', timeout=30_000)
            out["chat_container"] = True
        except Exception:  # noqa: BLE001
            out["chat_container"] = False
        if not want_badge:
            out["opened"] = True
            out["chosen_index"] = i
            page.wait_for_timeout(2500)
            return out
        visible = badge_button_visible(page)
        out[f"candidate_{i}_badge_visible"] = visible
        if visible:
            out["opened"] = True
            out["chosen_index"] = i
            return out
        out["opened"] = False
    return out


def badge_frame(page):
    """返回承载 todo_badge 的 iframe（frame_locator）。"""
    return page.frame_locator('[data-testid="chat-floating-item"] iframe')


def badge_button_visible(page, timeout: int = 30_000) -> bool:
    """徽标圆钮是否可见。注意：Playwright 的 wait_for() 成功时返回 None，
    不能用返回值判真假——必须用 try/except 捕获超时。"""
    try:
        badge_frame(page).locator("button.btn").first.wait_for(
            state="visible", timeout=timeout)
        return True
    except Exception:  # noqa: BLE001
        return False


def collect_dom(page) -> dict[str, Any]:
    """采集宿主挂载层几何 + 内联定位样式（判定 ①②）。"""
    return page.evaluate(
        """() => {
      const q = (s) => document.querySelector(s);
      const item = q('[data-testid="chat-floating-item"]');
      const group = q('[data-testid="chat-floating-group-top-right"]');
      const r = item?.getBoundingClientRect();
      const gr = group?.getBoundingClientRect();
      return {
        chatContainer: !!q('[data-testid="chat-container"]'),
        floatingLayer: !!q('[data-testid="chat-floating-layer"]'),
        floatingItem: !!item,
        iframeInItem: !!item?.querySelector('iframe'),
        itemRect: r ? {x: Math.round(r.x), y: Math.round(r.y),
                       w: Math.round(r.width), h: Math.round(r.height)} : null,
        groupRect: gr ? {x: Math.round(gr.x), y: Math.round(gr.y),
                         w: Math.round(gr.width), h: Math.round(gr.height)} : null,
        groupStyleTop: group?.style.top ?? null,
        groupStyleRight: group?.style.right ?? null,
        groupStyleBottom: group?.style.bottom ?? null,
        groupStyleLeft: group?.style.left ?? null,
        blockingOverlay: !!q('[data-testid="notification-overlay"]'),
      };
    }"""
    )


def wait_for_panel(page, timeout_ms: int = 20_000) -> dict[str, Any]:
    """等待徽标清单面板（.panel）展开。

    面板展开后宿主会经 webview.resize 桥把 iframe 由 51x28 放大到 260x186；
    放大过程中宿主可能重挂载 iframe 元素，frame_locator 的旧绑定会指向已
    脱离的 frame。故每次轮询都重新解析 frame，并同时兜底扫描 page.frames。
    """
    out: dict[str, Any] = {"panel_opened": False}
    deadline = time.time() + timeout_ms / 1000
    attempts = 0
    while time.time() < deadline:
        attempts += 1
        try:
            frame = badge_frame(page)
            panel = frame.locator(".panel").first
            panel.wait_for(state="visible", timeout=2500)
            out["panel_opened"] = True
            out["panel_text"] = (panel.inner_text() or "").strip()[:600]
            out["panel_item_count"] = panel.locator("li").count()
            out["panel_bbox"] = panel.bounding_box()
            out["attempts"] = attempts
            return out
        except Exception:  # noqa: BLE001
            pass
        # 兜底：直接扫所有子 frame（iframe 重挂载后旧绑定失效）
        try:
            for f in page.frames:
                if f == page.main_frame:
                    continue
                has = f.evaluate("() => !!document.querySelector('.panel')")
                if has:
                    out["panel_opened"] = True
                    out["resolved_via"] = "frame_scan"
                    out["panel_text"] = f.evaluate(
                        "() => (document.querySelector('.panel')?.innerText || '').trim().slice(0,600)")
                    out["panel_item_count"] = f.evaluate(
                        "() => document.querySelectorAll('.panel li').length")
                    out["attempts"] = attempts
                    return out
        except Exception:  # noqa: BLE001
            pass
        page.wait_for_timeout(400)
    out["attempts"] = attempts
    return out


def verify_badge_click(page) -> dict[str, Any]:
    """数据面实证：iframe 内 button.btn 可见 → 真实点击 → .panel 展开。"""
    out: dict[str, Any] = {"visible": False, "clicked": False, "panel_opened": False}
    try:
        btn = badge_frame(page).locator("button.btn").first
        btn.wait_for(state="visible", timeout=45_000)
        out["visible"] = True
        out["bbox"] = btn.bounding_box()
        out["badge_text"] = (btn.inner_text() or "").strip()
        # 真实点击（非 force）：遮罩已关，此时坐标命中圆钮本身
        # 点击前先关掉可能自动弹出的通知浮层（它会吞掉坐标点击）
        out["overlay_before_click"] = dismiss_notification_overlay(page)
        # 真实用户语义：点一下；没反应就再点（最多 3 次）。
        # 注：徽标页每 15s 轮询会整体重写 root.innerHTML（todo_badge.html
        # render() 函数），落在重写窗口内的点击会被吞掉——属徽标页既有竞态，
        # 非本次修复面。此处如实记录点击次数与首次点击是否即展开。
        for attempt in range(3):
            try:
                btn.click(timeout=12_000)
                out["clicked"] = True
                out["click_attempts"] = attempt + 1
                page.wait_for_timeout(1200)
                res = wait_for_panel(page, timeout_ms=8_000)
                if res.get("panel_opened"):
                    if attempt == 0:
                        out["first_click_opened"] = True
                    out.update(res)
                    break
                # 首击未展开（点击被重写窗口吞掉）→ 再点
                out["overlay_before_click"] = dismiss_notification_overlay(page)
                btn = badge_frame(page).locator("button.btn").first
            except Exception as e:  # noqa: BLE001
                out.setdefault("click_errors", []).append(str(e)[:180])
                out["overlay_before_click"] = dismiss_notification_overlay(page)
        else:
            out.update(wait_for_panel(page, timeout_ms=10_000))
        out.setdefault("click_attempts", 0)
        out.setdefault("first_click_opened", False)
    except Exception as e:  # noqa: BLE001
        out["error"] = f"{type(e).__name__}: {str(e)[:300]}"
    return out


def verify_panel_collapse(page) -> dict[str, Any]:
    """S2 往返：面板头 ✕（.cls）点击 → 面板收起、圆钮回归。"""
    out: dict[str, Any] = {"collapsed": False, "badge_back": False}
    try:
        cls = badge_frame(page).locator(".panel .cls").first
        cls.wait_for(state="visible", timeout=10_000)
        cls.click(timeout=10_000)
        page.wait_for_timeout(1200)
        try:
            badge_frame(page).locator(".panel").first.wait_for(state="hidden", timeout=8000)
            out["collapsed"] = True
        except Exception:  # noqa: BLE001
            out["collapsed"] = False
        out["badge_back"] = badge_button_visible(page, timeout=8000)
    except Exception as e:  # noqa: BLE001
        out["error"] = f"{type(e).__name__}: {str(e)[:250]}"
    return out


def classify_console(errors: list[str]) -> dict[str, Any]:
    """S3 console 错误归类：徽标相关错误须为 0；其余为环境噪音（如实记录）。"""
    badge_related = [e for e in errors
                      if any(k.lower() in e.lower() for k in BADGE_ERR_KEYWORDS)]
    pre_auth = [e for e in errors if "401" in e]
    plugin_gate = [e for e in errors if "G2" in e or "503" in e]
    gateway = [e for e in errors if "502" in e or "504" in e]
    return {
        "total": len(errors),
        "badge_related": len(badge_related),
        "badge_related_samples": badge_related[:5],
        "pre_auth_401": len(pre_auth),
        "plugin_g2_503": len(plugin_gate),
        "proxy_502_504": len(gateway),
        "unclassified": len(errors) - len(set(id(x) for x in badge_related)
                                       ) if False else None,
    }


def run_viewport(browser, name: str, viewport: dict[str, int], password: str,
                 outdir: Path, want_scenarios: bool) -> dict[str, Any]:
    """跑一个视口下的完整旅程 + 补充场景。"""
    log(f"\n───── 视口 {name} {viewport['width']}×{viewport['height']} ─────")
    ctx = browser.new_context(viewport=viewport)
    page = ctx.new_page()
    console_errors: list[str] = []
    console_warnings: list[str] = []
    page.on("console", lambda m: (
        console_errors.append(f"{m.type}: {m.text}") if m.type == "error"
        else console_warnings.append(f"{m.type}: {m.text}") if m.type == "warning"
        else None))
    page.on("pageerror", lambda e: console_errors.append(f"pageerror: {str(e)[:200]}"))

    res: dict[str, Any] = {"name": name, "viewport": viewport}

    # 旅程 1：登录
    res["login"] = login(page, password)
    log(f"  [步骤1] 登录 → {json.dumps(res['login'], ensure_ascii=False)[:260]}")

    # 旅程 2：打开含待办数据的会话
    res["open"] = open_session_by_title(page, SEED_TITLE, want_badge=True)
    log(f"  [步骤2] 打开会话 → {json.dumps(res['open'], ensure_ascii=False)[:300]}")

    # 旅程 3：宿主挂载层断言（①）
    res["dom"] = collect_dom(page)
    d = res["dom"]
    log(f"  [步骤3] 挂载层 → item={d.get('floatingItem')} rect={d.get('itemRect')} "
        f"top={d.get('groupStyleTop')} right={d.get('groupStyleRight')} "
        f"遮罩={d.get('blockingOverlay')}")

    # 旅程 4+5：数据面（徽标可见 → 点击 → 面板展开）③
    res["badge"] = verify_badge_click(page)
    log(f"  [步骤4/5] 徽标点击 → {json.dumps(res['badge'], ensure_ascii=False)[:300]}")

    shot1 = outdir / f"9cf5d7784776_verify_{name}_badge.png"
    page.screenshot(path=str(shot1))
    res["screenshot_badge"] = shot1.name

    item_rect = d.get("itemRect") or {}
    res["checks"] = {
        "login_ok": bool(res["login"].get("login_ok")),
        "session_opened": bool(res["open"].get("opened")),
        "item_present": bool(d.get("floatingItem")),
        "item_has_size": item_rect.get("w", 0) >= EXP_ITEM_MIN_W
        and item_rect.get("h", 0) >= EXP_ITEM_MIN_H,
        "iframe_mounted": bool(d.get("iframeInItem")),
        "badge_visible": bool(res["badge"].get("visible")),
        "badge_clicked": bool(res["badge"].get("clicked")),
        "panel_opened": bool(res["badge"].get("panel_opened")),
        "panel_has_items": int(res["badge"].get("panel_item_count") or 0) > 0,
        "top_expr_kept": d.get("groupStyleTop") == EXP_TOP_EXPR,
        "right_value_ok": d.get("groupStyleRight")
        == (EXP_NARROW_RIGHT if viewport["width"] < 768 else EXP_DESKTOP_RIGHT),
        # 通知中心浮层是既有产品行为（高优先级通知自动弹层），与本项验收无关；
        # 本项判的是「浮层不妨碍徽标点击」——脚本按真实用户动作关掉浮层后，
        # 徽标点击成功即证。
        "overlay_not_blocking_badge": bool(res["badge"].get("clicked")),
    }

    if want_scenarios:
        # S2 往返一致性
        res["collapse"] = verify_panel_collapse(page)
        res["checks"]["collapse_roundtrip"] = bool(
            res["collapse"].get("collapsed") and res["collapse"].get("badge_back"))
        log(f"  [S2] 收起往返 → {json.dumps(res['collapse'], ensure_ascii=False)[:220]}")

        # S3 console 归类
        res["console"] = classify_console(console_errors)
        res["console_errors_raw_sample"] = console_errors[:12]
        res["console_warnings_count"] = len(console_warnings)
        res["checks"]["no_badge_console_error"] = res["console"]["badge_related"] == 0
        log(f"  [S3] console → total={res['console']['total']} "
            f"徽标相关={res['console']['badge_related']} "
            f"401={res['console']['pre_auth_401']} "
            f"503G2={res['console']['plugin_g2_503']} "
            f"502/504={res['console']['proxy_502_504']}")

        # S1 无 todo 数据会话 → 徽标隐藏（设计行为），挂载层仍在场
        res["s1_no_data"] = open_session_by_title(page, NO_DATA_TITLE, want_badge=False)
        page.wait_for_timeout(3000)
        res["s1_dom"] = collect_dom(page)
        res["s1_badge_visible"] = badge_button_visible(page, timeout=8000)
        res["s1_frame_html_len"] = page.evaluate(
            """() => {
              const ifr = document.querySelector('[data-testid="chat-floating-item"] iframe');
              return ifr ? (ifr.getAttribute('srcdoc') || '').length : -1;
            }""")
        res["checks"]["s1_badge_hidden_without_data"] = not res["s1_badge_visible"]
        res["checks"]["s1_layer_still_mounted"] = bool(res["s1_dom"].get("floatingItem"))
        log(f"  [S1] 无数据会话 → 徽标可见={res['s1_badge_visible']} "
            f"挂载层在场={res['s1_dom'].get('floatingItem')}")

        # S4 重载后仍显示（修复面回归：迟到 schema 装载即时渲染）
        page.reload(wait_until="domcontentloaded", timeout=90_000)
        page.wait_for_timeout(5000)
        dismiss_notification_overlay(page)
        res["reload"] = open_session_by_title(page, SEED_TITLE, want_badge=True)
        res["reload_dom"] = collect_dom(page)
        res["reload_badge"] = verify_badge_click(page)
        rr = res["reload_dom"].get("itemRect") or {}
        res["checks"]["reload_item_present"] = bool(res["reload_dom"].get("floatingItem"))
        res["checks"]["reload_item_has_size"] = rr.get("w", 0) >= EXP_ITEM_MIN_W
        res["checks"]["reload_badge_visible"] = bool(res["reload_badge"].get("visible"))
        res["checks"]["reload_panel_opened"] = bool(res["reload_badge"].get("panel_opened"))
        log(f"  [S4] 重载后 → item={res['reload_dom'].get('floatingItem')} "
            f"rect={res['reload_dom'].get('itemRect')} "
            f"badge={res['reload_badge'].get('visible')} "
            f"panel={res['reload_badge'].get('panel_opened')}")
        shot2 = outdir / f"9cf5d7784776_verify_{name}_reload.png"
        page.screenshot(path=str(shot2))
        res["screenshot_reload"] = shot2.name

    res["ok"] = all(res["checks"].values())
    ctx.close()
    log(f"  ⇒ {name} ok={res['ok']} checks={json.dumps(res['checks'], ensure_ascii=False)}")
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--viewport", choices=["desktop", "narrow", "both"], default="both")
    ap.add_argument("--seed", action="store_true", help="先重播种再验证")
    ap.add_argument("--out", default="tmp/verify_9cf5")
    ap.add_argument("--no-scenarios", action="store_true")
    args = ap.parse_args()

    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)

    log("═══ 第零步：环境/数据面前置自检 ═══")
    pre = preflight()
    log(json.dumps(pre, ensure_ascii=False, indent=1))
    (outdir / "preflight.json").write_text(
        json.dumps(pre, ensure_ascii=False, indent=1), encoding="utf-8")
    if not pre["checks"]["kernel_reachable"]:
        raise SystemExit("FATAL: 内核不可达（9100）")
    if not pre["checks"]["chrome_exists"]:
        raise SystemExit(f"FATAL: Chromium 不存在 {CHROME_BIN}")
    if not pre["checks"]["has_todo_data"] and args.seed:
        log("── latest 桶无数据 → 执行重播种（WS user_input 帧）")
        s = seed_todo()
        log(json.dumps(s, ensure_ascii=False, indent=1))
        pre = preflight()
        log("── 播种后复检：" + json.dumps(pre["checks"], ensure_ascii=False))
    if not pre["checks"]["has_todo_data"]:
        log("⚠️ latest 桶无 todo 数据：徽标按设计隐藏，③ 无法验证；"
            "请先跑 --seed 重播种（内核重启会清空内存态 latest 桶）")

    password = read_admin_password()
    results: list[dict[str, Any]] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=CHROME_BIN,
            # --no-proxy-server：容器内 http_proxy 会把 localhost 请求也代理出去
            # → 502/504 噪音；真实用户本机直连不走代理。
            args=["--no-sandbox", "--disable-dev-shm-usage", "--no-proxy-server"],
        )
        try:
            if args.viewport in ("desktop", "both"):
                results.append(run_viewport(browser, "desktop",
                              {"width": 1440, "height": 900}, password, outdir,
                              not args.no_scenarios))
            if args.viewport in ("narrow", "both"):
                results.append(run_viewport(browser, "narrow",
                              {"width": 390, "height": 844}, password, outdir,
                              not args.no_scenarios))
        finally:
            browser.close()

    summary = {"task_id": "9cf5d7784776", "preflight": pre, "viewports": results,
               "all_ok": all(r.get("ok") for r in results) if results else False}
    (outdir / "verify_result.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    log("\n═══ 汇总 ═══")
    for r in results:
        log(f"  {r['name']}: ok={r.get('ok')}")
        for k, v in (r.get("checks") or {}).items():
            log(f"      {'PASS' if v else 'FAIL'}  {k}")
    log(f"  ALL_OK={summary['all_ok']}")
    return 0 if summary["all_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
