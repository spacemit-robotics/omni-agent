# Omni Agent 接入规范

先选择要提供的服务。使用文字控制的机器人只需要实现本体服务，填写一份应用配置即可。已有本体的用户可以单独替换语音或判断服务。

| 我要做什么 | 需要实现 | 如何验证 |
|---|---|---|
| 接入一个会运动的机器人 | [信封 v1](envelope/README.md)、[本体 body/1](body/README.md)、[本体安全义务](safety/README.md) | [独立模拟与 33 项本体检查](../runtimes/README.md#验证模拟本体) |
| 替换语音服务 | 同一连接提供[语音输入](sense/ears.md)和[播报](sense/mouth.md)，授予控制角色 | [握手示例与语音验收](sense/README.md) |
| 替换本地意图判断 | [判断服务 judge/1](judge/README.md)，无需接触运动接口 | [6 项判断服务检查](../deploy/README.md#一致性用例) |
| 使用已实现服务 | 设置套接字和权限，按需配置 [direct 插件](../plugins/README.md) | [静态配置校验与启动](../deploy/README.md) |

## 第一次接入本体

1. 先在源码根目录运行 `python3 -I -S examples/demo.py`。示例只启用虚拟设备，展示一次动作完成和一次打断。
2. 应用以本机 Unix 域套接字提供服务。可使用任意语言。在 `[runtime]` 下将 `socket` 指向该套接字，进程不共用用户时配置访问组。参考[文字配置](../examples/external_body/text.toml)。
3. [握手](body/README.md#连接)报告机器人身份、当前状态和能力。以[模拟器](../examples/external_body/simulator.py)的 `move` 为例，标准语义为 `motion.move_relative`，应用配置中快脑使用 `body:move`。
4. 实现租约、执行、查询、取消和独立的停止通道。根据[消息示例](body/README.md#示例)核对请求与结果。实现实际设备的锁存、人工接管和停止核验后，再做整机验收。

| 范围 | 本体需要提供什么 |
|---|---|
| 基础通信 | 两条连接的 `hello`、`status`、状态和能力变更事件。主连接与停止连接的 `robot_id`、`boot` 必须一致 |
| 运动控制 | `lease.*`、`action.submit`、`action.cancel`、`action.get`、`actions.list`、动作事件及 `stop`，遵守 [S-1 至 S-10](safety/README.md#本体义务) |
| 按设备选配 | 只声明实际支持的动作。没有相机时 `camera.views` 可返回空列表或 `unsupported`。不提供位置时 `location.get` 返回 `unsupported` |
| 测试环境 | 用假驱动、隔离状态和 [bodytest/1 测试口](body/testing.md)注入故障。生产环境不开放测试口 |

纯查询设备可以参考基础通信格式。现有 33 项测试以运动本体为对象，尚无独立的只读本体验收方案。不能用跳过运动检查的结果宣称已完成运动验收。

## 版本与兼容性

- 本文档集的版本是 `0.1.0`。通信按信封 `v: 1` 和 `hello.data.protocol: 1` 识别版本，不发送包版本作为协议号。
- 本体使用 `hello.data.contract` 和 `hello.data.state.contract` 标识 `body/1`。判断服务使用 `hello.data.state.contract` 标识 `judge/1`。语音控制连接按[输入和播报状态](sense/README.md)握手。
- 新增可选字段时，旧接收方忽略不认识的字段。不能用缺省值推断控制权或运动许可。删除必填字段、改变含义或单位需要升级对应契约的主版本。变更信封的兼容性时升级 `v`。
- 当前公开接入使用本机 Unix 套接字。跨机传输、持续感知、显示和 MCP 的设想见[路线图](../docs/roadmap.md)。`planner` 是内部接口。

## 验收边界

`omni-agent check` 只检查静态配置。Schema 检查单条消息的结构，无法证明时序、动作幂等或物理制动。`conformance body --strict` 和 `conformance judge --strict` 还会核对测试配置中预先声明的总数、跳过和不适用名单。语音服务目前按用例验收，没有独立的 `conformance voice` 命令。

严格测试只能对隔离的假驱动运行。整机方还需在受控环境验证设备的独立停止源、接管、失联和实际制动，并记录不能从软件核实的结果。

## 用 Schema 校验

提供方可以拿 Schema 自己校验发出和收到的每条消息（JSON Schema 2020-12），分两层：

1. 整条消息按信封校验：[envelope/envelope.json](envelope/envelope.json)。
2. `data` / `args` 按所属契约的 Schema 里对应的定义校验：

| 消息 | 定义 |
|---|---|
| 事件 `name` 的 `data` | `#/$defs/event_data/<name>` |
| 指令 `name` 的 `args` | `#/$defs/args/<name>` |
| 指令 `name` 成功回复（`ok=true`）的 `data` | `#/$defs/reply_data/<name>` |
| `hello` 的 `state` | `#/$defs/state`；本体契约是整个 `hello` 的 `data`：`#/$defs/hello_data` |

一条连接说几个契约（例如语音前端同时是耳朵和嘴）时，`hello` 的 `state` 和 `status` 的回复要同时满足各契约的定义；事件和指令按名字归属各自的契约。

Schema 之间用相对路径引用（例如 `../../envelope/envelope.json`），校验时以文件所在位置为基准解析。Python（`jsonschema` ≥ 4.18）的写法示意：

```python
import json, pathlib
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

root = pathlib.Path("contracts").resolve()
registry = Registry().with_resources(
    (p.as_uri(), Resource.from_contents(json.loads(p.read_text())))
    for p in root.rglob("*.json"))

def check(schema_file, pointer, instance):  # 例如 ("sense/schema/ears.json", "/$defs/event_data/wake", data)
    uri = (root / schema_file).as_uri() + "#" + pointer
    Draft202012Validator({"$ref": uri}, registry=registry).validate(instance)
```
