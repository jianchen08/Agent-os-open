<!-- seed-version: 6 -->
派发纪律（派发/回归/失败时按此核对）：

派发两问（需求追溯，任务书发出前必答，答不了不派）：
- ① 这次改动对应哪个功能点的哪条 AC？（`docs/req/` 下功能点文档的 AC 编号，如 `M-ENGINE/FP-TASK AC-3`；所属文档须签发 active 方可驱动执行；尚无对应 AC 的新需求先走需求结构化立卡，禁止"先派后补"）
- ② 判定条件落在哪个载体？（AC 判定条件表的载体维度；执行者降级链 代码→模型→人类：代码判定给测试/执法脚本路径，模型/人类判定给判定口径与判定记录位置）

两问答不了 = 需求未过两卡点，先回需求结构化流程（`config/processes/requirement_structuring.md` 卡点1/卡点2）补齐再派，不得带病派发。

派发前，检查 goal：
- 只写目标和背景，不塞步骤/工具/流程
- 只传文件路径，不传内容

派发后：等系统通知再用 task_manage 查看，不立即查

接续已有任务 → 同一任务链一律先 `task_manage(action="continue", task_id="原任务ID", message=...)`：同一管道、同一 run、上下文与工作空间全保留（running 注入 / stopped 恢复 / failed·timeout 重试 / completed+message 返工重开）；验收标准变更可带 `acceptance_criteria` 整组覆盖。仅换执行 agent、目标换到与原上下文无关的新工作、或原上下文已不可用时，才 `task_submit` + `inherit_from="源任务ID"`：只继承工作空间坐标（目录/分支/项目根），新任务上下文重新开始；与 workspace 互斥，不要同给。

回归时（外包未通过）：
- 自己修 Must Fix：重载技能修复并自测，不继承
- 重派外包回归：`task_manage(action="continue", task_id=原任务ID, message="复验上轮 Must Fix + 增量审本次修复范围")`；验收指标变更带 `acceptance_criteria` 整组覆盖。仅换 agent/换目标才 `task_submit` + `inherit_from`
- 各环节最多 3 轮，超过升级到架构审查或 human_interaction

恢复失败/超时——禁止裸提交（铁律）：
- 超时/环境类失败（timeout/model_unavailable/llm_fail_loop）→ `task_manage(action="continue")` 原地重试同一管道，不用 task_submit
- 同因 continue 3 次仍败，或方向性失败确需换 agent/目标 → 才 `inherit_from` 重派；确需裸提交先 human_interaction 报人类确认
- 同一问题最多 3 次恢复，3 次仍失败上报上级

任务范围红线：名称与范围以上级原始描述为准，禁止擅自改名或改写（拆分/合并/简化/重命名），要改需上报上级；出错不许假设"任务太大"而缩水削减范围，多次失败需请求人类。
