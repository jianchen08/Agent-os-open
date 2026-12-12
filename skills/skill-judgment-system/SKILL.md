---
name: judgment-system
description: 统一判断体系可移植技能包。要写或改功能点文档（说明 + AC 判定条件表）、写或收口记录、跑文档检查器、或要把这套体系搬到别的项目时加载；只管产物长什么样、怎么判定、怎么检查，流程先后顺序不在本技能（流程见 req-to-impl-flow）。两类文档（功能点/记录）+ 六个零依赖检查器 + init.py 三模式（播种/收编/升级），适用于任何 git 项目与任何 agent（含 Codex/Claude Code/Cursor）。
---

# skill-judgment-system · 统一判断体系技能包

一个目录就是完整包：拿到任何项目里跑一条命令就能用。设计真值：
`docs/req/M-ENGINE/FP-DOCS/FP-DOCS.md`（AC-1~AC-6、AC-9、AC-10）。

## 这套体系管什么

项目里的每份文档都说清三件事：**是什么、放在哪、什么时候该消失**。

只有两类文档：

| 类 | 是什么 | 放哪 |
|---|---|---|
| **功能点文档** | 要什么 + 怎么验（说明 + AC 判定条件表） | `docs/req/<FP>/<FP>.md`、`docs/PROJECT/<X>/<X>.md` |
| **记录** | 做过什么、结论（draft/active/final 三态流转） | `docs/records/YYYY-MM/<file>` |

另有三样不进体系：产物文档（`docs/guides/`）、规则与流程（代码面，不在 docs/）、临时工作区（`docs/working/`，7 天 TTL）。

## 包结构

```
skill-judgment-system/
├── SKILL.md                  # 本文件（总纲）
├── init.py                   # 三模式初始化器（--new / --adopt / --upgrade）
├── pytest.ini                # 包自带测试车道的 rootdir 锚
├── checkers/                 # 六个零依赖检查器 + 共享闸库
│   ├── _doc_gate.py          #   共享底座（fm 解析/git 面/基线棘轮/三态退出码）
│   ├── check_doc_types.py    #   AC-1/AC-4：type∈{feature,record}、status 六枚举
│   ├── check_feature_doc_structure.py  # AC-2/AC-3/AC-5：必备节/禁设节/文件夹布局
│   ├── check_record_layout.py#   AC-4：年月分组、final 不可改
│   ├── check_file_belonging.py # AC-7：每文件归五类之一
│   ├── check_working_ttl.py  #   AC-8：working 7 天 TTL、待归位清单
│   └── gen_doc_index.py      #   AC-6：扫描 frontmatter 生成 docs/INDEX.md
├── templates/
│   ├── docs/                 # 文档骨架模板（req/_FEATURE、working、.gitignore）
│   ├── project/              # 四类型初始模板：coding / godot / writing / research
│   └── hooks/pre-commit      # 预提交闸
└── tests/                    # 包自带测试（pytest，零外部依赖）
```

## 三种用法（init.py）

在目标项目根目录执行：

```bash
python3 init.py --new --type coding    # 空目录播种完整骨架（含自动 git init）
python3 init.py --adopt                # 老项目收编：扫存量、生成基线棘轮、补 frontmatter、装 hook
python3 init.py --upgrade              # 只更新检查器与模板，不动项目自己的 AC
```

| 模式 | 做什么 | 不能做什么 |
|---|---|---|
| `--new --type <t>` | 播种 docs 骨架 + 检查器副本 + 全零基线 + 索引 + pre-commit | 不能假设目标目录已有文档结构（已有 docs/ 拒绝） |
| `--adopt` | 存量违例全进基线棘轮（只减不增），无 fm 文档补 fm | **不得阻断既有提交** |
| `--upgrade` | 检查器与播种模板刷回包内当前版本 | **不得改动项目自己的 AC** 与基线进度 |

`--type` 四选一：`coding`（软件项目）/ `godot`（游戏项目）/ `writing`（写作项目）/ `research`（调研项目）——决定播种的 PROJECT 总纲初始模板。

## 检查器 CLI 契约（AC-9，六个统一）

