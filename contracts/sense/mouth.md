# 嘴

感官契约的一部分，0.1.0 草案。传输、信封和通用义务见 [contracts/envelope](../envelope/README.md)。字段和语义以本文为准，消息格式见 [schema/mouth.json](schema/mouth.json)；提供方可以多发字段，大脑忽略不认识的。

| 指令 | args | 回复 data | 说明 |
|---|---|---|---|
| `say` | `text`（非空；提供方可以设长度上限，超了回 `bad_request`） | `turn_id` | 播报一轮。正在播报时回 `busy`，还没准备好回 `not_ready`；要插话先 `cancel` 再等 `turn.end` |
| `cancel` | — | `cancelled`（有没有停下一轮） | 只停当前这一轮播报，没有别的作用（SM-2） |
| `status` | — | `ready`、`turn_id`（0 = 没在播） | 随时可用 |

`hello` 的 `state` 带 `status` 回复的这些字段；同一条连接也是耳朵时，还带耳朵的字段。

| 事件 | data | 时机 |
|---|---|---|
| `turn.start` / `turn.end` | `turn_id`、`kind`、`text` / `status`（`completed` / `interrupted` / `failed`） | 播报开始 / 结束 |

唤醒时由提供方打断正在播的一轮（[耳朵](ears.md) SE-4），大脑只清自己排队的话，不再为这一轮发 `cancel`。大脑仍会发 `cancel` 的情况：唤醒不经过这个提供方（命令行、别的按键）；`say` 的回复晚于唤醒到、唤醒时这一轮还没开播（提供方没打断它）。

## 一致性用例

| 编号 | 场景 | 期望 |
|---|---|---|
| SM-1 | 播报中发 `cancel` | 回 `cancelled=true`；这一轮 `turn.end`（`status=interrupted`） |
| SM-2 | 没有播报时发 `cancel`，包括唤醒提示音正在放的时候 | 回 `cancelled=false`，别的都不受影响：提示音照放，正在进行和随后的识别照常 |
| SM-3 | 播报中发 `say` | 回 `busy`，正在播的这一轮不受影响 |

## 待定

- `play`：按名字或引用播放音效（笑声、提示音）。
