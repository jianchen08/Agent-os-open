---
doc_id: project-godot
type: feature
status: active
---

# 项目总纲（godot）

## 说明

本项目是一个 Godot 游戏项目。本文件由 skill-judgment-system 播种，是项目自己的 AC 骨架——按项目实际填充；检查器只管结构（必备节齐全），不管内容怎么写。

## AC

### AC-1 文档骨架就绪

**判定条件**

| 维度 | 契约 | 执行者 | 载体 | 阻断 |
|---|---|---|---|---|
| 骨架可校验 | docs/ 目录按骨架组织，散件可归五类之一 | 代码 | scripts/check_file_belonging.py | warn |
| 索引新鲜 | docs/INDEX.md 与源 frontmatter 一致 | 代码 | scripts/gen_doc_index.py | block |
| 临时区有期限 | docs/working/ 内文件超 TTL 进待归位清单 | 代码 | scripts/check_working_ttl.py | ratchet |

### AC-2 场景可运行

**判定条件**

| 维度 | 契约 | 执行者 | 载体 | 阻断 |
|---|---|---|---|---|
| 主场景可开 | 主场景在 Godot 编辑器中打开无报错 | 人类 | （按项目补：主场景 .tscn 路径） | block |
