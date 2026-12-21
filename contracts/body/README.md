# 本体服务 body/1

应用以本机 Unix 套接字提供服务。通信格式见[信封](../envelope/README.md)，字段见 [body.json](schema/body.json)，运动控制义务见[安全契约](../safety/README.md)。初次实现可先对照[消息示例](#示例)。

## 连接

核心向同一套接字分别建立主连接和停止连接。服务端在每条连接上先发送 `hello`，无需等客户端发起命令。每条连接独立维护事件序号。两个快照的 `robot_id` 和 `boot` 必须相同，`epoch` 和剩余租期则可能因状态变化而不同。

首次建立两条连接后，核心才会申请租约。停止连接单独断开时，核心暂停新动作提交，重新核对身份。重连期间仍可经主连接请求停止。主连接断开时，服务端按租约失效处理。

| 连接 | 用途 |
|---|---|
| 主连接 | 大脑用：`hello` → 获取租约 → 提交 / 取消动作 → 收事件 |
| 停止连接 | 大脑另开一条，只发 `stop` 和查状态，不排在动作流量后面（S-4） |
| 观察者 | 其他连接（例如运维工具）：读状态、收事件、取图；不能续租、不能提交动作 |

| 指令 | 谁能发 |
|---|---|
| `status`、`camera.*`、`location.get`、`action.get`、`actions.list`、`stop`、`x.*` | 任何连接 |
| `lease.acquire` | 任何连接；没人持有时成为持有者 |
| `lease.renew`、`lease.release`、`action.submit`、`action.cancel` | 只有租约持有者 |

## hello 与状态

`hello.data`：

| 字段 | 说明 |
|---|---|
| `protocol` | 信封版本，1 |
| `contract` | `body/1`，与状态中的 `contract` 一致 |
| `state` | 核心状态快照（见下） |
| `capabilities` | 能力描述符列表 |

核心状态（`hello.data.state`、`status` 的回复、`state.changed` 事件里都是这一份）：

| 字段 | 说明 |
|---|---|
| `contract`、`robot_id`、`boot` | 契约版本、机器人、这次启动的 boot id |
| `epoch` | 当前控制 epoch，不透明字符串，只比相等（S-7） |
| `lease` | `{held, remaining_s}` |
| `latch` | `{latched, reason, since}`；`since` 是 RFC 3339 墙钟时间（锁存跨重启保持，不能用 monotonic） |
| `owned`、`ownership_reason` | 控制权是否交给了大脑（例如 Go2 遥控切到 AI 档）；没交给时的原因 |
| `ready`、`issues` | 身体是否健康（传感器新鲜等），不健康的原因 |
| `motion_ready`、`blockers` | 现在能不能动，不能的原因 |
| `stopped` | 身体是否静止：runtime 用它拿得到的最好的证据判断，看的是什么写在它的本体参数里（[contracts/safety](../safety/README.md)「每个 runtime 要定的本体参数」）。有身体读数（机体速度、关节、IMU）的用读数；拿不到的用运控回报的状态，这时它不是测得的。和停止回执里的 `stopped` 含义不同，见 S-10 |
| `posture`（可选） | 现在的姿势：`standing` / `sitting` / `lying`，和姿态效果的词一样；不知道或不属于这三种是 `null`。大脑拿它回答"你现在什么姿势"，不拿它判断能不能动 |
| `active_actions` | 还没结束的动作 key |
| `x` | 机器人专用诊断，大脑不读 |

| 事件 | data | 时机 |
|---|---|---|
| `state.changed` | 完整核心状态 | 核心字段变化时；`lease.remaining_s` 的递减不算变化；限频，锁存和控制权变化立即推 |
| `capabilities.changed` | `capabilities` | 能力上下线或描述符变化时 |

核心要求状态快照包含 [Schema 中的全部必填项](schema/body.json)。控制权 `owned`、健康 `ready`、运动许可 `motion_ready`、锁存 `latch.latched` 和租约 `lease.held` 必须使用布尔值。缺失或类型错误时核心关闭该连接。主连接上的 `state.changed` 是完整快照，不能只发改变的字段。取得租约后及时发布对应 `epoch` 和 `lease.held`，核心在两者与当前租约一致前阻止运动。

## 租约

| 指令 | args | 回复 data | 错误 |
|---|---|---|---|
| `lease.acquire` | — | `epoch`、`ttl_s` | `stop_latched`、`lease_held` |
| `lease.renew` | `epoch` | `remaining_s` | `not_lease_holder`、`stale_epoch`、`stale_lease` |
| `lease.release` | `epoch` | — | `not_lease_holder`、`stale_epoch` |

- 只有 `lease.renew` 续命；读状态、查动作都不续（S-8）。建议每 `ttl_s / 4` 续一次。
- 租约和连接绑定：持有者断开，立即按租约过期处理——有动作在执行或运动来源在动就停止并锁存，空闲就作废 epoch（S-8）。
- 被外部接管（遥控、厂商 App）：作废 epoch、取消动作、停运动来源，不锁存（S-7）；`owned` 变为假，推 `state.changed`。

## 动作

| 指令 | args | 回复 data |
|---|---|---|
| `action.submit` | `action_key`、`capability_id`、`epoch`、`args` | `action_key`、`state`：新提交是 `accepted`，同 key 重复提交返回当前状态 |
| `action.cancel` | `action_key` | `action_key`、`state` |
| `action.get` | `action_key` | 动作记录 |
| `actions.list` | — | `actions`：动作记录列表（这次启动以来未结束的和最近结束的） |

`action.submit` 没有派发时的错误码：

| code | 含义 |
|---|---|
| `stop_latched` | 锁存中 |
| `not_lease_holder` | 不是租约持有者 |
| `stale_epoch`、`stale_lease` | epoch 不对，或租约已过期 |
| `busy` | 已有运动动作在执行，或 runtime 不允许和当前动作并行 |
| `unsupported_capability` | 没有这个能力 |
| `unavailable` | 能力暂时不可用（`message` 写原因） |
| `invalid_args` | `args` 不符合 `input_schema` |
| `capability_not_armed` | `high` 能力没有布防 |
| `blocked` | 身体现在不能动（包括控制权没交给大脑），`data.blockers` 列原因 |
| `action_key_reused` | key 用过，但请求体不同 |

`action.cancel` 的错误码：

| code | 含义 |
|---|---|
| `not_lease_holder` | 不是租约持有者 |
| `not_interruptible` | 这个动作现在停不下来，`data.remaining_s`（秒，大于 0）是到它结束最长还要多久，`message` 写原因 |

`not_interruptible`：有的动作一旦开始，硬件要把它做完，runtime 手里没有能让它提前停下的命令，或者中途打断比让它做完更危险（空中的空翻）。这时 runtime 不结束这个动作、不为这次取消发任何命令，回 `not_interruptible`；动作照常做完，以它自己的结果 `action.end`（成功时 `halted` 为真）。

- 只在真的停不下来的那一段回：还没开始动、已经在收尾，取消照常生效。同一个动作可以这次回 `not_interruptible`、下次照常取消。
- `remaining_s` 是上限，runtime 要守得住：大脑过了这个时间还没等到 `action.end`，按取消没确认处理，升级为 `stop`。
- 这段时间它是 S-2 的运动来源：`stopped` 为假，别的运动动作提交回 `busy` 或 `blocked`，解锁检查要算上。
- 只管 `action.cancel`。`stop`、租约过期、持有者断开照旧（S-3、S-8）：照常锁存，回执照实写没停下（S-10）。
- 大脑收到后不升级 `stop`，照实告诉用户这个动作停不下来；这个序列后面的步骤不再提交，新的运动等它 `action.end` 之后才提交。
- 哪些能力、哪一段停不下来，写在 runtime 的文档里；这类能力要不要先确认、要不要布防由 `risk_class` 管，和这一条无关。

规则：

1. 幂等：同一个 `action_key`、同样的请求体，返回已有状态，不重复执行。
2. `kind: motion` 的动作互斥（学习型策略也按 `kind` 算，例如 VLN 是 `motion`）；非运动、查询能不能并行由 runtime 决定，不行回 `busy`。
3. runtime 自己按 `max_duration_s` 判超时。

| 事件 | data | 时机 |
|---|---|---|
| `action.state` | `action_key`、`state`（`accepted` / `running` / `canceling`）、`progress`（可选） | 状态变化；进度可选，不超过 5 Hz |
| `action.end` | `action_key`、`capability_id`、`state`、`code`、`halted`、`result`、`message` | 动作结束 |

`action.end`：

- `state`：`succeeded` / `failed` / `canceled`。
- `code`：成功 `completed`；失败如 `timeout`、`no_progress`、`blocked`、`preempted`、`cancel_timeout`；取消如 `brain_cancel`、`stop`、`lease_expired`、`ownership_lost`（遥控抢回控制算取消）。
- `halted`：这个动作启动的所有运动来源是否都已停下（例如导航的规划器目标已清掉）。为假时大脑升级为 `stop`。
  - 取消一个停不下来的动作，不用"按取消结束、`halted` 为假"来表示：那样大脑只能升级 `stop`、锁存，而锁存也停不下它。回 `not_interruptible`（见上）。
  - `succeeded` 时必须为真。会一直动下去的行为（例如 Go2 的招手，不会自己停）不能一进去就报成功：要么 runtime 自己收尾、做成有限的（挥几下再放下站好），要么一直执行中，直到被取消或被下一个动作抢占。
  - 动作记录结束不等于运动来源停了：没有动作在执行、但它启动的运动还在动，照样是 S-2 的运动来源，失联、停止、解锁检查都要算上。
- `result.effects`：每个预期效果一条 `{effect, verdict, evidence}`：
  - `verdict`：`verified` / `unverified` / `contradicted`，由 runtime 判定；
  - `evidence`：`[{source, closed_loop, measured}]`；`closed_loop: true` 的证据必须带 `measured`（读数）；
  - `target`、`tolerance`：目标值和容差，字段同 `measured`；标准效果按下面的「效果核验」填，容差由 runtime 定；
  - `verified` 至少要有一条带读数的闭环证据。开环证据（例如只知道下发了多少速度）只能是 `unverified`。
- `result.output`：可选，能力的返回内容（例如查询结果、环顾拍到的帧引用），格式待定。

效果核验：下列标准效果判 `verified` 时，必须带 `target`、`tolerance`（姿态不带容差）和对应字段的闭环读数，读数满足条件。

| 效果 | 字段 | 条件 |
|---|---|---|
| `relative_distance_reached` | `distance_m`：沿指令方向实际移动的距离 | 读数和 `target` 之差不超过 `tolerance` |
| `relative_heading_reached` | `angle_deg`：沿指令方向实际转过的角度 | 同上 |
| `place_reached` | `distance_to_goal_m`：停下时到目标点的距离，`target` 为 0 | 同上 |
| `posture_reached`、`posture_held` | `posture`：`standing` / `sitting` / `lying` | 读数等于 `target` |

其余标准效果（`surroundings_captured`、`instruction_walked`、`skill_completed`）和 `x-` 效果，读数字段由 runtime 定。大脑见到 `verified` 但没有带读数的闭环证据、标准效果缺目标或容差、或读数不满足上表条件，都按 `unverified` 处理。

动作记录（`action.get`、`actions.list`）字段：`action_key`、`capability_id`、`epoch`、`args`、`state`、`code`、`halted`、`result`、`message`、`accepted_at`、`finished_at`。没结束时 `code`、`halted`、`result`、`finished_at` 为 null；时间是 RFC 3339 墙钟时间。

## 停止

| 指令 | args | 回复 data |
|---|---|---|
| `stop` | `reason` | `latched`、`persisted`、`stopped`、`epoch`、`failures`（每条写失败的步骤和原因） |

任何连接都能发。顺序和回执语义见安全标准 S-3、S-10；解除锁存不在本契约里，只能走操作员入口（S-6）。

## 取图

相机可选。没有相机时，`camera.views` 可回 `{"views":[]}` 或 `unsupported`。核心按需取图，不要求持续视频流。

| 指令 | args | 回复 data |
|---|---|---|
| `camera.views` | — | `views`：`[{view_id, label}]` |
| `camera.capture` | `view_ids` | `frames`：`[{view_id, image, stamp_ns, clock_domain}]`，`image` 是引用 |

任何连接都能调，不要租约（视觉插件以观察者身份取图）。错误：`unsupported`（没有这个视角）、`busy`、`not_ready`（相机没就绪）。

## 位置

| 指令 | args | 回复 data |
|---|---|---|
| `location.get` | — | `known`：现在知不知道自己在哪；`reason`：不知道的原因（给人看的话），知道时不带；`places`：`[{place, distance_m}]`，现在到各个地名的直线距离（米，不是要走的路程），地名只能是 `motion.navigate_place` 声明的那些，这会儿读不到距离的不列，近的在前，不知道时为空 |

可选，任何连接都能调，不要租约，不动。只给地名和距离，不给坐标：地图和坐标由本体管理。大脑拿它回答"你在哪""到哪了"，不拿它判断到没到（到没到看 `place_reached` 的核验）。错误：`unsupported`（这台不报位置，例如没接导航）、`not_ready`（这会儿问不到）。

## 能力描述符

| 字段 | 必填 | 说明 |
|---|---|---|
| `capability_id` | 是 | runtime 自己的 id |
| `standard_id` | 否 | 对应的标准能力 |
| `version` | 是 | 能力版本 |
| `kind` | 是 | `motion` / `non_motion` / `query`：动不动，决定互斥（动作规则 2） |
| `learned` | 否 | 学习型策略（VLN / VLA / WAM 等）为真，默认假；只说明实现方式，互斥和安全按 `kind` |
| `title`、`description` | 是 | 按 `deploy` 指定的语言写；快脑的 Intent 和慢脑靠它们选能力 |
| `risk_class` | 是 | `normal` / `elevated` / `high` |
| `input_schema` | 是 | JSON Schema，参数可带 `default` |
| `expected_effects` | 是 | 标准效果词，自定义的加 `x-` 前缀 |
| `resumable` | 是 | 被打断后能否安全重发：绝对目标可以，相对移动不行 |
| `max_duration_s` | 是 | 最长时长 |
| `operator_checks` | 否 | 确认问句用，例如"前方 1.5 m 净空" |
| `available`、`unavailable_reason` | 是；`available` 为假时必填 | 暂时不可用时留在列表里并说明原因 |

## 标准能力词表

| standard_id | 参数 | kind | 预期效果 | 可重发 |
|---|---|---|---|---|
| `motion.move_relative` | `direction`：forward / backward / left / right（left、right 是横移），`distance_m` | motion | `relative_distance_reached` | 否 |
| `motion.rotate_relative` | `direction`：clockwise / counterclockwise，`angle_deg` | motion | `relative_heading_reached` | 否 |
| `motion.navigate_place` | `place`（地名，取值由 `input_schema` 的 enum 声明） | motion | `place_reached` | 是 |
| `posture.stand` / `posture.sit` / `posture.lie_down` | — | motion | `posture_reached` | 是 |
| `gesture.wave` | — | motion | `posture_held` | 是 |
| `perception.look_around` | — | motion（原地转） | `surroundings_captured` | 是 |
| `policy.follow_instruction` | `instruction` | motion，`learned: true` | `instruction_walked`（不证明到达） | 是 |

标准效果词：`relative_distance_reached`、`relative_heading_reached`、`place_reached`、`posture_reached`、`posture_held`、`surroundings_captured`、`instruction_walked`、`skill_completed`（有限动作做完并停稳）。

声明了 `standard_id` 的能力，`kind`（和 `learned`）、预期效果、参数名、取值和单位必须和上表一致；`direction` 可以只支持一部分取值（例如不能横移的机器人只声明 forward、backward）；范围（最小、最大）和默认值由 runtime 定。"可重发"一列，相对移动必须为否（重发会多走一遍），其余是建议值。

## 扩展

- runtime 自己的指令用 `x.<runtime>.<名字>` 前缀（例如 `x.go2.spatial_probe`），给运维和调试工具用；大脑核心不依赖，大脑要用的功能必须做成能力。
- 状态里的 `x`、效果里的 `x-` 同理。
- `stream.*` 留给以后的连续数据流（相机、关节，WAM 用），不在 `body/1` 里。

## 示例

下面是服务端发出（→）和收到（←）的消息节选。主连接（`b-`）、独立取图的观察者连接（`v-`）和停止连接（`s-`）各自完成握手。示例只列出主连接的 `hello`，并省略后续部分状态快照。

```text
→ {"v":1,"type":"hello","seq":0,"stamp_ns":1,"clock_domain":"monotonic","data":{"protocol":1,"contract":"body/1","state":{"contract":"body/1","robot_id":"go2-demo","boot":"9f2c","epoch":"9f2c.0","lease":{"held":false,"remaining_s":0},"latch":{"latched":false,"reason":null,"since":null},"owned":true,"ownership_reason":null,"ready":true,"issues":[],"motion_ready":true,"blockers":[],"stopped":true,"active_actions":[],"x":{}},"capabilities":[{"capability_id":"move_relative","standard_id":"motion.move_relative","version":"1","kind":"motion","title":"走一段距离","description":"沿当前朝向前后走或横移一段距离后停下","risk_class":"normal","input_schema":{"type":"object","properties":{"direction":{"enum":["forward","backward","left","right"]},"distance_m":{"type":"number","minimum":0.1,"maximum":3.0,"default":1.0}},"required":["direction"]},"expected_effects":["relative_distance_reached"],"resumable":false,"max_duration_s":30,"available":true}]}}
← {"v":1,"type":"cmd","id":"b-1","name":"lease.acquire"}
→ {"v":1,"type":"reply","id":"b-1","ok":true,"code":"ok","message":"","data":{"epoch":"9f2c.1","ttl_s":2.0}}
→ {"v":1,"type":"event","name":"state.changed","seq":1,"stamp_ns":2,"clock_domain":"monotonic","data":{"contract":"body/1","robot_id":"go2-demo","boot":"9f2c","epoch":"9f2c.1","lease":{"held":true,"remaining_s":2.0},"latch":{"latched":false,"reason":null,"since":null},"owned":true,"ownership_reason":null,"ready":true,"issues":[],"motion_ready":true,"blockers":[],"stopped":true,"active_actions":[],"x":{}}}
← {"v":1,"type":"cmd","id":"b-2","name":"action.submit","args":{"action_key":"a-7","capability_id":"move_relative","epoch":"9f2c.1","args":{"direction":"forward","distance_m":1.0}}}
→ {"v":1,"type":"reply","id":"b-2","ok":true,"code":"ok","message":"","data":{"action_key":"a-7","state":"accepted"}}
→ {"v":1,"type":"event","name":"action.state","seq":2,"stamp_ns":3,"clock_domain":"monotonic","data":{"action_key":"a-7","state":"running"}}
← {"v":1,"type":"cmd","id":"b-3","name":"lease.renew","args":{"epoch":"9f2c.1"}}
→ {"v":1,"type":"reply","id":"b-3","ok":true,"code":"ok","message":"","data":{"remaining_s":2.0}}
← {"v":1,"type":"cmd","id":"v-1","name":"camera.capture","args":{"view_ids":["front"]}}
→ {"v":1,"type":"reply","id":"v-1","ok":true,"code":"ok","message":"","data":{"frames":[{"view_id":"front","image":{"kind":"file","path":"/run/go2/frames/front-000123.jpg"},"stamp_ns":4,"clock_domain":"monotonic"}]}}
→ {"v":1,"type":"event","name":"action.end","seq":3,"stamp_ns":5,"clock_domain":"monotonic","data":{"action_key":"a-7","capability_id":"move_relative","state":"succeeded","code":"completed","halted":true,"result":{"effects":[{"effect":"relative_distance_reached","verdict":"verified","target":{"distance_m":1.0},"tolerance":{"distance_m":0.1},"evidence":[{"source":"leg_stride","closed_loop":true,"measured":{"distance_m":0.97}}]}]},"message":""}}
← {"v":1,"type":"cmd","id":"s-1","name":"stop","args":{"reason":"remote_estop"}}
→ {"v":1,"type":"reply","id":"s-1","ok":true,"code":"ok","message":"","data":{"latched":true,"persisted":true,"stopped":true,"epoch":"9f2c.2","failures":[]}}
← {"v":1,"type":"cmd","id":"b-4","name":"action.submit","args":{"action_key":"a-8","capability_id":"move_relative","epoch":"9f2c.1","args":{"direction":"forward"}}}
→ {"v":1,"type":"reply","id":"b-4","ok":false,"code":"stop_latched","message":"","data":{}}
```

## 一致性用例

本机通用用例 EN-1～EN-5 见 [contracts/envelope](../envelope/README.md)，安全用例 SC-1～SC-13 见 [contracts/safety](../safety/README.md)，都要经本契约的连接跑。执行器是 `omni-agent conformance body`（[deploy](../../deploy/README.md)「一致性用例」）；要看 runtime 里面的用例（BC-2、BC-6、BC-8、BC-10～12、BC-14 和一部分 SC）经[测试口](testing.md)。本契约自己的：

| 编号 | 场景 | 期望 |
|---|---|---|
| BC-1 | 连上 | `hello` 带 `contract: body/1`、核心状态、能力描述符，都符合 schema |
| BC-2 | 没拿租约就提交 | `not_lease_holder`，未派发 |
| BC-3 | 观察者连接 | 能查 `status`，有视角时能 `camera.capture`。没有相机时检查空列表或 `unsupported`。提交、续租都回 `not_lease_holder` |
| BC-4 | 同一 key 提交两次 | 请求体相同返回已有状态、只执行一次；不同回 `action_key_reused` |
| BC-5 | 运动动作执行中再提交一个运动动作 | `busy` |
| BC-6 | `args` 不符合 `input_schema` | `invalid_args`，未派发 |
| BC-7 | 动作正常完成 | `action.end`：`succeeded`、`completed`、`halted: true`；每个 `verified` 都有带读数的闭环证据，标准效果满足「效果核验」 |
| BC-8 | 执行中 `action.cancel` | `action.end`：`canceled`、`brain_cancel`、`halted: true`；之后假驱动收不到运动命令。用测试配置的 `long` 动作，它要是能取消的；`not_interruptible` 还没有一致性用例，由各 runtime 自己的测试管 |
| BC-9 | 持有者在动作执行中断开 | 停止并锁存；空闲时断开只作废 epoch、不锁存 |
| BC-10 | 让能力下线（例如断开导航） | 推 `capabilities.changed`，该能力 `available: false` 带原因；提交回 `unavailable` |
| BC-11 | 锁存、控制权变化 | 立即推 `state.changed` |
| BC-12 | 只有开环证据时完成 | 对应效果的 `verdict` 是 `unverified` |
| BC-13 | 声明了 `standard_id` 的能力 | 参数名、取值、单位和标准词表一致 |
| BC-14 | 假驱动让实际移动偏离目标超过容差（例如让走 1 m 只走 0.6 m） | 对应效果不是 `verified` |
| BC-15 | 观察者不拿租约问 `location.get`（可选） | 回复符合 schema：不知道时带 `reason`、`places` 为空；知道时不带 `reason`，地名都是 `motion.navigate_place` 声明的、不重复、近的在前、没有坐标；租约和 epoch 不变，假驱动收不到运动命令。回 `unsupported` 的这条跳过 |

## 客户端默认时限

这些数值是当前核心等待回复的默认时间。接入方应在模拟和实机环境分别验证时延。未按时收到回复时，应遵守[结果未知的处理规则](../envelope/README.md#错误码)。

| 场景 | 核心默认值 |
|---|---|
| 每条连接的 hello、普通命令 | 2 秒 |
| 续租周期、单次续租超时 | 本体返回的 `ttl_s` 的 1/4、1/2 |
| 相机取图 | 6 秒 |
| 位置查询 | 0.8 秒 |
| `stop` 回执 | 每条连接 3 秒，不代表机体制动时间 |

## 尚未统一的参数

- 最大连接数、`state.changed` 的频率上限。
- `actions.list` 保留多少条已结束的记录。
- `result.output` 的格式：是否在描述符里加 `output_schema`，接环顾和查询类能力时定。
