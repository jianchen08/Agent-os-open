---
doc_id: 20261211-guide-system-smoke
type: record
status: active
---

# 系统冒烟任务（任务链 + 前端渲染）

> 产物文档（体系外）：面向开发/运维的可重复冒烟流程说明。
> 脚本真值：`scripts/system_smoke_task.py`（`--help` 为参数单源）。
> 首跑记录：[[docs/records/2026-12/20261211-system-smoke-run.md]]。

## 它测什么

一条约 1~2 分钟的短任务，串起任务域与前端主链：

- 会话创建 → `POST /ext/task_service/tasks/root` 派发 → 隔离工作区；
- agent 多轮工具调用：`file_write` / `bash` / `file_read` / `task_evaluate`；
- 产出 `input.csv`、`summarize.sh`（POSIX shell + awk，不依赖 Python/Node）、
  `summary.json`、`report.md`；
- 任务终态、`task.evaluation` 评估记录、工作区文件与统计值；
- 前端登录 → 任务管理任务行（标题/已完成/耗时）→ 打开对话 →
  工具卡（写入/执行命令/读取文件/Task Evaluate）与任务现场渲染。

不覆盖：审批交互、长任务、装机包、移动端、并发压测。

## 前置

- 开发内核 `http://127.0.0.1:9100` 与 Vite `http://127.0.0.1:6390` 已由既有开发启动方式拉起；
  脚本只做请求，不负责拉起/重启内核（内核生命周期归 Electron/运维侧）。
- `AGENTOS_ADMIN_PASSWORD` 已注入运行环境；口令不写仓库、不打印。
- 前端核对需要本机 Playwright Chromium；`--skip-frontend` 可只跑后端任务链。

## 用法

```bash
# 全链路（默认）
python scripts/system_smoke_task.py

# 自定义标题 / 超时
python scripts/system_smoke_task.py --title "系统冒烟·回归" --timeout 240

# 只跑后端任务链（无浏览器环境）
python scripts/system_smoke_task.py --skip-frontend
```

## 通过判据

脚本任一步失败即非零退出：

1. 任务终态 `completed`（超时会调 cancel 并失败）；
2. `task.evaluation.overall_passed == true`；
3. 工作区 `report.md` 含本次运行标记，`summary.json` 等于
   `{"count":5,"average":86.6,"top":"Eve","bottom":"Carol"}`；
4. 前端任务行可见且含「已完成」；任务对话含运行标记、工具卡与「任务现场」。

## 证据

每次运行落 `reports/system_smoke/<run>/`：

- `result.json`：任务 id / 会话 id / 状态 / 评估 / 文件校验 / 前端断言；
- `tasks.png`：任务管理页（任务行 + 状态 + 耗时）；
- `conversation.png`：任务对话页（工具卡 + 任务现场 + 报告）。

`reports/` 为运行产物，不入库；需要留档时把关键结论写进记录。

## 首跑发现（2026-12-11）

1. **任务管理默认筛选（已修）**：面板在无活跃会话时挂载会把默认状态筛选
   钉在「运行中」，登录后已完成任务被隐藏。修法：活跃会话到达且用户未
   手动改过筛选时取消默认「运行中」；用户手动选择保留。冒烟脚本复跑
   `frontend.notes` 为空，任务行直接可见。
2. **任务标题来源**：`tasks/root` 的 title 必须显式给；用简报文件名派发时
   任务行会显示文件名（首跑显示 `task`）。脚本已显式使用会话标题。
3. **bash 绝对路径**：隔离工作区里 agent 首次用宿主机绝对路径会被安全闸
   拦截并重试；任务描述已明确「所有路径用相对路径」。
4. **隔离后端差异（任务改为后端无关）**：隔离插件热重载后 CONTAINER 槽位由
   `wsl_native`（Ubuntu，自带 Python）切到 `mxc_native/wslc`（Alpine，零预装）；
   旧任务依赖 `python`，agent 在容器内反复探测解释器直至超时。统计脚本改为
   POSIX shell + awk 后在同一后端下 64s 通过，任务链与前端渲染断言不受后端影响。
5. **前端登录早点击**：Vite 冷启动后首屏事件绑定可能晚于 `domcontentloaded`，
   登录按钮点击可能丢失；`_login_ui` 改为轮询侧栏并在仍见登录表单时补交，
   30s 未见侧栏才失败。
