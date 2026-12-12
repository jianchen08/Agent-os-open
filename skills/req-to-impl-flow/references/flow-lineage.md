# 流程谱系：与 superpowers / SDD / 既有流程的对照

> 评估或修订流程主干（`../SKILL.md`）时读。上游版本、许可与改动声明见
> `../NOTICE.md`。

## 一、逐段对照

| 主干段 | superpowers | SDD（spec-kit） | 本仓既有 | 本流程取自 |
|---|---|---|---|---|
| 入口·先装载再动手 | using-superpowers：任何回应前先调用相关技能；流程技能先于实现技能 | — | 任务书技能索引指针；模式包域路由 | superpowers |
| 入口·先查后问 | brainstorming「Look Before You Ask」 | — | 需求承接查重（先找承接 AC） | superpowers + 既有 |
| 入口·定规模 | brainstorming「Size the Work」 | — | bug 直修不拿需求文档挡；非平凡写功能点文档 | 两者合并 |
| S1 承接 | — | Specify（spec.md 只写 WHAT / WHY） | 功能点文档 = 说明 + AC | 既有 |
| S2 澄清 | brainstorming：一次一问、只问会改变要做什么的、边理解边回放 | Clarify（`[NEEDS CLARIFICATION]`，不猜） | 需求结构化七步 + 两卡点 + 需求对抗 | 既有为主；采纳一次一问与「默认说出来」 |
| S3 签发 | HARD-GATE：设计文档未批准不许动手 | spec 入分支、团队评审 | `draft → active`；commit ≠ 签发 | 既有（签发落在文档状态上，可查） |
| S4 方案 | 列 2–3 个备选并推荐；书面设计五要素 | Plan（宪法门禁：简单性 / 反抽象 / 集成优先） | skill-solution-*；`design.md` 被否方案强制 | superpowers + 既有 |
| S5 分解 | writing-plans：一步一个有可检查结果的动作；自检覆盖 | Tasks（`[P]` 并行标记）+ Analyze（跨产物一致性） | 任务书契约；`traces_to`；需求一致性核对 | 三者合并 |
| S6 执行 | executing-plans：完成契约四条；计划错 / 代码错分流 | Implement（逐任务、测试先行） | code-implement 的 TDD；code-debug | superpowers + 既有 |
| S7 验证 | verification-before-completion：证据先于结论；独立终审 | Checklist（验收条逐项核对） | AC-5 全绿才完成；AC-9 三层审查 | 既有为主；采纳「验证门」表述 |
| S8 收口 | finishing-a-development-branch | 分支合并 | 记录 `final` + 索引重生成 + 提交 | 既有 |

## 二、采纳了什么（规则表述照搬，译成中文）

- 先装载再动手；先查后问；一次一问、其余说出默认和理由（S2、入口规则）。
- 完成契约四条（S6）。
- 验证门：说出能证明结论的命令 → 本轮完整跑 → 读完整输出 → 带证据说（S7）。
- 列 2–3 个真实备选、推荐一个并说理由（S4）。
- 一步一个有可检查结果的动作；写完分解自检覆盖（S5）。
- 计划错了与成果错了分流（S6）。
- 收到审查意见先核实再改，不做表演性同意（S7）。
- TDD 三条（Iron Law、Red 必须因缺功能而失败、完成核对清单）→ 模式包
  `plugins/shared/mode_coding/skills/code-implement/SKILL.md`。

## 三、没采纳什么，为什么

| 未采纳 | 原因 |
|---|---|
| superpowers 的子代理派发 / 并行派发 / worktree / 分支收尾技能 | AgentOS 有自己的隔离与合并机制（任务隔离空间、合并工具），两套并存会打架 |
| superpowers 的 hooks 强制注入 | 本仓走任务书技能索引指针 + AGENTS.md 技能索引 |
| SDD 的 `specs/NNN-*/` 目录与斜杠命令 | 本仓已有 `docs/req/<模块>/FP-<名>/` 与记录体系（FP-DOCS） |
| SDD 宪法九条 | 对应物是 AGENTS.md 铁律 + `config/rules/` + 机械门禁；机械闸强于写在提示词里的门禁 |
| 「代码是规格的生成物」立场与自动重生成 | 本仓口径是 AC 为任务书唯一依据、只许从上往下改，不做规格到代码的自动重生成 |

## 四、三套流程的公共骨架

去掉领域细节后三套流程是同一个形状，本流程主干即它的成文：

```
装载 → 承接 → 澄清 → 签发（硬门）→ 方案 → 分解 → 执行 → 验证（证据）→ 收口
```

差别只在两处：门禁落在哪（superpowers 落在对话确认，SDD 落在分支与宪法，
本仓落在文档 `status` 与检查器），以及证据怎么算数（本仓要求 AC 逐条全绿且
审查者独立于执行者）。
