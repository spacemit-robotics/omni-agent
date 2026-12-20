# 架构决策记录（ADR）

一个决策一个文件，命名 `NNNN-标题.md`，编号递增、不复用。

每份记录写清：状态、背景、决策、后果。状态取值：`Proposed`（提议，未生效）、`Accepted`（已拍板）、`Superseded by NNNN`（被替代）。

只有 `Accepted` 的记录约束代码；它优先于对话中的临时说法，有冲突时指出，不静默偏离。还没决定、要等条件成熟的接口设计放在 [docs/proposals](../proposals/README.md)，采纳时再写成 ADR。

| 编号 | 标题 | 状态 |
|---|---|---|
| [0001](0001-仓库结构与依赖方向.md) | 仓库结构与依赖方向 | Accepted |
| [0002](0002-安全归属.md) | 安全归属：本体 runtime 是唯一执行点 | Accepted |
| [0003](0003-感官接入与MCP工具.md) | 感官接入与 MCP 工具 | Accepted |
| [0004](0004-大脑内部结构.md) | 大脑内部结构 | Accepted |
| [0005](0005-本体契约.md) | 本体契约 | Accepted |
| [0006](0006-交付与部署.md) | 交付与部署 | Accepted |
| [0007](0007-慢脑harness.md) | 慢脑 harness | Accepted |
| [0008](0008-记忆.md) | 记忆 | Accepted |
