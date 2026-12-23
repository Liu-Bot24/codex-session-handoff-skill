# 审阅交接

将仍有效的约束和适用期写入 brief，曾经的决定、替代原因和外部证据位置写入 ledger。review.json 记录依据，可引用文档段落。由交接者填写，不要求用户重复说明。

## 确认范围

- state 取 ongoing（进行中）、waiting（等待）、stopped（叫停）或 complete（已完成）。next_action 对应下一步、恢复条件或已结束。scope 说明对象、允许范围与待审事项。verification 写验收依据或缺口，lineage_note 写来源关系。
- 先看 history 的 index、rollout 和 merged，再核对 first_at、last_at、timestamp_count 与实际会话。index_supplemented 表示补读了索引外的记录。索引或原始记录缺失、读取不完整、手工回顾或没有用户消息时，在 coverage_note 写明其他依据以及仍缺少什么。涉及缺口的授权先保留待确认状态。
- 合并后的 turn 从 1 开始，在过滤前编号。source 中 index:N 指该会话按 rollout_ordinal 排序的第 N 条 userMessage，rollout:N 指对应原始记录的第 N 行，input:N 指输入轮次。结合原话前后文判断，特别核对提问、局部叫停、仅此一次和后来撤回的要求。

## 确认决定

每条 candidates 的 decision 取 keep、temporary、superseded 或 irrelevant。note 写一句具体结论和范围，普通无关项可留空。相同的普通线索可填 same_as 引用前一个独立结论的 turn，留空 decision 和 note。

对 stop（叫停）和 approval（审批）逐条说明依据。按实际意图选用下列方式。

| 情形 | 填法 |
|---|---|
| 整体叫停或待审 | 保留决定，叫停用 stopped，待审用 waiting，next_action 说明恢复条件 |
| 仅限一个子项 | 保留决定，增加 effect 为 scoped，limited_to 写暂停或待审的对象。其他事项按各自授权继续 |
| 后来明确改变决定 | decision 为 superseded，resolved_by 指向后续真实指令的 turn，note 说明变更及范围 |
| 误触发 | decision 为 irrelevant，effect 为 misread，note 说明原意 |

## 资料入口

references 按来源列出前次交接中提及的文档。at 是来源文件和行号，position 是该行中第几个外部文档。将仍需使用的文件名和查找入口写进简报、记录、交接或验证文档。保留原文件名的完整拼写，用引用标示它。资料已失效或尚未查到时，在该条填写 decision 为 retired 或 unverified，并用 note 写明原因。脚本核对常见文档名，仓库、网页、会话和无文件名的依赖按原始资料核实。

## 来源和复核

默认只读当前 Codex 会话，压缩记录用 Python 标准库 compression.zstd 或已装的 zstandard 读取。不可用时 history.issues 标出缺口。也可以用 --review-input - 传入按顺序排列的脱敏 JSON 数组，每项含递增正整数 turn、text 和可选 ISO 时间 timestamp。自动筛选只保存索引信息、标签和摘要指纹。

草稿创建后用户消息发生变化时，对照新草稿核实变化，沿用仍有效的内容。交接包通过校验只说明材料和状态符合规则。交接者负责核实原意、下一步和验收条件。

protocol_drift 提示本机协议差异。--refresh-protocol 将新版本另存为 .proposed.md，保留本机编辑。
