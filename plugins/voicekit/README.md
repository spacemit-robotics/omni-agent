# VoiceKit

VoiceKit 已实现[耳朵和嘴契约](../../contracts/sense/README.md)。插件只有一份[声明](plugin.toml)，不启动进程。唤醒、识别、播报和音频设备都由 `voicekitd` 管理。

```toml
[plugins.voice]
provider = "voicekit"
group = "voicekit"                  # 与服务端套接字属组一致
# socket = "/run/voicekit/voice.sock"  # 默认值，路径不同时再写
```

服务端在 `users` 中给运行大脑的用户（默认 `omni-agent`）分配 `controller`。组权限只决定能否打开 `voice.sock`，控制角色决定能否收到唤醒并打断播报。语音总线用 `voice.sock`，推理 API 用的 `api.sock` 没有这组事件。

`omni-agent check` 只检查配置。连接时，大脑要求 `hello.data.state.role` 为 `controller` 且 `hearing` 为布尔值。权限不符或字段无效时断开重试。收音中断或连接断开会取消正在执行的运动、阻止新运动，恢复后才解除这项限制。

VoiceKit 的默认 `local.json` 只开放推理接口。启用语音交互时参考 `/usr/share/voicekit/robot.json`，检查模型、录音设备和用户授权后合并到 `/etc/voicekit/voicekit.json`。先使用 `sudo -u voicekit voicekitd --check --config /etc/voicekit/voicekit.json` 检查。下面是账号和组配置片段。

```json
{
  "group": "voicekit",
  "users": {"omni-agent": "controller"}
}
```

如果原有示例使用其他账号，请按实际运行 `omni-agent-core` 的系统用户调整。仅连接推理 API 无法接收唤醒和打断事件。

自有语音服务可以用 `direct` 指定套接字，握手时同样必须报告控制角色和收音状态。
