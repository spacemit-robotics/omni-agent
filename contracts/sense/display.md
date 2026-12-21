# 显示（设计草案）

> 尚未接入核心，不属于本版服务验收项。当前支持范围见[接入规范](../README.md)，规划见[路线图](../../docs/roadmap.md)。 草案格式见 [display.json](schema/display.json)。

## 范围

- 只在大脑驱动屏幕时用。机器人自己处理表情、不经大脑的，不需要实现。
- 谁拥有屏幕谁实现：runtime 或厂商显示服务直接说本契约，不说的可由[显示插件](../../docs/roadmap.md)转换。
- 只规定表达什么（大脑状态、表情、文字、图片），不规定怎么画。
- 视频推流（RTSP 等）和大脑无关，不在本契约内。

## 显示面

提供方在 `status` 里声明，大脑只按显示面寻址：

| kind | 例子 | 说明 |
|---|---|---|
| `expression` | `face` | 表情面。双屏也是一个 `face`，两块屏怎么配合由提供方决定 |
| `content` | `panel` | 内容面：文字、图片；可选 |

## 驱动方

| 编号 | 义务（提供方） |
|---|---|
| D-1 | 同一时刻只有一个驱动方：第一个发显示指令（`state`、`express`、`show`、`clear`）的连接成为驱动方；其他连接发显示指令回 `busy`。`status` 谁都能查 |
| D-2 | 发现驱动方断开后立即释放：清掉内容面上的内容，回到提供方自己的自动表情（没有自动逻辑的显示 `neutral`）；之后下一个发显示指令的连接成为驱动方 |
| D-3 | 有驱动方期间，提供方自己的自动表情逻辑让位，不和驱动方抢屏 |

## 指令

| 指令 | args | 回复 data | 说明 |
|---|---|---|---|
| `state` | `state` | — | 大脑状态一变就发；提供方把每个状态映射成默认表情 |
| `express` | `name`、`duration_ms`（可选） | `expression_id`、`shown` | 显式表情，见下 |
| `show` | `surface`、`text` 或 `image`（二选一，`image` 是引用）、`duration_ms`（可选） | — | 在内容面上显示；不带 `duration_ms` 就一直显示到被替换或 `clear` |
| `clear` | `surface`（可选，缺省全部） | — | 清内容面；对表情面则结束当前显式表情 |
| `status` | — | `surfaces`、`expressions`、`max_text`、`image_formats`、`driven`、`state`、`expression` | 随时可用，谁都能查 |

错误：

| 情况 | code |
|---|---|
| 不是驱动方却发显示指令 | `busy` |
| 表情名匹配不上、显示面不存在或类型不对、图片格式不支持 | `unsupported` |
| `text` 超过 `max_text`、`text` 和 `image` 同时有或都没有、`state` 不在取值里 | `bad_request` |

## 状态和表情

`state` 取值：`idle`、`listening`、`thinking`、`speaking`、`acting`、`error`、`sleeping`。每个状态显示什么默认表情，由提供方决定。

显式表情（`express`）：

- 盖过当前状态的默认表情，到 `duration_ms` 后结束，回到当前状态的默认表情；不带 `duration_ms` 时长度由提供方定。
- 显式表情期间状态变了，不打断它，结束后显示新状态的默认表情。
- 新的 `express` 打断旧的；对表情面 `clear` 也会结束它。被打断的发 `expression.end`（`interrupted`）。

表情名：

- 建议核心集：`neutral`、`happy`、`sad`、`surprised`、`thinking`、`listening`、`speaking`、`sleepy`。提供方支持的名字在 `status` 的 `expressions` 里列出。
- 提供方可以用自己的办法匹配名字（包括模糊匹配），回复里 `shown` 写实际显示的表情；完全匹配不上回 `unsupported`，大脑退回 `neutral`。

| 事件 | data | 时机 |
|---|---|---|
| `expression.start` | `expression_id`、`shown` | 显式表情开始 |
| `expression.end` | `expression_id`、`status`（`completed` / `interrupted`） | 显式表情结束 |

## 和其他通道配合

- 和语音同步：大脑收到嘴的 `turn.start` 就发 `state: speaking`，`turn.end` 后切回。跟着音量动嘴型不在本契约内，提供方能拿到音频可以自己做。
- 带动作的组合表演（例如摇尾巴 + 开心 + 笑声）会让机器人动，是 runtime 的能力；不带动作的（开心 + 笑声）由大脑并行给显示和嘴发指令。

## 示例

```text
← {"v":1,"type":"cmd","id":"d-1","name":"state","args":{"state":"listening"}}
→ {"v":1,"type":"reply","id":"d-1","ok":true,"code":"ok","message":"","data":{}}
← {"v":1,"type":"cmd","id":"d-2","name":"express","args":{"name":"开心","duration_ms":3000}}
→ {"v":1,"type":"reply","id":"d-2","ok":true,"code":"ok","message":"","data":{"expression_id":12,"shown":"happy"}}
→ {"v":1,"type":"event","name":"expression.start","seq":7,"stamp_ns":1,"clock_domain":"monotonic","data":{"expression_id":12,"shown":"happy"}}
→ {"v":1,"type":"event","name":"expression.end","seq":8,"stamp_ns":2,"clock_domain":"monotonic","data":{"expression_id":12,"status":"completed"}}
← {"v":1,"type":"cmd","id":"d-3","name":"show","args":{"surface":"panel","text":"已到达会议室","duration_ms":5000}}
← {"v":1,"type":"cmd","id":"d-4","name":"status"}
→ {"v":1,"type":"reply","id":"d-4","ok":true,"code":"ok","message":"","data":{"surfaces":[{"id":"face","kind":"expression"},{"id":"panel","kind":"content"}],"expressions":["neutral","happy","sad","surprised","thinking","listening","speaking","sleepy","wink"],"max_text":64,"image_formats":["png","jpeg"],"driven":true,"state":"listening","expression":"listening"}}
```

第三行用中文名"开心"，提供方模糊匹配到 `happy`，`shown` 告诉大脑实际显示的是什么。

## 一致性用例

| 编号 | 场景 | 期望 |
|---|---|---|
| SD-1 | 查 `status` | 声明了显示面、表情名、`max_text`、`image_formats` |
| SD-2 | `express` 带 `duration_ms` | 先 `expression.start`，到时 `expression.end`（`completed`），`status.expression` 回到当前状态的默认表情 |
| SD-3 | `express` 进行中再发一个 | 旧的收到 `expression.end`（`interrupted`） |
| SD-4 | 发一个匹配不上的表情名 | `ok=false`，`code=unsupported` |
| SD-5 | A 已在驱动，B 发显示指令 | B 收到 `busy`；B 查 `status` 正常 |
| SD-6 | 驱动方 A 断开 | `status.driven=false`，内容面已清空，表情回到提供方自动逻辑；之后 B 能成为驱动方 |
| SD-7 | `show` 的文字超过 `max_text` | `ok=false`，`code=bad_request` |

## 未定

- 从收到指令到屏幕变化的时延上限：要实测后定。
- 跨机时多久判定驱动方断开：跟 README 里的 WebSocket 心跳一起定。