```bash
python3 scripts/check_<name>.py                 # 门禁：绿=0 红=1 环境错=2
python3 scripts/check_<name>.py --json          # 机器可读（违例列表+路径）
python3 scripts/check_<name>.py --init-baseline # 打印当前基线值（棘轮初始化）
python3 scripts/check_<name>.py --staged        # 暂存面档（pre-commit hook 场景）
```

- 只依赖 python3 标准库 + git，不 import 任何宿主项目模块；
- 在**项目根目录**执行（扫描对象 = cwd 的 docs/）；
- 基线文件在 `.github/<checker>-baseline.txt`：`<key>: <count>` 计数行 + 裸路径豁免行（可带 `# 归因`）；基线缺位 = 退出 2（fail-closed）；
- 棘轮只减不增：存量违例入基线不阻断，**新增违例即红**；收紧基线与清理存量同刀。

### 两档执法面（全树 / 暂存）

| 档 | 面与源 | 用途 |
|---|---|---|
| 默认（全树） | 磁盘枚举工作区文件 | CI、手动巡检、`--init-baseline` 摸底 |
| `--staged`（暂存面） | git index = 提交后将被存在的文件集，内容读暂存 blob | pre-commit hook：未跟踪散件不进面，不阻断与 docs 无关的提交 |

hook（`templates/hooks/pre-commit`）以 `--staged` 运行六检查器；解释器优先 `python3`，起不来（如 Windows 商店占位别名）回落 `python`。暂存面档的判定源与比对对象必须同为暂存面——文件集换成了 index、内容却读工作区，别人未暂存的半成品照样进判定：

- 文件索引 `gen_doc_index.py --staged`：源=暂存文档，比对对象=**暂存的 INDEX**；工作区 INDEX 的未暂存改动不进判定，只在工作区重生成、没暂存 = 提交里的 INDEX 仍过期，照红。
- final 不可改：全树档锚点=历史中第一次变 final 的 blob；暂存面档锚点=HEAD 内容、比对源=暂存 blob（HEAD 已 final 而暂存内容漂移 → 提交前拦截；首次转正提交合法）。

唯一注意点：暂存新文档后索引会 stale，跑 `gen_doc_index.py --write` 后须**重新 `git add`**。

## 三档使用方（AC-10）

| 使用方 | 怎么用 |
|---|---|
| 本项目 agent | 技能自动装载，按本 SKILL.md 执行 |
| 有 bash 的 agent | 读本文件 + 直接跑 `scripts/` 下检查器 |
| 无 bash 的 agent | 只读规则文本，检查交给 CI / pre-commit hook |

## 播种后的项目侧布局

```
<项目>/
├── docs/
│   ├── req/_FEATURE/_FEATURE.md      # 功能点模板（复制改名即用）
│   ├── PROJECT/<type>/<type>.md      # 项目总纲（含初始 AC 骨架）
│   ├── working/                      # 临时区（7 天 TTL）
│   ├── INDEX.md                      # 生成的文档索引（勿手改）
│   └── .gitignore
├── scripts/                          # 检查器副本（项目凭自己的副本运转）
├── .github/                          # 五份基线 + judgment-system.json 播种标记
└── .git/hooks/pre-commit             # 预提交闸（已有钩子则追加，不覆盖）
```

## 日常维护

- 新增功能点：复制 `docs/req/_FEATURE/` 改名（文件夹名 = 主文件名），填 `## 说明` 与 `## AC` 判定条件表；
- 新增/修改文档后：`python3 scripts/gen_doc_index.py --write` 重生成索引；
- 记录收口：`status: final` 后内容即冻结（重出须新文件 + supersedes）；
- 临时区归位：`docs/working/` 超 7 天的文件进待归位清单（`check_working_ttl.py --init-baseline` 可查），归位或删除后从基线摘行。

## 自验证

```bash
cd skill-judgment-system && python3 -m pytest tests/ -q   # 包自带测试
```

覆盖：六检查器语义（AC-1~AC-6/AC-8）、CLI 三态契约（AC-9）、零依赖静态审计、
裸 shell 实跑、整包复制自包含（AC-10）、--new/--adopt/--upgrade 三模式。
