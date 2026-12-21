# Omni Agent

Omni Agent connects a shared decision loop to different robots through the _body/1_ protocol. The core handles interruptions, limits and action verification. Each runtime owns its control lease, motion gate and stop latch.

Omni Agent is a reusable Robotics SDK component. A robot application provides its deployment configuration and its own _body/1_ service. Use [local text control](examples/external_body/text.toml) without a speech service, or connect **VoiceKit** for speech capture, ASR, wake words and playback.

## 先在电脑上试用

Linux 和 macOS 均可，使用 Python 3.11 以上。下面的[交互示例](examples/external_body/simulator.py)会启动模拟本体、正式核心和文字终端。无需机器人、ROS、语音服务、模型或密钥。

拿到 wheel 后，在它所在的目录执行以下命令。依赖可从本地缓存或 Python 包源安装。

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install ./spacemit_omni_agent-0.1.0-py3-none-any.whl
python "$VIRTUAL_ENV/share/omni-agent/examples/simulator.py"
```

已装 deb 的机器用普通用户执行 `/usr/bin/python3 /usr/share/omni-agent/examples/simulator.py`，无需启用系统服务。

1. 看到“已连接”后输入 `往前走一米`，等待 `succeeded` 和位置 `1.00 m`。
2. 输入 `往前走两米`，看到 `running` 时输入 `/stop`。模拟本体报告 `canceled halted=True`，核心核对状态后回复“停下了”。
3. 输入 `/quit` 退出。示例会结束子进程，删除临时配置、日志和套接字。

模拟器只实现演示所需的 `body/1` 消息，位置来自虚拟坐标，锁存只保存在内存中。不要连接驱动或用于整机安全验收。

**已有源码**时，也可以在仓库根目录用标准库自动跑完上述两次动作。这个[自测](examples/demo.py)直接调用核心，额外检查动作结果为 `succeeded verified`。

```bash
python3 -I -S examples/demo.py
```

## 独立接入自己的机器人

机器人应用负责提供 [body/1 服务](runtimes/README.md)。接入新机型只需要该服务和一份应用配置，无需修改 `deploy/`、注册机型或重新编译 Omni Agent。下面三份配置与安装包的 `simulator.py` 放在一起。

| 使用方式 | 复制为应用的 `robot.toml` | 需要准备 |
|---|---|---|
| 文字规则指令 | [text.toml](examples/external_body/text.toml) | 本体套接字、快脑白名单、独立停止装置 |
| 文字和慢脑 | [planner.toml](examples/external_body/planner.toml) | 另加模型地址、模型名、上下文窗口和 `LLM_API_KEY` |
| 语音 | [robot.toml](examples/external_body/robot.toml) | 另加 VoiceKit 设备服务和控制权限，可追加慢脑配置 |

先填写 `runtime.socket` 的绝对路径。若套接字归其他用户，核对目录和套接字权限，按需填写 `runtime.group`。按本体握手报告的 `capability_id` 修改 `[core.fast.judge_labels]`。例如本体上报 `move_relative` 时，把 `body:move` 改成 `body:move_relative`。

按实际设备将 `stop_sources` 设为硬件急停 `["estop"]` 或遥控停止 `["remote"]`。文字模式没有唤醒即停，接真机前须独立验证停止装置。`check` 只做配置校验。

用上面安装 wheel 的虚拟环境，准备好自己的 `robot.toml` 后，以有套接字访问权限的用户启动文字核心。

```bash
omni-agent --root "$HOME/.omni-agent" check --config ./robot.toml --show
omni-agent --root "$HOME/.omni-agent" run core --config ./robot.toml
```

同一用户在另一个终端激活虚拟环境，运行 `omni-agent --root "$HOME/.omni-agent" chat`。未连接文字终端时，核心禁止提交运动。启用慢脑还需要单独启动 planner，详见[慢脑配置](deploy/README.md#接入慢脑)和[系统服务](deploy/README.md#本地-deb)。

## Robotics 工作区

| 项目 | 路径 | 用途 |
|---|---|---|
| Omni Agent | `components/omni_agent`（组件布局）或 `application/native/omni_agent`（迁移前的布局） | 生成 `spacemit-omni-agent`，提供大脑、启动器和协议 |
| VoiceKit | `components/voice_kit` | 独立提供语音服务，通过 [VoiceKit 插件](plugins/voicekit/README.md) 连接 |
| 机器人应用 | `application/` | 提供本体服务、设备参数和应用配置。通过 `body/1` 声明实际可用的动作、视角和位置 |

可独立构建和测试。新机型无需改动核心或登记型号。应用提供[完整 TOML](examples/external_body/robot.toml)，由应用启动本体服务，Omni Agent 连接其 Unix 套接字。导航、标点、相机采集和运动安全由本体管理。角色、应答篇幅、默认取图视角和巡检技能由部署配置决定。

在源码目录用 Python 3.11 以上检查示例，无需启动机器人或模型服务。

```bash
PYTHONPATH=deploy:robot_brain/src python3 -m omni_agent check --config examples/external_body/robot.toml --show
```

详见[第三方接入与模拟一致性测试](runtimes/README.md)和[应用配置安装](deploy/README.md)。

## 构建与装机

默认执行 `./build.sh` 生成 Python wheel。Debian 设备可以使用 `./build.sh deb` 生成的 `spacemit-omni-agent_*_all.deb`，两个包使用同一套 Python 入口和协议。SDK 默认仍构建 wheel。

安装 deb 不会启用或启动服务。按[装机说明](deploy/README.md#本地-deb)准备应用配置和停止保障，执行 `omni-agent enable` 通过校验后，按配置启用开机自启。当前启动需要单独执行 `systemctl start omni-agent.target`。

## 快速了解

- 开发本体、语音服务或意图引擎时，从[接入规范](contracts/README.md)选择需要实现的接口。
- 理解进程分工、动作抢占和控制权时，阅读[架构与设计决策](docs/architecture/README.md)。
- 集成实际设备前，请先读[停止与控制权契约](contracts/safety/README.md)和[部署说明](deploy/README.md)。

| 目录 | 职责 |
|---|---|
| `robot_brain/` | 核心：`brain-core`（仲裁器、快脑、限权、执行器、能力目录、记忆、表达、感官端口）和 `brain-planner`（慢脑） |
| `contracts/` | 接入标准：信封、本体契约 `body/1`、感官契约、判断服务契约、安全标准，带一致性用例，单独定版本；只有规范，不提供实现代码 |
| [`plugins/`](plugins/README.md) | VoiceKit 直连语音总线。可选的 Intent 判断服务在独立进程运行 |
| `deploy/` | `omni-agent` 启动器、配置校验、契约测试和系统服务启用命令 |
| `debian/` | deb 元数据、系统账号、目录权限和 systemd 单元 |
| [docs/architecture/](docs/architecture/README.md) | 架构图、设计决策和维护边界 |
| [docs/roadmap.md](docs/roadmap.md) | 规划中的能力及接口草案 |
| [runtimes/](runtimes/README.md) | 本体服务接入、模拟测试和安全要求 |

[接口版本](contracts/README.md#版本与兼容性)独立于安装包版本。本版服务通过本机 Unix 套接字通信。

`robot_brain`、插件和本体 runtime 通过 `contracts` 通信。启动器按 [robot.toml](deploy/README.md) 选择插件，不扫描目录执行代码。运动统一由执行器提交给 runtime。现场技能写在 `[[planner.skills]]`，每一步仍要通过限权。

应用管理的本体服务只需配置套接字。需要启动器托管本体时，用 Python 入口点 `omni_agent.runtimes` 注册。语音和判断服务通过 `omni_agent.plugins` 注册。详见[插件开发](plugins/README.md)和[路线图](docs/roadmap.md)。

## 架构图

![一台机器人上的组成](docs/architecture/overview.svg)

另有大脑内部一张（慢脑进程；核心的决策、约束、出口、状态和连接），见 [docs/architecture](docs/architecture/README.md)。

## 开发与测试

核心和启动器的测试可独立运行。下面的命令在当前 Python 虚拟环境中安装测试依赖。

```bash
python3 -m pip install '.[vision,conformance]'
PYTHONPATH=robot_brain/src python3 -m unittest discover -s robot_brain/tests
PYTHONPATH=deploy:robot_brain/src python3 -m unittest discover -s deploy/tests
```

构建 wheel 可以运行 `./build.sh`。独立构建将文件放在 `dist/`，Robotics SDK 构建放在 `$PREFIX/share/omni-agent/wheels/`。需要 Python 3.11 以上和 uv，或 Python build 与 Hatchling 1.27 以上。

运行模拟演示无需安装其他项目。接入本体时请参阅[本体接入说明](runtimes/README.md)和[部署步骤](deploy/README.md)。

## License

[Apache License 2.0](LICENSE) · [NOTICE](NOTICE). Runtime repositories and external services carry their own license terms.
