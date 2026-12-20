# contracts/sense

感官契约，0.1.0 草案：大脑和感官组件之间的消息。决策见 [ADR-0003](../../docs/adr/0003-感官接入与MCP工具.md)。

传输、信封、通用义务、通用错误码和引用见 [contracts/envelope](../envelope/README.md)，本文只写感官特有的部分。

组件按契约直连大脑。例如 [VoiceKit](../../plugins/voicekit/README.md) 直接提供耳朵和嘴。若需要转换 ROS、V4L2、MCP 或 HTTP 消息，转换逻辑放在对应插件中，由 `deploy` 选择。

| 文件 | 内容 | 状态 |
|---|---|---|
| [ears.md](ears.md) | 耳朵：唤醒、断句、识别、打断、收音存活 | 草案 |
| [mouth.md](mouth.md) | 嘴：播报、取消、播报事件 | 草案；`play` 待定 |
| [eyes.md](eyes.md) | 眼睛 | 只有原则，词表待定 |
| [display.md](display.md) | 显示：表情、文字、图片 | 草案 |
| [schema/](schema/) | JSON Schema：耳朵、嘴、显示（用法见 [contracts](../README.md#用-schema-校验)） | 草案 |

## 感官特有的义务

| 编号 | 义务 |
|---|---|
| SN-1 | 感官通道不承载运动控制和停止；会让机器人动的走本体契约（[ADR-0003](../../docs/adr/0003-感官接入与MCP工具.md) 第 9 条） |

## 一致性用例

通用用例 EN-1～EN-6 见 [contracts/envelope](../envelope/README.md)，耳朵的 SE-1～SE-5 见 [ears.md](ears.md)，嘴的 SM-1～SM-3 见 [mouth.md](mouth.md)，显示的 SD-1～SD-7 见 [display.md](display.md)。

## 未定

- 文字通道：文字输入（App、屏幕）走事件，文字输出走指令，形态同耳朵和嘴；词表待定。
- 眼睛的词表；嘴的 `play`。
