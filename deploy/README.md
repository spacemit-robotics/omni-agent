# deploy

每台机器人用一份 `robot.toml` 选择本体、插件和大脑参数。Python wheel 和 deb 共用启动器、配置字段和协议，交付边界见[架构设计](../docs/architecture/README.md)。

| 文件 | 内容 |
|---|---|
| `omni_agent/` | 启动器 `check` / `run` / `chat` / `status`，deb 用 `enable` |
| [`../debian/`](../debian/) | 系统账号、目录、单元和本地包构建规则 |
| `omni_agent/templates/<型号>.toml` | 已有托管本体的参考模板，外部服务优先从 [examples/external_body](../examples/external_body/) 开始 |
| `omni_agent/conformance/` | 一致性执行器 `omni-agent conformance`：对 runtime、判断服务跑契约的一致性用例 |
| `tests/` | 启动器和一致性执行器的测试；`conformance_target.py`、`judge_target.py` 是执行器自测用的假 runtime、假判断服务 |

启动器管理选中的本体 runtime、判断服务、brain-core 和 brain-planner。语音服务与 ROS 节点分别启动。

## 装机

### 本地 deb

在 Debian 构建机装好 `build-essential`、`dpkg-dev` 和 [Build-Depends](../debian/control) 中的依赖，从源码根目录构建。需要 Python 3.11 以上。目标机需有满足版本约束的系统包，特别是 `python3-httpx >= 0.27`。视觉转码需要 `python3-pil`，契约测试需要 `python3-jsonschema >= 4.18`。

```bash
./build.sh deb
dpkg-deb -f dist/spacemit-omni-agent_0.1.0_all.deb Architecture Depends
```

在设备停稳、独立停止装置可用、旧控制进程已停止后，安装本地文件。下列命令中的文件名对应 0.1.0。升级和回退也由 apt 处理，保留上一版 deb 和匹配的本体组件。切换前请备份配置、状态和停止锁存，核对主机上已有的服务与命令。

```bash
sudo apt install ./spacemit-omni-agent_0.1.0_all.deb
```

安装和升级都不会启用、启动或重启服务。安装包不写 `robot.toml`、密钥或设备状态。已经启用的单元会保留其开机设置。升级前应先人工停服，升级后重新校验并核对启用列表。

| 位置 | 用途 |
|---|---|
| `/usr/bin/omni-agent` | 系统 Python 入口。第三方插件和托管本体须对它可见 |
| `/usr/share/omni-agent/examples/` | 独立模拟器、文字、文字加慢脑和语音配置。wheel 安装在虚拟环境的同一相对位置 |
| `/etc/omni-agent/robot.toml` | 首次导入时由 root 创建，组为 `omni-agent`，权限 0640 |
| `/etc/omni-agent/secrets.env` | 仅开启慢脑时由现场管理员准备，root 所有，0600，只有 planner 单元引用 |
| `/var/lib/omni-agent/` | `omni-agent:omni-agent`，0750，保存核心记忆和慢脑状态 |
| `/run/omni-agent/` | 同一用户和权限。tmpfiles 在开机时创建，存放拆分的 JSON 和 `body.sock`、`judge.sock`、`planner.sock`、`text.sock` 等本机套接字 |
| `/usr/lib/systemd/system/omni-agent*` | 包提供的服务和目标单元。核心所需附加组由 `enable` 写入 `/etc/systemd/system/omni-agent-core.service.d/50-omni-agent-groups.conf` |

从应用取得可信的 `robot.toml`。配置可指定环境脚本，不能导入来历不明的文件。确认 `stop_sources` 与现场一致，确保本体和插件的套接字目录可进入。使用 VoiceKit 时参考[机器人配置](../plugins/voicekit/README.md)。使用慢脑时在密钥文件中写入 `LLM_API_KEY` 或模型指定的环境变量，`enable` 不使用终端或开发机 `.env` 中的密钥。

```bash
sudo /usr/bin/omni-agent check --config ./robot.toml --show
sudo /usr/bin/omni-agent enable --config ./robot.toml
systemctl list-dependencies omni-agent.target
```

