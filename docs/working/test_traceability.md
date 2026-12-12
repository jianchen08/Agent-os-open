# 测试追溯矩阵

> 把「**项目愿景 → 架构决策 → 审查要求 → 功能点 → 测试 → CI**」六层显式连起来。
> 每一层服务于上一层:愿景定方向,架构服务于愿景,审查要求服务于架构,测试细化到每个功能点并据此编写,最后纳入 CI。
> 本文档是这条递进链的中心载体;测试文件头的 `@feature/@vision/@audit/@ci` 标记是去中心化载体(双轨)。两者由 `scripts/check_test_traceability.py`(阶段 5)交叉校验,防止脱节。

---

## 〇、追溯链总图

```
项目愿景 (ROADMAP §愿景 — 六条能力演进主线 V1~V6)
   │  服务于
   ▼
架构决策 (0.2:最小内核+全插件 / AdrEngine 重设计 / 第三方插件协议 / 路由收敛 / 多租户)
   │  服务于
   ▼
审查要求 (config/rules/* + reports/audit_round{1,2,3} — 把架构约束固化为可检查的规则)
   │  细化到
   ▼
功能点 (FP-0.2.〇~八 + FP-DB + FP-T01~T12 — 每个功能点源自 ROADMAP §0.2 / docs/tasks / .project/features)
   │  驱动
   ▼
测试 (每个测试文件头声明 @feature/@vision/@audit,反查本矩阵)
   │  纳入
   ▼
CI (.github/workflows/ci.yml — 测试跑 + 覆盖率门禁 + 追溯校验)
```

---

## 一、追溯标记规范(双轨之一:去中心化)

详见 `config/rules/testing_rules.md §9`。摘要:

每个测试文件**顶部**声明四元组(至少 `@feature`,其余按需):

| 语言 | 格式 |
|------|------|
| Python | `# @feature: FP-0.2.〇 管道引擎 \| @vision: V3 可嵌入 \| @audit: T5#3 \| @ci: python-coverage` |
| 前端 TS/TSX | `/** @feature FP-0.2.四 前端Schema @vision V2全能闭环 @audit T5#1 @ci frontend-test */` |
| Rust | `// @feature: FP-0.2.一 插件协议 \| @vision: V3 可嵌入 \| @audit: T5#16 \| @ci: rust-test` |

- `@feature`:必填,引用下方表 A/B 的功能点 ID。
- `@vision`:建议填,引用 V1~V6 愿景主线。
- `@audit`:如该测试回应了某条审查问题,填 `T5#编号`(audit_round3/T5_tests.md 问题清单)。
- `@ci`:该测试实际进入的 ci.yml job 名。

---

## 二、表 A — 愿景主线 → 架构决策 → 功能点

愿景主线编号取自 ROADMAP §愿景六条能力演进主线。

