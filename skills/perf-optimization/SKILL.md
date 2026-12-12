---
name: perf-optimization
description: 性能优化与基准测量任务前加载——跑基准（修复前后对比/发布前 perf 车道）、写或审 bench_gate 基线与判定器、派发测量类子代理、判断一项性能检查该进 CI 还是留发布前车道。含五步跑法、指标口径（三列/相位/分账/地板）、红线、测量任务书模板与常见坑。设计真值 = docs/req/M-ENGINE/FP-PERFBASE/FP-PERFBASE.md。
---

# 性能优化与基准测量

> 本技能是 2026-12-09/10 性能轮与 Q11 阶段 B 测量跑通做法的可执行沉淀。
> 协议细节真值 = `docs/working/perf_20261209/基准场景与测量规程.md`（active）；
> 需求与判定口径真值 = `docs/req/M-ENGINE/FP-PERFBASE/FP-PERFBASE.md`；
> 数据读数真值 = Q11 基准测量报告 / ACC 实际场景分账 / FE-11 真实数据验收
> （三份 final）。技能与真值冲突时以真值文档为准。

## 〇、何时加载

- 要跑性能基准：修复前后对比、发布前 perf 车道、高负载压力场景（S5/S6）。
- 要写或审 `bench_gate.py` 判定器、`baseline.json` 基线条目。
- 要派发测量类子代理（任务书模板见 §五）。
- 要判断一项性能检查「进 CI 还是留发布前车道」（边界见 §三）。
- 纯代码热点优化（无测量需求）不加载本技能，按常规编码流程走；但产出要
  回到本技能的判定面验证收益（先测后改、同法对比）。

## 一、五步跑法

测量 = 五步固定次序，脚本真源 `scripts/perf_baseline/`（单测在 `tests/test_bench_*.py`）：

| 步 | 命令 | 要点 |
|---|---|---|
| 1 起桩 | `python scripts/perf_baseline/bench_llm_stub.py --port 19300 --log <场景目录>/stub_log.jsonl` | 确定性 LLM 替身（OpenAI 兼容，首包 3000 ms + 10 片 × 1000 ms），零外呼；每场景重启桩拿干净日志 |
| 2 采样 | `python scripts/perf_baseline/bench_sampler.py --root-pid <pid> [--root-pid <pid>] --duration 900 --interval 5 --out samples.jsonl` | 5 s 定栅三列同采；**先起采样后发车**；采集失败落带 error 的记录不吞 |
| 3 发车 | 先 `python scripts/perf_baseline/bench_load.py --dry-run --scenario S2 --out events.jsonl` 校验；真实跑去掉 `--dry-run` 加 `--token <token> --base-url` | 无环境时 `--dry-run` 即可校验（预检 fail-closed 拒绝 9100/9101/8420）；测量实例内核端口恒 19100 |
| 4 报告 | `python scripts/perf_baseline/bench_report.py --samples … --events … --stub-log … --scenario S2 --build <哈希>` | 每场景 × 每指标一行 + 有效性结论；取数窗 [热身, 热身+取数) |
| 5 判定 | `python scripts/perf_baseline/bench_gate.py`（对照 `baseline.json`） | 退出码 0 = 全在容差内；1 = 缺指标或超容差（fail-closed）；判定线与容差随输出回显 |

- 一键入口 `bench_run.py` 串接五步（WP1 落库后可用；落库前按表逐条跑）。
- 场景顺序固定 S0→S4；场景间清一次执行数据并等 60 s 静置。
- 场景矩阵：S0 空闲 / S1 单管道 / S2 四管道 / S3 单查询端 / S4 单管道+单查询端；
  高负载 S5 = 8 管道 + 0 查询端、S6 = 16 管道 + 4 查询端（热身 180 s +
  取数 420 s + 恢复 120 s）——S5/S6 属**发布前车道**，不进 CI（§三）。
- 渲染进程指标（帧间隔/长帧/主线程忙碌）用 `smoothness_probe.mjs`
  （被动 CDP，仅窗口双 visible 有效）。

## 二、指标与口径

- **三列同采**（内存，每进程逐拍）：总工作集（参考列）、私有工作集
  （**主口径**，任务管理器「内存」列）、提交量（辅口径）。缺读数的进程
  不计入合计、单独计 missing。统计面默认 = 内核进程树（不含桌面壳与向量
  模型进程）；整应用面单列。
- **相位**：读数可比的前提是同相位（boot 后多久采样、几宿主在位、窗口可见
  态）。Q11 实证：同构建同协议下「boot 后 ~40 min 长闲置」与「boot 后
  ~3 min 新启动」私有工作集差 +239 MB——**跨相位组不可相减**，相位组单列。
