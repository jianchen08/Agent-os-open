# NOTICE — req-to-impl-flow 外部来源声明

## 内容来源

- 上游一：github.com/obra/superpowers（superpowers by Jesse Vincent）
  - 参照版本：`22f0b46`（2026-11-03，main 浅克隆，克隆日 2026-12-09）
  - 参照技能：using-superpowers、brainstorming、writing-plans、executing-plans、
    test-driven-development、systematic-debugging、verification-before-completion、
    receiving-code-review
- 上游二：github.com/github/spec-kit（Spec-Driven Development by GitHub, Inc.）
  - 参照版本：`80556f5`（2026-12-08，main 浅克隆，克隆日 2026-12-09）
  - 参照内容：`spec-driven.md`、`templates/`（spec / plan / tasks / checklist
    模板与 clarify / analyze 命令定义）

## 许可

两个上游仓库均为 **MIT License**。未 vendor 任何上游文件；本包与
`plugins/shared/mode_coding/skills/code-implement/SKILL.md` 中的相关规则表述
系基于上游内容改编。上游许可正本如下：

superpowers：

```
MIT License

Copyright (c) 2025 Jesse Vincent

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

spec-kit：

```
MIT License

Copyright GitHub, Inc.

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## 改动声明（Changes）

- `SKILL.md`：**改编**——把 superpowers 与 SDD 的流程规则译成中文，与本仓既有
  流程（功能点文档、需求结构化七步、签发、任务书契约、TDD、三层审查、记录）
  合并为八段主干；逐段来源见 `references/flow-lineage.md`。
- `references/flow-lineage.md`：新写（对照与取舍说明）。
- `plugins/shared/mode_coding/skills/code-implement/SKILL.md`：**改编**——在既有
  TDD 流程上并入三条增量（Iron Law、Red 须因缺功能而失败、完成核对清单），
  出处 superpowers `test-driven-development`。
