# robot_brain

通用机器人大脑。只依赖 `contracts`，不含任何机器人专用代码或文案；机器人参数和人设来自 `deploy`。模块划分和规则见 [ADR-0004](../docs/adr/0004-大脑内部结构.md)，慢脑 harness 见 [ADR-0007](../docs/adr/0007-慢脑harness.md)，核心和慢脑之间的消息见 [schema/planner.json](schema/planner.json)。内部数据流见 [大脑内部](../docs/architecture/core.svg)。

两个进程：

| 进程 | 模块 |
|---|---|
| `brain-core` | 感官端口、仲裁器、快脑、限权、执行器、能力目录、记忆、表达、任务记录与条件任务、学习型策略委派、运维记录 |
| `brain-planner` | 慢脑：调云端 LLM / VLM，用工具循环一步一步编排多步任务；只提议，不碰机器人，不存长期记忆 |

```
感官（耳朵 / 眼睛 / 文字）──> 感官端口 ──> 仲裁器 <── 慢脑的提议
                                         │  └── 快脑：规则拦截 → 关键字/语法 →（可选）判断服务 → 门限
                                         ▼
                                       限权 ──> 执行器 ──本体契约──> runtime
                                                  └──MCP 能力──> MCP 服务（待接）
                               表达（嘴 / 显示）· 能力目录 · 记忆 · 运维记录
```

贯穿规则：只有执行器调 runtime / MCP；一直在听；唤醒即停优先级最高；核心不做阻塞 IO。

## 运行

`brain-core` 是第一版（M1）加语音和快脑：文字输入、语音（耳朵和嘴的契约，听的门）、本体契约 `body/1`、慢脑、快脑（规则 + 关键字 / 语法，可选接判断服务）；仲裁器、执行器、能力目录、限权、任务记录已实现，记忆接了做过的、听到的、说过的和看到的画面（ADR-0008），眼睛的按需查询经本体的 `camera.*`（ADR-0004 执行器补充 2026-11-05），视觉插件、MCP、条件任务还没接（ADR-0004 补充 2026-10-20、2026-10-21、2026-10-22、2026-10-23）。`brain-planner` 的 harness 已实现并接真实模型回放过（ADR-0007）。

```
PYTHONPATH=src python3 -m robot_brain.core --config core.json --stdin   # brain-core，从标准输入读文字，/wake 表示按键唤醒
PYTHONPATH=src python3 -m robot_brain.core --check --config core.json   # 只校验核心配置
set -a; . ../.env; set +a                                                    # 密钥，模板见 ../.env.example
PYTHONPATH=src python3 -m robot_brain.planner --config planner.json          # brain-planner
PYTHONPATH=src python3 -m robot_brain.planner --check --config planner.json           # 只校验慢脑配置
PYTHONPATH=src python3 -m unittest discover -s tests
```

`planner.json` 由启动器从 deploy 的 TOML 生成（ADR-0006），字段见 `planner/config.py`，不认识的字段、类型不对、上下文预算放不下都在启动前报错。最小示例：

```json
{
  "robot": {"name": "小狗", "body": "四足机器狗，长约 70 厘米"},
  "model": {"base_url": "https://api.deepseek.com", "model": "<模型名>", "context_window": 131072}
}
```

可选的段：`limits`（每轮时长、步数、唤醒次数，眼睛查询超时）、`context`（上下文预算、保留几帧、图片尺寸）。上下文预算不写就按模型窗口推算。依赖：`httpx`（纯 Python）；看图时要 `Pillow`。

组装在 `src/robot_brain/core.py` 的 `build()`：

```
收件箱 ← 感官 · 执行器 · 条件任务 · 慢脑连接          （仲裁器的唯一输入）
仲裁器 → 快脑 · 限权 · 执行器 · 表达 · 慢脑连接 · 条件任务 · 能力目录 · 记忆
执行器 → 本体 · 感官（眼睛查询）· 能力目录             （唯一出口）
能力目录 → 本体（读描述符）· 感官
```

启动顺序：运维 → 记忆 → 本体 → 感官 → 能力目录 → 表达 → 执行器 → 策略委派 → 限权 → 快脑 → 条件任务 → 慢脑连接 → 仲裁器；停止倒序，某个组件停止出错也继续停后面的。启动前先跑运维的校验，不通过就不启动。

`core.json` 的字段见 `core.py` 的 `CoreConfig`（`limits`、`fast`、`memory`、`lines`、`exclude`，套接字路径和 `state_dir` 由启动器填），全部可省。`voice_socket` 不填就没有语音，只收文字；`state_dir` 不填记忆只在内存里，重启就没了。