- **分账**：发现先打标 `[BUG]` / `[OPT]` / `[取舍]`。判定线 = 「去 Bug 后」
  基线 × 目标比例（本轮 50%）；Bug 贡献 = 去Bug后 − 修复前，单列不计入
  目标；混笔按优化整笔计（方向保守：优化侧少记收益）。三构建 = 修复前 /
  去 Bug 后 / 最终，**标识只认提交哈希**。
- **地板**：数据本体不是瓶颈（Q11 §五点六：运行地板 46–61 MB，整应用
  commit ≈ 地板 25–34 倍，数据本体占 1–3%）。优化目标框架 = 数据驻留
  ≤ 地板×2~3、进程面为主战场、整应用 commit 目标 ≤800 MB。
- **延迟**：首 Token 我方开销与轮间 gap 用 p50 + p95 双口径；配对按时间窗
  归属（并行会话下同 (slot,run) 标签会被污染，Q11 §六·1）。
- **hindsight**：标准场景不含向量化任务 → 预期 absent；实测 idle/busy 即
  作废。核算剔除只剔模型固有体积（`model_inherent_mb` 默认 0，不拍脑袋），
  不剔整个进程。
- **基线来源**：`baseline.json` 每条阈值带来源指针（三份 final 报告之一的
  节/表锚）；无源条目不许入库。

## 三、CI 子集与发布前车道的边界

| 车道 | 内容 | 判定 | 为什么 |
|---|---|---|---|
| **CI（perf-harness gate，每 push）** | bench 单测 + S0–S4 五场景干跑（无实例/无采样/无外呼） | gate 绿红 | 确定性、分钟级、可复现——守住「计划合法性与协议面」回归 |
| **发布前车道（环境动作）** | 三构建真测量（S0–S4 真实采样）、S5/S6 高负载、渲染进程可见态指标 | bench_gate 对照 baseline.json；S5/S6 按稳定性/线性度/恢复三判定线 | 带噪声、带时长、带环境前提；拉实例须用户同意（AGENTS.md 裁定） |

- 判「进 CI」的标准：换一台机器、换一个时间跑，结论不变 → 可进 CI；
  否则留发布前车道。被否方案与升级触发（如独占基准机、nightly 缩窗）
  见 FP-PERFBASE 同目录 `design.md`。
- S5/S6 三判定线：**稳定性**（有效性门槛零命中）、**线性度**（16 管道相对
  8 管道的增量斜率对照容差）、**恢复**（取数后 120 s 回落空闲水位带）；
  **不设内存绝对值一刀切**。

## 四、红线（全部来自用户裁定与规程，违反即数据作废或事故）

1. **装机版只读**：不启停、不写文件、不发 WS 帧、不查其库；装机位与
   `%APPDATA%\agentos` 全程不碰。测量实例端口恒 19100 起（预检拒绝
   9100/9101/8420）。
2. **独立 user-data-dir**：起壳必带
   `--user-data-dir=<隔离目录>`（腿前清空重建）——dev 壳默认 userData 与
   装机壳同目录，会写坏活 profile（Q11 §六·2 实证写入 126 文件）。
3. **口令恒读 .env**：禁历史值、禁硬编码（错误口令触发内核断连而非 401）。
4. **WS 直发须 CDP 可用**：CDP 9222 不可用就走 REST——WS 直发 = 抢占通道
   踢前端连接。
5. **不直拉内核**：动内核只能经 electron/launcher；bash 直拉 = 毒化
   （缺密钥注入致 LLM 全断 + 占 9101，装机启动器拒启）。
6. **正式测量是环境动作**：拉起任何实例（含开发版）动手前须用户同意；
   装机版「关闭 or 静止」二选一也须用户确认。
7. **隔离三要件**（每轮测量前核对并记入报告元数据）：独立端口、独立数据
   目录（`AGENTOS_DB_PATH`/`AGENTOS_USER_ROOT` 指仓外基准目录）、hindsight
   三变量显式（`HINDSIGHT_PORT`/`HINDSIGHT_API_DATABASE_URL`/`HINDSIGHT_DATA_DIR`）
   或声明不装载。

## 五、派发测量子代理的任务书模板

> 按派发契约（`skills/req-to-impl-flow/references/dispatch-contract.md`）
> 填空即用；完成判据必须指向交付物内容，不写「落盘报告即完成」。

