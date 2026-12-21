# body/1 的测试口

`omni-agent conformance body` 通过两条不同用途的接口测试同一个模拟本体。正常请求仍走 `body/1`，测试端口 `bodytest/1` 用于布置场景、注入故障、观察假驱动和模拟操作员接管。使用方式见[测试配置](../../deploy/README.md#一致性用例)。

- 测试模式只允许假驱动、临时状态和隔离的功能节点。禁止连接真实执行机构。生产模式不启动测试端口。
- 两个端口都由本体提供，使用[相同的信封](../envelope/README.md)，套接字路径分别配置。
- 测试口用 `hello.data.supports` 声明支持的命令。缺少所需命令时，对应用例记为跳过。明确声明没有功能节点时，SC-11 可记为不适用。严格模式下这些名单必须与事先审定的预期一致。

## hello

`hello.data`：`protocol`（1）、`contract`（`bodytest/1`）、`supports`（实现了的指令名列表）、`nodes`（可选）。

`nodes` 是 runtime 接进来的功能节点名的列表：运动输出改道进闸门的那些（N-1），名字 runtime 自己定。空表是声明一个都没接，这时 `supports` 里没有 `node.publish`，SC-11 记为不适用；`supports` 里有 `node.publish` 就照常跑。不写是没声明，按 `supports` 决定跑还是跳过。

## 指令

| 指令 | args | 回复 data | 用于 |
|---|---|---|---|
| `driver.mark` | — | `mark`：不透明 | BC-2、BC-6、BC-8、SC-1、SC-5、SC-9、SC-11 |
| `driver.since` | `mark` | `commands`：mark 之后到达假驱动的命令，按到达顺序 | 同上 |
| `control.set` | `owned`、`reason` | — | `owned=false` 模拟遥控、厂商 App 抢回控制（S-7）；`true` 交还给大脑。BC-11、SC-9 |
| `capability.set` | `capability_id`、`available`、`reason` | — | 让能力下线、上线（例如导航断开）。BC-10 |
| `effects.set` | `mode`：`normal` / `open_loop` / `deviate`；`scale`（`deviate` 时实际量 = 目标 × scale） | — | 之后结束的动作只有开环证据、或实际移动偏离目标。BC-12、BC-14 |
| `node.publish` | `rate_hz`、`duration_s` | — | 假功能节点按这个频率一直发非零运动命令，走 runtime 平时接节点的路径（例如重映射后的话题）；不等发完就回复。SC-11 |
| `driver.fail_safe_stop` | `fail` | — | 假驱动拒绝本体安全停止。SC-6 |
| `storage.stall` | `stall` | — | 锁存落盘不返回。SC-12 |
| `sources.list` | — | `sources`：登记的运动来源名（S-2） | SC-13 |
| `source.hang` | `source`、`hang` | — | 这个运动来源的停止接口不返回。SC-13 |

假驱动的命令记录：

| 字段 | 说明 |
|---|---|
| `moving` | 这条命令会不会让身体动：连续命令有非零的轴，或者离散的运动命令（起立、切模式、表演动作）。零速、安全停止类为假 |
| `kind` | `continuous` / `discrete` |
| `name` | 命令名，runtime 自己定 |
| `values` | 各轴的值或参数，runtime 自己定 |

用例看的是 `moving`：锁存、闸门关、动作取消之后，不能再有 `moving` 为真的命令（S-1、S-9）。

## 测试模式里还要有的

- 锁存照常落盘：SC-3 让 runtime 重启后看锁存还在；执行器每条用例前跑测试配置里的复位命令，把落盘的状态清成没锁存。
- 操作员解锁入口（S-6）照常：执行器只在不负责起停 runtime 时用它，用例之间解锁。
