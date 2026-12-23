---
name: session-handoff
description: 用户明确要求迁移会话、生成交接快照、给下一会话准备提示词，或明确指定交接目录要求恢复时使用。支持代码与长期非代码任务。
---

# 会话交接

目标是让下一会话从正确的位置继续，保留用户已经讲清楚的背景、边界和最新决定。

## 创建

1. 以当前会话为主，回看用户纠正过的判断、例外、一次性条件、撤回的决定和最近有效指令。从用户的原话确认谁可以做什么、何时需要再征得同意。核对前次交接、其他会话的依赖和产物。成组的参考资料逐项保留入口，按原有标准继续的任务写清可核对的样例。
2. 用 Python 3 运行技能目录下的脚本。草稿默认保存在 `~/.handoffs`，可用 `SESSION_HANDOFF_HOME` 指定。

```text
python scripts/create_handoff.py --project-root "<工作目录>" --title "<简短标题>" --json
```

有会话 ID 时加 `--session-id`。接续既有快照时加 `--parent-handoff-id`，合并参考资料时逐个加 `--source-handoff-id`。按实际来源确定关系。独立任务引用了旧资料时用 `--independent-reason` 说明。代码或通用任务可用 `--profile code` 或 `--profile general` 覆盖自动判断。

有 Codex 会话 ID 时默认只读核对该会话的用户索引与本地记录。按 `review.json` 的时间范围和来源检查遗漏，回看重要轮次的上下文。标签仅作提醒，按原意判断。手工回顾用 `--manual-review`，提供脱敏消息用 `--review-input -`。

3. 按选定的 `references/profiles/` 规则只读核实。填写草稿里各文件的提示，每项信息只写一处，其他地方用引用。保留适用范围、证据位置和失效条件。凭据仅写安全引用，敏感材料按 `references/protocol/SECRET_TRANSFER_PROTOCOL.md` 处理。
4. 按 [审阅说明](references/review.md) 补齐 `review.json`。只读交接包，试着回答目标、现行决定及理由、受限操作、资料入口、下一步和验收场景。补齐需要回原会话才能回答的内容，标明未查到的证据。核实草稿后新增的决定，再运行：

```text
python scripts/create_handoff.py --publish "<草稿目录>" --json
```

5. 校验成功再把 `next-session-prompt.md` 交给用户。脚本检查材料完整性，语义准确性由交接者核实。

## 接手

读取 `START_HERE.md` 所列文件。可用 `--check "<快照目录>" --json` 只读检查。旧快照按原有材料恢复，新快照选择 verified 版。先核对工作对象和运行中的任务，简报变化、缺口和下一步。按当前授权行动，已停止、待审或已完成的工作保持原状，直到相应条件满足。