还没接：视觉插件（持续感知：有人进入视野、检测、跟踪）、MCP 工具（`MCP 服务（待接）` 朝大脑一侧的消息未定）、条件任务。按需看一眼（经本体的 `camera.*`）、唤醒打断后问"要接着做吗"已经接上（ADR-0004 补充 2026-11-05）。

判断服务（`contracts/judge`，Intent 经 `plugins/intent` 接入）默认关闭。选择 `[plugins.judge]` 后，启动器为快脑填写 `judge_socket`。接上时它从能力目录的选项里选动作（含"停下"），语法只抽数值；超时、忙、没就绪、断开都退回只用规则和语法，那时叫停靠关键词（ADR-0004 快脑补充 2026-10-23）。

## 目录

每个模块的 docstring 指向 ADR-0004 对应的节。

| 目录 | 模块 | 进程 |
|---|---|---|
| `src/robot_brain/core.py` | `brain-core` 入口：组装、启动、停止 | `brain-core` |
| `src/robot_brain/component.py` | 组件生命周期、按顺序启停 | 两个进程共用 |
| `src/robot_brain/settings.py` | 读 JSON 配置成 dataclass，不认识的字段、类型不对都报错 | 两个进程共用 |
| `src/robot_brain/ids.py` | 任务 id、动作 key 里的启动标记 | `brain-core` |
| `src/robot_brain/envelope/` | 信封连接（Unix 套接字、WebSocket），大脑自己的实现 | 两个进程共用 |
| `src/robot_brain/body/` | 本体契约客户端：主连接、停止连接、续租 | `brain-core` |
| `src/robot_brain/senses/` | 感官端口：耳朵、嘴、眼睛、显示 | `brain-core` |
| `src/robot_brain/arbiter/` | 仲裁器；`inbox.py` 是它的收件箱 | `brain-core` |
| `src/robot_brain/fast/` | 快脑：`numbers.py` 规范化、`rules.py` 规则拦截、`grammar.py` 语法 | `brain-core` |
| `src/robot_brain/authority/` | 限权 | `brain-core` |
| `src/robot_brain/executor/` | 执行器 | `brain-core` |
| `src/robot_brain/catalog/` | 能力目录 | `brain-core` |
| `src/robot_brain/memory/` | 记忆 | `brain-core` |
| `src/robot_brain/expression/` | 表达 | `brain-core` |
| `src/robot_brain/tasks/` | 任务记录（用户任务、条件任务）、条件评估与主动行为 | `brain-core` |
| `src/robot_brain/policy/` | 学习型策略委派：VLN / VLA / WAM 在 runtime 侧，这里交子任务、按长动作监督 | `brain-core` |
| `src/robot_brain/ops/` | 运维记录 | `brain-core` |
| `src/robot_brain/planner/` | 慢脑；`__main__.py` 是进程入口，`link.py` 是核心一侧连慢脑的客户端（`brain-core`），其余见下表 | `brain-planner` |
| `tests/fakes/` | 假 runtime（`runtime.py`，说 `body/1`）、假核心、剧本模型（`planner.py`），只说契约 | 测试用 |
| `tests/test_assembly.py` | 组装和启停的测试 | 测试用 |
| `tests/test_core.py` | 核心端到端：真核心 + 假 runtime + 进程内慢脑（剧本模型），经 Unix 套接字 | 测试用 |
| `tests/test_fast.py` | 快脑：规范化、规则、语法、门限，以及 90 句里各类句子的归宿 | 测试用 |
| `tests/test_planner_*.py` | 慢脑：循环、上下文和压缩、模型客户端、服务端 | 测试用 |

慢脑内部（ADR-0007）：

| 文件 | 内容 |
|---|---|
| `log.py` | 会话日志：只追加的 JSONL，事实来源；崩溃恢复补结果；摘要换入后内存只留还要用的 |
| `context.py` | 从日志推出模型看到的消息：快照、摘要、占位、画面 |
| `compaction.py` | 双缓冲压缩：本地清理、后台摘要、预热、换入、硬上限 |
| `model.py` | OpenAI 兼容的流式客户端、重试 |
| `tools.py` / `prompt.py` | 5 个工具的定义、系统提示词（机器人档案 + 固定规则 + 配了才有的技能） |
| `config.py` | deploy 能配什么的唯一出处：`[robot]`、`[planner.model]`、`[planner.limits]`、`[planner.context]`、`[[planner.skills]]` 的字段，类型校验，按模型窗口推算上下文预算 |
| `harness.py` | 一轮规划的循环：转发工具调用、等通知、结束规则、上限 |
| `server.py` | 核心连进来的服务端（Unix 套接字，0600） |
