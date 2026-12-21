# robot_brain 开发指南

接入新机器人请从[本体接入](../runtimes/README.md)开始。这里介绍核心和规划进程的源码入口。设计取舍见[架构与设计决策](../docs/architecture/README.md)。

## 从一条指令跟到动作结果

`brain-core` 在 [core.py](src/robot_brain/core.py) 的 `build()` 中组装组件。`brain-planner` 按需启动，通过本机套接字向核心提议步骤。两个进程的[内部消息](schema/planner.json)由本仓库维护。

| 要追踪的问题 | 从哪里开始 |
|---|---|
| 文字、唤醒或转写是否进入核心 | [senses](src/robot_brain/senses/) 处理输入，[arbiter/inbox.py](src/robot_brain/arbiter/inbox.py) 接收事件 |
| 走快脑还是请求规划 | [arbiter](src/robot_brain/arbiter/) 管理打断、当前请求和任务，[fast](src/robot_brain/fast/) 组合规则、语法和可选判断服务 |
| 机器人能做什么、用户能否发起 | [catalog](src/robot_brain/catalog/) 读取本体能力，[authority](src/robot_brain/authority/) 检查来源和风险 |
| 为什么没有执行或停下来 | [executor](src/robot_brain/executor/) 管理动作，[body](src/robot_brain/body/) 管理双连接、状态和租约，[envelope](src/robot_brain/envelope/) 处理消息 |
| 用户听到了什么、下一轮保留什么 | [expression](src/robot_brain/expression/) 输出反馈，[tasks](src/robot_brain/tasks/) 跟踪任务，[memory](src/robot_brain/memory/) 保存记录 |

规划进程的 [harness.py](src/robot_brain/planner/harness.py) 负责工具循环和结束条件。`prompt.py` 与 `tools.py` 决定模型可见的指令和工具，`model.py` 连接模型服务。排查历史消息时，从 `log.py` 的会话记录、`context.py` 的上下文构造和 `compaction.py` 的压缩逻辑依次查看。

## 本地调试

下面的命令在 `robot_brain/` 下执行。先按[开发与测试](../README.md#开发与测试)安装依赖。单元测试使用假本体和脚本模型，无需连接设备。

```bash
PYTHONPATH=src python3 -m unittest discover -s tests
```

- [test_core.py](tests/test_core.py) 通过 Unix 套接字覆盖指令、抢占和结果处理。
- [test_body_link.py](tests/test_body_link.py) 检查连接、握手和租约。[test_envelope.py](tests/test_envelope.py) 检查消息顺序。
- [test_contract_schemas.py](tests/test_contract_schemas.py) 校验协议样例。第三方服务另需执行[一致性用例](../deploy/README.md#一致性用例)。

通常由[启动器](../deploy/README.md)从应用的 `robot.toml` 生成进程配置。已有相应 JSON 文件时，可以单独检查或调试进程。请仅在隔离测试环境中使用下面的启动命令。

```bash
PYTHONPATH=src python3 -m robot_brain.core --check --config core.json
PYTHONPATH=src python3 -m robot_brain.planner --check --config planner.json

# 在不同终端运行。启用慢脑时，先配置模型服务和密钥。
PYTHONPATH=src python3 -m robot_brain.planner --config planner.json
PYTHONPATH=src python3 -m robot_brain.core --config core.json --stdin
```

`--stdin` 支持输入 `/wake` 模拟按键唤醒。核心参数见 `CoreConfig`，规划参数及上下文预算检查见 [planner/config.py](src/robot_brain/planner/config.py)。要体验完整的文字交互，可以从仓库根目录运行 `python3 -I -S examples/demo.py`。
