# 接入机器人应用

应用提供 [body/1](../contracts/body/README.md) 服务和 `robot.toml`。核心通过本机 Unix 套接字发现能力并管理动作。实现可以使用任意语言，无需在大脑中登记机型。

- 先看[接入范围与验收要求](../contracts/README.md)。文字模式下可以只装大脑和本体，语音与判断服务分别选配。
- 在同一个本体套接字上支持并发连接。主连接和停止连接都要主动发送 `hello`，保持机器人标识和启动标识一致。
- 运动输出、租约失效、停止锁存和人工解锁由整机方按[安全契约](../contracts/safety/README.md)落实。部署前用独立的假驱动测试。

## 先看一次交互

在安装了 wheel 的虚拟环境中执行 `python "$VIRTUAL_ENV/share/omni-agent/examples/simulator.py"`。deb 用户执行 `/usr/bin/python3 /usr/share/omni-agent/examples/simulator.py`。输入和预期结果见[本机试用](../README.md#先在电脑上试用)。

[simulator.py](../examples/external_body/simulator.py) 只使用 Python 标准库。它创建私有目录，启动独立的核心进程和文字终端，与核心之间只传递 Unix 套接字上的 JSON。阅读时可以按以下顺序跟踪一次动作。

| 入口 | 实际交互 |
|---|---|
| `serve` 和 `MOVE` | 发送 `hello`，声明本体动作 `move` 对应标准能力 `motion.move_relative` |
| `command` | 接收控制租约申请与续租、状态查询、取消和停止 |
| `submit`、`tick`、`finish` | 校验动作，更新虚拟位置，发送运行中和终态事件 |

模拟器不实现持久锁存、真实制动、人工接管和完整的测试口。整机集成方负责这些功能以及导航、运控和硬件接入。请用自己的假驱动环境做[契约测试](#验证模拟本体)，不要将示例直接改接电机。

## 连接已有服务

从[文字规则](../examples/external_body/text.toml)、[文字加慢脑](../examples/external_body/planner.toml)或[语音配置](../examples/external_body/robot.toml)开始，根据实际设备填写停止来源、服务地址、机器人档案和快脑白名单。快脑白名单只限制直接执行的指令。慢脑提出的动作仍需经过核心限权和本体校验。导航和相机通过 `motion.navigate_place`、`location.get` 和 `camera.*` 接入。标点、地图、ROS 话题和设备参数留在本体侧。

```toml
[runtime]
socket = "/run/visitor-robot/body.sock"
# group = "visitor-robot"
```

此模式省略 `name` 和 `setup`。启动器不创建本体服务单元。开通服务账号的套接字访问权限。使用 VoiceKit 时设置语音控制角色。使用[纯文字交互](../deploy/README.md#纯文字交互)时，要有独立硬件急停或遥控停止，使用 `omni-agent chat` 连接。

在源码根目录校验示例。命令不会连接机器人。默认只启动核心的配置应列出 `core`，需要慢脑时再填写模型参数和密钥。

```bash
PYTHONPATH=deploy:robot_brain/src python3 -m omni_agent check --config examples/external_body/robot.toml --show
```

安装时用 `--config` 导入应用配置，详见[部署说明](../deploy/README.md)。配置检查无法确认实际硬件是否具备声明的停止能力。

## 验证模拟本体

以下 33 项检查使用单独的测试程序 `conformance_target.py`，包含故障注入端口。交互示例 `simulator.py` 只演示一次接入，两者用途不同。在安装了 `spacemit-omni-agent[conformance]` 的虚拟环境中，从源码根目录执行以下命令。

```bash
(
  set -eu
  work=$(mktemp -d /tmp/omni-test.XXXXXXXX)
  trap 'rm -rf "$work"' EXIT
  cp examples/external_body/conformance.toml deploy/tests/conformance_target.py "$work/"
  omni-agent conformance body --strict --profile "$work/conformance.toml" --log-dir "$work/logs"
)
```

该示例覆盖 33 项契约检查。接入自己的服务时，按[测试协议](../contracts/body/testing.md)替换启动、复位命令和测试动作。使用独立的假驱动和临时状态，禁止连接真实的运动设备。测试端口不得暴露到生产环境。真机需要另外核验人工接管、失联、停止和制动。

## 可选的 Python 托管方式

需要启动器管理进程时，可在本体包的 `pyproject.toml` 注册入口点。

```toml
[project.entry-points."omni_agent.runtimes"]
acme = "acme_runtime"
```

将本体包装到运行启动器的 Python 环境，使用 `[runtime] name = "acme"`。启动器通过 `python -m acme_runtime --check --config <文件>` 校验配置并单独启动进程。该模式下套接字路径由启动器分配。使用 deb 时须预先安装系统 Python 可发现的本体包，`enable` 不会调用 pip。

托管模式仅发现 `omni_agent.runtimes` 入口点。重复注册会阻止启动。Go2 使用 unitree-go2 仓库随应用交付的完整配置和外部本体服务。
