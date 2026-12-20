# 耳朵

感官契约的一部分，0.1.0 草案。传输、信封和通用义务见 [contracts/envelope](../envelope/README.md)。字段和语义以本文为准，消息格式见 [schema/ears.json](schema/ears.json)；提供方可以多发字段，大脑忽略不认识的。任何语音前端实现了本文和[嘴](mouth.md)就能直连大脑。

连上即订阅，没有订阅指令；所有事件推给每个连接。`hello` 的 `state` 带 `wake_id`（当前唤醒会话，0 = 没有）和 `hearing`（见下文收音存活）。同一条连接也是嘴时，`state` 同时带嘴的字段。

| 指令 | args | 回复 data | 说明 |
|---|---|---|---|
| `status` | — | 同 `hello` 的 `state` | 随时可用 |
| `wake` | — | — | 可选：订阅方要求唤醒，效果同说唤醒词，引起的 `wake` 事件 `source=bus`（不停）。不支持回 `unsupported` |

| 事件 | data | 时机 |
|---|---|---|
| `wake` | `wake_id`、`source`（取值见下）、`interrupted` | 唤醒被接手时 |
| `listening.start` | `wake_id` | 开始一段语音 |
| `listening.end` | `wake_id`、`duration_ms`、`enqueued`、`doa_deg`（可选，声源方向） | 一段语音说完 |
| `asr.final` | `text`、`raw_text`、`wake_id`、`speaker`（声纹，空 = 未识别）、`dropped`（可选，被丢弃的原因）、`speech_start_ns`（可选，这段话开口的时刻，和 `stamp_ns` 同一个时钟） | 一段识别结束 |
| `barge_in` | `by`（`wake` / `voice` / `bus`）、`turn_id` | 播报中被打断 |
| `hearing` | `ok`；停了时可带 `reason`、`silent_ms` | 收音停了 / 又有了，见下 |

大脑的用法：

- `asr.final` 的 `text` 是指令文本（已去掉唤醒词）；带 `dropped` 的忽略。
- `speaker` 用于人物记忆和多人指令归属。
- `wake_id` 说明这段话属于哪次唤醒：提供方在自己的命令窗口内开口的段带这次唤醒的 `wake_id`，窗口外的段带 0。大脑只把带最近一次 `kws` / `hid` 唤醒的 `wake_id`、而且唤醒后不久开口的段当指令（大脑按自己的唤醒窗口再判一次，不全靠提供方）。
- `speech_start_ns` 和 `wake` 事件的 `stamp_ns` 比，判断是不是唤醒后不久开口的（唤醒窗口）；和播报的 `turn.start` / `turn.end` 比，判断是不是机器人刚说完时开口的（追问窗口）。不给时大脑用自己收到识别结果的时刻判断，更严，所以提供方应当给。

## 唤醒来源

`wake.source` 只有三个值。大脑靠它区分安全停止和自己发的唤醒，所以提供方不能自造新值：别的语音前端把关键词唤醒报成 `kws`，把任何唤醒按键报成 `hid`。

| `source` | 含义 | 大脑 |
|---|---|---|
| `kws` | 本机关键词唤醒（说唤醒词） | 安全停止：取消动作并核实停下（[ADR-0004](../../docs/adr/0004-大脑内部结构.md) 仲裁器第 1 条） |
| `hid` | 唤醒按键：机身按钮、遥控或手机上的唤醒键 | 同上 |
| `bus` | 订阅方自己发 `wake` 指令引起的 | 不停 |

大脑收到别的值不当安全停止，记错误日志。

## 收音存活

连接还在不等于听得见：USB 声卡复位后采集流可能静默停住，进程和连接都还在，唤醒词再也触发不了。所以提供方要盯着采集，太久没有音频（建议 1 s）就发 `hearing`（`ok=false`），恢复了发 `ok=true`；`hello` 的 `state` 和 `status`（见[嘴](mouth.md)）的回复里也带 `hearing`。

大脑把 `ok=false` 当作和断开一样：唤醒即停这条路断了，不能动，正在动的取消（[ADR-0004](../../docs/adr/0004-大脑内部结构.md) 2026-10-21 补充）。

所有语音服务都必须在 `hello.data.state` 报告 `role = "controller"` 和布尔值 `hearing`。只允许播报的客户端也可能收到收音事件，不能据此认定能够通过唤醒叫停。

## 一致性用例

| 编号 | 场景 | 期望 |
|---|---|---|
| SE-1 | 说唤醒词 | `wake.source=kws` |
| SE-2 | 按唤醒键 | `wake.source=hid` |
| SE-3 | 订阅方发 `wake` 指令 | `wake.source=bus` |
| SE-4 | 播报中唤醒 | `wake.interrupted=true`，并有 `barge_in`（`by=wake`） |
| SE-5 | 采集停了（拔掉麦克风、声卡复位） | 几秒内发 `hearing`（`ok=false`）；之后的 `hello` 和 `status` 里 `hearing=false`，直到恢复 |
