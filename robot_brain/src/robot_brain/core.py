"""brain-core 进程入口：组装模块，按依赖顺序启动，收到 SIGINT / SIGTERM 后倒序停止。

    python -m robot_brain.core --config core.json             # 运行
    python -m robot_brain.core --config core.json --stdin     # 运行，从标准输入读文字（/wake 表示按键唤醒）
    python -m robot_brain.core --config core.json --check     # 只校验配置

配置是启动器从 deploy 的 TOML 生成的 JSON，字段见 CoreConfig。
核心处理文字与可选语音输入，协调快脑、慢脑、记忆和动作执行。按需取图通过本体的 camera.* 完成。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import sys
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Callable

from robot_brain.arbiter import Arbiter, ArbiterConfig, Lines, VisionConfig, parse_yes_no
from robot_brain.arbiter.inbox import Inbox
from robot_brain.authority import Authority, AuthorityConfig
from robot_brain.body import Body, BodyConfig
from robot_brain.catalog import Catalog
from robot_brain.component import Component, serve
from robot_brain.executor import Executor, ExecutorConfig
from robot_brain.expression import Expression
from robot_brain.fast import FastBrain, bare, beyond_problem, misheard_problem, numbers, phrase_problem
from robot_brain.fast.judge import JudgeConfig, JudgeLink
from robot_brain.ids import boot_tag
from robot_brain.memory import Memory, MemoryConfig
from robot_brain.ops import Ops
from robot_brain.planner.link import PlannerLink, PlannerLinkConfig
from robot_brain.policy import PolicyDelegate
from robot_brain.senses import Senses
from robot_brain.senses.text import TextPort
from robot_brain.senses.voice import VoiceConfig, VoicePort
from robot_brain.settings import build as build_config
from robot_brain.tasks import Tasks

log = logging.getLogger(__name__)


@dataclass
class CoreLimits:
    """[core.limits]：确认、沉默兜底、预算、取消的时限。数值都待实测。"""

    confirm_timeout_s: float = 15.0  # 确认问句不回答按否
    stall_after_s: float = 3.0       # 慢脑在想、用户这么久没听到声音，说一句兜底的话
    stall_again_s: float = 15.0      # 还没想好，再说第二句
    motion_budget: int = 12          # 一个任务里慢脑连续发的运动步数上限，超了要重新确认
    cancel_timeout_s: float = 2.0    # 唤醒发 cancel 后等确认停下的时限，超时升级为 stop
    followup_s: float = 5.0          # 听的门：机器人说完这么久之内开口的话不用唤醒（初值同语音前端的命令窗口）
    wake_window_s: float = 5.0       # 听的门：唤醒后这么久之内开口的话算指令（初值同上）


@dataclass
class CoreFast:
    """[core.fast]：快脑。规则和语法总是开；判断服务（contracts/judge）可选，默认不接。"""

    ack: bool = True                 # 快脑直接执行后先说一句固定短应答（"好的。"），deploy 可以关
    judge_socket: str = ""           # 判断服务的套接字（[plugins.judge]）；空 = 不接，只用规则和语法
    judge_timeout_s: float = 1.0     # 一句话最多等判断服务多久，超了按没有答案
    judge_intent_threshold: float = 0.5  # 选中的能力自己的概率至少这么高才采信
    # 白名单兼选项措辞：能力 id → 给判断服务看的标签。
    # 这张表就是 S1 能决定的动作，表外的一律交慢脑；两个保留键 "stop" / "none" 是"停下"
    # 和"以上都不是"。不配整张表时不收窄（测试和离线用）。
    judge_labels: dict[str, str] = field(default_factory=dict)
    # 听错表：识别稳定地把某句指令听成的写法 → 它其实是哪句（"好下" → "趴下"）。
    # 整句去掉标点后和左边一样才换；只管快脑，交慢脑的仍是原句。
    misheard: dict[str, str] = field(default_factory=dict)
    # 这台机器人标准词表以外的动作词：句子里有就交慢脑，免得语法只认出同一句里的方向
    # （"向前跳一下"成了往前走）。随机器人变，写在它的模板里；不配就没有这条。
    beyond: list[str] = field(default_factory=list)
    # 口令表：整句 → 能力 id，或者 "stop"（"跟着我" → "body:follow_person"，"别跟了" → "stop"）。
    # 不问判断服务和慢脑，之后的限权、控制权、抢占、叫停和别的快脑指令完全一样。
    phrases: dict[str, str] = field(default_factory=dict)
    # 自定义动作词表。exact 关闭通用动作语法，保留明确叫停和可选的判断服务。
    exact: bool = False
    replies: dict[str, str] = field(default_factory=dict)
    confirm_phrases: dict[str, str] = field(default_factory=dict)


@dataclass
class CoreMemory:
    """[core.memory]：记忆。"""

    keep_days: float = 30.0          # 做过的、听到的、说过的留多少天


@dataclass
class CoreConfig:
    """deploy 给 brain-core 的那几段：[core.limits]、[core.fast]、[core.memory]、[core.lines]、[core.exclude]。

    其余参数（指令超时、重连间隔、续租失败次数等）是实现细节，留在各模块的 *Config 里，不进 deploy。
    """

    limits: CoreLimits = field(default_factory=CoreLimits)
    fast: CoreFast = field(default_factory=CoreFast)
    memory: CoreMemory = field(default_factory=CoreMemory)
    vision: VisionConfig = field(default_factory=VisionConfig)
    lines: Lines = field(default_factory=Lines)                      # 核心自己说的固定的话，随语言
    exclude: dict[str, list[str]] = field(default_factory=dict)      # 来源 → 不许它发起的能力 id
    body_socket: str = "/run/omni-agent/body.sock"                  # 启动器按部署目录填写
    planner_socket: str = "/run/omni-agent/planner.sock"
    voice_socket: str = ""  # 语音前端（[plugins.voice]）；空 = 没有语音，只收文字
    text_socket: str = ""   # interaction = "text" 时由启动器填，空 = 不监听文字控制
    state_dir: str = ""  # 启动器填（/var/lib/omni-agent/core）；空 = 记忆只在内存里


def load_config(raw: dict[str, Any]) -> CoreConfig:
    config: CoreConfig = build_config(CoreConfig, raw, "core")
    if config.text_socket and config.voice_socket:
        raise ValueError("文字控制不能和语音控制同时开启")
    vision = config.vision
    if vision.default_view.strip() != vision.default_view:
        raise ValueError("vision.default_view 不能带首尾空白")
    for name in ("look_near_m", "look_near_poll_s"):
        value = getattr(vision, name)
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"vision.{name} 必须是大于 0 的有限数值")
    lim = config.limits
    for where, value in [
        ("limits.confirm_timeout_s", lim.confirm_timeout_s),
        ("limits.stall_after_s", lim.stall_after_s),
        ("limits.motion_budget", lim.motion_budget),
        ("limits.cancel_timeout_s", lim.cancel_timeout_s),
        ("limits.followup_s", lim.followup_s),
        ("limits.wake_window_s", lim.wake_window_s),
    ]:
        if value <= 0:
            raise ValueError(f"{where} 必须大于 0，现在是 {value}")
    if lim.stall_again_s <= lim.stall_after_s:
        raise ValueError("limits.stall_again_s 要大于 stall_after_s")
    if config.memory.keep_days <= 0:
        raise ValueError(f"memory.keep_days 必须大于 0，现在是 {config.memory.keep_days}")
    sources = {"fast", "planner", "trigger", "proactive", "operator"}
    unknown = sorted(set(config.exclude) - sources)
    if unknown:
        raise ValueError(f"exclude 的来源只能是 {' / '.join(sorted(sources))}，不认识 {', '.join(unknown)}")
    for source, ids in config.exclude.items():
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise ValueError(f"exclude.{source} 应该是能力 id 的列表")
    fast = config.fast
    if fast.judge_timeout_s <= 0:
        raise ValueError(f"fast.judge_timeout_s 必须大于 0，现在是 {fast.judge_timeout_s}")
    if not 0 <= fast.judge_intent_threshold <= 1:
        raise ValueError(f"fast.judge_intent_threshold 要在 0～1 之间，现在是 {fast.judge_intent_threshold}")
    bad = {k for k, v in fast.judge_labels.items() if not isinstance(v, str) or not v.strip()}
    if bad:
        raise ValueError(f"fast.judge_labels 的措辞要是非空字符串：{', '.join(sorted(bad))}")
    for heard, meant in fast.misheard.items():
        if why := misheard_problem(heard, meant):
            raise ValueError(f"fast.misheard 的「{heard}」这一行不对：{why}")
    if not isinstance(fast.beyond, list):
        raise ValueError("fast.beyond 应该是词的列表")
    for word in fast.beyond:
        if why := beyond_problem(word):
            raise ValueError(f"fast.beyond 的 {word!r} 不对：{why}")
    misheard = {bare(heard) for heard in fast.misheard}
    seen = {}
    for table, entries in (("phrases", fast.phrases), ("confirm_phrases", fast.confirm_phrases),
                           ("replies", fast.replies)):
        for phrase, target in entries.items():
            key = numbers.normalize(bare(phrase))
            why = phrase_problem(phrase, "reply:text" if table == "replies" else target,
                                 exact=fast.exact and table == "phrases")
            if table != "phrases" and (not isinstance(target, str) or not target.strip() or target == "stop"):
                why = "需要指定能力或答复"
            if key in seen and seen[key] != (table, target):
                why = "规范化后与另一条口令冲突"
            seen[key] = (table, target)
            if not why and bare(phrase) in misheard:
                why = "听错表里也有这一句"
            if not why and target != "stop" and parse_yes_no(phrase) is not None:
                why = "这是回答确认用的话"
            if why:
                raise ValueError(f"fast.{table} 的「{phrase}」这一行不对：{why}")
    _check_lines(config.lines)
    return config


# 固定的话里允许的占位符；其余的花括号会在说的时候出错，启动前就报
_PLACEHOLDERS = {"confirm": {"actions": "x"}, "confirm_checks": {"checks": "x"}, "budget": {"n": 1},
                 "cannot_move": {"reason": "x"}}


def _check_lines(lines: Lines) -> None:
    for f in fields(lines):
        text = getattr(lines, f.name)
        try:
            text.format(**_PLACEHOLDERS.get(f.name, {}))
        except (KeyError, IndexError, ValueError) as e:
            allowed = "、".join("{" + k + "}" for k in _PLACEHOLDERS.get(f.name, {})) or "不能有占位符"
            raise ValueError(f"lines.{f.name} 的占位符不对（{e!r}）：{allowed}") from e


@dataclass
class Core:
    """字段顺序就是启动顺序：被依赖的在前。仲裁器最后启动、最先停止，开始做决策时其他模块都已就绪。"""

    ops: Ops
    memory: Memory
    body: Body
    senses: Senses
    catalog: Catalog
    expression: Expression
    executor: Executor
    policy: PolicyDelegate
    authority: Authority
    judge: JudgeLink
    fast: FastBrain
    tasks: Tasks
    planner: PlannerLink
    arbiter: Arbiter

    def components(self) -> list[Component]:
        return [getattr(self, f.name) for f in fields(self)]


def build(config: CoreConfig | None = None, *, body: BodyConfig | None = None,
          planner: PlannerLinkConfig | None = None, executor: ExecutorConfig | None = None,
          arbiter: ArbiterConfig | None = None, voice: VoiceConfig | None = None,
          fast: FastBrain | Callable[[Catalog], FastBrain] | None = None, memory: MemoryConfig | None = None) -> Core:
    """组装。本体连接只交给能力目录（读描述符）和执行器（唯一出口）。

    body / planner / executor / arbiter / voice / fast / memory 给测试换实现（更短的超时、只走慢脑）；
    fast 可以是一个已经建好的 FastBrain（测试用）或接收 catalog 和 judge 的工厂。
    """
    config = config or CoreConfig()
    lim = config.limits
    tag = boot_tag()
    inbox = Inbox()
    ops = Ops()
    memory_ = Memory(memory or MemoryConfig(path=str(Path(config.state_dir) / "memory.db") if config.state_dir else "",
                                            keep_days=config.memory.keep_days))
    body_ = Body(body or BodyConfig(socket=config.body_socket))
    senses = Senses(inbox)
    voice_config = voice
    if voice_config is None and config.voice_socket:
        voice_config = VoiceConfig(socket=config.voice_socket)
    if voice_config is not None:
        senses.voice = VoicePort(senses, voice_config)
    if config.text_socket:
        if voice_config is not None:
            raise ValueError("文字控制不能和语音控制同时开启")
        senses.text = TextPort(senses, Path(config.text_socket))
    catalog = Catalog(body_, senses)
    expression = Expression(senses)
    executor_ = Executor(
        body_, senses, catalog, inbox, executor or ExecutorConfig(cancel_timeout_s=lim.cancel_timeout_s), tag=tag
    )
    policy = PolicyDelegate(executor_)
    authority = Authority(catalog, AuthorityConfig(exclude=config.exclude, motion_budget=lim.motion_budget))
    judge = JudgeLink(inbox, JudgeConfig(socket=config.fast.judge_socket, timeout_s=config.fast.judge_timeout_s,
                                         intent_threshold=config.fast.judge_intent_threshold))
    if callable(fast):
        brain = fast(catalog, judge)
    elif fast is not None:
        brain = fast
    else:
        brain = FastBrain(catalog, judge, labels=config.fast.judge_labels,
                          misheard={} if config.text_socket else config.fast.misheard,
                          beyond=config.fast.beyond, phrases=config.fast.phrases, exact=config.fast.exact,
                          replies=config.fast.replies, confirm_phrases=config.fast.confirm_phrases)
    tasks = Tasks(memory_, inbox, tag=tag)
    link = PlannerLink(inbox, planner or PlannerLinkConfig(socket=config.planner_socket))
    arbiter_ = Arbiter(
        inbox,
        brain,
        authority,
        executor_,
        expression,
        senses,
        link,
        tasks,
        catalog,
        memory_,
        arbiter
        or ArbiterConfig(
            confirm_timeout_s=lim.confirm_timeout_s,
            stall_after_s=lim.stall_after_s,
            stall_again_s=lim.stall_again_s,
            followup_s=lim.followup_s,
            wake_window_s=lim.wake_window_s,
            ack_fast=config.fast.ack,
            vision=config.vision,
            lines=config.lines,
        ),
    )
    return Core(
        ops,
        memory_,
        body_,
        senses,
        catalog,
        expression,
        executor_,
        policy,
        authority,
        judge,
        brain,
        tasks,
        link,
        arbiter_,
    )


async def _stdin(core: Core) -> None:
    """命令行试用：一行一句话；/wake 表示按键唤醒（hid）。"""
    core.senses.mouth.append(lambda text, meta: print(f"🗣 {text}", flush=True))
    reader = asyncio.StreamReader()
    await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    while line := await reader.readline():
        text = line.decode("utf-8", "replace").strip()
        if text == "/wake":
            core.senses.wake("hid")
        elif text:
            core.senses.hear(text)


async def _main(config: CoreConfig, stdin: bool) -> None:
    core = build(config)
    problems = core.ops.preflight()
    if problems:
        raise SystemExit("启动前校验不通过：" + "；".join(problems))
    reader = asyncio.create_task(_stdin(core)) if stdin else None
    try:
        await serve(core.components())
    finally:
        if reader is not None:
            reader.cancel()


def main() -> None:
    parser = argparse.ArgumentParser(prog="brain-core")
    parser.add_argument("--config", type=Path, help="启动器生成的 JSON 配置；不给用默认值")
    parser.add_argument("--check", action="store_true", help="只校验配置")
    parser.add_argument("--stdin", action="store_true", help="从标准输入读文字（试用）")
    args = parser.parse_args()
    try:
        raw = json.loads(args.config.read_text(encoding="utf-8")) if args.config else {}
        config = load_config(raw)
        if args.stdin and config.text_socket:
            raise ValueError("已启用文字控制，请用 omni-agent chat，不要再加 --stdin")
    except (OSError, ValueError) as e:
        raise SystemExit(f"核心配置不通过：{e}")
    if args.check:
        print("核心配置通过")
        return
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    asyncio.run(_main(config, args.stdin))


if __name__ == "__main__":
    main()
