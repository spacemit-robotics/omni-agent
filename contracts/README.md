# contracts

接入标准，单独定版本。runtime 和插件 必须通过这里的一致性测试才算接入。

| 部分 | 内容 | 状态 |
|---|---|---|
| [`safety/`](safety/README.md) | 本体安全标准、一致性用例 | 0.1.0 草案 |
| [`envelope/`](envelope/README.md) | 信封：传输、消息类型、通用义务和错误码、引用；感官契约、本体契约、大脑核心与慢脑共用 | 0.1.0 草案 |
| [`body/`](body/README.md) | 本体契约 `body/1`：连接与租约、状态、能力描述符和标准词表、动作、停止、取图、JSON Schema | 0.1.0 草案 |
| [`judge/`](judge/README.md) | 判断服务契约 `judge/1`：快脑可选接入的判断引擎（例如 Intent），问几道题、拿回带概率的答案 | 0.1.0 草案 |
| [`sense/`](sense/README.md) | 感官契约：耳朵、嘴、眼睛、显示的消息和 JSON Schema；本机 Unix 套接字，跨机 WebSocket | 0.1.0 草案（眼睛、文字词表待定） |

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
