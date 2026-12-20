# 插件

在 `robot.toml` 中按接口选插件。启动器只读取选中的 `plugin.toml`，把套接字和必要的连接要求交给大脑。大脑不导入插件或厂商 SDK。

| 接口 | provider | 怎么运行 |
|---|---|---|
| `plugins.voice` | [`voicekit`](voicekit/README.md) | 大脑直连已有的 `voicekitd`，检查控制权和收音状态 |
| `plugins.voice` | `direct` | 直连实现[耳朵和嘴契约](../contracts/sense/README.md)的服务，需指定 `socket` |
| `plugins.judge` | [`intent`](intent/README.md) | 通过 Model Zoo 的 `spacemit_intent` 加载指定的本地模型，预热后提供 `judge/1` |
| `plugins.judge` | `direct` | 直连已有的 [`judge/1`](../contracts/judge/README.md) 服务，需指定 `socket` |

```toml
[plugins.voice]
provider = "voicekit"
group = "voicekit"

# 需要本地判断时，填写实际模型目录并取消下列注释。
# [plugins.judge]
# provider = "intent"
# model_dir = "/var/lib/omni-agent/models/laya-multilingual-v1"
# threads = 4
```

`omni-agent check --show` 列出选中的插件和要启动的进程。完整示例见 [deploy](../deploy/README.md)。运动交给本体 runtime。现场技能写在 `[[planner.skills]]`，每一步仍要通过限权和执行器。持续视觉、显示和 MCP 见[路线图](../docs/roadmap.md)。

## 接入一个外部插件

如果服务已实现契约，优先用 `direct` 和绝对路径 `socket`。需要提供默认套接字、要求语音控制角色或由启动器运行独立判断进程时，可以发布自己的 Python 包。

例如，语音提供方在包的 `pyproject.toml` 登记入口点。键是用户选的 `provider`，值是 Python 包名。

```toml
[project.entry-points."omni_agent.plugins"]
acme = "acme_voice"
```

将 `acme_voice/plugin.toml` 作为包数据一起放进 wheel。

```toml
kind = "voice"
socket = "/run/acme/voice.sock"
```

把这个 wheel 安装到启动器所在的虚拟环境。升级时新建的虚拟环境也要安装。将 `robot.toml` 的语音段替换为下面两行，用 `omni-agent check --show` 检查。实际连接时所有语音插件都要在握手中提供控制角色和收音状态。

```toml
[plugins.voice]
provider = "acme"
```

判断插件把 `kind` 写成 `"judge"`，随包提供 `__main__.py`。启动器运行 `python -m <包名> --socket <路径>`，按声明中 `options` 的顺序追加参数，例如 `model_dir` 对应 `--model-dir`。`paths` 中列出的选项必须指向存在的路径。参考 [Intent 声明](intent/plugin.toml)和[判断服务契约](../contracts/judge/README.md)。

`required` 可列出 `options` 中必须填写的参数，见 [Intent 声明](intent/plugin.toml)。

`direct` 是保留名称。启动器只读取选中入口点的声明，同名提供方、契约不匹配和未知配置都会阻止启动。插件包须来自可信来源，判断进程会执行包中的代码。大脑只通过契约和服务通信。新增一类接口需要先定义契约、权限与调用方。
