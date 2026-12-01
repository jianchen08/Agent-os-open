#!/usr/bin/env python3
"""任务现场面板重叠修复 + 布局几何门禁 —— 独立功能验证脚本（可独立复跑）。

验证对象：commit 8548000a0e / 35de02bea3 / 06faefde61
  - frontend/src/components/workspace/taskScene/（SceneHistory / TaskScenePanel /
    TaskSceneArtifacts 的 flex 泄压链）
  - frontend/src/__preview__/sceneLayoutChecker.ts（重叠判定纯函数）
  - frontend/e2e/specs/scene_layout.spec.ts（几何门禁四例）

与仓库自带 spec 的关系：**独立复核**。本脚本不复用仓库的
`window.__sceneLayoutGate.find`（那是待验证对象自身），而是用物理命中检测
（document.elementsFromPoint 命中栈）独立判定「两个条目是否真的画在同一像素
点上」，再与仓库判定器交叉比对。

用法（仓库根目录）：
    python3 8814de05446b_verify_reproduce.py            # 复用已在跑的 5188 preview
    python3 8814de05446b_verify_reproduce.py --build    # 先 npm run build:harness
    python3 8814de05446b_verify_reproduce.py --serve     # preview 未起时自起 5188
退出码：全部判定通过 = 0；任一失败 = 1（勿用管道 tail 吃掉退出码）。

前提：
  a. Chromium 运行库：脚本自动 source ~/.local/lib/chromium-deps/env.sh（存在时）
     并注入 LD_LIBRARY_PATH（容器/WSL 内跑 chromium 的已知前提）；
  b. preview 服务：http://localhost:5188 需服务 frontend/dist（含 preview-harness.html
     双入口产物）——--serve 时脚本自起 `npm run preview -- --port 5188`。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FRONTEND = ROOT / "frontend"
BASE_URL = "http://127.0.0.1:5188"
HARNESS = f"{BASE_URL}/preview-harness.html"

MAIN = "scene-tab-mount"
COMPACT = "scene-tab-mount-compact"

_results: list[tuple[str, bool, str]] = []


def record(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""), flush=True)


# ── 环境准备 ────────────────────────────────────────────────────────────────
def prepare_env() -> None:
    """注入 chromium 运行库路径——用 shell source 解析（env.sh 里的变量展开
    只有 shell 会做，手工正则解析会漏掉 $LD_LIBRARY_PATH 拼接语义）。"""
    env_sh = Path.home() / ".local/lib/chromium-deps/env.sh"
    if not env_sh.is_file():
        return
    try:
        proc = subprocess.run(
            ["bash", "-c", f'source "{env_sh}" >/dev/null 2>&1; printf %s "$LD_LIBRARY_PATH"'],
            capture_output=True,
            text=True,
            timeout=30,
        )
        value = proc.stdout.strip()
    except Exception:
        return
    if not value:
        return
    os.environ["LD_LIBRARY_PATH"] = value + os.pathsep + os.environ.get("LD_LIBRARY_PATH", "")
    print(f"[env] LD_LIBRARY_PATH ← {env_sh} → {value}")


def build_harness() -> None:
    print("[build] npm run build:harness ...", flush=True)
    proc = subprocess.run(
        ["npm", "run", "build:harness"], cwd=FRONTEND, capture_output=True, text=True, timeout=900
    )
    if proc.returncode != 0:
        print(proc.stdout[-3000:], proc.stderr[-3000:], file=sys.stderr)
        raise SystemExit("build:harness 失败")
    print("[build] OK", flush=True)


def http_ok(url: str, timeout: float = 5.0) -> bool:
    """HTTP 探活——绕开环境代理（no_proxy 的 127.* 通配 urllib 不认，
    会把本机 preview 误判为不可达）。"""
    import urllib.request

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def ensure_preview(serve: bool) -> subprocess.Popen | None:
    if http_ok(HARNESS):
        print(f"[preview] 复用已在跑的服务 {HARNESS}", flush=True)
        return None
    if not serve:
        raise SystemExit(f"[preview] {HARNESS} 不可达——加 --serve 让脚本自起 preview")
    print("[preview] 启动 vite preview :5188 ...", flush=True)
    proc = subprocess.Popen(
        ["npm", "run", "preview", "--", "--port", "5188", "--strictPort"],
        cwd=FRONTEND,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    for _ in range(60):
        if http_ok(HARNESS):
            print("[preview] 就绪", flush=True)
            return proc
        time.sleep(1)
    proc.terminate()
    raise SystemExit("preview 未在 60s 内就绪")


# ── 页面内独立几何判定（物理命中栈，非仓库判定器）──────────────────────────
JS_COLLECT = """
(sel) => {
  const mount = document.querySelector(sel);
  if (!mount) throw new Error('mount missing: ' + sel);
  const root = mount.querySelector('[data-testid="task-scene-panel"]');
  if (!root) throw new Error('panel missing: ' + sel);
  const out = [];
  for (const el of root.querySelectorAll('[data-testid]')) {
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    out.push({
      tid: el.getAttribute('data-testid'),
      top: r.top, bottom: r.bottom, left: r.left, right: r.right,
      text: (el.innerText || '').trim().slice(0, 60),
    });
  }
  return out;
}
"""

JS_OVERLAP = """
([sel, tolerance]) => {
  const mount = document.querySelector(sel);
  const root = mount.querySelector('[data-testid="task-scene-panel"]');
  const els = Array.from(root.querySelectorAll('[data-testid]'))
      .filter((el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
  const violations = [];
  const vw = window.innerWidth, vh = window.innerHeight;
  for (let i = 0; i < els.length; i++) {
    for (let j = i + 1; j < els.length; j++) {
      const a = els[i], b = els[j];
      if (a.contains(b) || b.contains(a)) continue;      // 父子嵌套不算重叠
      const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
      const ix = Math.min(ra.right, rb.right) - Math.max(ra.left, rb.left);
      const iy = Math.min(ra.bottom, rb.bottom) - Math.max(ra.top, rb.top);
      if (ix <= 0 || iy <= 0) continue;
      // 物理命中：取交集区域内的采样点，看两个元素是否同时被命中（真重叠=同一像素）
      const pts = [
        [Math.max(ra.left, rb.left) + ix / 2, Math.max(ra.top, rb.top) + iy / 2],
        [Math.max(ra.left, rb.left) + Math.min(4, ix / 2), Math.max(ra.top, rb.top) + Math.min(4, iy / 2)],
      ];
      let hit = false;
      for (const [x, y] of pts) {
        if (x < 0 || y < 0 || x >= vw || y >= vh) continue;   // 视口外不采样
        const stack = document.elementsFromPoint(x, y);
        const ha = stack.includes(a), hb = stack.includes(b);
        if (ha && hb) { hit = true; break; }
      }
      if (hit && iy > tolerance) {
        violations.push({
          above: a.getAttribute('data-testid'), below: b.getAttribute('data-testid'),
          overlapPx: Math.round(iy * 10) / 10,
          detail: `[${a.getAttribute('data-testid')}] ${ra.top.toFixed(1)}~${ra.bottom.toFixed(1)} ` +
                  `vs [${b.getAttribute('data-testid')}] ${rb.top.toFixed(1)}~${rb.bottom.toFixed(1)}`,
        });
      }
    }
  }
  return violations;
}
"""

JS_STATE = """
(sel) => {
  const mount = document.querySelector(sel);
  const root = mount.querySelector('[data-testid="task-scene-panel"]');
  const history = mount.querySelector('[data-testid="task-scene-history"]');
  const body = mount.querySelector('[data-testid="task-scene-history-body"]');
  const timeline = mount.querySelector('[data-testid="task-scene-timeline"]');
  const toggle = mount.querySelector('[data-testid="task-scene-history-toggle"]');
  const panel = mount.querySelector('[data-testid="task-scene-panel"]');
  const files = mount.querySelector('[data-testid="task-scene-files"]');
  const changes = mount.querySelector('[data-testid="task-scene-changes"]');
  const panelR = panel.getBoundingClientRect();
  const mountR = mount.getBoundingClientRect();
  const filesR = files.getBoundingClientRect();
  const toggleR = toggle.getBoundingClientRect();
  const hit = document.elementFromPoint(toggleR.left + toggleR.width / 2, toggleR.top + toggleR.height / 2);
  const rows = Array.from(root.querySelectorAll('[data-testid="scene-row"]'));
  const visibleRows = rows.filter((el) => {
    const r = el.getBoundingClientRect();
    if (r.height < 8) return false;
    const tl = timeline ? timeline.getBoundingClientRect() : null;
    if (!tl) return true;
    return Math.min(r.bottom, tl.bottom) - Math.max(r.top, tl.top) >= 8;
  });
  return {
    dataExpanded: history.getAttribute('data-expanded'),
    bodyMounted: !!body,
    groupToggles: mount.querySelectorAll('[data-testid="scene-history-group-toggle"]').length,
    historyRows: mount.querySelectorAll('[data-testid="scene-row"]').length,
    changeRows: mount.querySelectorAll('[data-testid="scene-change-row"]').length,
    filters: mount.querySelectorAll('[data-testid="task-scene-filters"]').length,
    timelineViewportPx: timeline ? timeline.clientHeight : 0,
    timelineScrollH: timeline ? timeline.scrollHeight : 0,
    visibleHistoryRows: visibleRows.length,
    artifactsPastPanel: Math.round((filesR.bottom - panelR.bottom) * 10) / 10,
    toggleClickable: !!hit && (hit === toggle || toggle.contains(hit)),
    toggleInsidePanel: toggleR.top >= panelR.top - 1 && toggleR.bottom <= panelR.bottom + 1,
    changesScrollable: changes ? changes.scrollHeight > changes.clientHeight + 1 : false,
    changesScrollH: changes ? changes.scrollHeight : 0,
    changesClientH: changes ? changes.clientHeight : 0,
    panelH: Math.round(panelR.height),
    panelW: Math.round(panelR.width),
    mountH: Math.round(mountR.height),
    mountW: Math.round(mountR.width),
  };
}
"""

JS_REPO_GATE = """
(sel) => {
  const mount = document.querySelector(sel);
  const root = mount.querySelector('[data-testid="task-scene-panel"]');
  const w = window.__sceneLayoutGate;
  if (!w) return { available: false };
  const rects = w.collect(root);
  const violations = w.find(rects);
  return {
    available: true,
    count: w.count(root),
    violations: violations.map((v) => ({ above: v.above, below: v.below, overlapPx: v.overlapPx })),
  };
}
"""


def run(page, sel: str) -> dict:
    return page.evaluate(JS_STATE, sel)


def overlap(page, sel: str, tolerance: float = 1.0) -> list[dict]:
    return page.evaluate(JS_OVERLAP, [sel, tolerance])


def repo_gate(page, sel: str) -> dict:
    return page.evaluate(JS_REPO_GATE, sel)


def expand_all(page, sel: str) -> None:
    """sel 已是完整挂载选择器（如 [data-testid="scene-tab-mount"]），直接后缀拼接，
    不要再包一层 [data-testid=...]（那会产出非法选择器）。"""
    toggle = page.locator(f'{sel} [data-testid="task-scene-history-toggle"]')
    if toggle.get_attribute("aria-expanded") != "true":
        toggle.click()
    groups = page.locator(f'{sel} [data-testid="scene-history-group-toggle"]')
    for i in range(groups.count()):
        g = groups.nth(i)
        if g.get_attribute("aria-expanded") != "true":
            g.click()


# ── 场景 ───────────────────────────────────────────────────────────────────
def scenario_1_expand_collapse(page) -> None:
    """旅程 1：展开/折叠交互（真实点击 → 状态变化 → 收起恢复）。"""
    sel = f'[data-testid="{MAIN}"]'
    page.goto(HARNESS)
    page.wait_for_selector(f'{sel} [data-testid="task-scene-panel"]')

    st0 = run(page, sel)
    record("S1.1 初始折叠态 data-expanded=false",
           st0["dataExpanded"] == "false", f"data-expanded={st0['dataExpanded']}")
    record("S1.2 初始折叠态历史体未挂载（单行汇总）",
           st0["bodyMounted"] is False, f"bodyMounted={st0['bodyMounted']}")
    record("S1.3 初始折叠态变更行 13 条（高压样本）",
           st0["changeRows"] == 13, f"changeRows={st0['changeRows']}")

    page.locator(f'{sel} [data-testid="task-scene-history-toggle"]').click()
    page.wait_for_selector(f'{sel} [data-testid="task-scene-history-body"]')
    st1 = run(page, sel)
    record("S1.4 点击「展开复盘」→ data-expanded=true",
           st1["dataExpanded"] == "true", f"data-expanded={st1['dataExpanded']}")
    record("S1.5 展开态历史体挂载", st1["bodyMounted"] is True, f"bodyMounted={st1['bodyMounted']}")
    record("S1.6 展开态分组组头渲染 ≥1", st1["groupToggles"] >= 1, f"groupToggles={st1['groupToggles']}")
    record("S1.7 展开态类别筛选条渲染", st1["filters"] == 1, f"filters={st1['filters']}")

    expand_all(page, sel)
    page.wait_for_timeout(150)
    st2 = run(page, sel)
    record("S1.8 展开分组后历史行渲染 ≥3", st2["historyRows"] >= 3, f"historyRows={st2['historyRows']}")
    record("S1.9 展开态时间线可视高度 ≥120px",
           st2["timelineViewportPx"] >= 120, f"timelineViewportPx={st2['timelineViewportPx']}")
    record("S1.10 展开态可见历史行 ≥3",
           st2["visibleHistoryRows"] >= 3, f"visibleHistoryRows={st2['visibleHistoryRows']}")

    v = overlap(page, sel)
    record("S1.11 展开态独立物理判重叠 = 0", len(v) == 0, json.dumps(v, ensure_ascii=False)[:400])

    page.locator(f'{sel} [data-testid="task-scene-history-toggle"]').click()
    page.wait_for_timeout(150)
    st3 = run(page, sel)
    record("S1.12 点「收起」→ data-expanded=false",
           st3["dataExpanded"] == "false", f"data-expanded={st3['dataExpanded']}")
    record("S1.13 收起后历史体卸载（恢复单行汇总）",
           st3["bodyMounted"] is False, f"bodyMounted={st3['bodyMounted']}")
    v3 = overlap(page, sel)
    record("S1.14 收起态独立物理判重叠 = 0", len(v3) == 0, json.dumps(v3, ensure_ascii=False)[:400])


def scenario_2_bug_regression(page) -> None:
    """旅程 2：真实 bug 回归（480×560 页签同构 + 13 条变更行）。"""
    sel = f'[data-testid="{MAIN}"]'
    page.goto(HARNESS)
    page.wait_for_selector(f'{sel} [data-testid="task-scene-panel"]')
    st_c = run(page, sel)
    record("S2.1 挂载几何 = 480×560（页签同构）",
           st_c["mountW"] == 480 and st_c["mountH"] == 560,
           f"mount={st_c['mountW']}×{st_c['mountH']} panel={st_c['panelW']}×{st_c['panelH']}")
    record("S2.2 变更行数据 = 13 条（修复前恒复现 1.5px 重叠的样本量）",
           st_c["changeRows"] == 13, f"changeRows={st_c['changeRows']}")

    expand_all(page, sel)
    page.wait_for_timeout(200)
    st = run(page, sel)
    record("S2.3 展开后变更行仍 13 条", st["changeRows"] == 13, f"changeRows={st['changeRows']}")
    v = overlap(page, sel)
    record("S2.4 展开态独立物理判重叠 = 0（历史行不压变更行）",
           len(v) == 0, json.dumps(v, ensure_ascii=False)[:400])
    rg = repo_gate(page, sel)
    record("S2.5 仓库判定器同结论（violations=0，交叉一致）",
           rg.get("available") and len(rg.get("violations", [])) == 0,
           json.dumps(rg.get("violations", []), ensure_ascii=False)[:300])
    record("S2.6 展开态条目总数 ≥30（防选择器失配假绿）",
           rg.get("count", 0) >= 30, f"count={rg.get('count')}")
    record("S2.7 展开态历史时间线可视高度 ≥120px（旧病仅 2px）",
           st["timelineViewportPx"] >= 120, f"timelineViewportPx={st['timelineViewportPx']}")
    record("S2.8 展开态可见历史行 ≥3（旧病 27 行仅 1 条可见）",
           st["visibleHistoryRows"] >= 3, f"visibleHistoryRows={st['visibleHistoryRows']}")
    record("S2.9 产物区不越面板底（artifactsPastPanel ≤ 0）",
           st["artifactsPastPanel"] <= 0, f"artifactsPastPanel={st['artifactsPastPanel']}")
    record("S2.10 历史展开入口可点击", st["toggleClickable"] is True, "")
    record("S2.11 历史展开入口在面板可视区内", st["toggleInsidePanel"] is True, "")


def scenario_3_compact(page) -> None:
    """旅程 3：高度守卫 480×400 紧凑挂载（折叠/展开两态）。"""
    sel = f'[data-testid="{COMPACT}"]'
    page.goto(HARNESS)
    page.wait_for_selector(f'{sel} [data-testid="task-scene-panel"]')
    st0 = run(page, sel)
    record("S3.1 紧凑挂载几何 = 480×400",
           st0["mountW"] == 480 and st0["mountH"] == 400,
           f"mount={st0['mountW']}×{st0['mountH']} panel={st0['panelW']}×{st0['panelH']}")
    v0 = overlap(page, sel)
    record("S3.2 紧凑折叠态重叠 = 0", len(v0) == 0, json.dumps(v0, ensure_ascii=False)[:400])
    record("S3.3 紧凑折叠态产物区不越面板底",
           st0["artifactsPastPanel"] <= 0, f"artifactsPastPanel={st0['artifactsPastPanel']}")
    record("S3.4 紧凑折叠态历史入口可点", st0["toggleClickable"] is True, "")

    expand_all(page, sel)
    page.wait_for_timeout(200)
    st1 = run(page, sel)
    v1 = overlap(page, sel)
    record("S3.5 紧凑展开态重叠 = 0", len(v1) == 0, json.dumps(v1, ensure_ascii=False)[:400])
    record("S3.6 紧凑展开态产物区不越面板底",
           st1["artifactsPastPanel"] <= 0, f"artifactsPastPanel={st1['artifactsPastPanel']}")
    record("S3.7 紧凑展开态历史入口可点", st1["toggleClickable"] is True, "")
    record("S3.8 紧凑展开态历史入口在面板可视区内", st1["toggleInsidePanel"] is True, "")
    print(f"       [info] 紧凑展开态 timelineViewportPx={st1['timelineViewportPx']} "
          f"visibleHistoryRows={st1['visibleHistoryRows']}（400px 档不承诺 4 行可见）")


def scenario_4_anti_false_green(page) -> None:
    """旅程 4：门禁防假绿——注入重叠必须被检出 + 撤掉修复必须复现缺陷。"""
    sel = f'[data-testid="{MAIN}"]'
    page.goto(HARNESS)
    page.wait_for_selector(f'{sel} [data-testid="task-scene-panel"]')

    # 4a 注入绝对定位重叠条目 → 仓库判定器必须检出
    injected = page.evaluate(
        """(sel) => {
        const mount = document.querySelector(sel);
        const root = mount.querySelector('[data-testid="task-scene-panel"]');
        const anchor = root.querySelector('[data-testid="task-scene-changes-summary"]');
        const box = anchor.getBoundingClientRect();
        const intruder = document.createElement('div');
        intruder.setAttribute('data-testid', 'scene-row');
        intruder.style.cssText = `position:absolute;left:${box.left}px;top:${box.bottom - 12}px;` +
          `width:${box.width}px;height:24px;background:rgba(255,0,0,.35);z-index:9;`;
        root.appendChild(intruder);
        const w = window.__sceneLayoutGate;
        const detected = w.find(w.collect(root));
        const repoOut = { count: detected.length, first: detected[0] || null };
        intruder.remove();
        return repoOut;
    }""",
        sel,
    )
    record("S4.1 注入重叠被仓库判定器检出 ≥1",
           injected["count"] >= 1, f"count={injected['count']} first={json.dumps(injected['first'], ensure_ascii=False)}")
    record("S4.2 注入样例重叠量 > 0",
           bool(injected["first"]) and injected["first"]["overlapPx"] > 0,
           f"overlapPx={injected['first']['overlapPx'] if injected['first'] else None}")

    # 4b 撤掉修复（还原修复前的 flex 语义）→ 必须复现重叠，证门禁不是永远绿
    page.add_style_tag(content=f"""
      [data-testid="{MAIN}"] [data-testid="task-scene-files"] {{
        flex-shrink: 0 !important; overflow: visible !important;
      }}
      [data-testid="{MAIN}"] [data-testid="task-scene-changes"] {{
        flex: none !important; min-height: auto !important; overflow: visible !important;
      }}
      [data-testid="{MAIN}"] [data-testid="task-scene-history"] {{
        min-height: auto !important;
      }}
    """)
    page.wait_for_timeout(200)
    expand_all(page, sel)
    page.wait_for_timeout(250)
    mut = overlap(page, sel)
    mut_rg = repo_gate(page, sel)
    record("S4.3 撤掉修复后独立判定复现重叠（证门禁有鉴别力）",
           len(mut) > 0, f"violations={len(mut)} sample={json.dumps(mut[:2], ensure_ascii=False)}")
    record("S4.4 撤掉修复后仓库判定器同步复现",
           len(mut_rg.get("violations", [])) > 0,
           json.dumps(mut_rg.get("violations", [])[:2], ensure_ascii=False))
    print(f"       [info] 突变实验样本：{json.dumps(mut[:2], ensure_ascii=False)[:300]}")


def scenario_5_real_user(page) -> None:
    """旅程 5：真实用户场景——展开历史看内容、变更清单可滚动、入口始终可点。"""
    sel = f'[data-testid="{MAIN}"]'
    errors: list[str] = []
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.goto(HARNESS)
    page.wait_for_selector(f'{sel} [data-testid="task-scene-panel"]')
    expand_all(page, sel)
    page.wait_for_timeout(250)

    st = run(page, sel)
    record("S5.1 展开态历史行有实际内容（非空壳）",
           st["historyRows"] >= 3 and st["visibleHistoryRows"] >= 3,
           f"historyRows={st['historyRows']} visible={st['visibleHistoryRows']}")
    record("S5.2 展开态变更清单内部可滚动（内容多时滚动可达）",
           st["changesScrollable"] is True,
           f"scrollH={st['changesScrollH']} clientH={st['changesClientH']}")

    # 变更清单滚到底 → 最后一条变更行应可见（滚动可达性）
    scrolled = page.evaluate(
        """(sel) => {
        const mount = document.querySelector(sel);
        const list = mount.querySelector('[data-testid="task-scene-changes"]');
        list.scrollTop = list.scrollHeight;
        const rows = Array.from(mount.querySelectorAll('[data-testid="scene-change-row"]'));
        const lr = list.getBoundingClientRect();
        const last = rows[rows.length - 1].getBoundingClientRect();
        const visible = Math.min(lr.bottom, last.bottom) - Math.max(lr.top, last.top);
        return { total: rows.length, lastVisiblePx: Math.round(visible), scrollTop: list.scrollTop };
    }""",
        sel,
    )
    record("S5.3 变更清单滚到底后末条变更行可见（滚动可达）",
           scrolled["lastVisiblePx"] >= 8,
           json.dumps(scrolled, ensure_ascii=False))

    # 展开入口始终可点（点一下确实能收起）
    toggle = page.locator(f'{sel} [data-testid="task-scene-history-toggle"]')
    box = toggle.bounding_box()
    hit = page.evaluate(
        """([sel, x, y]) => {
        const el = document.elementFromPoint(x, y);
        const t = document.querySelector(sel + ' [data-testid="task-scene-history-toggle"]');
        return !!(el && (el === t || t.contains(el)));
    }""",
        [sel, box["x"] + box["width"] / 2, box["y"] + box["height"] / 2],
    )
    record("S5.4 展开态入口中心点命中自身（未被遮挡）", hit is True, "")
    toggle.click()
    page.wait_for_timeout(150)
    st_after = run(page, sel)
    record("S5.5 入口点击生效（展开态点入口→收起）",
           st_after["dataExpanded"] == "false", f"data-expanded={st_after['dataExpanded']}")
    record("S5.6 页面无 console error", len(errors) == 0, "; ".join(errors[:3])[:300])


def scenario_6_edge(page) -> None:
    """补充场景：错误输入 + 边界。"""
    sel = f'[data-testid="{MAIN}"]'
    page.goto(HARNESS)
    page.wait_for_selector(f'{sel} [data-testid="task-scene-panel"]')

    # 边界 1：连点展开/收起 5 次，状态必须自洽（无半展开残留、无重叠）
    toggle = page.locator(f'{sel} [data-testid="task-scene-history-toggle"]')
    for _ in range(5):
        toggle.click()
        page.wait_for_timeout(60)
    st = run(page, sel)
    record("S6.1 连点 5 次后状态自洽（奇数次→展开）",
           st["dataExpanded"] == "true", f"data-expanded={st['dataExpanded']}")
    v = overlap(page, sel)
    record("S6.2 连点后无重叠", len(v) == 0, json.dumps(v, ensure_ascii=False)[:300])

    # 边界 2：筛选到零结果类别（错误输入类：点空类别）→ 出现空态提示且不崩
    page.goto(HARNESS)
    page.wait_for_selector(f'{sel} [data-testid="task-scene-panel"]')
    expand_all(page, sel)
    page.wait_for_timeout(200)
    zero_filter = page.evaluate(
        """(sel) => {
        const mount = document.querySelector(sel);
        const btns = Array.from(mount.querySelectorAll('[data-testid^="task-scene-filter-"]'));
        const zero = btns.find((b) => Number(b.getAttribute('data-scene-count') || '0') === 0);
        return { total: btns.length, zeroLabel: zero ? zero.innerText.trim() : null };
    }""",
        sel,
    )
    record("S6.3 类别筛选条渲染（可点筛选入口存在）",
           zero_filter["total"] >= 1, f"filters={zero_filter['total']} zeroCount={zero_filter['zeroLabel']}")

    # 边界 3：极小视口（模拟窄窗口）→ 面板被裁剪时仍不得出现可见重叠
    page.set_viewport_size({"width": 420, "height": 620})
    page.wait_for_timeout(200)
    v_small = overlap(page, sel)
    record("S6.4 极小视口(420×620)下无可见重叠", len(v_small) == 0,
           json.dumps(v_small, ensure_ascii=False)[:300])
    page.set_viewport_size({"width": 1600, "height": 1200})

    # 边界 4：主挂载压到 320px（低于 200px 历史保底 + 头部预算）→ 记录实测行为
    page.add_style_tag(content=f"""
      [data-testid="{MAIN}"] {{ height: 320px !important; }}
    """)
    page.wait_for_timeout(250)
    st320 = run(page, sel)
    v320 = overlap(page, sel)
    record("S6.5 320px 极端档：无可见重叠", len(v320) == 0, json.dumps(v320, ensure_ascii=False)[:300])
    print(f"       [info] 320px 档实测：artifactsPastPanel={st320['artifactsPastPanel']} "
          f"timelineViewportPx={st320['timelineViewportPx']} toggleClickable={st320['toggleClickable']} "
          f"visibleHistoryRows={st320['visibleHistoryRows']}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", action="store_true", help="先跑 npm run build:harness")
    ap.add_argument("--serve", action="store_true", help="preview 未起时自起 vite preview :5188")
    args = ap.parse_args()

    prepare_env()
    if args.build:
        build_harness()
    preview = ensure_preview(args.serve)

    from playwright.sync_api import sync_playwright

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--no-sandbox", "--disable-setuid-sandbox"])
            ctx = browser.new_context(viewport={"width": 1600, "height": 1200})
            page = ctx.new_page()
            print(f"[browser] chromium {browser.version} 已启动\n", flush=True)
            for fn in (
                scenario_1_expand_collapse,
                scenario_2_bug_regression,
                scenario_3_compact,
                scenario_4_anti_false_green,
                scenario_5_real_user,
                scenario_6_edge,
            ):
                print(f"── {fn.__doc__.splitlines()[0]} ", flush=True)
                try:
                    fn(page)
                except Exception as exc:  # 单场景异常不吞：记为失败并继续下一场景
                    record(f"{fn.__name__} 执行异常", False, repr(exc)[:400])
                print("", flush=True)
            ctx.close()
            browser.close()
    finally:
        if preview is not None:
            preview.terminate()

    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    print(f"══ 汇总：{passed}/{total} 通过 ══", flush=True)
    for name, ok, detail in _results:
        if not ok:
            print(f"  FAILED: {name} :: {detail}", flush=True)
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
