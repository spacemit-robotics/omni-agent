# 语音输入

服务端遵循[信封 v1](../envelope/README.md)和[语音控制握手](README.md#控制连接)，消息格式见 [ears.json](schema/ears.json)。同一条连接也提供[播报](mouth.md)。

控制连接建立后自动订阅事件。`hello.data.state` 和 `status` 回复都要包含 `role`、`hearing`、`wake_id` 及播报状态。角色按实际授权报告，只有 `controller` 能承担大脑的语音控制通道。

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
| `kws` | 本机关键词唤醒（说唤醒词） | 优先取消动作并核实结果，见[停止流程](../../docs/architecture/README.md#控制权和停止) |
| `hid` | 唤醒按键：机身按钮、遥控或手机上的唤醒键 | 同上 |
| `bus` | 订阅方自己发 `wake` 指令引起的 | 不停 |

大脑收到别的值不当安全停止，记错误日志。

## 收音存活

连接还在不等于听得见：USB 声卡复位后采集流可能静默停住，进程和连接都还在，唤醒词再也触发不了。所以提供方要盯着采集，太久没有音频（建议 1 s）就发 `hearing`（`ok=false`），恢复了发 `ok=true`；`hello` 的 `state` 和 `status`（见[嘴](mouth.md)）的回复里也带 `hearing`。

大脑把 `ok=false` 当作和断开一样：唤醒即停这条路断了，不能动，正在动的取消。

`hearing` 必须是布尔值。只允许播报的客户端也可能收到收音事件，不能据此认定具有控制权限。

## 一致性用例

| 编号 | 场景 | 期望 |
|---|---|---|
| SE-1 | 说唤醒词 | `wake.source=kws` |
| SE-2 | 按唤醒键 | `wake.source=hid` |
| SE-3 | 控制方发 `wake` 指令 | 支持时 `wake.source=bus`，不支持时回复 `unsupported` |
| SE-4 | 播报中唤醒 | `wake.interrupted=true`，并有 `barge_in`（`by=wake`） |
| SE-5 | 采集停了（拔掉麦克风、声卡复位） | 几秒内发 `hearing`（`ok=false`）；之后的 `hello` 和 `status` 里 `hearing=false`，直到恢复 |
