# contracts/judge

判断服务契约 `judge/1`，0.1.0 草案：快脑向判断服务问几道结构化的题（选哪个、打几分、是或否），拿回带概率的答案。决策见 [ADR-0004](../../docs/adr/0004-大脑内部结构.md) 快脑一节的补充；消息格式见 [schema/judge.json](schema/judge.json)。

传输、信封、通用义务和通用错误码见 [contracts/envelope](../envelope/README.md)。

判断服务是可选的：没接时快脑只用规则和关键字/语法，没把握的交慢脑。Intent 是其中一个实现，经 [plugins/intent](../../plugins/intent/README.md) 接入；别的模型或引擎照本契约实现也能接，用什么语言随意：自己起服务，在 `[plugins.judge]` 里选 `provider = "direct"`，填写 `socket` 和 `group`（[deploy](../../deploy/README.md)）。

## 角色

| 一方 | 做什么 |
|---|---|
| 判断服务（提供方，服务端） | 只回答题目。不知道机器人有哪些能力，不保存对话，不执行任何动作 |
| 快脑（`robot_brain/fast`，连接方） | 根据能力目录出题、给上下文，按 `deploy` 配的门限决定用不用答案 |

## hello 与状态

`hello.data.state` 和 `status` 的回复相同：

| 字段 | 说明 |
|---|---|
| `contract` | `judge/1` |
| `ready` | 能不能答题（模型加载完之前为假） |
| `engine`、`model` | 引擎和模型名，记日志用 |
| `limits` | `max_questions`、`max_options`、`max_request_bytes`、`question_types` |

## 指令

| 指令 | args | 回复 data |
|---|---|---|
| `ask` | `context`、`questions` | `answers`、`latency_ms`、`x`（可选，引擎专用字段） |
| `status` | — | 同 `hello.data.state` |

`context`：题目依据的上下文，字符串或对象（例如"用户说：往前走两米。机器人正坐着。"）。

`questions`：按顺序排列的对象，键是题号，值是一道题：

| type | criteria | 答案 |
|---|---|---|
| `choice` | 有序的 `{标签: 说明}` | `choice`（选中的标签）、`probabilities`（每个标签的概率，和为 1）、`confidence` |
| `score` | 有序的评分说明数组 | `score`（下标的概率期望）、`probabilities`（按下标）、`confidence` |
| `yes_no` | 可选的 `{false: 说明, true: 说明}` | `probability`（是的概率）、`confidence` |

每道题还有 `instructions`：问什么。

错误：

| 情况 | code |
|---|---|
| 题数、选项数或请求大小超过 `limits`；格式不对 | `bad_request` |
| 题型不在 `limits.question_types` 里 | `unsupported` |
| 模型还没加载好 | `not_ready` |
| 正在答题，排不下 | `busy` |

## 义务（提供方）

| 编号 | 义务 |
|---|---|
| J-1 | 连上先发 `hello`，带 `limits`；`ready` 变化时发 `state.changed` 事件 |
| J-2 | 每道题都要有答案，题号、选项顺序和请求一致；不能只答一部分 |
| J-3 | 概率在 0～1 之间；`choice` 的概率和为 1（误差 ≤ 0.001） |
| J-4 | 无状态：每次 `ask` 独立，不依赖之前的请求 |
| J-5 | 只回答，不调用别的服务、不执行任何动作 |
| J-6 | 可以串行处理；排队满了回 `busy`，不无限排队 |

## 大脑的用法

- 判断服务是快脑选动作的**主路径**（ADR-0004 快脑补充 2026-10-23）：快脑问"做什么"，答案选中哪个能力就执行哪个，参数由语法从句子里的数值抽。答案"以上都不是"交慢脑；答案"停下"就让机器人停。
- 选项的措辞由快脑按 `deploy` 配：判断服务不知道机器人有哪些能力，也不知道这些能力在人话里怎么叫。
- 答案只是参考：用不用、门限多少由快脑和 `deploy` 决定；只用于快脑能直接执行的 `normal` 风险能力（ADR-0004 限权）。
- 超时（`deploy` 配）、`busy`、`not_ready`、断开，都按"没有答案"处理：退回关键字/语法，没把握就交慢脑。
- 题目由快脑从能力目录生成；判断服务不需要、也不应该知道机器人有哪些能力。

## 示例

```text
→ {"v":1,"type":"hello","seq":0,"stamp_ns":1,"clock_domain":"monotonic","data":{"protocol":1,"state":{"contract":"judge/1","ready":true,"engine":"intent","model":"laya-rl-agent","limits":{"max_questions":8,"max_options":64,"max_request_bytes":65536,"question_types":["choice","score","yes_no"]}}}}
← {"v":1,"type":"cmd","id":"j-1","name":"ask","args":{"context":"用户说：往前走两米","questions":{"intent":{"type":"choice","instructions":"用户要机器人做哪个动作？","criteria":{"move":"走一段距离","rotate":"原地转向","sit":"坐下","none":"都不是"}}}}}
→ {"v":1,"type":"reply","id":"j-1","ok":true,"code":"ok","message":"","data":{"answers":{"intent":{"type":"choice","choice":"move","probabilities":{"move":0.88,"rotate":0.06,"sit":0.02,"none":0.04},"confidence":0.61}},"latency_ms":120}}
← {"v":1,"type":"cmd","id":"j-2","name":"ask","args":{"context":"用户说：你会跳舞吗？","questions":{"intent":{"type":"vote","instructions":"？","criteria":{"a":"x","b":"y"}}}}}
→ {"v":1,"type":"reply","id":"j-2","ok":false,"code":"unsupported","message":"题型 vote 不支持","data":{}}
```

数值只演示格式。

## 一致性用例

执行器：`omni-agent conformance judge`（[deploy](../../deploy/README.md)「一致性用例」），对任何实现都能跑。

| 编号 | 场景 | 期望 |
|---|---|---|
| JG-1 | 连上 | `hello` 带 `contract: judge/1` 和 `limits`，符合 schema |
| JG-2 | 正常 `ask`，三种题型各一道 | 每道题都有答案，题号和选项顺序一致；概率满足 J-3 |
| JG-3 | 选项数超过 `max_options` | `bad_request` |
| JG-4 | 未知题型 | `unsupported` |
| JG-5 | 同一请求连发两次 | 两次答案相同（误差 ≤ 0.001），说明无状态 |
| JG-6 | 模型加载中 `ask` | `not_ready`；加载完推 `state.changed`，`ready` 为真 |

## 未定

- 超时默认值、排队上限：接 Intent 实测后定（Intent 换输入长度的首调约 370 ms，开 `pad_multiple` 后一道题约 92 ms）。
- 要不要一次请求带多个候选上下文（批量）。