| 愿景主线 | 0.2 架构决策(服务于该主线) | 功能点 ID | 功能点 | 来源 |
|---------|---------------------------|----------|--------|------|
| **V1 可进化** | 复盘系统(trigger_review→review_agent)+ 插件化越彻底复盘可优化面越广 | FP-0.2.六 | 记忆检索/注入补全(VECTOR/TAGWAVE/SUMMARY) | ROADMAP §0.2 六 |
| **V1 可进化** | 记忆系统插件化（hindsight 后端承接）+ 资源可观测可调 | FP-EMB | 记忆向量模型按需化（驻留/触发三路/增量账本可续跑） | docs/req/M-ENGINE/FP-EMB/FP-EMB.md |
| **V2 全能闭环** | 统一交互入口 + 判断卡界面层（摘要卡+可展开判断页 / 产物直点 / 浮窗队列） | FP-INTERACT | 交互能力（阻塞两态/判断卡/needs_human 队列） | docs/req/M-ENGINE/FP-INTERACT/FP-INTERACT.md |
| **V2 全能闭环** | 文本审批闭环 + 管道暂停/恢复 + 反馈注入;AdrEngine 多分支回滚 | FP-0.2.五 | 审批闭环补全(review-request + diff 渲染联动) | ROADMAP §0.2 五 |
| **V3 可嵌入** | 最小内核+全插件;AdrEngine 重设计(调度器+账本/SQLite四表/串行循环);第三方插件协议;路由收敛;多租户契约 | FP-0.2.〇 | 管道引擎与插件执行模型(内核地基) | ROADMAP §0.2 〇 |
| V3 可嵌入 | 同上 | FP-0.2.一 | 第三方插件协议(manifest/双根/生命周期/安全) | ROADMAP §0.2 一 |
| V3 可嵌入 | 同上 | FP-0.2.二 | 内部模块统一 manifest 化(工具/连接器/Agent/通道) | ROADMAP §0.2 二 |
| V3 可嵌入 | 同上 | FP-0.2.三 | 宿主接入(悬浮窗/内置插件/进程内,0.2 验证 1-2 宿主) | ROADMAP §0.2 三 |
| V3 可嵌入 | 同上 | FP-0.2.七 | 路由方式收敛(6 信号→4 信号,跨管道走工具触发) | ROADMAP §0.2 七 |
| **V4 多用户** | TenantContext 穿透 + 数据访问咽喉点 + tenant_id 隔离(0.2 只做地基) | FP-0.2.八 | 多租户核心系统 | ROADMAP §0.2 八 |
| **V6 可即用** | 前端 Schema 驱动(后端能力→前端自动长界面);统一数据接口 | FP-0.2.四 | 前端 Schema 驱动调优 | ROADMAP §0.2 四 |
| V6 可即用 | 统一通用数据接口(/api/v1/db/*)+ DB 管理页 | FP-DB | 统一数据接口+DB 管理页(F1-F4) | .project/features.md |
| (贯穿) | 配置系统(YAML 驱动)+ 插件配置注入链路 | FP-0.2.CFG | 配置系统与插件配置注入 | docs/tasks/task_04 |
| (贯穿) | 0.1→0.2 架构迁移(src/→plugins/、/api/v1→/ext/channel_api、移除 stream_bridge/websocket/registry) | FP-MIGR | 0.1→0.2 迁移清理 | docs/0.2架构迁移_checkpoints.md |
| (贯穿) | 可观测性(trace 全链路/track 契约/事件上报,DSH 决策适配层移植) | FP-0.2.可观测性 | 可观测性基座 | docs/tasks/task_observability.md |
| (贯穿) | spill_guard(上下文溢出守护 + spill 存取/builtin 工具护栏) | FP-0.2.spill_guard | spill_guard | docs/tasks/task_spill_guard.md |
| (贯穿) | 开发工具箱技能(插件脚手架生成/统一门禁入口/进化写区指引——开发脚本一站式,随任务工作空间技能快照可达) | FP-0.2.dev_toolkit | 开发工具箱技能包 | skills/skill-dev-toolkit |
| (贯穿) | 多端平台差异收敛(路径大小写canon单源/跨平台布局分支断言——普查⚠️项逐项收敛) | FP-0.2.平台差异收敛 | 多端平台差异收敛 | docs/working/多端平台差异收敛_台账.md |
| (贯穿) | TB参赛评测适配(Harbor BaseAgent 适配器/容器探针/内核桥/端到端适配测试,scripts/eval_bench/harbor_agentos/) | FP-0.2.TB评测适配 | TB参赛评测适配(登记补课:随 b41b53cf1 落地的测试面补注册,2026-11-16) | commit b41b53cf1 |
| (贯穿) | 移动端壳原生能力桥(Android 系统 SpeechRecognizer 桥接:原生优先+server-asr 回退,零权限申请——识别服务自持录音) | FP-0.2.shell_speech | 移动端原生 ASR 桥 ShellSpeech(登记:随移动端原生语音输入落地补注册,2026-11-18) | docs/working/移动端原生ASR桥_台账.md |
| (贯穿) | 侧边栏 UI 对象化(感知/操作/声明三面:ui_bridge 插件 + 前端 uiBridge 服务族 + ui_describe/ui_act 工具面;零内核改动——一切皆插件公理承载界面对象,ADR 2026-11-18-sidebar-ui-object-model) | FP-0.2.侧边栏UI对象化 | 侧边栏 UI 对象化(P0 感知闭环;登记:随验收测试起草 TDD Red 补注册,2026-11-18) | docs/project/侧边栏UI对象化/需求冻结_2026-11-18.md |
| (贯穿) | 移动端视觉优化(冗余/省略/换行 P1 批:作曲器模型信息合一/任务行收纳与详情省略/消息动作收纳/错误折叠/标题 chip 语义化/Android back 浮层优先) | FP-0.2.mobile_visual_p1 | 移动端视觉优化 P1 批(登记:随 P1 八项修复落地补注册,2026-11-19) | docs/working/移动端视觉优化_台账.md |
| (贯穿) | 授权账本(grants 系统插件:SQLite 账本+动作级策略引擎+proto-grant 只读投影+管理端点;执法接线 P1,ADR 2026-11-19-grants-ledger-and-tool-classification) | FP-0.2.grants_ledger | grants 账本 P0 骨架(登记:随 P0 落地补注册,2026-11-19) | docs/working/grants账本执行_台账.md |
| (贯穿) | 消息列表真虚拟化(最重会话打开态 DOM≤3 万/堆≤80MB,AC-1;react-virtuoso 换装+四件套语义保持) | FP-MSGLIST-VIRT | 消息列表真虚拟化(登记:随刀1换装落地补注册,2026-12-11) | docs/req/M-FRONTEND/FP-MSGLIST-VIRT/FP-MSGLIST-VIRT.md |
| (贯穿) | 任务树数据源窄查询(紧凑投影 view=compact / 增量 updated_since+ids / 字段白名单 fields= / db-read blob 重建;加法式契约旧形态零变化;354 管道 9 键投影 2.5–3.0ms) | FP-PSLIST | 管道 state 列表紧凑投影与增量取(登记:随签发 active 补注册,2026-12-11) | docs/req/M-ENGINE/FP-PSLIST/FP-PSLIST.md |
| (贯穿) | tool 消息 blob 存储格式 v2(content 派生去重+读时回填+v1 免迁移直读;AC-1 写入单份/AC-2 回填等价/AC-3 兼容读/AC-4 迁移判据/AC-5 GC 账本兼容) | FP-TOOLRES-V2 | tool 消息 blob 存储格式 v2(登记:随实现轮载体测试落位补注册,2026-12-11) | docs/req/M-KERNEL/FP-TOOLRES-V2/FP-TOOLRES-V2.md |
| (贯穿) | 性能基线评测与回归门(测量脚手架五步 stub→sampler→load→report→gate / 基线+判定器 fail-closed 阈值逐项带 Q11·ACC·FE-11 来源 / perf-harness CI 子集 / 发布前车道 S0–S4 协议+高负载 S5/S6 三判定线(稳定性/线性度/恢复,不设内存绝对值一刀切) / 技能与索引) | FP-PERFBASE | 性能基线评测与回归门(登记:随 WP2 文档与技能沉淀落库补注册,2026-12-12) | docs/req/M-ENGINE/FP-PERFBASE/FP-PERFBASE.md |

> `FP-T01~T12` 对应 `docs/tasks/task_01~12`(docker环境/契约定义/scaffold cicd/配置系统/插件系统/管道引擎/llm api/python sdk/tools迁移/system插件/前端适配/测试框架),是实现任务粒度,映射到上表功能点。

---

## 三、表 B — 功能点 → 测试 → CI job → 审查问题 → 覆盖率现状

> 测试文件列为「代表性/核心」文件,完整清单由 `scripts/check_test_traceability.py`(阶段 5)从文件头标记自动汇总回填。覆盖率列为 2026-08-12 本地实测。

| 功能点 ID | 代表测试文件/目录 | CI job | audit# | 覆盖率现状 |
|----------|------------------|--------|--------|-----------|
| FP-0.2.〇 管道引擎 | `kernel/crates/engine/`(内嵌 tests)、`kernel/crates/integration-tests/tests/pipeline_execution_test.rs`、`kernel/crates/integration-tests/tests/cross_module_integration.rs`、`tests/suites/core/`、`plugins/shared/pipeline/` | rust-test / python-coverage(部分) | T5#9(bench 无断言)、T5#15(timing 未标) | Rust engine 82–94% line |
| FP-0.2.一 插件协议 | `kernel/crates/plugin-loader/`、`kernel/crates/invoker/`、`kernel/crates/mcp/`、`tests/plugins/`、`tests/suites/plugins/`、`kernel/crates/integration-tests/tests/config_injection_test.rs`、`kernel/crates/core/src/traits/tests.rs`(manifest/invoker 契约) | rust-test / python-coverage | T5#16(invoker/tenant/hooks 无 tests/)、T5#3(timing) | plugin-loader 81–97%;invoker 0%(llvm-cov 插桩假象,实跑 35/36) |
| FP-0.2.二 内部模块 manifest | `plugins/shared/tools/`、`plugins/shared/system/`、`plugins/test_system_plugins.py` | python-coverage | — | Python plugins 54%(整体) |
| FP-0.2.三 宿主接入 | (0.2 验证性,测试稀少) | — | — | — |
| FP-0.2.四 前端 Schema | `frontend/src/services/schema/__tests__/`、`frontend/src/components/schema/`、`frontend/src/__tests__/architecture/` | frontend-test | T5#1(vitest 进 CI,已修)、T5#13(impl-detail) | 前端覆盖率本地未生成(Node25+v8 不兼容) |
| FP-0.2.五 审批闭环 | `frontend/src/components/approval/__tests__/`、`frontend/src/components/approval/` diff 相关 | frontend-test | — | 同上 |
| FP-0.2.六 记忆检索 | `plugins/shared/system/memory/`、`tests/suites/memory/` | (suites 未进 CI) | T5#4(suites 整片不进 CI) | 未测 |
| FP-0.2.七 路由收敛 | `kernel/crates/engine` route 相关、`plugins` route | rust-test | — | engine 覆盖内 |
| FP-0.2.八 多租户 | `kernel/crates/tenant/`、`kernel/crates/engine store::tests::test_*_cross_tenant_isolation`、`kernel/crates/session` tenant | rust-test | — | tenant 100%;session 60–100% |
| FP-DB 统一数据接口 | `kernel/crates/api/tests/` db 相关、`frontend/src/pages/debug/__tests__/DbAdminPage.test.tsx` | rust-test / frontend-test | — | api db_routes 90.85% |
| FP-0.2.CFG 配置注入 | `kernel/crates/integration-tests/tests/config_injection_test.rs`(FP1-FP5+E2E)、`kernel/crates/config/` | rust-test | (Windows 跨平台失败 7) | config 75–88% |
| FP-MIGR 0.1→0.2 迁移 | `tests/test_p0_regression.py`、`tests/test_track_*.py`、`frontend/src/services/api/__tests__/` | python-coverage(部分)/ frontend-test | (300+ 迁移遗留失败) | 迁移遗留测试未通过,未贡献覆盖 |
| FP-0.2.可观测性 可观测性 | `tests/test_track_cost_update_event.py`、`plugins/sdk/tests/test_frontend_emit.py`、`tests/plugins/input/termination_advisor/`、`tests/plugins/tools/bash/test_progress_reporter.py` | python-coverage | — | — |
| FP-0.2.可观测性 dsh_adapter DSH兼容四件垫片 | `plugins/shared/dsh_adapter/tests/test_bridge_agentos_dispatch.py`、`plugins/shared/dsh_adapter/runtime/test/shims-unit.test.mjs`、`plugins/shared/dsh_adapter/runtime/test/shims-e2e.test.mjs` | python-coverage / 手动(node --test,依赖门控 skip 不假绿) | — | DSH 四件垫片 P0(身份表/参数展开/this 代理/exec 物化+决策词表;L2 真实 cordis+真实插件零改动;真值 docs/working/5ffe4ae858af_DSH四件垫片实施报告.md) |
| FP-0.2.spill_guard spill_guard | `plugins/shared/tools/spill_retrieve/test_spill_store.py`、`plugins/shared/tools/builtin_tools/tests/test_fs_read_unbounded.py`、`tests/tools/builtin/bash/test_spill_guard_handoff.py`、`kernel/crates/engine/tests/pipeline_end_hook_test.rs` | python-coverage / rust-test | — | — |
| (横向) timing 不变量 | `tests/test_isolation_docker_timeout.py`、`tests/test_rate_limiter.py` | timing | T5#3(已修,5 个 timing 标记) | — |
| (横向) TDD 合规 | (静态检查,无测试文件) | tdd-gate | — | — |
| FP-GATE 覆盖率棘轮门禁 | `tests/gates/`(基线锁+diff 覆盖率检查器单测) | python-coverage | — | ADR 2026-08-20(基线锁+改动行100%) |
| FP-GATE-META 元门禁 gate-wiring | `tests/gates/test_gate_wiring.py`(V1–V8 校验函数回归+删值实验六件+活体冒烟) | gate-wiring | — | 执行方案批次M(企业级成熟度整改执行方案_20260924) |
| FP-0.2.批C-a 技能安检并入提案管道 | `plugins/shared/modes/mode_evolution/test_skill_audit.py` | python-coverage | — | mode 收口批次 C 技能面安检(ADR 2026-10-09-mode-system-consolidation 批C-a) |
| FP-0.2.批C-a-3 回顾工作流图（步骤节点落账） | `plugins/shared/mode_evolution/test_workflow_ledger.py` | python-coverage | — | 自进化面板一体化工作流图：T1-T8 从静态 SVG 改为工具 handler 埋点驱动的真实节点（flow_steps.yaml 声明 + workflow_ledger 事件层 + traces 派生 T2/T7 + 面板同图渲染） |
| FP-0.2.批C-a-2 出厂 skills/ 写区收敛 | `plugins/shared/pipeline/input/security_check/test_factory_skills_zone.py`、`plugins/shared/tools/builtin_tools/tests/test_factory_skills_fs.py` | python-coverage | — | 批C-a 红线①(原则7:skills/ 唯一写路径=自进化提案管道,管道层+工具层双闸) |
| FP-0.2.dev_toolkit 开发工具箱 | `tests/test_scaffold_plugin.py` | python-coverage | — | 插件脚手架生成器(工具四件套/管道模板渲染/拒绝面) |
| FP-0.2.shell_speech 移动端原生 ASR 桥 | `frontend/src/hooks/__tests__/useVoiceInput.native.test.tsx`、`frontend/src/hooks/__tests__/nativeSpeechDecision.test.tsx` | frontend-test | — | 契约面已测(88 用例:通道序/回退三口/同码×文本状态分叉);APK 真机实测待装机轮(台账遗留 2) |
| FP-0.2.mobile_visual_p1 移动端视觉优化 P1 批 | `frontend/src/components/chat/__tests__/ChatInputErrorAlert.collapse.test.tsx`、`frontend/src/components/chat/__tests__/ChatInput.composerModelEntry.test.tsx`、`frontend/src/components/chat/__tests__/MessageActions.mobileMenu.test.tsx`、`frontend/src/components/chat/__tests__/tabStatusSemantics.test.tsx`、`frontend/src/components/schema/widgets/__tests__/pipelineDetailFormat.test.ts`、`frontend/src/components/schema/widgets/__tests__/PipelineManagerTreeParts.mobileCompact.test.tsx`、`frontend/src/components/layout/__tests__/WorkspacePanel.mobileTabCompact.test.tsx`、`frontend/src/services/__tests__/androidBackBridge.test.ts` | frontend-test | — | 八项修复逻辑面 45 用例(错误三态/单入口契约/⋯菜单可达/状态映射/短 ID·本地时间·错误折叠/收纳与空值不渲染/标签宽界/back 消费契约);375px 仿真前后对照见台账;浮窗 back 现场复验待装机轮(台账遗留) |
| FP-0.2.grants_ledger 授权账本 | `plugins/shared/grants/test_grants_ledger.py`、`plugins/shared/grants/test_grants_policy.py`、`plugins/shared/grants/test_grants_proto_adapters.py`、`plugins/shared/security_check/test_grants_action_default.py` | python-coverage | — | P0 账本骨架 83 用例(五断言生命周期/classify fail-closed 双保险:未分类与坏条目均 deny+审计/三投影实时读源增删即时与畸形跳条/管理端点 list·revoke·audit;diff coverage 100%;scratch 装载留 P1,台账遗留 1);执法侧动作键派生 schema default 23 用例(2026-11-27 盲区修复:省略 action 派生空键误判 unclassified deny,显式参数>schema default>command_in_container>空串) |
| FP-0.2.CI 步骤声明↔注册 parity | `tests/gates/test_check_step_declaration_parity.py` | python-coverage | — | 2026-10-10 CI 防再犯清单 C 项(STEP_NOT_FOUND 潜伏雷静态清零) |
| FP-0.2.PACK 打包/部署 CI 门（CI 不过不打包不部署，ADR 2026-10-28） | `tests/gates/test_check_ci_gate.py`、`tests/gates/test_check_deploy_env.py`、`tests/gates/test_install_smoke_windows.py` | python-test | — | env-gate.yml pack-windows/deploy-env 车道 + check_ci_gate 链首执法 |
| FP-MSGLIST-VIRT 消息列表真虚拟化 | `frontend/src/components/chat/__tests__/MessageList.virtualization*.test.tsx`、`frontend/src/components/chat/__tests__/MessageList*.test.tsx`(契约重签) | frontend-test | — | 刀1 换装 94 用例绿;AC-1 真实数据读数留刀3 bench(docs/working/perf_20261209/) |
| FP-TOOLRES-V2 tool 消息 blob 存储格式 v2 | `kernel/crates/engine/src/store/tests/toolres_v2.rs`、`kernel/crates/api/src/ws_session/tests/regenerate.rs`(账本面)、`plugins/sdk/tests/test_tool_result_protocol.py`(契约夹具双车道锚) | rust-test / sdk-test | — | AC-1…5 载体 TDD(红态 7 failed→绿态全绿);AC-4 快照对账 SQL 收口附(docs/working/perf_20261209/Q27_实现交付说明.md) |
| FP-0.2.整改F-2 根解析单源 | `tests/plugins/shared/test_project_root.py` | python-coverage | — | 全仓审查整改 F-2(project_root 三步解析单源) |
| FP-0.2.九 会话树按工作空间聚合 | `frontend/src/components/session/__tests__/SessionList.workspaceTree.test.tsx`、`frontend/src/components/layout/__tests__/Sidebar.workspaceTreeCreate.test.tsx` | frontend-test | — | 显式选空间的会话按目录聚合成树(2026-09 会话域用户旅程) |
| FP-0.2.Fmin 本机 MCP server | `deploy/remote/local_mcp_server/tests/` | 本地 uv run(未进 CI 矩阵) | — | F-min 云脑延伸算力(mcp SDK 2.0 + deploy/remote 配方,2026-10-12) |
| FP-0.2.移动端适配 | `frontend/src/**/__tests__/*.test.tsx`(移动端适配轮 M 系列新增) | frontend-test | — | 移动端适配优化轮(docs/working/移动端适配优化_台账.md,M1-M21) |
| FP-INTERACT 交互能力 | `plugins/shared/human/test_judgment_payload.py`(判断卡载荷契约)、`frontend/src/components/chat/__tests__/JudgmentCard.test.tsx`(判断页三区/原文不可折叠/浮窗队列)、`frontend/src/components/chat/__tests__/InteractionCard.artifactClick.test.tsx`(产物直点/未决策可重看)、`frontend/src/utils/__tests__/artifactOpener.test.ts`(产物直点通道行为：单源锚/失败明示/未知kind)、`frontend/src/components/chat/__tests__/HumanInteractionFlow.test.tsx`(摘要卡回归) | python-coverage / frontend-test | — | AC-1 三载体回归保护 + P3 界面层判断卡(docs/req/M-ENGINE/FP-INTERACT/FP-INTERACT.md)；AC-7 呈现降级链=人类抽检(3 次,记录落 docs/records/) |
| FP-0.2.多端同步 HLC-LWW | `tests/e2e_02/test_16_sync_gs1_dual_kernel.py`、`tests/e2e_02/test_17_sync_join_pairing_dual_kernel.py`、`tests/plugins/shared/test_hlc_clock.py`、`tests/plugins/shared/test_sync_event.py`、`tests/plugins/system/sync_agent/test_agent_core.py`、`tests/plugins/system/sync_agent/test_agent_server.py`、`tests/plugins/system/sync_relay/test_relay_core.py`、`tests/plugins/system/sync_relay/test_relay_server.py`、`tests/test_sync_agent_remote_fs.py`（远端文件面 /ext/sync_agent/fs/**，R46）、`frontend/src/pages/settings/__tests__/SyncSettingsPage.test.tsx` | python-coverage / frontend-test | — | 2a/2b 多端同步(sync_agent/sync_relay 双插件,ADR 2026-10-15-multi-device-sync-hlc-lww) |
| FP-RELEASE 统一发布管线 | `tests/deploy/test_make_delivery_manifest.py`、`tests/gates/test_check_release_pending.py` | python-coverage | — | 全客户端统一发布(release_all.sh 单入口+统一交付清单,12500a7b3) |
| FP-DEPLOY 部署回读校验（发版清单 vs 部署位字节） | `tests/deploy/test_verify_deploy_manifest.py`、`tests/deploy/test_verify_deploy_sh.py`、`tests/gates/test_electron_after_pack.py`、`electron/__tests__/deploy-verify.test.ts` | python-test / frontend-test | — | 安装/升级/部署后回读 deploy-manifest.json（关键项拦启动,ADR 2026-11-10-deploy-freshness-verification） |
| FP-RP面板v3.1刀3 | `frontend/src/components/chat/__tests__/MessageItem.bubbleBody.test.tsx`、`frontend/src/components/schema/widgets/__tests__/WebviewWidget.autoHeight.test.tsx`、`frontend/src/services/__tests__/pluginStyles.modes.test.ts`、`plugins/shared/_libs/mode_tests/test_roleplay_bubble_card.py` | frontend-test / python-coverage | — | RP 面板 v3.1 刀3(气泡体渲染/WebView 自动高度/模式样式) |
| FP-RP面板v3.1刀5 | `frontend/src/components/chat/contentCard/__tests__/ContentCardGate.test.tsx`、`frontend/src/components/chat/contentCard/__tests__/parseCsv.test.ts`、`frontend/src/components/chat/contentCard/__tests__/templateRenderer.test.tsx`、`frontend/src/services/schema/__tests__/registerWidgets.firstPartyCards.test.ts` | frontend-test | — | RP 面板 v3.1 刀5(内容卡族门面/CSV/模板渲染/一方卡注册) |
| FP-RP面板UX收敛 | `frontend/src/components/schema/widgets/__tests__/WebviewWidget.workspaceFullscreen.test.tsx` | frontend-test | — | RP 面板 UX 收敛(工作区全屏桥路由:游玩态进出全屏/非法载荷 fail-closed 回执) |
| FP-0.2.工具卡开页 | `frontend/src/components/chat/__tests__/ActivityCardOpenPage.test.tsx` | frontend-test | — | 工具卡 open_page 跳转(render 声明→入口→回调带 pageId/itemId,声明直读真实 plugin.json 防镜像漂移) |
| FP-0.2.WebView主题令牌 | `frontend/src/services/__tests__/webviewThemeTokens.test.ts` | frontend-test | — | WebView 主题令牌 theme.sync 下行载荷(品牌主色入载荷+浅底派生,1017 分界条恒紫修复) |
| FP-0.2.内核内存治理 | `kernel/crates/memory/src/lib.rs`、`kernel/crates/api/tests/memory_stress.rs`、`kernel/crates/api/src/bin/agentos-kernel/main.rs`(G1a/G3b/D5)、`kernel/crates/invoker/src/invoker/host_job.rs`(G1b)、`kernel/crates/invoker/src/invoker/host_pool.rs`、`kernel/crates/invoker/src/invoker/inflight_gc.rs`(G2b)、`tests/test_memory_storm_replay_script.py`(G3a 复现车道) | rust-test | — | 内核内存所有权与阻塞执行器策略(mimalloc abandoned 页结算/线程本地 scratch/高频跨线程分配压测;内存治理 G 系列 G1a/G1b/G2b/G3a/G3b/D5,ADR 2026-10-19) |
| FP-0.2.ACP额度池 | `plugins/shared/acp_quota_pool/tests/test_acp_*.py`(10 件:M0 派发/账本/播种/注册、M1 oneshot/zcode 冒烟、R6 网关托管/manifest/服务接线) | python-coverage | — | ACP 额度池插件(acp_engine ndjson JSON-RPC 派发 + acp_ledger 账本 + acp_gateway 网关托管) |
| FP-EXTAGENT 外部agent接入 | `plugins/shared/acp_quota_pool/tests/test_provider_registration_config_only.py`、`plugins/shared/acp_quota_pool/tests/test_providers_extagent.py`、`plugins/shared/acp_quota_pool/tests/test_manifest_no_tool_entry.py` | python-coverage | — | 外部 agent 接入第一批(docs/req/M-AGENTS/FP-EXTAGENT/：九家注册表配置扩容 + 注册即接入/初始档位/无凭据字段/无工具入口执法载体，2026-12-11) |
| FP-0.2.通知音效 | `plugins/shared/notification_sounds/tests/test_sound_store.py`、`frontend/src/utils/__tests__/audioNotification.test.ts` | python-coverage / frontend-test | — | 通知音效(插件目录存储/出厂预设面 + 前端合成引擎递送/偏好持久化) |
| FP-0.2.提示词预览 | `plugins/shared/prompt_build/test_preview_service.py`、`frontend/src/components/agent/__tests__/PromptPreviewModal.test.tsx` | python-coverage / frontend-test | — | agent 组装提示词预览(prompt.preview 离线组装服务 + 管理页「查看提示词」入口,a697fb8d8) |
| FP-0.2.流式气泡稳定 | `frontend/src/components/chat/__tests__/MessageListKeyStability.test.tsx`、`frontend/src/services/websocket/streaming/handlers/__tests__/emptyRoundPlaceholderContinuity.test.ts` | frontend-test | — | 思考中气泡闪烁治理(空轮次占位跨轮保留 + 气泡 key 去 sequence 拼接,7f811809d) |
| FP-0.2.平台差异收敛 平台差异收敛 | `tests/plugins/shared/test_paths_canon.py` | python-coverage | — | 多端平台差异普查⚠️-2 收敛回归锚(路径canon单源/消费方同一性/SDK副本对齐,9f8d0773f) |
| FP-0.2.route_error回执 | `frontend/src/hooks/__tests__/useRealtimeEvents.routeError.test.ts` | frontend-test | — | route_error 回执前端消费(路由拒绝必可见,ADR 2026-09-29 回执契约前端半边,装机 2026-10-16 实证收口) |
| FP-0.2.登录失败分类 | `frontend/src/services/api/__tests__/loginFailure.test.ts`、`frontend/src/stores/__tests__/authStore.loginFailureCopy.test.ts` | frontend-test | — | 登录失败三分类横幅文案(429 终态锁/凭据错原文/网络失败附基址,S5-A②/S5-D①) |
| FP-0.2.任务卡导航 | `frontend/src/components/chat/__tests__/ActivityCardTaskCard.test.tsx` | frontend-test | — | task_card 卡型页点击导航(打开任务执行管道双入口,声明取自真实 plugin.json,8b14852df) |
| FP-0.2.双端优化R38 | `frontend/src/services/__tests__/themeService.colorMixNormalize.webview110.test.ts` | frontend-test | — | WebView110 color-mix 静态等价转换(皮肤令牌派生面 IACVT 修复,双端优化轮 R38) |
| FP-0.2.外部生态导入 A批 | `plugins/shared/ecosystem_import/tests/`(Codex 翻译器/技能落地/许可证闸门/溯源登记) | python-coverage | — | 外部 Agent 生态接入 A 批(manifest IR + Codex 翻译器 + 技能落用户根 + 来源/版本/许可证治理,2026-10-17) |
| FP-0.2.外部生态导入 B批 | `plugins/shared/ecosystem_import/tests/test_claude_translate.py`、`plugins/shared/ecosystem_import/tests/test_claude_apply.py` | python-coverage | — | 外部 Agent 生态接入 B 批(Claude Code 三形态翻译器 + 未声明许可证开关与留痕,ADR 2026-10-17-undeclared-license-import-policy,2026-10-17) |
| FP-0.2.MCP OAuth 授权 | `plugins/shared/oauth_broker/tests/`(协议面发现/DCR/PKCE/授权码与 refresh/回调闸门/.env 读写与凭据零泄漏) | python-coverage | — | 外部 Agent 生态接入 C 批(远程 MCP 授权:插件承载 OAuth 授权码流程,token 落用户空间 .env;ADR 2026-10-17-mcp-oauth-broker-plugin,2026-10-17) |
| FP-0.2.外部生态导入MCP | `plugins/shared/ecosystem_import/tests/test_mcp_config.py`(配置根解析/合并幂等/拒写保字节/OAuth 跳过/凭据零泄漏) | python-coverage | — | 外部生态导入 MCP 写面(apply_mcp=true 把源非 OAuth 条目合并进当前配置根,写面现场重读源文件;ADR 2026-10-17-mcp-config-write-automation,2026-10-17) |
| FP-PROMPT 物料整改 | `plugins/shared/task_evaluate/test_placeholder_title.py`、`tests/test_task_submit_placeholder_gate.py` | python-coverage | — | 提示词物料占位符治理({title} 派发契约+glob 唯一匹配/验收参数占位符提交期闸门,docs/working/提示词Skill物料审查报告_20261018.md §3 P0-2) |
| FP-0.2.用户隔离 账户隔离执法 | `plugins/shared/project_manager/test_zone_tenant_resolution.py`(服务端执法点 2:project.* 租户取序)、`frontend/src/utils/__tests__/userScopedStorage.test.ts`(前端执法点 1:账户命名空间)、`frontend/src/services/auth/__tests__/cacheBoundary.test.ts`(前端执法点②:切户清账) | python-coverage / frontend-test | — | 用户隔离机制审计与修复(1018 审计 G1 收口,docs/working/用户隔离机制_审计与修复_20261018.md §5) |
| FP-0.2.装机venv自愈 | `tests/test_ensure_plugin_venvs.py` | python-coverage | — | launcher venv 自愈三犯缺陷回归锁(「venv 可用」判据含 SDK import 断言+断言失败触发补装,装机 2026-10-18 三犯实证) |
| FP-0.2.工具尾活性 | `frontend/src/components/chat/__tests__/MessageItemToolTailActivity.test.tsx` | frontend-test | — | 消息流工具尾部活性指示(工具卡下恒转圈/LLM 推送到达切思考中,b0256c087) |
| FP-0.2.多设备目录树 | `frontend/src/components/schema/widgets/__tests__/FileTreeWidget.fsbrowse.test.tsx`、`frontend/src/components/workspace/__tests__/DirectoryTreePickerModal.test.tsx`、`frontend/src/pages/settings/devices/__tests__/DeviceDirectoryBrowser.test.tsx`、`frontend/src/services/schema/__tests__/treeDataSources.test.ts`、`plugins/shared/workspace/test_fs_tree.py` | frontend-test / python-coverage | — | 前端多设备目录树(fs-tree 端点+数据源可插拔+工作空间选择/设备中心两入口,0828feb27) |
| FP-0.2.内核API面 | `kernel/crates/api/src/auth/tests.rs`、`kernel/crates/api/src/server/tests/`(7 文件:auth_surface_reconciliation/cors_auth_middleware/execution_context/routes_endpoints/run_terminal_events/server_gap/session_endpoints) | rust-test | — | 内核 api crate HTTP 端点/鉴权面对账/CORS/会话/执行上下文测试(e2ab643d1 拆分产物登记,A1第二批拆缩审查报告 Must Fix 2;原错标内核内存治理/CFG 已校正) |

| FP-0.2.待发送队列 | `frontend/src/services/__tests__/pendingForceSend.test.ts`、`frontend/src/stores/__tests__/pendingInputStore.test.ts` | frontend-test | — | 待发送队列交互升级(强制发送/退回输入框/轮末兜底对账,0e2606d9b) |
| FP-0.2.评审引用交互 | `frontend/src/components/chat/__tests__/FullscreenComposer.test.tsx`、`frontend/src/components/chat/__tests__/MessageActions.citation.test.tsx`、`frontend/src/components/workspace/__tests__/CodeEditor.citation.test.tsx`、`frontend/src/utils/__tests__/citationCompose.test.ts` | frontend-test | — | 评审/引用交互阶段一(全屏简化 composer 浮窗同源镜像+消息卡片引用/评审入口+CodeEditor 评审入口,条目组装真源 citationCompose,台账 docs/working/评审引用阶段一_台账_20261105.md) |
| FP-0.2.WS停止清除 | `kernel/crates/api/src/ws_session.rs`、`kernel/crates/api/src/ws_session/tests/stop_clearance.rs` | rust-test | — | 派发链收尾清除 pending_cancel(stop 残留标记跨链误杀新消息收口,d78337d53) |
| FP-0.2.WS强制发送 | `kernel/crates/api/src/ws_session/tests/force_channel.rs` | rust-test | — | 强制发送通道 WS 腿(送消息给下级与队列立即发送=停当前 run→投递→触发新一轮,0071f85e5;功能点行由监控会话同刀补登,原提交漏登记) |
| FP-0.2.G6退役闸 | `tests/test_manifest_retired_fields_guard.py` | python-coverage | — | G6 granted_capabilities 退役防回潮静态闸(plugin.json 禁再声明,e8e5e0673 拆除刀配套) |
| FP-0.2.流式活性统一 | `frontend/src/components/chat/__tests__/StreamActivityIndicator.test.tsx` | frontend-test | — | 消息流活性指示统一(思考中/执行中转圈图标归一+自触发消息起的实时总耗时,f966f1346,用户裁定 2026-11-06;表 B 登记 2026-11-07 补) |
| (横向) 前端 e2e | `frontend/e2e/specs/*.spec.ts`(14 个) | frontend-e2e(ci-smoke 子集) | T5#2、T5#5、T5#6、T5#7、T5#8、T5#14 | 0% CI |
| (横向) 兜底反模式零静默(fallback-audit) | `tests/test_context_build_agent_yaml_observability.py`(P3)、`plugins/shared/tools/tests/test_workspace_aware_degrade_warning.py`(P7)、`plugins/shared/pipeline/input/security_check/test_encoded_traversal.py`(P14);其余 P 项就地扩展既有 @feature 测试文件(task_submit/prompt_build/triggers_ext/resource_merge/task_evaluate/task_manage/context_window_guard/workspace/knowledge_inject/tool_schema 漂移) | python-coverage(部分)/none-local | — | 来源 docs/working/兜底反模式全库审查_20260820.md 三节 |
| (横向) 兜底反模式零静默(fallback-audit, 前端) | FE1/FE2 `configEditorGuard`/`PipelineSettingsPage`/`PluginConfigEditor.typed`、FE3 `WidgetRegistry`、FE4 `toolResultSuccessFallback`、FE5 `ApprovalRouter.declared`、FE6 `pipelineRegistryStore.statesError`、FE8 `FileTreeWidget.errorState`、FE9/FE10、FE11 `GrowthLoop.schemaLoadError`、FE12 `authStore.registerUserInfoFailure`、FE13 `InteractionCard.modes` | frontend-test | — | 来源 docs/working/兜底反模式全库审查_20260820.md 四节,标记引用 FP-0.2.四/五 |
| FP-0.2.TB评测适配 | `scripts/eval_bench/harbor_agentos/test_adapter.py`、`scripts/eval_bench/harbor_agentos/test_container_probe.py`、`scripts/eval_bench/harbor_agentos/test_e2e_harbor_adapter.py`、`scripts/eval_bench/harbor_agentos/test_kernel_bridge.py` | python-coverage | — | Harbor 适配器/容器探针/内核桥/e2e(随 b41b53cf1 落地,标记 2026-11-16 补——未标记基线锁回归清偿) |
| FP-RP卡带脚本如实降级 | `plugins/shared/_libs/mode_tests/test_roleplay_card_script_warnings.py` | python-coverage | — | RP 收口方案批 5 缺口补齐(卡带 STscript/Quick Replies 结构透传、不执行——warnings 如实降级标注;脚本执行面改道宿主 JS,STscript 转译 shim 后置) |
| FP-0.2.侧边栏UI对象化 | `plugins/shared/ui_bridge/tests/test_ui_bridge_state.py`(AC-P0-1/2/3/5/6)、`plugins/shared/ui_bridge/tests/test_ui_bridge_act.py`(AC-P1-1/2/3)、`frontend/src/services/uiBridge/__tests__/stateReporter.test.ts`(AC-P0-7/8)、`frontend/src/services/uiBridge/__tests__/commandExecutor.test.ts`(AC-P1-4/5)、`frontend/src/services/uiBridge/__tests__/reporterMount.test.ts`(AC-P1-7) | python-coverage / frontend-test | — | 侧边栏 UI 对象化 P0 感知闭环(快照上报回读/注入时钟新鲜度/多端缓存降序/fail-closed 400/ui_describe 过 output_schema + 前端 builtin 声明表/快照纯函数/防抖·重连·心跳上报与失败重试;TDD Red 起草,需求冻结件 §三,ADR 2026-11-18-sidebar-ui-object-model);P1 命令闭环+生产接线(2026-11-18 补:ui_act 四拒绝路径 fail-closed/外发 seam/回执唤醒·超时·取首个 applied + 前端四动作映射/未知 action 回执 rejected/双订阅者各报 + client_id 稳定生成/挂载首发/四源订阅防抖/reconnected/dispose 无泄漏) |
| FP-PSLIST 管道 state 列表紧凑投影与增量取 | `kernel/crates/api/src/routes/pipelines_state_tests.rs`、`kernel/crates/engine/src/store/tests/read_and_checkpoints.rs`、`kernel/crates/db-admin/src/read_faces/tests.rs`、`plugins/shared/approval/test_approval_inbox_read.py` | rust-test / python-coverage | — | AC-1…5 载体在位;KE-6 定向车道(core/engine/api lib)全绿 + AC-4 回归(api bin 47 passed、capability_router 199 passed),提交 0d75f9022 |
| FP-PERFBASE 性能基线评测与回归门 | `tests/test_bench_llm_stub.py`、`tests/test_bench_sampler.py`、`tests/test_bench_load.py`、`tests/test_bench_report.py`、`tests/test_bench_schedule.py`(五步脚手架单测,AC 判定条件表按 ::函数名 绑定) | perf-harness(CI 子集 gate 随 WP1 落库;落库前归 timing/python 车道) | — | WP2 文档面已落库(FP-PERFBASE draft + design.md 被否方案七条 + skills/perf-optimization/SKILL.md + 规程 active 含 S5/S6 节,提交 d21b99333/8d21a7577/7d7629003);WP1 载体挂账(bench_run/bench_gate/baseline.json/README/run_gates perf-harness 登记/ci.yml job/ADR);S5/S6 场景常量随 WP3 |

---

## 四、表 C — audit_round3 复测状态(2026-08-12)

> 对照 `reports/audit_round3/T5_tests.md` §⑨ 问题清单,基于本次 `ci.yml` 实读 + 本地三语言实测复跑。

| # | 问题摘要 | 级别 | 状态 | 证据 / 备注 |
|---|---------|------|------|------------|
| 1 | 前端 vitest 无 job | Must Fix | **✅ 已修** | ci.yml 新增 `frontend-test` job(L331-357)。本地实测 1214/1361 通过 |
| 2 | playwright e2e 无 job | Must Fix | **✅ 已修** | ci.yml 新增 `frontend-e2e` job(build+preview+`ci-smoke.spec.ts` 零后端冒烟),PR 级实跑。journey_*/热加载全流程归本地/手动(见 e2e-manual) |
| 3 | timing 门禁缺位 | Must Fix | **✅ 已修** | ci.yml 新增 `timing` job(L295-323);仓库现有 5 个 `@pytest.mark.timing` 标记 |
| 4 | Python tests/ 顶层不进 CI | Must Fix | **🟡 部分** | P0/安全/track/isolation 高价值子集已进 python-plugins-test;tests/suites/{core,llm,...} 整片仍空白 |
| 5 | e2e-manual 语义造假 | Must Fix | **✅ 已修** | e2e-manual 注释诚实化(明确 PR 级门禁由 frontend-e2e 提供,本 job 仅文档化手动跑法);不再有"有 e2e 覆盖"假象 |
| 6 | AC-8 固定 sleep | Must Fix | **✅ 已修** | e2e 改 `page.clock.fastForward` 替代墙钟;边界逻辑下沉到 `authStoreTokenExpiry.test.ts`(vi.useFakeTimers 精确断言 TTL 边界前后真值) |
| 7 | e2e 吞失败 | Must Fix | **✅ 已修** | `ac_validation.spec.ts` catch 内显式抛错(不再吞失败,T5#7) |
| 8 | e2e 50+ waitForTimeout | Should Fix | **🟡 部分** | 共享 cleanup fixture 接入 9 spec;post-click waitForTimeout→networkidle;剩 9 处 fill-debounce/upload/redirect 特殊场景待运行时上下文转 |
| 9 | bench_baseline 只 println 不 assert | Should Fix | **✅ 已修(2026-08-12 复审更正)** | `bench_baseline.rs` 5 个 bench 现全带耗时断言(`<5ms`/`<50ms` 等)并实跑通过；原 _RECHECK「❌ 未修」结论过时 |
| 10 | test_channel_gateway impl-detail | Should Fix | **✅ 已修** | `assert_called_once` 改断言可观察状态(adapter started/stopped;handler 收到正确 state),不钉内部调用次数(T5#10) |
| 11 | tests/integration 空目录误导 | Should Fix | **🟡 部分** | CI 已移除引用规避 collection error;目录仍在 → **阶段 1 清理孤儿** |
| 12 | m6_plugins 空引用空跑 | Should Fix | **❌ 未修** | ci.yml:262 仍引用空目录 → **阶段 1 清理孤儿** |
| 13 | ConversationNavigateTab impl-detail | Nit | **✅ 已修** | `mock.calls[0][1]` 下标读取改 `toHaveBeenCalledWith` 意图层断言(T5#13) |
| 14 | e2e 10/14 无清理钩子 | Should Fix | **✅ 已修** | 共享 `frontend/e2e/fixtures.ts`(afterEach 自动清 localStorage/cookie);9 个无钩子 spec 迁移接入 |
| 15 | pipeline_stability/keypool sleep 模拟时序未标 timing | Should Fix | **✅ 已修** | keypool 并发测试加 `@pytest.mark.timing` + 并发持有峰值≤max_concurrent 不变量;pipeline_stability 事件循环测试标 timing(T5#15) |
| 16 | 4 个 Rust crate 无 tests/ 目录 | Should Fix | **✅ 已修** | `invoker/tests/config_injection.rs` 补上(8 测试,T5#16);hooks 复核已有 5 个 tokio 内嵌测试(audit"hooks 无测试"结论过时);native-sdk 为测试桩插件 |

**新增发现(非 audit 原条目,本次复测查出):**

| 编号 | 问题 | 状态 | 处置阶段 |
|------|------|------|---------|
| N1 | `frontend-baseline.txt`+`check_frontend_baseline.py` 孤儿:frontend-test 直接跑 vitest,无"只减不增"基线锁 | **✅ 已接入** | 阶段 2.4:CI 调 `check_frontend_baseline.py --from-file`(复用 tee,不重跑) |
| N2 | `test-batch-baseline.txt`+`check_test_batch_baseline.py` 孤儿:batch 模型废弃,脚本无 CI 调用 | **✅ 已删除** | 2026-08-16 移除脚本与基线文件（Python 失败数基线由 pytest-failure-baseline.txt 承接） |
| N3 | 覆盖率门禁全面缺位:pyproject 无 `[tool.coverage.*]`、vitest thresholds=0、kernel 无工具、CI 无 `--cov-fail-under`;testing_rules §3 的 P0 100/P1 90/P2 80 完全未强制 | **✅ 三语言门禁就位** | 阶段 2.1/2.2/2.3:Python `--cov-fail-under=50`(起手)、前端 vitest thresholds=1、Rust `rust-coverage` job(cargo-llvm-cov,起手 55);均"从现状起步,只升不降" |
| N4 | `check_rust_test_baseline.py` 在 ci.yml 内重复跑 cargo test(先 tee 再脚本又跑一次) | **✅ 已修** | 阶段 2.5:脚本支持 `--from-file`,CI 复用已 tee 的 `/tmp/rust_test_output.txt` |
| N5 | 300+ 测试失败无一真实 bug,全为 0.1→0.2 迁移债 + Windows 环境 | **✅ 阶段 1 清偿** | 阶段 1:前端 147→87(非迁移类),Python/Rust 0 失败 |

---

## 五、表 D — 覆盖率门禁目标(对照 testing_rules §3)

testing_rules §3 规定:P0 核心业务 100% 分支 / P1 公共服务工具 90% / P2 一般业务 80% / P3 异常边界关键路径。
**门禁状态(2026-08-13,阶段 2 完工):三语言 `--cov-fail-under`/thresholds 全部就位(N3 收口)**——Python `--cov-fail-under=50`、前端 vitest thresholds=1、Rust `rust-coverage` job(起手 55),均"从现状起步、只升不降、分功能点独立阈值"。起手下限为保守地板,CI 跑出实测基线后逐级上调向 P 级目标推;现状列由 `scripts/sync_coverage_to_matrix.py` 从 coverage 报告自动回填(见 `docs/coverage_report.md`)。

| 功能点 ID | 模块 | P 级 | 目标 line% | 现状 line% | 差距 | 起手下限(阶段2) |
|----------|------|------|-----------|-----------|------|----------------|
| FP-0.2.〇 | kernel/engine | P0 | 90 | 82–94 | 核心 store 已 94%,template 97% | 85 |
| FP-0.2.〇 | kernel/core(traits/types) | P1 | 80 | **45** | **大** | 50 |
| FP-0.2.一 | kernel/plugin-loader | P1 | 85 | 81–97 | loader/registry 已 94%+ | 85 |
| FP-0.2.一 | kernel/invoker | P0 | 85 | (插桩假象 0%,实跑 35/36 通过) | 工具口径需修 | (排除后统计) |
| FP-0.2.一 | kernel/mcp | P1 | 80 | 55–95 | client 55% 偏低 | 60 |
| FP-0.2.八 | kernel/tenant | P1 | 90 | 100 | 已达标 | 95 |
| FP-0.2.八 | kernel/session | P1 | 80 | 60–100 | connection_registry 60% | 70 |
| FP-DB | kernel/api(db_routes 等) | P1 | 80 | 65–95 | server 58%、routes 73% | 70 |
| FP-0.2.CFG | kernel/config | P1 | 80 | 75–88 | config_center 65% | 75 |
| FP-0.2.二/六 | Python plugins(整体) | P2 | 80 | **54** | 大(含迁移遗留拖累) | 55 |
| FP-0.2.四/五 | 前端 src(整体) | P2 | 70 | 未生成(Node25) | CI Node20 跑通后起步 | (待测) |

> 起手下限原则:**从现状值起步,只升不降**,每个功能点独立阈值,避免"整体达标但核心模块裸奔"。

---

## 六、维护规则

1. **新增测试**:文件头必须加 `@feature`(必填)+ `@vision`/`@audit`(按需);`@feature` 引用的 ID 必须存在于本矩阵表 A/B。
2. **新增功能点**:先在 ROADMAP §0.2 或 docs/tasks 落功能点定义,再在本矩阵表 A/B 登记 ID,再写测试。
3. **审查问题闭环**:每个 audit# 修复后在表 C 标 ✅ + 证据(commit/PR);新发现问题追加到表 C「新增发现」段。
4. **覆盖率回填**:阶段 5 起,表 B 覆盖率列 + 表 D 现状列由 `scripts/check_test_traceability.py` 从 coverage 报告自动填充,人工只调目标列。
5. **校验**:CI(阶段 5 的 traceability-gate)强制每个测试文件带合法 `@feature`,引用闭环。

---

---

## 七、阶段 1 修复后实测(2026-08-12,本地 Windows 复跑)

| 语言 | 修复前 | 修复后 | 处置 |
|------|--------|--------|------|
| 前端(vitest) | 147 failed / 30 files | **87 failed / 23 files**(减 60) | 组2 localStorage shim(`setup.ts`,~40)+ 组1 API 迁移 3 文件(tasks/projects 域→`/ext/channel_api`,~20)。剩余 87 为 React19/jsdom 渲染与状态类,非 API 迁移,留待阶段 3+ |
| Python(pytest) | 150 failed + 15 error | **50 passed / 60 skipped / 0 failed** | 组3+4:`security_check`(6 pass,绕开已删 config_center)+ `tasks_plugin`(44 pass,修平铺 import sys.modules 污染)真实修复;`p0_regression`/`track_*`(60 skip)合理 skip(0.1 遗留) |
| Rust(cargo test) | 7 failed(Windows `/tmp`) | **0 failed / 7 ignored** | 组5:`config_injection_test` 路径改 `temp_dir()` + mock server 依赖 Unix bash 的 7 测试 `#[cfg_attr(windows, ignore)]`,CI(Ubuntu)仍全跑 |

**累计:~304 失败 → 前端 87(非迁移类)+ Python/Rust 0 失败。** CI 主线(Rust 全量、Python 高价值子集、前端 vitest)迁移遗留债基本清偿。

---

*文档版本:v3(阶段 2–5 推进,2026-08-13):三语言覆盖率门禁就位(2.1/2.2/2.3)、追溯链 CI 强制(5.1/5.2)、矩阵覆盖率自动回填(5.3);audit 表 C 大面积 ✅ 收口。剩余 🟡:3.4 e2e 卫生特殊场景、3.8 前端失败 88→73(组件演进过时)、4.3 Python 补测(L 级持续)。*
| FP-0.2.shotcraft 视频分镜技能 | `skills/video-shotcraft/assets/scripts/test_sfx_source.py`、`skills/video-shotcraft/publish/test_upload_post.py`、`skills/video-shotcraft/shot-polish/test_sheet.py` | 本地 python(未进 CI 矩阵) | — | video-shotcraft 技能离线回归(sfx 源选择/upload_post 离线单测/contact-sheet CLI 回归) |
| FP-LLM网关随包分发 | `plugins/shared/llm_provider_gateway/tests/`、`plugins/shared/acp_quota_pool/tests/test_acp_gateway.py`、`plugins/shared/acp_quota_pool/tests/test_acp_manifest.py`、`plugins/shared/acp_quota_pool/tests/test_acp_server_wiring.py` | python-coverage(插件车道) | — | 网关 provider 插件(via=plugin 首实例)三态拉起/SSE 聚合/种子幂等/acp 拉起面退役回归(2026-11-21) |
| FP-0.2.文件打开 | `frontend/src/services/__tests__/fileOpener.test.ts` | frontend-test | — | 文件打开链路单测（openFile 路由/按需加载窗口/去重激活/_local 回退/移动端展开口径收 workspacePanelOpener 单点） |
| FP-DOCS 文档体系 | `tests/gates/test_judgment_gate.py`、`tests/gates/test_check_doc_types.py`、`tests/gates/test_check_feature_doc_structure.py`、`tests/gates/test_check_record_layout.py`、`tests/gates/test_check_file_belonging.py`、`tests/gates/test_check_working_ttl.py`、`tests/gates/test_gen_doc_index.py`、`tests/gates/test_check_ac_completeness.py`、`tests/gates/test_check_carrier_exists.py`、`tests/gates/test_check_ac_dependencies.py`、`tests/gates/test_check_cli_contract.py` | python-coverage | — | 统一判断与验证体系 P0 十检查器（judgment_gate 共享底座+CLI 契约+基线棘轮；设计真值 docs/req/M-ENGINE/FP-DOCS/FP-DOCS.md AC-1~AC-9，2026-12-08） |
| FP-EXEC 命令执行面 | `tests/gates/test_derive_exec_closure.py` | python-coverage | — | Codex 命令执行栈副本的裁剪清单（crate 内与跨 crate 的模块闭包、无关模块处截断及截断边、保留模块被谁拉入；设计真值 docs/req/M-ENGINE/FP-EXEC/FP-EXEC.md AC-8，2026-12-09） |
| FP-EXEC 命令执行面 | `tests/gates/test_vendor_codex_stack.py` | python-coverage | — | 闭包清单落成上游副本（保留文件逐字、根文件与父文件只删被裁声明并接垫片、依赖清单只留用到的条目、逐文件哈希登记与搬运清单；设计真值 docs/req/M-ENGINE/FP-EXEC/FP-EXEC.md AC-8，2026-12-09） |
| FP-EXEC 命令执行面 | `tests/gates/test_check_derived_upstream.py` | python-coverage | — | 上游副本登记完整性与实物哈希咬合（UPSTREAM.toml 逐条对文件、未登记自造件拦截、生成件与 shim-crates 适配层放行；设计真值 docs/req/M-ENGINE/FP-EXEC/FP-EXEC.md AC-8，2026-12-10） |
| FP-DEVFLOW 需求到实现通用流程 | `tests/gates/test_req_to_impl_flow_index.py`、`plugins/shared/agent_manager/test_modes_api.py`、`tests/plugins/shared/test_mode_keys.py` | python-coverage | — | 流程主干结构闸 + 模式插件技能聚合（八段要素齐、AGENTS.md 开发流程只留索引、索引路径可解析、主干不枚举模式内技能、mode.list 载荷聚合包内技能清单；设计真值 docs/req/M-ENGINE/FP-DEVFLOW/FP-DEVFLOW.md AC-1~AC-5，2026-12-09） |
| **V2 全能闭环** | 统一判断体系（功能点文档 AC / 三执行者 / 单物理闸 / 一致率降层） | FP-JUDGMENT | 统一判断与验证体系（AC 可验/载体存在/签发闸/收尾门控/落点统一/一致率/降层） | docs/req/M-ENGINE/FP-JUDGMENT/FP-JUDGMENT.md |
| FP-EXEC 命令执行面 | `plugins/shared/shell_tool/rust/src/*.rs`（内联测试） | rust-test | — | shell_tool 二进制边车：两工具规格、会话语义、输出截断/增量、五种后端 argv、控制台 pid 探针、工作目录注入（2026-12-10） |
| FP-EXEC 命令执行面 | `plugins/shared/sandbox_service/rust/src/main.rs`（内联测试） | rust-test | — | sandbox_service：MCP 服务面（capabilities/endpoint 在 tools/list 与 manifest 对齐）、执行器未启动失败面、监听地址参数解析（2026-12-10） |
| FP-EXEC 命令执行面 | `plugins/shared/isolation/test_sandbox_service_provider.py` | python-coverage(插件车道) | — | sandbox_service 隔离 provider：能力探测门、环境下发 exec_backend endpoint、缺 endpoint 拒绝、execute_in_environment 显式不支持、manager 工厂 opt-in 选择（2026-12-10） |
| FP-EXEC 命令执行面 | `tests/gates/test_ensure_shell_tool_binary.py`、`tests/gates/test_ensure_sandbox_service_binary.py` | python-coverage | — | 两个二进制边车的构建/落位配方：独立 target、--check、分平台产物名、cargo 未产出时报错（2026-12-10） |
| FP-EXEC 命令执行面 | `kernel/crates/invoker/src/invoker/tests/invocation.rs`（binary entry 三项 + result shape） | rust-test | — | 二进制入口按插件目录解析绝对路径、相对入口缺失 fail-closed、绝对/裸命令透传；二进制边车 MCP 信封归一与 Python 同形（成功 data / 失败 error）（2026-12-10） |
| FP-EXEC 命令执行面 | `kernel/crates/invoker/src/bin/g2check.rs`（内联测试） | rust-test | — | G2 独立 CLI 的二进制入口解析：插件目录内命中转绝对路径、缺失相对入口跳过不假绿、Python 入口仍走解释器解析（2026-12-10） |
| FP-EXEC 命令执行面 | `tests/gates/test_check_derived_toolchain_isolation.py` | python-coverage | — | 二进制边车工具链隔离：两插件自带 toolchain/独立工作区、构建 target 钉在插件目录、内核锁与成员面不含派生栈/插件包（2026-12-10） |
| FP-INTERACT 交互能力 | `frontend/src/components/schema/__tests__/InteractionQueuePanel.test.tsx`、`frontend/src/components/schema/__tests__/SchemaFullscreenHost.test.tsx`（缩小保留用例） | frontend-test | — | 审批队列浮窗顶栏收敛为唯一「缩小」按钮（浮窗无全屏语义）、顶栏拖动不再吞按钮点击、缩小保留待决策条目可经审批列表再展开（2026-12-10） |
| FP-EMB 记忆向量模型按需化 | `plugins/shared/hindsight_memory/test_embedding_on_demand.py`（18 用例：9 调度器/配置单测 + 9 隔离实例集成，ISO-1 fail-closed 车道） | python-coverage(插件车道；集成用例无 aux venv 环境 skip) | — | 调度器/配置面全覆盖 + 隔离实例实跑 18 passed 503s exit 0（AC-1 空闲卸载/AC-2 懒加载单飞/AC-6 只算增量/AC-7 账本可续跑/AC-9 sync 档等价均真实实例实证，2026-12-10；设计真值 docs/req/M-ENGINE/FP-EMB/FP-EMB.md） |
