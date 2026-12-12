# 同负载基准：单命令与判定门（perf_baseline 入口）

> 一页入口。设计真值 = `docs/working/perf_20261209/基准场景与测量规程.md`；
> CI 接线决策 = `docs/decisions/2026-12-12-perf-harness-ci-gate.md`。
> 场景矩阵 / 取基准规则 / 有效性门槛以规程为准，本文不复述。

## 何时用

- **优化刀合入前后要拿同负载内存读数**：`bench_run.py` 一条命令跑完一个标准场景
  （S0 空载 / S1 单管道 / S2 多管道 / S3 单查询端 / S4 组合），产物落在
  `--out-dir`，可直接归档比对。
- **要机器可判定**：`bench_gate.py` 把 `bench_report.py` 的产出对照
  `baseline.json` 阈值出判定（退出码 0/1，末行 JSON 机器可读），供脚本与 CI 消费。
- **只想离线校验**：`--dry-run` 打印计划、校验参数，零进程零环境变量读取。

## 环境前提（动手前逐条核对，动手前须用户同意）

1. **内核已在测量端口就绪**：本编排不拉内核（环境动作）；`--kernel-port` 指向
   你的隔离实例（规程 §8：不得用 9100/9101/8420，预检 fail-closed 拒绝）。
2. **隔离三要件齐**：`AGENTOS_KERNEL_PORT` / `AGENTOS_DB_PATH` /
   `AGENTOS_USER_ROOT` 显式指向基准专用目录（禁指装机目录）；装载向量相关插件时
   `HINDSIGHT_PORT` / `HINDSIGHT_API_DATABASE_URL` / `HINDSIGHT_DATA_DIR` 三变量
   显式且独立——不装载就带 `--no-hindsight`（口径注明「不含向量模型进程」）。
3. **独立 user-data-dir**：涉及壳/渲染面时一律 `--user-data-dir=<基准专用目录>`
   （腿前清空重建），绝不复用默认 userData。
4. **口令/token 恒读 .env 或当次登录获取**，禁从历史记录、聊天、脚本默认值取。
5. **装机版只读红线**：装机位与 `%APPDATA%\agentos` 不启停、不写、不发 WS 帧；
   测量实例必须独立端口 + 独立数据目录。
6. 测量窗口机器独占、电源插电；内存取数期间窗口可见不操作（规程 §8）。

## 五步命令（规程 §9 第 4/7/8/9 步的展开）

```bash
# 0. 干跑：离线校验计划与参数（零进程、零环境读取）
python scripts/perf_baseline/bench_run.py --scenario S1 --kernel-port 19100 \
  --kernel-pid <内核pid> --out-dir <基准目录>/S1 --build-name <哈希> --dry-run

# 单命令真实跑（stub→sampler→load→report→gate 一条龙；异常必杀子进程）
python scripts/perf_baseline/bench_run.py --scenario S1 --kernel-port 19100 \
  --kernel-pid <内核pid> --out-dir <基准目录>/S1 --build-name <哈希> \
  --token <登录token> --baseline scripts/perf_baseline/baseline.json

# 手工分步（等价于 bench_run 内部编排；需要细粒度控制时用）
python scripts/perf_baseline/bench_llm_stub.py --port 19300 --log stub_log.jsonl   # 1 起桩
python scripts/perf_baseline/bench_sampler.py --root-pid <内核pid> \
  --duration 900 --interval 5 --out samples.jsonl                                  # 2 起采样
python scripts/perf_baseline/bench_load.py --scenario S1 --warmup 300 --measure 600 \
  --out events.jsonl --token <token>                                               # 3 发车（threaded）
python scripts/perf_baseline/bench_report.py --samples samples.jsonl \
  --events events.jsonl --stub-log stub_log.jsonl --scenario S1 --build <哈希> \
  > report.jsonl                                                                   # 4 出报告
python scripts/perf_baseline/bench_gate.py --report report.jsonl \
  --baseline scripts/perf_baseline/baseline.json                                   # 5 判定
```

- `bench_gate.py --report` 收 **bench_report 的完整 stdout**（逐指标行带场景定位 +
  末行有效性摘要）；只喂末行会因缺场景定位红（fail-closed）。
- CI 车道 = `pytest -q tests/test_bench_*.py` + 五场景 `bench_load --dry-run`
  （确定性子集，见 `run_gates.py` 的 `perf-harness` gate）；环境内存实测不进
  per-push CI。

## 判定线（baseline.json，容差 15%）

| 场景 | ws_private_mean ≤ | commit_mean ≤ | 口径 | 来源 |
|---|---:|---:|---|---|
| S0 | 645.0 MB | 991.7 MB | 整应用（含壳/渲染/pyhost） | ACC 分账 §2.1 |
| S1 | 478.8 MB | 528.0 MB | 内核进程树 | Q11 §三 C 构建行 |
| S2 | 586.6 MB | 649.4 MB | 内核进程树 | Q11 §三 C 构建行 |
| S3 | 499.3 MB | 547.6 MB | 内核进程树 | Q11 §三 C 构建行 |
| S4 | 592.2 MB | 654.8 MB | 内核进程树 | Q11 §三 C 构建行 |

判定公式：`value ≤ 基线 × (1 + 容差%)`（direction=max）；反向指标 direction=min
取 `value ≥ 基线 × (1 - 容差%)`。指标缺失 / 场景无基线组 / 报告无效轮 / 摘要缺失
一律红（fail-closed）。**更新基线** = 有新测量报告后改 `baseline.json`
（`version` +1、`updated` 换日、`source` 指向新报告），随提交归因；棘轮只许随
真实复测调整，禁拍脑袋。

## 红线

- 不碰装机实例（`D:\agentos-r297-main\`、`%APPDATA%\agentos`）：不启停、不读
  进程、不发请求；预检黑名单（端口 9100/9101/8420、路径 `Roaming\agentos`、
  `agentos-r297-main`）命中即拒跑。
- 内核只能经 electron/用户同意的环境动作拉起；**绝不经 bash 直拉**。
- 有效性门槛任一命中（拍数不足 / 采样错误 / 发车跳过 / 轮失败 / hindsight 状态
  不符 / 计划外请求）该轮作废重跑，不出判定。
- CI 只跑确定性子集（测试族 + 计划干跑）；真实内存测量属发布前 perf 车道，
  动手前须用户同意（环境动作）。
