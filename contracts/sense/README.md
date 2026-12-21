# 语音服务接入

核心通过一个本机 Unix 套接字同时接收[语音输入](ears.md)和控制[播报](mouth.md)。可以使用 [VoiceKit](../../plugins/voicekit/README.md)，也可在 `[plugins.voice]` 中选择 `provider = "direct"` 并填入已有服务的 `socket`。

## 控制连接

服务端按[信封 v1](../envelope/README.md)发送 `hello`。下面的示例是一行完整消息。

```json
{"v":1,"type":"hello","seq":0,"stamp_ns":1,"clock_domain":"monotonic","data":{"protocol":1,"state":{"role":"controller","hearing":true,"wake_id":0,"ready":true,"turn_id":0}}}
```

`hello.data.state` 和 `status` 的回复同时满足 [ears.json](schema/ears.json) 和 [mouth.json](schema/mouth.json)。

| 字段 | 语义 |
|---|---|
| `role` | 对端授予此连接的角色。大脑需要 `controller`，仅能播报或旁听的连接不可用于控制 |
| `hearing` | 布尔值，反映实际收音状态。`false` 时保留连接，核心禁止运动并处理正在执行的运动 |
| `wake_id` | 当前唤醒会话编号，没有会话时为 0 |
| `ready` | 播报端是否可用，与麦克风收音状态分开报告 |
| `turn_id` | 当前播报轮次，没有播报时为 0 |

握手缺少控制角色、角色不匹配或 `hearing` 不是布尔值时，核心断开并重试。服务端可给其他客户端授予观察角色，此处的 Schema 专用于大脑的控制连接。

## 事件和权限

- 收到本地唤醒词或唤醒按键时，分别上报 `kws` 或 `hid`。通过总线命令触发的唤醒用 `bus`。核心区分这些来源来处理打断。
- 收音中断和恢复时主动发送 `hearing` 事件。识别结果保留对应的 `wake_id` 和过滤标记。
- 播报通过 `say`、`cancel` 和 `turn.*` 协作。语音服务需要关闭独立的对话应答，避免和核心重复回答。
- SN-1 语音通道只传交互事件和播报请求。核心经 [body/1](../body/README.md) 发出运动与停止命令，语音服务不直接控制本体。

## 验收

先校验握手和各条消息，再按[输入用例 SE-1 至 SE-5](ears.md#一致性用例)和[播报用例 SM-1 至 SM-3](mouth.md#一致性用例)逐项验证。额外检查错误角色、收音丢失、断线重连和事件跳号。当前没有独立的语音一致性测试命令。

本地文字终端见[纯文字交互](../../deploy/README.md#纯文字交互)。按需取图见[本体接口](../body/README.md#取图)。连续感知和显示属于[未来设计](../../docs/roadmap.md)，接入语音无需实现。
