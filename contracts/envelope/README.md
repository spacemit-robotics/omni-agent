# contracts/envelope

信封 v1：感官契约、本体契约、判断服务契约、大脑核心和慢脑之间都用这一套消息格式，以本文和 [envelope.json](envelope.json) 为准。

## 传输

| 场景 | 传输 | 要求 |
|---|---|---|
| 同一台机器 | Unix 域流套接字，每行一个 JSON（UTF-8，`\n` 结尾） | 权限 0600（只有同一用户的进程能连），或 0660 加 `deploy` 指定的组（只有这个组里的进程能连）；其他用户都不能连 |
| 跨机器 | WebSocket，每个文本帧一条 JSON | 必须鉴权；令牌放 `deploy` 的站点数据，不进 git |

两种传输的消息完全相同。提供方（组件、runtime）是服务端，套接字路径或地址由 `deploy` 配。

## 消息

`→` 提供方发给连接方，`←` 连接方发给提供方：

```text
→ {"v":1,"type":"hello","seq":41,"stamp_ns":…,"clock_domain":"monotonic","data":{"protocol":1,"state":{…}}}
→ {"v":1,"type":"event","name":"wake","seq":42,"stamp_ns":…,"clock_domain":"monotonic","data":{…}}
← {"v":1,"type":"cmd","id":"c-1","name":"say","args":{"text":"你好"}}
→ {"v":1,"type":"reply","id":"c-1","ok":true,"code":"ok","message":"","data":{"turn_id":7}}
```

双向都能发 `cmd`（例如慢脑向大脑核心查记忆）；提供方之外的一方发 `cmd` 时，回复方式相同。

| 编号 | 提供方义务 |
|---|---|
| E-1 | 连上先发 `hello`：`seq` 是此前最后一个事件的序号，`state` 是当前状态快照 |
| E-2 | 事件 `seq` 逐个加 1、不缺号。连接方发现跳号就当连接已坏，重连 |
| E-3 | `stamp_ns` 必须带 `clock_domain`。本机用 `monotonic`；跨机时两边时钟不可比，连接方只按收到的时刻排序 |
| E-4 | `cmd` 和 `reply` 用 `id` 对应；指令引起的事件可以先于回复到达，用业务 id（例如 `turn_id`、`action_key`）对应 |
| E-5 | 某个连接积压超过上限就断开它，不阻塞自己、不在中途丢事件；重连后从 `hello` 重新开始 |
| E-6 | 未知字段忽略；不兼容的改动升 `v` |
| E-7 | 图像、音频不内联，传引用（见下） |
| E-8 | 拒绝码只用于确实没执行的情况；执行到一半出错回 `internal`，不能回拒绝码。往下游发了命令却等不到回复（例如 ROS 服务超时），也不知道执行没有：不能当拒绝，要么接下来按实际状况结束，要么回 `internal` |

## 错误码

`reply.code` 是字符串，成功为 `ok`。通用码各契约共用：

| code | 含义 |
|---|---|
| `bad_request` | 消息或参数不合法 |
| `busy` | 正忙，稍后再试 |
| `not_ready` | 还没准备好（例如模型在加载） |
| `unsupported` | 不认识的指令，或不支持的取值 |
| `internal` | 提供方内部错误 |

各契约在自己的文档里列专用码（例如本体契约的 `stop_latched`、`stale_epoch`）。

指令的结果分三种：

| 情况 | 含义 | 调用方 |
|---|---|---|
| `ok=true` | 执行了，或已受理（结果按各契约的事件回来） | — |
| `ok=false`，`internal` 以外的码 | 拒绝，没有执行（E-8） | 按原因处理（例如 `busy` 稍后再试） |
| `ok=false` 且 `internal`；或等不到回复（超时、断开） | 结果未知，可能执行了一部分 | 先查状态（例如本体契约的 `action.get`）；有副作用的指令只能用同一个幂等 key 原样重发（例如 `action_key`），不能换 key 重发 |

## 引用

图像、音频这类大块数据用引用对象传：

| kind | 字段 | 用于 |
|---|---|---|
| `file` | `path` | 本机，编码后的文件（PNG、JPEG、WAV 等） |
| `url` | `url` | 跨机 |

共享内存引用（零拷贝）待定。

## 一致性用例（通用）

用例从外部连提供方驱动。本体契约的提供方（runtime）用 `omni-agent conformance body` 跑 EN-1～EN-5（[deploy](../../deploy/README.md)「一致性用例」）；EN-6 跨机才有；判断服务的提供方用 `omni-agent conformance judge` 跑 JG-1～6；其他契约的执行器待补。各契约自己的用例见各自文档。

| 编号 | 场景 | 期望 |
|---|---|---|
| EN-1 | 连上 | 第一条是 `hello` |
| EN-2 | 连续触发事件 | `seq` 不缺号 |
| EN-3 | 某个连接不读 | 超过上限被断开，提供方和其他连接不受影响；重连先收到 `hello` |
| EN-4 | 发未知指令 | `ok=false`，`code=unsupported` |
| EN-5 | 消息里带未知字段 | 被忽略，照常处理 |
| EN-6 | 跨机连接不带令牌 | 被拒 |

## 未定

- 积压上限和最大连接数。
- 跨机 WebSocket 的心跳间隔和断开判定时间。