```markdown
# <包号> 性能测量任务书

- 类型：测量包（只测量 + 判定，不改业务代码；探索性测量须显式声明探索模式）
- 设计真值：docs/req/M-ENGINE/FP-PERFBASE/FP-PERFBASE.md（判定口径）
  + docs/working/perf_20261209/基准场景与测量规程.md（协议，active）
- 技能指针：skills/perf-optimization/SKILL.md（五步跑法/红线/常见坑）
- 写面（只许动）：<仓外 bench 工作区>、{{task_id}}_<固定后缀> 报告、
  （如显式授权）scripts/perf_baseline/baseline.json 条目
- 产出：
  1. 原始证据：samples/events/stub_log/机器负载逐拍记录 + manifest
    （SHA-256 与字节数）；
  2. 报告：每场景 × 每指标行（对照规程 §5 取基准规则）+ 有效性结论 +
    hindsight 三态 + 相位标注；
  3. 判定：bench_gate 输出全文（退出码回显）；红样本逐条归因；
  4. 披露：受扰窗口与并发态清单（逐条时间窗）。
- 验收判据（指向交付物内容）：
  - <{{task_id}}_基准测量报告.md> 里存在 <场景 × 指标表，含有效性声明列
    与构建哈希列>；
  - bench_gate 退出码 0（或红样本逐条归因并带红样本复跑证据）。
- 环境约束：内核 19100 / 桩 19300 / CDP 19222；数据目录仓外隔离；
  装机只读；拉实例前已获用户同意（任务书附同意留痕）；测量机独占
  （背景负载逐 10 s 记录）。
- 纪律：有效性门槛任一命中即该轮作废重跑、不出判定；构建标识只认提交哈希；
  判定记录归档 docs/working/perf_<日期>/ 并带构建哈希。
```

## 六、常见坑（2026-12-09/11 轮实证，逐条有事故出处）

1. **采样相位**：对照前先核对相位组（boot 后时长/宿主数/窗口可见态）；
   相位不同 → 单列，不可相减（Q11 §五点五，+239 MB 私有差）。
2. **llm stub 认轮**：轮次标记 `BENCH-P<槽>-R<轮>` 必须是**最后一条**
   user 消息——上游 dynamic_vars 尾消息与工具对账通告会把标记挤出末位 →
   桩把全部请求判计划外 → 场景作废（Q11 §1.3）。修法 = bench 配置副本
   `dynamic_vars.enabled: false`；且 **config_root 与 user_root 双副本**
   都要改（BuiltinFirst：内核实际读 user_root，Q11 §六·1 的 S2 作废事故）。
   计划外请求 > 0 = 场景作废。
3. **并发上限 5**：`config/plugins/llm/llm.yaml`
   `max_concurrent_pipelines: 5`；标准场景 S2 用 4 槽避开上限。S5/S6 按
   钉数 8/16 走高负载协议——预期触顶排队，判稳定性/线性度/恢复，
   不判延迟分位数。
4. **有效性门槛**（任一命中 = 该轮作废重跑，不出判定）：采样拍数 < 30；
   采样错误 > 0；发车跳过 > 0；轮失败 > 0；hindsight 状态与场景预期不符；
   桩计划外请求 > 0。
5. **他人负载**：同机并行会话与装机生产内核常驻是常态（Q11 背景 ~1.13 核）。
   逐 10 s 记录机器负载、受扰窗口如实披露；同背景横向对比仍公平，
   绝对值不可跨机比。**不杀他人进程、不动他人实例**（外来占用者 → 拒起
   本腿，不清理别人资产）。
6. **preview/node 子进程清理**：只杀 npm.cmd 包装进程不够——node 子进程
   存活并持有端口，下一腿「already up」复用旧 dist（Q11 §六·3 事故，
   两腿作废）。清理 = 按 cmdline 匹配连杀子进程 + 外来占用者拒绝起腿。
7. **每场景重启桩**：拿干净 stub_log；混入上一场景/并行会话的请求会把
   配对统计污染（Q11 §六·1 gap p95 5765→746.5 ms 伪影更正）。
8. **内存闸与安静窗口**：开跑前核对空闲内存与机器负载（脚本身命等待，
   如 1.18 GB < 1.5 GB 则等待放行）；并行测量按用户裁定可用，但并发态
   逐会话标注。

## 七、真值与工具指针

| 件 | 路径 |
|---|---|
| 需求与判定口径 | `docs/req/M-ENGINE/FP-PERFBASE/FP-PERFBASE.md`（+ 同目录 design.md） |
| 测量协议（场景/采样/取基准/隔离/流程） | `docs/working/perf_20261209/基准场景与测量规程.md` |
| 数据读数真值 | `docs/working/perf_20261209/Q11_基准测量报告.md`、`内核前端实际场景分账.md`、`FE-11_消息列表虚拟化.md` |
| 脚手架 | `scripts/perf_baseline/`（bench_* + README；单测 `tests/test_bench_*.py`） |
| CI 子集 | `run_gates.py` 的 perf-harness gate + `.github/workflows/ci.yml` perf-harness job（ADR `docs/decisions/2026-12-12-perf-harness-ci-gate.md`） |
| 过程叙事（分账表/已修清单） | `docs/working/内存与流畅度优化_台账.md` |