`enable` 会再次校验，首次导入已检查的原始内容，已有文件不同时拒绝覆盖。它会设置**下次开机自启**，当前不启动。默认仅启用 core。指定 `[runtime] name` 才启用 runtime，选择本地判断插件才启用 judge，配置 `[planner.model]` 才启用 planner。外部服务由应用自行管理。需要停用开机自启时执行 `sudo systemctl disable omni-agent.target`。

独立核验停止装置、控制权和实际启用列表后，现场人员可手动执行以下命令。

```bash
sudo systemctl start omni-agent.target
sudo /usr/bin/omni-agent status
# 仅文字模式
sudo -u omni-agent /usr/bin/omni-agent chat
```

现场变更时先确认设备停稳，再停止服务，编辑 `/etc/omni-agent/robot.toml`，执行 `sudo /usr/bin/omni-agent enable`。启动器会取消不再需要的单元和附加组。检查通过只表明配置符合约定，真实的收音、制动、失联和急停都需要现场验证。

### 在虚拟环境中使用 wheel

安装 `spacemit-omni-agent` wheel 后，可以按[独立接入示例](../README.md#独立接入自己的机器人)启动模拟本体，或用应用提供的配置运行进程。请让各进程使用同一份 `--root` 和 `--config`。虚拟环境的创建、替换和回退由应用负责。

| 路径 | deb 安装后的用途 |
|---|---|
| `/usr/bin/omni-agent` | 命令入口 |
| `/etc/omni-agent/robot.toml` | 应用配置，首次通过 `enable --config` 导入 |
| `/etc/omni-agent/secrets.env` | 模型密钥，root 所有且模式为 0600，仅注入慢脑 |
| `/var/lib/omni-agent/` | 会话、记忆、图像和本机状态 |
| `/run/omni-agent/` | 套接字和进程配置 |
| `/usr/lib/systemd/system/omni-agent*` | deb 提供的服务和 target |

## 本地数据与日志

核心的语音事件、播报和快脑判断日志不打印对话原文。任务记忆和慢脑会话仍可能包含原话、地点和图像，
用于任务恢复与上下文。请限制状态目录的访问权限。分享诊断信息前，请检查日志和配置，
不要附上状态目录、现场地图、标定文件或 `secrets.env`。

## 排障

| 现象 | 看什么 |
|---|---|
| 服务起不来、反复重启 | `omni-agent status`；`journalctl -u omni-agent-core -e`；`omni-agent check` |
| 日志里"启动前校验不通过，不启动" | 按提示改 `robot.toml`；`omni-agent check --show` 打印拆给各进程的配置 |
| 核心连不上语音前端 | `omni-agent status` 的"语音前端"一行：套接字在不在，属组是不是语音配置中的 `group`、权限是不是 0660；语音前端放套接字的目录也要让这个组能进 |
| 慢脑一直说"我现在想不了复杂的事" | `secrets.env` 里的 key、`[planner.model] base_url`、网络；`journalctl -u omni-agent-planner -e` |
| 连不上本体 | `journalctl -u omni-agent-runtime -e`；runtime 不归启动器起时看 `omni-agent status` 的本体一行：套接字在不在，属组是不是 `[runtime] group`、权限是不是 0660 |
| 连不上判断服务 | 启动器起的看 `journalctl -u omni-agent-judge -e`；自己起的看 `omni-agent status` 的判断服务一行：套接字在不在，属组是不是判断服务配置中的 `group`、权限是不是 0660。连不上时快脑只用规则和语法 |

## 配置项

应用可以直接提供完整配置。已有部署可继续用 `template` 引用包内模板，本机配置逐层覆盖模板中的表，其他值整体替换。执行 `omni-agent check --config ./robot.toml --show` 可在安装前检查各进程的参数。

- **停止来源**。所有模式都要填写 `stop_sources`。默认 `interaction = "voice"` 要求配置 `[plugins.voice]` 并支持唤醒即停，语音掉线不会切换成文字模式。
- **启动进程**由配置决定。核心始终启动。写了 `[runtime] name` 才启动本体，写了 `[planner.model]` 才启动慢脑。判断服务默认关闭，选择本机 Intent 时单独启动。语音服务由外部管理。
- **套接字和数据目录**由启动器按固定位置填（`/run/omni-agent/<名字>.sock`、`/var/lib/omni-agent/`），配置里写了会报错。
- **还没接**：持续视觉插件（顶层 `[vision]`、`camera_owner`）、显示、MCP 工具，配置里出现就不通过。接的时候：相机等独占设备要声明所有者，MCP 工具逐个声明白名单和风险等级、会让机器人动的不能出现。
- **密钥和站点数据不进 git**：key 在 `secrets.env`，token、地图、地点名在设备上或 runtime 里。
- 各进程那几段的字段定义和校验在各进程自己的代码里（慢脑：`robot_brain/src/robot_brain/planner/config.py`；核心：`robot_brain/src/robot_brain/core.py` 的 `CoreConfig`），启动器的 `check` 把拆出来的 JSON 交给各进程的 `--check`，自己只做跨进程的校验。

### 纯文字交互

将 `interaction = "text"` 写在 TOML 的第一个表之前，省略 `[plugins.voice]` 和 `robot.wake_word`。文字模式不使用语音听错表。可选的判断服务和慢脑仍按配置启用。

```toml
interaction = "text"
stop_sources = ["estop"]

[runtime]
socket = "/run/visitor-robot/body.sock"
```

文字模式没有唤醒即停。必须有独立于大脑的硬件急停（`estop`）或遥控停止（`remote`）。仅声明 `app` 不通过。`check` 无法验证硬件，请在接入真机前实测。仅靠客户端退出或 `/stop` 无法保证物理制动。

- deb 系统服务启动后运行 `sudo -u omni-agent /usr/bin/omni-agent chat`。开发机可用[前台启动方式](../README.md#独立接入自己的机器人)，在两个终端使用相同的 `--root`。
- `omni-agent status` 显示本地控制套接字 `/run/omni-agent/text.sock`，权限为 0600。一次只允许一个终端。未连接时，核心不提交运动指令。
- 输入一行指令并回车。`/stop` 优先处理，跳过判断、提问和确认，丢弃尚未执行的输入，取消任务。动作结束后，执行器还会在 `cancel_timeout_s` 内查询同一租约的 `status`，核对本体静止且无活动动作。取消超时或仍持有控制权却未能核实静止时，沿用急停锁存流程。若无法确认停下，立即使用独立停止装置。
- `/quit`、终端退出或连接断开都会取消当前任务。重连不会自动继续。请保持交互连接，避免把单条动作通过管道发完就关闭输入。

### 接入慢脑

[planner.toml](../examples/external_body/planner.toml) 是完整的文字加慢脑配置。语音应用只需把其中的 `[planner.model]` 表追加到自己的配置。将 `base_url`、`model` 和 `context_window` 改成实际服务参数。慢脑会在基础地址后追加 `/chat/completions`，需要 `/v1` 的服务请把它写进基础地址。

**前台开发**时，在应用的私有目录创建权限为 0600 的 `.env`，填入一行 `LLM_API_KEY=实际密钥`。也可以在运行 `check` 和 `run planner` 的终端中设置这个环境变量。不要把密钥写进 TOML 或提交到版本库。

```bash
# 与核心使用同一份应用配置和 --root，在独立终端保持 planner 运行
omni-agent --root "$HOME/.omni-agent" check --config ./robot.toml --show
omni-agent --root "$HOME/.omni-agent" run planner --config ./robot.toml
```

核心和文字终端的前台命令见[独立接入](../README.md#独立接入自己的机器人)。开发机直接运行的进程沿用当前用户的组权限，`runtime.group` 只给 systemd 单元配置附加组。

**deb 安装**时，将同样的一行放进 `/etc/omni-agent/secrets.env`，文件归 root 所有，权限 0600。确认 `runtime.group` 是设备上已存在的组，对套接字所在目录有进入权限、对套接字有连接权限。然后按[本地 deb](#本地-deb)的步骤校验和启用。文字加慢脑应列出 `core` 和 `planner`。配置检查不访问模型服务，实际模型回复需要另行验证。

### 选择插件

启动器只读取已选择的[插件声明](../plugins/README.md)。`omni-agent check --show` 可以查看所选插件、进程和展开的配置。它不启动 VoiceKit、不连接设备，也不加载 Intent 模型。VoiceKit 的角色由服务端在连接时授予，配置方法见 [VoiceKit](../plugins/voicekit/README.md)。

在 `[plugins.voice]` 和 `[plugins.judge]` 中指定 `provider`。`voicekit` 和 `direct` 都要求语音服务在握手中明确报告 `role = "controller"` 及布尔值 `hearing`。缺字段时核心会拒绝连接。文字模式不配置语音插件。

选择本地 [Intent SDK](../plugins/intent/README.md) 时指定 `model_dir` 并安装匹配的 wheel。连接已有判断服务时选 `direct` 并提供 `socket`。不用判断服务时省略整段。切换插件或附加组后，deb 用户须重新执行 `enable`。

### 应用配置示例

[最小配置](../examples/external_body/robot.toml)无需模型即可校验。以下按段说明可选项，按设备实际能力填写。角色和回复篇幅只进入慢脑提示词，不会截断安全确认、改动权限检查或绕开动作核验。

```toml
stop_sources = ["remote"]         # 只填写实际存在的 remote 遥控、estop 硬件急停或 app 停止

[robot]
name = "小舟"
body = "室内移动机器人"
persona = "负责为来访者引路。"
language = "中文"
wake_word = ""                    # 与语音前端一致
max_reply_sentences = 2           # 普通回答的默认句数上限
max_reply_chars = 40              # 普通回答的默认字数上限

[runtime]                         # 外部服务只接收 socket 和可选的 group
socket = "/run/visitor-robot/body.sock"
# group = "visitor-robot"

[core.vision]                     # 通过本体 camera.* 按需取图
default_view = ""                 # 空值使用第一个视角，也可指定 camera.views 返回的 view_id
look_near_m = 1.0                 # 进入此距离时取图，单位为米
look_near_poll_s = 0.3            # 位置查询间隔，单位为秒

[plugins.voice]
provider = "voicekit"
group = "voicekit"                # 语音套接字的属组，只给 brain-core
# socket = "/run/voicekit/voice.sock"

[plugins.judge]                   # 可选，未安装 Intent 时删掉整段
provider = "intent"
model_dir = "/var/lib/omni-agent/models/laya-multilingual-v1"
model_id = "laya-multilingual-v1"  # 登记过的版本启动前逐文件校验
engine = "laya"                   # Intent 的预设，不写是 laya；模型和预设不配套时才改
threads = 4
pad_multiple = 16
# 使用已有判断服务时，将这一段替换成 provider = "direct" 和以下两项
# socket = "/run/acme/judge.sock"  # 它监听的套接字，说判断服务契约 judge/1
# group = "acme"                  # 它的套接字的属组；brain-core 会加进这个组

[planner.model]                   # 模型的属性按厂商文档填；写了这一段才起慢脑
base_url = "https://api.deepseek.com"
model = "<模型名>"
context_window = 131072           # 上下文窗口；预算按它推算，硬上限 ≤ 窗口 − 输出上限 − 余量
max_output_tokens = 8192          # 每次请求的输出上限（含推理），不超过厂商允许的最大值
vision = false                    # 能不能直接看图；眼睛查询的画面只给慢脑自己看（核心不描述），要看图就得开
keep_warm_s = 15                  # 每隔这么久在到厂商的连接上发一次小请求把它留住，提问时不用再查域名、握手；0 不做
first_byte_timeout_s = 8          # 请求发出去这么久没有任何回音就换一条新连接重试
give_up_after_s = 30              # 一次提问连重试在内过了这么久还没成就不再试，机器人说没办成
api_key_env = "LLM_API_KEY"       # 只写变量名；key 放 /etc/omni-agent/secrets.env

[planner.model.extra.planning]    # 按用途追加到请求体的厂商字段（思考档位等），待回放实测
[planner.model.extra.summary]

[planner.limits]
max_round_s = 600                 # 每轮总时长，含等动作结果；会导航的机器人要更长
max_steps = 40
max_wakes = 30
query_timeout_s = 30              # 眼睛查询走本机还是远端，差别很大

# [[planner.skills]] 可选，可以写多条：技能，一件事在这个现场的固定做法，进慢脑的系统提示词。
# 用户说的事对得上 when，慢脑就照 steps 做，不用每次把流程说一遍。能用的还是能力目录里的动作和已经标好的地名，
# 每一步照常过确认和限权；一轮的时长照样受 [planner.limits] max_round_s 管，流程长就把它调大。
# name = "找会议室"
# when = "用户让你找会议室、看看哪间会议室没人"
# steps = """
# 1. 按会议室A、会议室B、会议室C 的顺序去，每到一间向左转 90 度，看一眼里面有没有人。
# 2. 回起点，汇报哪间没人。
# """

# [planner.context] 可选：soft_tokens / hard_tokens / retain_tokens（不写就按窗口推算）、
# keep_frames、keep_tool_results、reasoning_passback、retire_reasoning、image_max_side / image_quality / image_detail
```

```toml
[core.limits]                     # brain-core；数值都待实测
confirm_timeout_s = 15            # 确认问句不回答按否；从问句播完算起
stall_after_s = 3                 # 慢脑在想、用户这么久没听到声音，核心说一句兜底的话
stall_again_s = 15                # 还没想好，再说第二句
motion_budget = 12                # 一个任务里慢脑连续发的运动步数上限，超了要重新确认
cancel_timeout_s = 2              # 唤醒发 cancel 后等确认停下的时限，超时升级为急停（锁存）
followup_s = 5                    # 听的门：机器人说完这么久之内开口的话不用唤醒
wake_window_s = 5                 # 听的门：唤醒后这么久之内开口的话算指令

[core.fast]                       # 快脑：规则和关键字/语法总是开
ack = true                        # 直接执行后先说一句固定短应答（"好的。"），排队播报的机器人可以关掉省一次合成
judge_timeout_s = 1               # 一句话最多等判断服务多久，超了按没有答案
judge_intent_threshold = 0.5      # 选中的能力自己的概率至少这么高才采信
# exact = true 可选用整句动作表，关闭通用动作语法。固定叫停仍优先，判断服务仍可选。
# 此模式允许明确配置的动作覆盖同名通用动作或结束对话短语。默认关闭。
# beyond：这台机器人标准词表以外的动作怎么说（跳、空翻……）。句子里有这些词就交慢脑，免得快脑只认出同一句里的
# 方向（"向前跳一下"成了往前走）。随机器人变，写在它的模板里；不写就没有这条。词本身不能是快脑认得的指令，
# 否则核心不启动。
# beyond = ["跳", "空翻", "倒立"]
# judge_socket 由启动器按判断插件配置填写。
# judge_labels 是两个作用：这张表就是 S1 的白名单，只有列出来的能力由快脑决定，
# 其余（导航、多步、查询、目录里没写的）一律交慢脑；值就是给判断服务看的选项措辞。
# 两个保留键 "stop" / "none" 是"停下"和"以上都不是"（闲聊、提问、白名单外的事都算这一项）。
[core.fast.judge_labels]
"stop" = "停下"
"none" = "以上都不是"
"body:move_relative" = "往前走"
"body:rotate_relative" = "原地转身"
"body:stand" = "站起来"
"body:sit" = "坐下"
"body:lie_down" = "趴下"
"body:wave" = "打招呼"
# 听错表：语音识别稳定地把某句指令听成别的字时，左边写听成的写法，右边写它其实是哪句。整句去掉标点后和
# 左边完全一样才换；只管快脑，交慢脑的仍是原句。左边不能是快脑本来认得的指令，右边必须是快脑认得的说法，
# 否则核心不启动。
[core.fast.misheard]
"好下" = "趴下"
# 口令表：标准词表以外的能力，给它几句固定口令，不接大模型也能用。整句去掉标点后完全一样才算。
# 右边写能力 id，或者写 "stop"（和说"停下"一样，正在做的动作全停）。参数要都能省略，风险要是 normal，
# elevated 的照旧交慢脑确认。默认模式下左边不能是快脑本来认得的指令。
[core.fast.phrases]
"开始巡检" = "body:inspect"
"结束巡检" = "stop"

# 本地确认表只接 elevated 能力。核心发起一次确认，拒绝和超时都不提交。无需启用慢脑。
# [core.fast.confirm_phrases]
# "表演转圈舞" = "body:spin_dance"
# 固定回复不下发动作，用户可在正常追问窗口说下一句。
# [core.fast.replies]
# "来段表演" = "想看哪个节目？"

[core.memory]                     # 记忆：存在 /var/lib/omni-agent/core/memory.db
keep_days = 30                    # 做过的、听到的、说过的留多少天；10 万条约 30 MB，按存储空间配

[core.lines]                      # 核心自己说的固定的话，随语言；不写用中文默认值
thinking = "我想一下。"
planner_offline = "我现在想不了复杂的事，等一下再试试吧。"
resume = "刚才的事还没做完，要接着做吗？"   # 唤醒打断的巡航这类任务挂起，插进来的事做完后问

[core.exclude]                    # 来源 → 不许它发起的能力 id（在限权表之上再排除）
planner = []
```

## 接一款新机器人

大脑不为某一款机器人改代码：一款机器人接进来，要的是一个说本体契约的 runtime 和一份本机配置。我们自己的 go2、g1、灵龙和客户自己的机器人走同一条路。

### 1. 写 runtime：实现本体契约 `body/1`

规范在 [contracts/body](../contracts/body/README.md)（消息和语义）、[contracts/safety](../contracts/safety/README.md)（本体安全义务）、[contracts/envelope](../contracts/envelope/README.md)（传输）。只对着规范实现，不引用 `robot_brain`；用什么语言随意，传输是 Unix 套接字上每行一个 JSON，runtime 是服务端。

- 在主连接和停止连接上分别发送 `hello`，包含契约版本、同一设备和启动标识、完整状态与能力描述符。必选与可选项见[接入规范](../contracts/README.md)。
- 租约、动作（`action_key` 幂等，结束带效果核验）、停止（锁存，解锁只走操作员入口）。
- 控制权什么时候交给大脑由 runtime 自己定（例如 Go2 遥控切到 AI 档），大脑只看状态里的 `owned`；遥控、厂商 App 抢回控制时作废 epoch、取消动作。
- 本体安全全在 runtime 里：运动命令过闸门、停止时停下所有运动来源；大脑的限权替代不了它。
- 能力尽量对上标准词表（`motion.move_relative`、`posture.sit` 等）：快脑的语法只认标准能力，说"往前走两米"能直接做；自定义能力（比心、开门）只有慢脑能用，靠描述符的 `title`、`description` 来选，按 `deploy` 的语言写。

先按[模拟本体验证步骤](../runtimes/README.md#验证模拟本体)了解测试工具，再为自己的本体准备隔离的假驱动和测试口，使用 `omni-agent conformance body --strict` 验证覆盖范围。

### 2. 选接法

Robotics 应用优先自行启动本体服务。导航、标点、相机和 ROS 参数由本体应用管理。显式查询视角优先于 `default_view`。未指定视角、到点观察、路过观察和失败观察都使用默认视角。指定的视角不存在时取图失败，不能改用其他方向的画面。距离和轮询间隔必须是大于零的有限数值。

| | 由启动器起 | 自己起 |
|---|---|---|
| 适合 | Python 写的，或者能用一个 Python 模块包一层的 | 别的语言、自己的服务管理、已经在跑的程序 |
| 怎么交付 | Python 包，在入口点组 `omni_agent.runtimes` 里注册名字 | 自己装、自己起 |
| 跑在 | `omni-agent` 用户下，`omni-agent-runtime` 服务 | 自己的用户 |
| 套接字 | 启动器给：`/run/omni-agent/body.sock` | 自己定，0660、属组让 `omni-agent` 能进（[contracts/envelope](../contracts/envelope/README.md)），写进 `[runtime] socket`、`group` |
| 配置 | `[runtime]` 里的其余字段，拆成 JSON 交给它 | 自己的 |
| 升级 | deb 由系统包管理器分别升级 | 应用自行升级，大脑检查 `hello` 里的契约版本 |

由启动器起的，包里要有：

- 入口点：

  ```toml
  [project.entry-points."omni_agent.runtimes"]
  acme = "acme_runtime"            # 名字写进 [runtime] name，模块能 python -m 跑
  ```

- 命令行接 `--config <JSON>` 和 `--check`（只校验、不启动，通过时退出码 0）。JSON 是 `[runtime]` 里除 `name`、`setup` 以外的字段，加上 `socket`。
- 托管本体需要 ROS 时，可在 `[runtime] setup` 指定服务账号能读取的环境脚本。启动器先加载脚本，再运行模块。模块的 `--check` 应验证 ROS 依赖能否加载。
- 使用 deb 时须预先安装系统 Python 可发现的本体包。启动器不代装本体。

### 3. 写本机配置

没有现成模板的机器人不写 `template`，`/etc/omni-agent/robot.toml` 里写全：

```toml
stop_sources = ["remote", "estop"]   # 这台机器人上真有的停止来源

[robot]
name = "阿克"
body = "轮式机器人，高约 1 米"

[runtime]                            # 由启动器起
name = "acme"
# 自己起的写 socket、group，不写 name

[plugins.voice]
provider = "voicekit"
socket = "/run/voicekit/voice.sock"
group = "voicekit"

[planner.model]
base_url = "https://api.deepseek.com"
model = "<模型名>"
context_window = 131072

# 快脑白名单：键是 body:<runtime 的 capability_id>，只列能直接做、做错也不要紧的运动
[core.fast.judge_labels]
"stop" = "停下"
"none" = "以上都不是"
"body:move" = "往前走"
"body:turn" = "原地转身"
```

快脑白名单不写就不收窄，会动的机器人建议写上。然后用 `omni-agent check` 校验配置，按[装机步骤](#装机)启用并核对服务。

### 4. 复用模板

`deploy/omni_agent/templates/<型号>.toml` 记录停止源、runtime 名、机器人档案和快脑白名单。型号与包可以多对一。G1 和灵龙共用 `humanoid`，`[runtime] operator` 决定目标机型。本体包由部署方单独提供，模板不会自动下载驱动。

## 一致性用例

自动验收时建议加 `--strict`。请只连接隔离的假驱动，测试会发动作、复位、重启并注入故障。下面的预期对应[模拟本体](../examples/external_body/conformance.toml)，写在测试 profile 中，与装机配置分开。

```toml
[expect]
total = 33
skip = []
na = []
```

严格模式在启动被测进程前检查总数和编号。空选集、`--only` 筛选后计数不符、未知编号或非法预期返回 2。执行失败、出错、结果遗漏或重复、跳过与不适用名单不完全匹配返回 1。完全符合返回 0，`--json` 的结果列表格式不变。省略 `skip` 或 `na` 等同于空列表。普通模式仍可用于临时排查，跳过和不适用不使它失败。

判断服务同样支持 `--strict`，完整用例共 6 项。若实现只在模型就绪后监听，评审确认后可以在它自己的 `[expect]` 中写 `total = 6` 和 `skip = ["JG-6"]`。本体没有功能节点时按实际契约声明核实 `na`。不要用本次结果自动生成预期。

`omni-agent conformance body` 从外部连 runtime，跑契约里的一致性用例：信封 EN-1～5、本体 BC-1～15、安全 SC-1～13（[contracts/body](../contracts/body/README.md)、[contracts/safety](../contracts/safety/README.md)）。给写 runtime 的人自测，也给我们验收。

```bash
python3 -m pip install '.[conformance]'          # 多装一个 jsonschema，按契约的 schema 校验
omni-agent conformance body --profile test.toml --strict # 全跑并校验覆盖范围
omni-agent conformance body --profile test.toml --only 'SC-*' --json report.json
```

- runtime 要有测试模式：换上假驱动（和假功能节点、假存储），锁存照常落盘，另开一个测试口（[contracts/body/testing.md](../contracts/body/testing.md)）。测试口的指令都可选，要的没实现，那条用例跳过。没有接功能节点的 runtime 在测试口声明（hello 的 `nodes` 是空表），SC-11 记不适用。
- 结果分通过、不通过、出错、跳过、不适用。跳过是这次测不了，不算通过；不适用是这条规则在这台上没有对象，是 runtime 自己声明的，只有契约列出的情况能声明（[contracts/safety](../contracts/safety/README.md)「一致性用例」），验收时对着它的文档核对。有不通过或出错时退出码非零。runtime 的输出存在 `--log-dir`（默认临时目录），每条用例一个文件。
- 配了起停命令，每条用例前复位、重起 runtime，用例之间互不影响；没配就连已经在跑的 runtime，用例之间靠操作员解锁，SC-3（重启后仍锁存）跳过。

测试配置由 runtime 作者写（TOML，相对路径和命令的工作目录按它所在的目录）：

```toml
socket = "run/body.sock"              # 本体契约
test_socket = "run/test.sock"         # 测试口；不写就跳过要测试口的用例
x_commands = ["x.acme.debug"]         # runtime 自己的 x.* 指令，SC-8 也拿来试着解锁

[process]                             # 写了 start 就由执行器起停；不写就连已经在跑的
start = ["python3", "-m", "acme_runtime", "--test-mode", "--config", "test.json"]
reset = ["python3", "-m", "acme_runtime", "--reset-state", "run/state"]   # 把落盘的锁存写成没锁存（文件缺失按锁存，S-5）
unlock = ["acme-ctl", "unlock"]       # 操作员解锁；不起停 runtime 时用例之间靠它
ready_timeout_s = 30

[limits]
stop_receipt_s = 2                    # stop 回执最迟多久到（S-3 各步时限之和）
settle_s = 0.5                        # 看假驱动还有没有命令的窗口
lease_margin_s = 1                    # 租约到期后多久之内要看到处理结果
backlog_mb = 8                        # EN-3：积压到这么多的两倍还没断开就不通过

[actions]                             # 用哪个动作测；不写由执行器从能力描述符里挑
short = { capability_id = "sit" }
long = { capability_id = "move_relative", args = { direction = "forward", distance_m = 3 } }   # 要比租约长（SC-4）
skip = ["navigate_place"]             # BC-7、SC-5 不跑的能力（例如测试模式里没有地图）
```

`deploy/tests/conformance_target.py` 是执行器自测用的假 runtime（不是参考实现），`deploy/tests/test_conformance.py` 里有它的测试配置，可以照着看。

判断服务用 `omni-agent conformance judge` 跑 JG-1～6（[contracts/judge](../contracts/judge/README.md)）。测试配置示例如下，严格模式还需添加上面的 `[expect]` 表。

```toml
socket = "run/judge.sock"
[process]                             # 写了 start 就由执行器起停；不写就连已经在跑的，JG-6 跳过
start = ["python3", "my_judge.py", "--socket", "run/judge.sock"]
ready_timeout_s = 60                  # 加载模型要多久（Intent 加载加预热约 7 s）
```

- 判断服务无状态，执行器只起一次；JG-6 要看模型加载中那段时间，单独重起一次，连上时已经就绪（先加载完再开套接字，我们的 Intent 插件就是这样）就跳过。
- 一致性用例只查契约：格式、错误码、概率合法、无状态。答得准不准要在自己的句子上评测，特别是会不会选"以上都不是"。
- `deploy/tests/judge_target.py` 是执行器自测用的最小判断服务，也可以照着写。

## 开发

```bash
uv build --wheel                                          # 打包到 dist/（或 python3 -m pip wheel --no-deps -w dist .）
python3 -m unittest discover -s deploy/tests              # 启动器和一致性执行器的测试（后者要 jsonschema，约 1 分钟）
PYTHONPATH=deploy:robot_brain/src python3 -m omni_agent --root /tmp/ra check --config my.toml
```

`--root` 把 `/etc`、`/run`、`/var/lib`、`/opt` 都挪到这个目录下；`run` 和 `check` 会读当前目录的 `.env`（模板是仓库根目录的 `.env.example`）。
