"""仲裁器：唤醒即停、抢占、对话挂起与恢复。

单线程的事件循环：从收件箱一条条取消息处理，决策状态只在这里改，不加锁、可回放。
处理一条消息时不等任何慢操作：提交动作、发给慢脑、取消确认都另起任务，结果再投回收件箱。

一句话先问快脑，没把握交慢脑；慢脑的提议逐步检查后交执行器；确认、回答送回同一轮；
done 由核心根据动作记录判定任务终态；慢脑沉默太久核心说兜底话。
听到的、说出去的记进记忆；慢脑会话里没有的事从任务记录取，随下一次 plan 带过去。
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from robot_brain.authority import CONFIRM, DENY, EXECUTE
from robot_brain.blockers import READY
from robot_brain.catalog import check_args
from robot_brain.component import Component
from robot_brain.envelope import RemoteError, Reply, Unknown
from robot_brain.executor import CONFIRMED, RUNS_ON, STOP_FAILED, STOP_UNPERSISTED, STOPPED, Planned
from robot_brain.fast import ACT, ASK, STOP, Decision, bare
from robot_brain.memory import KINDS, MAX_LIMIT, MemoryUnavailable, parse_time
from robot_brain.tasks import ABANDONED, ACTIVE, COMPLETED, FAILED, INTERRUPTED, SUPERSEDED, Step, TaskError

if TYPE_CHECKING:
    from robot_brain.arbiter.inbox import Inbox, Msg
    from robot_brain.authority import Authority
    from robot_brain.catalog import Catalog
    from robot_brain.executor import Executor
    from robot_brain.expression import Expression
    from robot_brain.fast import FastBrain
    from robot_brain.memory import Memory
    from robot_brain.planner.link import PlannerLink
    from robot_brain.senses import Senses
    from robot_brain.tasks import Task, Tasks

log = logging.getLogger(__name__)



@dataclass
class Lines:
    """核心自己说的固定的话。语言随机器人档案，deploy 可以换。"""

    thinking: str = "我想一下。"
    thinking_long: str = "还在想，网络可能有点慢，再等我一下。"
    planner_offline: str = "我现在想不了复杂的事，等一下再试试吧。"
    failed: str = "抱歉，这件事没办成。"
    confirm: str = "要我{actions}吗？"
    confirm_checks: str = "请先确认{checks}。"
    budget: str = "已经连着做了 {n} 个动作，还要继续吗？"
    cancel_failed: str = "我没能确认停下来，已经急停，需要操作员解锁。"
    stop_unpersisted: str = "已急停，但锁存还没确认写入，请操作员检查。"
    stop_failed: str = "我停不下来，请马上用遥控停下！"
    text_stop_failed: str = "无法确认已停下，请立即使用硬件急停或遥控停止！"
    # 正在做的动作停不下来、要自己做完（本体对取消回 not_interruptible）：没有急停、没有锁存，
    # 照实说。第一句是被唤醒词打断时说的，第二句是用户明说"停"时说的，第三句是这时又来了新的动作指令（等它做完再做）
    runs_on: str = "这个动作停不下来，等我做完。"
    stop_runs_on: str = "这个动作停不下来，要马上停请用遥控。"
    queued: str = "等这个动作做完就做。"
    dismissed: str = "好的。"     # 用户说"退下 / 闭嘴"之后回一句，然后不再接着听；写成空串就不出声
    cannot_move: str = "现在不能动：{reason}。"  # 只说第一条原因，按类别换成下面的话；详细原因只进日志和慢脑
    blocked_link: str = "我和身体还没连上"
    blocked_latch: str = "急停还锁着，要操作员解锁"
    blocked_owner: str = "控制权还没交给我"
    blocked_ready: str = "身体还没准备好"
    blocked_hearing: str = "我现在听不到唤醒词，没法随时叫停我"
    blocked_unresolved: str = "上一个动作还没确认做完"
    ack: str = "好的。"          # 快脑直接执行后先说这一句
    stopped: str = "停下了。"     # 说话里的"停下 / 别动"之后回一句；停下本身不靠这句
    canceled: str = "好的，已取消。"
    resume: str = "刚才的事还没做完，要接着做吗？"  # 插进来的事做完，问要不要接着做挂起的任务
    ask_timeout: str = "没听到回答，这件事先不做了。"  # 慢脑问了问题没人答；写成空串就不出声


# 写在"动作结束"通知里给慢脑看的（不说给用户听）：这一步没成功，核心自动看了一眼
LOOKED = "这个动作没成功，系统取了默认视角的画面，附在后面"
LOOKED_ASKED = "这一步做成了，按你要的（look）取了默认视角的画面，附在后面"
LOOK_MISSED = "这一步做成了，但你要的那一眼没取到画面：还要看的话用 query kind=eyes"
LOOK_ASKED_S = 3.0               # 慢脑要的那一眼最多等这么久（没成功时自动看的那一眼关掉了也照这个等）
LOOKED_NEAR = "路过「{place}」时（离它 {d:.1f} m）按你要的（look_near）取了默认视角的画面，机器人没停，画面附在后面"
LOOK_NEAR_MISSED = "你要在路过「{place}」时看一眼，但没取到画面：{why}"


@dataclass
class VisionConfig:
    default_view: str = ""  # 空值沿用本体返回的首个视角
    look_near_m: float = 1.0
    look_near_poll_s: float = 0.3


@dataclass
class ArbiterConfig:
    confirm_timeout_s: float = 15.0  # 确认问句的超时，不回答按否（限权一节）；从问句播完算起
    confirm_speech_max_s: float = 30.0  # 等问句播完最多再等这么久；嘴一直不停也照常超时
    ask_timeout_s: float = 15.0      # 慢脑提问的超时：问句播完这么久没人开口就不等了；0 = 一直等
    stall_after_s: float = 3.0       # 慢脑在想、这么久没出声就说兜底话（初值，实测后调）
    stall_again_s: float = 15.0      # 还没想好，再说第二句
    followup_s: float = 5.0          # 听的门：机器人说完这么久之内开口的话不用唤醒（初值同语音前端的命令窗口）
    wake_window_s: float = 5.0       # 听的门：唤醒后这么久之内开口、带这次 wake_id 的话算指令（初值同上）
    tick_s: float = 0.5
    ack_fast: bool = True             # 快脑直接执行后先说一句固定短应答（可通过配置关闭）
    confirm_commands: dict[str, str] = field(default_factory=dict)
    cancel_commands: dict[str, str] = field(default_factory=dict)
    # 运动动作没成功、又能看时，给慢脑的"动作结束"通知附一眼前方的画面；取图最多等这么久，等不到就不附。0 关掉。
    # （导航在跑时一张约 0.05 s；runtime 自己开相机取的约 2 s）
    look_on_failure_s: float = 3.0
    vision: VisionConfig = field(default_factory=VisionConfig)
    lines: Lines = field(default_factory=Lines)


@dataclass
class Confirm:
    task_id: str
    plan_id: str
    call_id: str
    steps: list[Planned]
    budget: bool                     # 是不是超预算的确认
    review_after_s: float | None
    timer: asyncio.TimerHandle | None = None
    resume: bool = False             # 问的是要不要接着做挂起的任务，不是慢脑提议的动作
    local_utterance: dict[str, Any] | None = None
    local_epoch: str | None = None
    asked: float = field(default_factory=time.monotonic)  # 发问的时刻


@dataclass
class Ask:
    task_id: str
    plan_id: str
    call_id: str
    timer: asyncio.TimerHandle | None = None
    asked: float = field(default_factory=time.monotonic)  # 发问的时刻


MAX_RECALLED_FRAMES = 4  # 查记忆时附上的看到的画面，最多几张
MAX_LOCATION_PLACES = 8  # 每轮带给慢脑的"现在离各地名多远"最多列几个（近的在前）

_YES = {
    "是",
    "是的",
    "好",
    "好的",
    "好啊",
    "可以",
    "行",
    "对",
    "嗯",
    "嗯嗯",
    "确认",
    "要",
    "同意",
    "没问题",
    "去吧",
    "做吧",
    "继续",
    "ok",
    "yes",
}
_NO = {"不", "不要", "别", "算了", "取消", "不用", "不行", "否", "不了", "先不要", "no"}
# 短句的是 / 否。以前认的是"四个字以内、肯定词打头就是是"，
# "好像不行""嗯不要""可以吗""确认取消"都算成了
# 是：确认运动和"要接着做吗"都走这里，算错了机器人就动。现在：
# 是 = 一个肯定词打头，后面只能再跟语气词或肯定词（"好的好的""行吧""是的继续"）；"好了""行了"常是"够了"的意思，不算
_YES_SHORT = re.compile(r"(好|可以|行|是|嗯|确认|对|要)(的|啊|呀|吧|嘞|哦|噢|嗯|好|行|可以|是|对|去吧|做吧|继续)*")
# 否 = 短句里带着这些词（"好像不行""嗯不要""可以不去"）
_NO_INSIDE = ("不要", "不行", "不用", "不去", "不做", "不了", "算了", "取消", "别去", "别做")
# “要不要”在提问，但“不要不要”不能从第二个字起截成问句。
_ASKING = re.compile(r"(?<!不)(.)不\1|[吗么]$")
# 不等问、自己说要接着做挂起的任务：只认这类短句，"继续往前走两米"是新指令
_RESUME = re.compile(r"(请|那)?(继续|接着)(做|走|干|巡航|巡逻|刚才的(事|任务)?)?(吧|啊|呀|了)?")


def parse_yes_no(text: str, *, cancel_command: bool = False) -> bool | None:
    """配置校验和对话共用。只有明确配置的具名取消口令才优先于短句的否定含义。"""
    t = re.sub(r"[\s，。,.!！?？~～、]", "", text).lower()
    if not t:
        return None
    if _ASKING.search(t):
        return None
    if t in _NO:
        return False
    if (len(t) <= 4 and t[0] in "不别") or (len(t) <= 6 and any(w in t for w in _NO_INSIDE)):
        if cancel_command:
            # 只有取消动词后还带动作才算具名口令。语气词和重复的否定不算动作。
            stem = t.rstrip("啊呀吧啦哦呢嘞噢嘛").removesuffix("了")
            if stem.startswith(("取消", "别", "不要", "不用")) and not stem.endswith(_NO_INSIDE + ("别", "不")):
                return None
        return False
    if t in _YES or (len(t) <= 4 and _YES_SHORT.fullmatch(t)):
        return True
    return None


def _settled(snapshot: dict[str, Any]) -> dict[str, Any]:
    """快照里每次都变、不算"变了"的两项去掉以后的样子：时间和现在在哪。"""
    return {k: v for k, v in snapshot.items() if k not in ("time", "location")}


def _now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


# plan 的 events 里每件事带的字段（schema/planner.json）；记忆里多记的（效果明细、错误码）留给 query
_EVENT_KEYS = (
    "time",
    "source",
    "capability_id",
    "title",
    "args",
    "action_key",
    "state",
    "verdict",
    "utterance",
    "message",
)


def _event(rec: dict[str, Any]) -> dict[str, Any]:
    """记忆里的一条 → plan 的一件事：动作照原样；任务状态的变化、核心的说明都是 other。"""
    out = {k: rec[k] for k in _EVENT_KEYS if k in rec}
    if out.get("source") == "planner":
        out.pop("source")  # 慢脑自己发起的不标来源
    if rec.get("kind") != "action":
        out.pop("state", None)
        out["kind"] = "other"
        if rec.get("task_id"):
            out["task_id"] = rec["task_id"]
    else:
        out["kind"] = "action"
    return out


def _memory_filters(args: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """query kind=memory 的 args → Memory.query 的条件；不认识的键原样报回去。"""
    out: dict[str, Any] = {}
    known = {"minutes", "since", "until", "task_id", "kinds", "keywords", "limit"}
    minutes = args.get("minutes")
    if minutes is not None:
        if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or minutes <= 0:
            raise ValueError("minutes 要是正数：最近几分钟")
        out["since"] = time.time() - float(minutes) * 60
    for key in ("since", "until"):
        if args.get(key) is not None:
            t = parse_time(args[key])
            out[key] = max(out[key], t) if key in out else t
    if args.get("task_id") is not None:
        out["task"] = str(args["task_id"])
    kinds = args.get("kinds")
    if kinds is not None:
        kinds = [kinds] if isinstance(kinds, str) else kinds
        if not isinstance(kinds, list) or not all(k in KINDS for k in kinds):
            raise ValueError(f"kinds 只能是 {' / '.join(KINDS)}")
        out["kinds"] = list(kinds)
    words = args.get("keywords")
    if words is not None:
        words = words.split() if isinstance(words, str) else words
        if not isinstance(words, list) or not all(isinstance(w, str) for w in words):
            raise ValueError("keywords 要是空格分开的字符串，或者字符串列表")
        out["keywords"] = [w for w in words if w.strip()]
    limit = args.get("limit")
    if limit is not None:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
            raise ValueError(f"limit 要是 1 到 {MAX_LIMIT} 的整数")
        out["limit"] = limit
    return out, sorted(set(args) - known)


class Arbiter(Component):
    """唯一的决策点：从收件箱取输入，交快脑或慢脑，经限权交执行器。拿不到本体连接。"""

    name = "arbiter"

    def __init__(
        self,
        inbox: Inbox,
        fast: FastBrain,
        authority: Authority,
        executor: Executor,
        expression: Expression,
        senses: Senses,
        planner: PlannerLink,
        tasks: Tasks,
        catalog: Catalog,
        memory: Memory,
        config: ArbiterConfig | None = None,
    ) -> None:
        self.inbox = inbox
        self.fast = fast
        self.authority = authority
        self.executor = executor
        self.expression = expression
        self.senses = senses
        self.planner = planner
        self.tasks = tasks
        self.catalog = catalog
        self.memory = memory
        self.config = config or ArbiterConfig()
        self.task: Task | None = None        # 当前由慢脑编排的任务
        self.round_active = False            # 当前任务的这一轮规划还在进行
        self.planner_phase = "idle"
        self.thinking_since = 0.0             # 慢脑这次开始想的时刻
        self.confirm: Confirm | None = None
        self.ask: Ask | None = None
        self.stall_said = 0
        self.heard_at = 0.0                   # 用户最后一次听到真话（不算兜底话）的时刻
        self._reviews: list[asyncio.TimerHandle] = []
        self.last_snapshot: dict[str, Any] | None = None
        self._runner: asyncio.Task[None] | None = None
        self._ticker: asyncio.Task[None] | None = None
        self._bg: set[asyncio.Task[Any]] = set()
        self._step_tail: asyncio.Task[Any] | None = None   # 最近一条"动作结束"通知的发送任务：后面的排在它后面发
        self._near: dict[str, dict[str, Any]] = {}         # action_key → 路过某个地名时看一眼的进展（look_near）
        self.round_seen = False              # 慢脑确认收到了这一轮（plan 的回复到了）
        self.wake_id = 0                     # 最近一次 kws / hid 唤醒的 wake_id
        self.dismissed = False               # 用户让退下了：下一次唤醒之前不开追问窗口
        self.wake_stamp_ns: int | None = None  # 这次唤醒的时刻（语音前端的单调时钟）
        self.wake_local = 0.0                # 本机收到这次唤醒的时刻
        self.utt_seq = 0                     # 第几句指令：判断服务复核的结果晚了就不算
        self.suspended: Task | None = None   # 唤醒打断、等插进来的事做完再问要不要接着做的任务
        self._plan_lock = asyncio.Lock()     # 一次只发一个 plan（_send_plan）
        self.resume_after = 0.0              # 唤醒后用户一直没开口，过了这个时刻也问
        self._resume_asks = 0
        self.resume_asked = False            # 挂起的这个任务已经问过一次：不再问
        self.consulting = 0                  # 在等判断服务的那句话的序号；0 = 没有在等
        self._consult_canceled: dict[str, bool] = {}  # 点名取消的能力 → 是否另有取消回执
        self._cancel_reply: tuple[str, int] | None = None  # 动作 key 和请求时的对话序号
        catalog.listeners.append(lambda: self.inbox.put("snapshot.changed"))
        executor.listeners.append(lambda what: self.inbox.put("snapshot.changed"))

    # ---- 生命周期 ----

    async def start(self) -> None:
        self._runner = asyncio.create_task(self._run())
        self._ticker = asyncio.create_task(self._tick())

    async def stop(self) -> None:
        for t in (self._ticker, self._runner):
            if t is not None:
                t.cancel()
        await asyncio.gather(*(t for t in (self._ticker, self._runner) if t is not None), return_exceptions=True)
        for t in list(self._bg):
            t.cancel()

    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(self.config.tick_s)
            self.inbox.put("tick")

    async def _run(self) -> None:
        while True:
            msg = await self.inbox.get()
            try:
                self.handle(msg)
            except Exception as e:
                log.exception("处理 %s 出错", msg.kind)
                msg.answer(Reply.error("internal", repr(e)))

    def _spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)
        return task

    # ---- 分发 ----

    def handle(self, msg: Msg) -> None:
        kind, data = msg.kind, msg.data
        if kind == "wake":
            self._wake(data)
        elif kind == "text.stop":
            # 不经过对话、确认问句或意图判断。正在复核的上一句也必须作废。
            self.utt_seq += 1
            self.consulting = 0
            self.expression.silence()
            self._fast_stop(Decision(STOP, "/stop", "文字叫停或控制端断开"))
        elif kind == "utterance":
            self._utterance(data)
        elif kind == "planner.propose":
            msg.answer(self._propose(data))
        elif kind == "planner.query":
            current = self._current(data)
            if data.get("kind") == "memory" and current is not None:
                self._spawn(self._query_memory(msg, data.get("args") or {}))  # 在记忆的线程里查，不占住事件循环
            elif data.get("kind") == "eyes" and current is not None:
                self._spawn(self._query_eyes(msg, current, data.get("args") or {}))
            else:
                msg.answer(self._query(data))
        elif kind == "planner.trigger":
            msg.answer(Reply.error("unavailable", "条件任务还没接入"))
        elif kind == "planner.done":
            msg.answer(self._done(data))
        elif kind == "planner.say":
            self._planner_say(data)
        elif kind == "planner.ask":
            self._planner_ask(data)
        elif kind == "planner.state.changed":
            self._planner_state(data)
        elif kind == "planner.online":
            self._planner_state(data.get("state") or {})
        elif kind == "planner.lost":
            self._planner_lost()
        elif kind == "plan.failed":
            self._plan_failed(data)
        elif kind == "plan.sent":
            if self._current(data) is not None:
                self.round_seen = True
        elif kind == "step.start":
            self._step_start(data)
        elif kind == "step.end":
            self._step_end(data)
        elif kind == "confirm.timeout":
            if self.confirm is not None and self.confirm.call_id == data.get("call_id"):
                self._confirm_timeout(self.confirm)
        elif kind == "ask.timeout":
            if self.ask is not None and self.ask.call_id == data.get("call_id"):
                self._ask_timeout(self.ask)
        elif kind == "review":
            self._review(data)
        elif kind == "snapshot.changed":
            self._push_snapshot()
        elif kind == "fast.consulted":
            self._fast_consulted(data)
        elif kind == "voice.link":
            self._voice_link()
        elif kind == "judge.link":
            # 快脑每句话自己看判断服务在不在；这里只记一笔，连上由 JudgeLink 收到 hello 时记
            if not data.get("up"):
                log.warning("和判断服务断开，快脑先只用规则和语法")
        elif kind == "cancel.confirmed":
            if self._cancel_reply == (data["action_key"], self.utt_seq):
                self._cancel_reply = None
                self._say(self.config.lines.canceled)
        elif kind == "cancel.unconfirmed":
            lines = self.config.lines
            if data.get("result") == RUNS_ON:  # 没有急停：那个动作自己做完，它后面的步骤不做了
                self._say(lines.stop_runs_on if data.get("asked_stop") else
                          lines.queued if data.get("queued") else lines.runs_on)
            elif data.get("result") == STOP_UNPERSISTED:
                self._say(lines.stop_unpersisted)
            else:
                self._say(lines.cancel_failed if data.get("result") == STOPPED else lines.stop_failed)
        elif kind == "tick":
            self._check_stall()
            self._offer_resume()
        else:
            log.warning("不认识的消息 %s", kind)
            msg.answer(Reply.error("unsupported", kind))

    # ---- 唤醒即停 ----

    def _wake(self, data: dict[str, Any]) -> None:
        source = data.get("source")
        if source == "bus":
            return  # 大脑自己经总线发的 wake 不停
        if source not in ("kws", "hid"):
            # 耳朵契约只有 kws / hid / bus；前端自造的值不当安全停止，要改前端
            log.error("唤醒来源 %r 不在耳朵契约里（kws / hid / bus），没有停下；语音前端要改报 kws 或 hid", source)
            return
        # 开听指令的窗口：带这个 wake_id、窗口内开口的识别结果算指令。没有 wake_id（按键、命令行）就关掉上一次的
        self.wake_id = data.get("wake_id") or 0
        self.dismissed = False
        stamp = data.get("stamp_ns")
        self.wake_stamp_ns = stamp if type(stamp) is int else None
        self.wake_local = time.monotonic()
        # 还在等判断服务的那句作废（按句子的序号）：唤醒前说的话，答案晚到也不能再让机器人动
        self.utt_seq += 1
        self.expression.silence()
        self._clear_pending()
        task = self.task
        if task is not None and not task.ended and task is not self.suspended:
            self._cancel_round()
            suspend = self._resumable(task)
            note = "被唤醒打断"
            if suspend:
                note += "，先挂起：插进来的事做完后问用户要不要接着做"
            elif task.source == "planner" and task.steps and not self._unfinished(task):
                note += "；提过的步骤都做成了，不挂起、不问要不要接着做"
            self.tasks.interrupt(task, tell=True, note=note)
            if suspend:
                self._suspend(task)
        if self.suspended is not None:
            self.resume_after = time.monotonic() + self.config.wake_window_s  # 等用户开口，不急着问
        if self.executor.sequences or self.executor.unresolved or self.executor.body_state().get("active_actions"):
            self._spawn(self._cancel_all("wake"))

    def _voice_link(self) -> None:
        """和语音前端断开、或者它收不到声音，就听不到唤醒：不能再动（执行器的 blockers），
        正在动的取消。

        按处理这条消息时的实际状况判断：断开的消息插队，可能比先投的连上消息先到。
        """
        self._push_snapshot()
        reasons = self.senses.blockers()
        if not reasons:
            return
        if self.executor.sequences or self.executor.unresolved or self.executor.body_state().get("active_actions"):
            log.error("%s，取消正在执行的动作", reasons[0])
            self._spawn(self._cancel_all("voice_lost"))

    async def _cancel_all(self, code: str) -> None:
        result = await self.executor.cancel_all(code)
        if result != CONFIRMED:
            self.inbox.put("cancel.unconfirmed", {"result": result})

    def _clear_pending(self) -> None:
        if self.confirm is not None and self.confirm.timer is not None:
            self.confirm.timer.cancel()
        self.confirm = None
        if self.ask is not None and self.ask.timer is not None:
            self.ask.timer.cancel()
        self.ask = None

    # ---- 一句话（仲裁器第 4、5 条） ----

    def _utterance(self, data: dict[str, Any]) -> None:
        if data.get("dropped"):
            return
        port = self.senses.text
        if port is not None and (not port.ready or data.get("generation") != port.generation):
            return  # 叫停前排队的指令不能在停止后或下一次连接时执行
        utt = data["utterance"]
        phrase = bare(str(utt.get("text", "")))
        admitted = self._admit(data) if data.get("via") == "voice" else "text"
        if admitted is None:
            log.info("没唤醒的语音，不当指令")
            return
        self.memory.record(
            "heard",
            {"kind": "heard", "source": "user", "utterance": utt, "via": data.get("via", "text")},
            source="user",
        )
        cancel = self.config.cancel_commands.get(phrase)
        if self.confirm is not None or cancel:
            answer = parse_yes_no(phrase if cancel else utt.get("text", ""), cancel_command=bool(cancel))
            if self.confirm is not None and answer is not None:
                self._resolve_confirm(answer)
                return
            if cancel and answer is None:
                self._cancel_command(cancel, answer_only=admitted == "answer")
                return
        if self.fast.dismisses(str(utt.get("text", ""))):
            self._dismiss(utt)  # "退下 / 闭嘴"：在等确认、等回答时说也一样，不当回答送给慢脑
            return
        if self.confirm is not None:
            if admitted == "answer":
                # 只因为在等确认才放进来的语音（没唤醒、也不是刚说完话时开口的）：只认是 / 否，
                # 别的多半是周围的人在说话，丢掉；确认接着等，超时按否
                log.info("在等确认，这句不是是 / 否，不当指令")
                return
            # 本地指令不能接管正在等待确认的规划轮次。明确否决，避免慢脑一直等旧回答。
            if self.round_active and phrase in self.config.confirm_commands:
                self.utt_seq += 1
                self._resolve_confirm(False)
                self._say("已取消上一个请求，请稍后重新下达指令。")
                return
            self._resolve_confirm(False, notify=False)  # 其他话视为新指令，取消待确认（这一轮随后取消）
        elif self.ask is not None:
            if phrase in self.config.confirm_commands:
                self._say("请先结束当前任务。")
                return
            ask, self.ask = self.ask, None
            if ask.timer is not None:
                ask.timer.cancel()
            self._notify(ask.task_id, ask.plan_id, "answer", {"call_id": ask.call_id, "utterance": utt})
            return
        if self.suspended is not None:
            text = str(utt.get("text", ""))
            # 问过、问句被唤醒清掉以后才回答的"好 / 不要"也算回答
            answer = parse_yes_no(text) if self.resume_asked else None
            if answer or _RESUME.fullmatch(re.sub(r"[\s，。,.!！?？~～、]", "", text)):
                self._resume(utt)
                return
            if answer is False:
                self._drop_suspended("用户说不接着做了")
                return
            if self.resume_asked:
                # 只问一次：问过以后说了别的话，按新指令处理，挂起的作废、不再问
                self._drop_suspended("问过要不要接着做，用户说了别的事，不接着做了")
        self._new_instruction(utt)

    def _cancel_command(self, cid: str, *, answer_only: bool) -> None:
        declined = self.confirm is not None and any(p.cap.id == cid for p in self.confirm.steps)
        if declined:
            self._resolve_confirm(False)
        # 仅因等待回答而放进来的语音不能撤销正在执行的动作。
        if answer_only:
            return
        # 定向取消不取代正在判断的指令。已提交的序列和在途判断可能同时命中。
        key = self.executor.cancel_motion(cid)
        if key is not None:
            self._cancel_reply = (key, self.utt_seq)
        if self.consulting and self.consulting == self.utt_seq:
            self._consult_canceled[cid] = key is not None or declined or self._consult_canceled.get(cid, False)
        elif key is None and not declined:
            self._say("我没有在执行这项动作。")

    def _dismiss(self, utt: dict[str, Any]) -> None:
        """用户让退下 / 别说了：停嘴，回到等唤醒词的状态。

        播报后持续收到旁人交谈可能反复打开追问窗口。
        收到退下指令后停止播报，关闭交互窗口，在下一次唤醒前不接收追问。
        正在想的回答不要了。不动正在做的动作（要它停是"停"和唤醒词的事）：有动作在做时任务照常做完、照常说结果，
        只是说完不再接着听。
        """
        log.info("用户让退下，回到等唤醒")
        self.utt_seq += 1  # 作废还没回来的判断，已经提交的动作不受影响
        self.consulting = 0
        self.expression.silence()
        self._drop_suspended("用户让退下，不接着做了")
        task = self.task
        if self.executor.motion_sequence() is None and not self.executor.unresolved:
            if task is not None and not task.ended:
                self._cancel_round()
                self.tasks.interrupt(task, note="用户让退下，不用回答了", tell=True)
            self._clear_pending()
        elif self.confirm is not None:
            self._resolve_confirm(False)  # 有动作在做：只把等着的确认按否回掉，别的不动
        self.wake_id = 0
        self.dismissed = True
        self._say(self.config.lines.dismissed)

    def _admit(self, data: dict[str, Any]) -> str | None:
        """听的门：语音的识别结果收不收，收的话按哪一条。文字不过这道门。

        wake：唤醒后的指令；followup：机器人刚说完时开口的；answer：只因为在等回答、等确认；None：丢掉。
        """
        wake_id = data.get("wake_id") or 0
        start = data.get("speech_start_ns")
        if wake_id and wake_id == self.wake_id and self._in_wake_window(start):
            return "wake"      # 1. 唤醒后的指令
        idle = self.executor.motion_sequence() is None and not self.executor.unresolved
        if idle and not self.dismissed and self.senses.spoke_within(start, self.config.followup_s):
            return "followup"  # 3. 没在动、机器人刚说完话：追问窗口（用户让退下以后不开，到下一次唤醒为止）
        if self.confirm is not None or self.ask is not None:
            return "answer"    # 2. 等回答、等确认
        return None            # 4. 其余丢掉

    def _in_wake_window(self, speech_start_ns: int | None) -> bool:
        """这句话是不是在唤醒后 wake_window_s 之内开口的。开口可以早于唤醒（唤醒词和指令一口气说完）。

        有开口时刻和唤醒时刻就直接比（同是语音前端的时钟）；没有就用本机收到识别结果的时刻比，更严。
        """
        window = self.config.wake_window_s
        if speech_start_ns is not None and self.wake_stamp_ns is not None:
            return speech_start_ns - self.wake_stamp_ns <= window * 1e9
        return time.monotonic() - self.wake_local <= window

    def _new_instruction(self, utt: dict[str, Any]) -> None:
        self.utt_seq += 1
        local = self.config.confirm_commands.get(bare(str(utt.get("text", ""))))
        if local:
            self._local_motion(local, utt)
            return
        decision = self.fast.decide(str(utt.get("text", "")))
        if decision.kind == ASK and self.fast.judge is not None and self.fast.judge.ready:
            # 判断服务选动作要等 150～400 ms：另起任务，不占住事件循环（唤醒必须能插队）
            self.consulting = self.utt_seq
            self._consult_canceled.clear()
            self._spawn(self._consult(self.utt_seq, utt, decision))
            return
        if self._fast_act(utt, decision):
            return
        self._slow_instruction(utt)

    def _local_motion(self, cid: str, utt: dict[str, Any], approved: Confirm | None = None) -> None:
        """Recheck the catalog, permissions and the same control epoch when the answer arrives."""
        cap = self.catalog.get(cid)
        if not cap or not self.authority.can_confirm_locally(cap):
            self._say("当前无法使用这项动作。")
            return
        if not cap.available:
            self._say(cap.unavailable_reason or self.config.lines.blocked_ready)
            return
        if blockers := self.executor.blockers():
            self._say(self._cannot_move(blockers))
            return
        if self.executor.motion_sequence() or self.round_active:
            self._say("请先结束当前任务。")
            return
        args, error = check_args(cap.input_schema, {})
        epoch = self.executor.body_state().get("epoch")
        if error or not epoch:
            self._say(self.config.lines.blocked_ready)
            return
        if approved is not None:
            if approved.local_epoch != epoch or approved.steps[0].cap != cap:
                self._say("控制权或动作已经变化，请重新下达指令。")
                return
            self._fast_run(utt, approved.steps)
            return
        c = Confirm("", "", f"local-{self.utt_seq}", [Planned("", cap, args, None)], False, None,
                    local_utterance=utt, local_epoch=epoch)
        self._arm_confirm(c, self.config.confirm_timeout_s)
        self.confirm = c
        question = self.config.lines.confirm.format(actions=cap.title)
        if cap.operator_checks:
            question += self.config.lines.confirm_checks.format(checks="、".join(cap.operator_checks))
        self._say(question)

    async def _consult(self, seq: int, utt: dict[str, Any], decision: Decision) -> None:
        try:
            answered = await self.fast.consult(decision, str(utt.get("text", "")))
        except Exception:  # 判断服务出什么错都退回语法，不因为等不到或者出错就不动作
            log.exception("问判断服务出错，退回语法")
            answered = self.fast.fallback(decision)
        self.inbox.put("fast.consulted", {"seq": seq, "utt": utt, "decision": answered})

    def _fast_consulted(self, data: dict[str, Any]) -> None:
        if data["seq"] >= self.consulting:
            self.consulting = 0
        if data["seq"] != self.utt_seq:
            log.info("这句的判断服务结果晚了，用户又说了话或者唤醒了：丢掉")
            return
        utt, decision = data["utt"], data["decision"]
        if decision.kind == ACT:
            canceled = [self._consult_canceled[m.cap.id] for m in decision.matches
                        if m.cap.id in self._consult_canceled]
            if canceled:
                if not any(canceled):  # 已提交的动作要等本体回执，不能提前或重复播报
                    self._say(self.config.lines.canceled)
                return
        self._cancel_reply = None  # 新的动作或停止决定优先于还在途中的取消播报
        if self._fast_act(utt, decision):
            return
        self._slow_instruction(utt)

    def _slow_instruction(self, utt: dict[str, Any]) -> None:
        if not self.planner.online:
            self._say(self.config.lines.planner_offline)  # 没有快脑：交慢脑的说固定应答
            return
        cur = self.task
        if cur is not None and not cur.ended and cur.state == ACTIVE and self.round_active and not cur.steps:
            # 慢脑还在想、还没做事：取消旧的一轮，同一个任务带上两句重新规划
            self.tasks.remark(cur, "这句话的规划被下一句取代，两句一起考虑", utterance=cur.utterance)
            cur.utterance = utt
            self._cancel_round()
            self._plan(cur, utt)
            return
        if cur is not None and not cur.ended and cur is not self.suspended:
            # 已经在做事：旧任务作废，新开一个任务（挂起的任务留着）
            # 新话本身不打断动作：旧任务的整段照常做完；慢脑理解后提议了新的运动才抢占
            self._cancel_round()
            running = [s.action_key for s in cur.pending()]
            self.tasks.finish(cur, SUPERSEDED, tell=True,
                              note="被新的指令取代" + (f"，动作 {', '.join(running)} 还在执行" if running else ""))
        task = self.tasks.new("planner", utt)
        self.task = task
        self._plan(task, utt)

    # ---- 挂起和恢复 ----

    def _resumable(self, task: Task) -> bool:
        """唤醒打断的这个任务能不能挂起：慢脑的任务、有运动步骤、这些步骤的能力都可重发、其中还有没做成的。

        提过的运动步骤都做成了就不挂起：核心看不到慢脑后面还有没有要做的，这时候事后问
        "要接着做吗"多半问错。
        代价：分几段提的巡航正好在两段之间被打断，不挂起，要用户重新说。
        """
        if task.source != "planner":
            return False
        motion = [s for s in task.steps.values() if s.motion]
        caps = [self.catalog.get(s.capability_id) for s in motion]
        if not motion or not all(c is not None and c.resumable for c in caps):
            return False
        return any(s.state != "succeeded" for s in motion)

    def _suspend(self, task: Task) -> None:
        old = self.suspended
        if old is not None and old is not task:
            self._drop_suspended("又有任务被打断挂起，这个不接着做了")
        if old is not task:
            self.resume_asked = False
        self.suspended = task

    def _drop_suspended(self, note: str) -> None:
        task, self.suspended = self.suspended, None
        self.resume_asked = False
        if self.confirm is not None and self.confirm.resume:
            self._resolve_confirm(False, notify=False)
        if task is not None and not task.ended:
            self.tasks.finish(task, ABANDONED, tell=True, note=note)

    @staticmethod
    def _unfinished(task: Task) -> list[dict[str, Any]]:
        return [{"capability_id": s.capability_id, "title": s.title, "args": s.args, "state": s.state}
                for s in task.steps.values() if s.state != "succeeded"]

    def _offer_resume(self) -> None:
        """插进来的事做完了（唤醒后一直没开口也算），问一次要不要接着做。

        每个挂起的任务只问一次，避免将后续输入反复当作恢复确认。
        """
        task = self.suspended
        if task is None or self.confirm is not None or self.ask is not None or self.round_active:
            return
        if self.consulting:
            return  # 用户刚说了一句，判断服务还没答：这句是新的事，等它做完
        if time.monotonic() < self.resume_after:
            # 刚唤醒：先等用户开口。当前任务是不是挂起的那个都要等：用户喊唤醒词是要说新的事，唤醒清掉了上一次
            # 的问句，这里马上再问就抢在他前面了
            return
        cur = self.task
        if cur is not None and cur is not task and not cur.ended:
            return
        if self.executor.sequences or self.executor.unresolved:
            return  # 还在动或者还在停
        if task.ended:
            self.suspended = None
            return
        if not self.planner.online:
            self._drop_suspended("慢脑不在线，接不着做")
            return
        if self.resume_asked:
            # 问过了，问句被唤醒清掉，用户之后一直没开口：和问了没回答一样
            self._drop_suspended("用户没回答，不接着做了")
            return
        self.resume_asked = True
        self._resume_asks += 1
        c = Confirm(task.task_id, "", f"resume-{self._resume_asks}", [], False, None, resume=True)
        self._arm_confirm(c, self.config.confirm_timeout_s)
        self.confirm = c
        self._say(self.config.lines.resume)

    def _resume(self, utt: dict[str, Any] | None, added: bool = False) -> None:
        """接着做挂起的任务：同一个任务开新的一轮，告诉慢脑哪些没做完，由它接着编排、照常 done。

        added：不是用户说的"接着做"，是慢脑判断插进来的那句话（utt）属于这个任务。"""
        task, self.suspended = self.suspended, None
        self.resume_asked = False
        if self.confirm is not None and self.confirm.resume:
            self._resolve_confirm(False, notify=False)
        if task is None or task.ended:
            return
        if not self.planner.online:
            self.tasks.finish(task, ABANDONED, tell=True, note="慢脑不在线，接不着做")
            self._say(self.config.lines.planner_offline)
            return
        cur = self.task
        if cur is not None and cur is not task and not cur.ended:
            self._cancel_round()
            self.tasks.finish(cur, SUPERSEDED, tell=True, note=f"用户要接着做被打断的任务 {task.task_id}")
        left = self._unfinished(task)
        what = (
            "；".join(
                f"{s['title'] or s['capability_id']} {json.dumps(s['args'], ensure_ascii=False)}（{s['state']}）"
                for s in left
            )
            or "没有在执行的步骤（在想下一段时被打断）"
        )
        said = str((utt or {}).get("text", "")).strip()
        why = (
            f"用户中途插了一句话（「{said}」），你判断它属于任务 {task.task_id}，系统没有再问用户、"
            "直接接着做；这句话里的要求照办"
            if added
            else f"用户要接着做任务 {task.task_id}"
        )
        self.tasks.resume(task, f"{why}。被打断时没做完的：{what}。"
                                "从没做完的地方接着做，做过的不要再做；做完照常 done")
        task.budget_base = task.motion_steps()  # 用户刚说了接着做，连续动作的预算重新算
        self.task = task
        log.info("接着做挂起的任务 %s", task.task_id)
        self._plan(task, utt, source="resume")

    # ---- 快脑（通过限权后交执行器） ----

    def _fast_act(self, utt: dict[str, Any], decision: Decision) -> bool:
        """快脑有把握就直接执行。返回真表示这句话已经处理完（执行、停下或说了不能动），不再交慢脑。"""
        if decision.kind == STOP:
            if self.senses.text is not None:
                self.senses.text.request_stop()
            else:
                self._fast_stop(decision)
            return True
        if decision.kind != ACT or not decision.matches:
            log.info("快脑交慢脑（%s）", decision.reason.partition("：")[0])
            return False
        planned: list[Planned] = []
        for m in decision.matches:
            if self.authority.check("fast", m.cap).verdict != EXECUTE:
                log.info("快脑认出了 %s，但限权不让它直接执行", m.cap.title)
                return False
            planned.append(Planned("", m.cap, m.args, None))
        motion = any(p.cap.motion for p in planned)
        if motion and (blockers := self.executor.blockers()):
            log.info("快脑认出了 %s，但现在不能动（%s）", "、".join(p.cap.id for p in planned), blockers[0])
            self._say(self._cannot_move(blockers))
            return True
        self._fast_run(utt, planned)
        return True

    def _cannot_move(self, blockers: list[str]) -> str:
        """核心自己说的"不能动"：用户听不懂 runtime 的代码（not_handed_over），按第一条原因的类别换成固定的话。"""
        lines = self.config.lines
        kind = getattr(blockers[0], "kind", READY)
        return lines.cannot_move.format(reason=getattr(lines, f"blocked_{kind}", lines.blocked_ready))

    def _fast_stop(self, decision: Decision) -> None:
        """说话里的"停下 / 别动"：取消正在跑的动作，不锁存。

        与唤醒共用取消流程：不管有没有把握、不管慢脑在想什么，都停；取消没确认再升级急停。
        和唤醒的区别只在：这不是安全兜底，没有唤醒也可以停，所以不用等唤醒词。
        """
        log.info("快脑叫停（%s）", decision.reason)
        self._clear_pending()
        self._drop_suspended("用户叫停，不接着做了")  # 叫停是明说不要做了
        task = self.task
        if task is not None and not task.ended:
            self._cancel_round()
            if self.senses.text is not None:
                self.tasks.finish(task, ABANDONED, note="文字叫停或控制端断开，取消任务", tell=True)
            else:
                self.tasks.interrupt(task, note="被叫停", tell=True)
        state = self.executor.body_state()
        if (self.senses.text is not None or self.executor.sequences or self.executor.unresolved
                or self.executor.stop_pending or state.get("active_actions")
                or (state.get("latch") or {}).get("latched")):
            self._spawn(self._stop_and_say())
        elif state.get("owned") is not True:
            self._say(self.config.lines.blocked_owner)
        elif state.get("stopped") is not True:
            self._say(self.config.lines.text_stop_failed)
        else:
            self._say(self.config.lines.stopped)

    async def _stop_and_say(self) -> None:
        """等取消确认了再说"停下了"：还没停下就说，是在骗用户。取消没确认由 cancel.unconfirmed 说失败的话；
        正在做的动作停不下来（RUNS_ON）也在那里说，说的是停不下来、要马上停用遥控。"""
        port = self.senses.text
        result = await self.executor.cancel_all("text_stop" if port else "voice_stop")
        if port is not None:
            port.stopping = False
            if not port.ready:
                log.info("文字控制断开，取消结果 %s", result)
                return
            if result in (RUNS_ON, STOP_FAILED):
                self._say(self.config.lines.text_stop_failed)
                return
        if result == CONFIRMED:
            self._say(self.config.lines.stopped)
        else:
            self.inbox.put("cancel.unconfirmed", {"result": result, "asked_stop": True})

    def _fast_run(self, utt: dict[str, Any], planned: list[Planned]) -> None:
        """建任务、执行。快脑的动作抢占正在执行的慢脑任务（以最新意图为准）。"""
        cur = self.task
        if cur is not None and not cur.ended and cur is not self.suspended:
            self._cancel_round()
            self.tasks.finish(cur, SUPERSEDED, note="被快脑直接执行的动作取代", tell=True)
        task = self.tasks.new("fast", utt)
        log.info("快脑直接执行 %s", "、".join(p.cap.id for p in planned))
        self.task = task
        self.round_active = False
        self.heard_at = time.monotonic()
        self.stall_said = 0
        if self.config.ack_fast:
            self._say(self.config.lines.ack, task)  # 先说一句固定短应答
        for p, key in zip(planned, self.executor.new_keys(len(planned))):
            p.key = key
        for p in planned:  # 慢脑不知道快脑做了什么：随下一次 plan 带过去
            self.tasks.add_step(task, Step(p.key, p.cap.id, p.args, p.cap.motion, None, None, title=p.cap.title),
                                tell=True)
        self.executor.run(task.task_id, planned, {"call_id": "", "plan_id": ""},
                          preempt=any(p.cap.motion for p in planned))

    def _plan(self, task: Task, utt: dict[str, Any] | None, source: str = "user") -> None:
        plan_id = self.tasks.next_plan(task)
        snapshot = self._snapshot()
        args: dict[str, Any] = {"task_id": task.task_id, "plan_id": plan_id, "source": source,
                                "utterance": utt, "snapshot": snapshot}
        self.last_snapshot = snapshot
        self.round_active = True
        self.round_seen = False
        self.stall_said = 0
        self.heard_at = time.monotonic()  # 沉默从这一轮开始算
        self._spawn(self._send_plan(args))

    async def _send_plan(self, args: dict[str, Any]) -> None:
        """带上慢脑会话里没有的事：慢脑回了 plan 游标才前进，没送到下次再带。

        一次只发一个：前一个送没送到定下来，后一个才取事件。两个同时在路上时，后一个送到、前一个没送到，
        游标会越过前一个带的事，那几件就再也到不了慢脑。
        取完事件（要等记忆的线程）这一轮已经过时（被唤醒、被下一句取代、任务结束）就不发：发出去的话，
        取消这一轮的 cancel 可能先到慢脑，过时的一轮照样跑起来。它要带的事留给下一个 plan。
        结果未知（超时、断开）按没送到：宁可下次重复带，不丢。
        """
        async with self._plan_lock:
            memory = self.memory
            start = memory.sent_upto
            located = asyncio.ensure_future(self._locate(args["snapshot"]))   # 和取事件同时问，不多等
            try:
                events, upto, skipped = await memory.unsent(start)
            except MemoryUnavailable as e:
                log.warning("这次 plan 没带上之前发生的事：%s", e)
                events, upto, skipped = [], start, 0
            await located
            if self._current(args) is None:
                log.info("plan %s/%s 还没发出去就过时了，不发", args["task_id"], args["plan_id"])
                return
            if events:
                if skipped:
                    events.insert(0, {"kind": "other", "time": events[0]["time"],
                                      "message": f"还有 {skipped} 件更早的事没列出，需要时用 query 查记忆"})
                args["events"] = [_event(e) for e in events]
            try:
                # 查过还是当前的一轮之后直接写出去，中间不让出事件循环：取消这一轮的 cancel 一定排在它后面
                await self.planner.plan(args)
            except (RemoteError, Unknown) as e:
                log.warning("plan 没发出去：%s", e)
                self.inbox.put("plan.failed", {"task_id": args["task_id"], "plan_id": args["plan_id"]})
                return
            memory.sent_upto = max(start, upto)
            memory.planner_saw(upto)
            self.inbox.put("plan.sent", {"task_id": args["task_id"], "plan_id": args["plan_id"]})

    def _plan_failed(self, data: dict[str, Any]) -> None:
        task = self.task
        if task is None or task.task_id != data["task_id"] or task.plan_id != data["plan_id"] or task.ended:
            return
        self.round_active = False
        self.tasks.finish(task, ABANDONED, note="慢脑没收到规划请求")
        self._say(self.config.lines.planner_offline)

    def _cancel_round(self) -> None:
        task = self.task
        if task is not None and self.round_active and task.plan_id is not None:
            self._spawn(self._quiet(self.planner.cancel(task.task_id, task.plan_id)))
        self._end_round()

    def _end_round(self) -> None:
        self.round_active = False
        self._clear_pending()
        for h in self._reviews:
            h.cancel()
        self._reviews.clear()

    @staticmethod
    async def _quiet(coro: Any) -> None:
        try:
            await coro
        except (RemoteError, Unknown) as e:
            log.info("发给慢脑没成功：%s", e)

    def _notify(self, task_id: str, plan_id: str, kind: str, data: dict[str, Any]) -> None:
        self._spawn(self._quiet(self.planner.notify(task_id, plan_id, kind, data)))

    # ---- 慢脑的指令（仅处理当前规划轮次） ----

    def _current(self, args: dict[str, Any]) -> Task | None:
        """慢脑发来的消息是不是当前任务的当前一轮。"""
        task = self.task
        if (task is None or task.ended or not self.round_active or task.task_id != args.get("task_id")
                or task.plan_id != args.get("plan_id")):
            return None
        return task

    def _propose(self, args: dict[str, Any]) -> Reply:
        task = self._current(args)
        if task is None:
            log.info("过时的 propose：%s/%s", args.get("task_id"), args.get("plan_id"))
            return Reply.error("stale_plan", "不是当前任务的当前一轮")
        if self.confirm is not None:
            return Reply.error("busy", "还有一段在等用户确认")
        raw = args.get("steps")
        if not isinstance(raw, list) or not 1 <= len(raw) <= 6:
            return Reply.error("invalid_args", "steps 要有 1 到 6 步")
        planned: list[Planned] = []
        confirm = False
        for i, st in enumerate(raw, 1):
            where = f"第 {i} 步" if len(raw) > 1 else ""
            cap = self.catalog.get(str(st.get("capability_id", "")))
            if cap is None:
                return Reply.error(
                    "unknown_capability", f"{where}没有能力 {st.get('capability_id')}，只能用能力目录里的"
                )
            if not cap.available:
                return Reply.error(
                    "unavailable", f"{where}{cap.title}现在不可用：{cap.unavailable_reason or '原因未知'}"
                )
            filled, err = check_args(cap.input_schema, st.get("args", {}))
            if err:
                return Reply.error("invalid_args", f"{where}{cap.title}：{err}")
            decision = self.authority.check("planner", cap)
            if decision.verdict == DENY:
                return Reply.error("denied", f"{where}{decision.reason}")
            confirm |= decision.verdict == CONFIRM
            planned.append(Planned("", cap, filled, st.get("announce") or None, look=st.get("look") is True,
                                   look_near=st.get("look_near") or None))
        motions = sum(1 for p in planned if p.cap.motion)
        if motions:
            blockers = self.executor.blockers()
            if blockers:
                return Reply.error("unavailable", f"现在不能动：{'；'.join(blockers)}")
            running = self.executor.motion_sequence()
            if running is not None and running.task_id == task.task_id:
                return Reply.error("busy", "上一个动作还在执行，等它结束")  # 慢脑自己的运动不抢占
        budget = motions > 0 and self.authority.over_budget(task.motion_steps() - task.budget_base, motions)
        for p, key in zip(planned, self.executor.new_keys(len(planned))):
            p.key = key
        review = args.get("review_after_s")
        review = float(review) if isinstance(review, (int, float)) and review > 0 else None
        if confirm or budget:
            self._ask_confirm(task, args["call_id"], planned, budget, review)
            return Reply(True, data={"decision": "confirm"})
        self._submit(task, args["call_id"], planned, review)
        return Reply(True, data={"decision": "accepted", "action_keys": [p.key for p in planned]})

    def _submit(self, task: Task, call_id: str, planned: list[Planned], review: float | None) -> None:
        for p in planned:
            self.tasks.add_step(task, Step(p.key, p.cap.id, p.args, p.cap.motion, call_id, task.plan_id,
                                           title=p.cap.title, look=p.look, look_near=p.look_near))
        motion = any(p.cap.motion for p in planned)
        running = self.executor.motion_sequence()
        preempt = motion and running is not None  # 别的任务的运动还在跑：以最新的意图为准
        self.executor.run(task.task_id, planned, {"call_id": call_id, "plan_id": task.plan_id}, preempt=preempt)
        if review is not None:
            self._reviews.append(asyncio.get_running_loop().call_later(review, self.inbox.put, "review",
                                                  {"task_id": task.task_id, "plan_id": task.plan_id,
                                                   "call_id": call_id, "keys": [p.key for p in planned],
                                                   "started": time.monotonic()}))

    def _ask_confirm(self, task: Task, call_id: str, planned: list[Planned], budget: bool,
                     review: float | None) -> None:
        lines = self.config.lines
        risky = [p for p in planned if self.authority.check("planner", p.cap).verdict == CONFIRM]
        question = lines.budget.format(n=task.motion_steps() - task.budget_base) if budget else ""
        if risky or not budget:  # 超预算时也要把需要确认的动作和检查项说出来（限权：确认问句用能力标题生成）
            question += lines.confirm.format(actions="，再".join(p.cap.title for p in planned))
            checks = [c for p in planned for c in p.cap.operator_checks]
            if checks:
                question += lines.confirm_checks.format(checks="、".join(checks))
        c = Confirm(task.task_id, task.plan_id or "", call_id, planned, budget, review)
        self._arm_confirm(c, self.config.confirm_timeout_s)
        self.confirm = c
        self._say(question, task)

    def _arm_confirm(self, c: Confirm, delay: float) -> None:
        c.timer = asyncio.get_running_loop().call_later(delay, self.inbox.put, "confirm.timeout",
                                                        {"call_id": c.call_id})

    def _confirm_timeout(self, c: Confirm) -> None:
        """确认的超时从问句播完算起：问句还在播、还排着的时候用户没法答。

        确认超时从问句播完开始计算，防止较长的问句提前耗尽等待时间。嘴一直不停的话
        最多等到发问后 confirm_speech_max_s + confirm_timeout_s，照常按否：确认不能一直开着。只有文字输出时
        没有"播完"这回事，和原来一样从发问算。
        """
        now = time.monotonic()
        left = c.asked + self.config.confirm_speech_max_s + self.config.confirm_timeout_s - now
        if left > 0:
            if self.expression.busy():
                self._arm_confirm(c, min(self.config.tick_s, left))
                return
            quiet = self.expression.quiet_since()
            wait = min(quiet + self.config.confirm_timeout_s - now, left) if quiet is not None else 0.0
            if wait > 0.01:
                self._arm_confirm(c, wait)
                return
        log.info("确认超时，按否处理")
        self._resolve_confirm(False, timeout=True)

    def _resolve_confirm(self, approved: bool, *, notify: bool = True, timeout: bool = False) -> None:
        c = self.confirm
        if c is None:
            return
        if c.timer is not None:
            c.timer.cancel()
        self.confirm = None
        if c.local_utterance is not None:
            if approved and notify:
                self._local_motion(c.steps[0].cap.id, c.local_utterance, c)
            elif notify:
                self._say(self.config.lines.ask_timeout if timeout else self.config.lines.canceled)
            return
        if c.resume:
            if not notify:
                return  # 说了别的话：按新指令处理；挂起的任务由 _utterance 作废（只问一次）
            if approved:
                self._resume(None)
            else:
                self._drop_suspended("用户没回答，不接着做了" if timeout else "用户说不接着做了")
            return
        task = self.task
        if task is None or task.task_id != c.task_id or task.plan_id != c.plan_id or task.ended or not notify:
            return
        data: dict[str, Any] = {"call_id": c.call_id, "approved": approved}
        if approved:
            blockers = self.executor.blockers() if any(p.cap.motion for p in c.steps) else []
            if blockers:  # 等确认期间身体状态变了
                data = {"call_id": c.call_id, "approved": False}
                self._say(self._cannot_move(blockers), task)
            else:
                if c.budget:
                    task.budget_base = task.motion_steps()
                self._submit(task, c.call_id, c.steps, c.review_after_s)
                data["action_keys"] = [p.key for p in c.steps]
        self._notify(c.task_id, c.plan_id, "confirmation", data)

    def _query(self, args: dict[str, Any]) -> Reply:
        task = self._current(args)
        if task is None:
            return Reply.error("stale_plan", "不是当前任务的当前一轮")
        kind, qargs = args.get("kind"), args.get("args") or {}
        if kind == "action":
            key = str(qargs.get("action_key", ""))
            owner = self.tasks.by_key.get(key)
            if owner is None:
                return Reply(True, data={"result": {"action_key": key, "found": False}})
            s = owner.steps[key]
            return Reply(True, data={"result": {"action_key": key, "capability_id": s.capability_id, "state": s.state,
                                                "code": s.code, "verdict": s.verdict, "effects": s.effects,
                                                "message": s.message}})
        return Reply.error("invalid_args", f"不认识的查询 {kind}")

    async def _query_memory(self, msg: Msg, args: dict[str, Any]) -> None:
        """慢脑查记忆：按时间、任务、类别、关键词。查询在记忆的线程里做，超时回 unavailable，慢脑照常往下走。"""
        try:
            filters, ignored = _memory_filters(args)
        except ValueError as e:
            msg.answer(Reply.error("invalid_args", str(e)))
            return
        try:
            items, more = await self.memory.query(**filters)
        except MemoryUnavailable as e:
            msg.answer(Reply.error("unavailable", f"记忆这会儿查不了：{e}"))
            return
        result: dict[str, Any] = {"items": items, "more": more}
        notes = []
        if more:
            notes.append("只列了最新的几条，更早的缩小时间范围或加关键词再查")
        # 看到的（seen）把画面也附上，最新的几张：慢脑能再看一眼当时拍的
        frames = [i["image"] for i in items if i.get("kind") == "seen" and isinstance(i.get("image"), dict)]
        frames = frames[-MAX_RECALLED_FRAMES:]
        if frames:
            notes.append(f"最新 {len(frames)} 张看到的画面附在后面")
        if notes:
            result["note"] = "；".join(notes)
        if ignored:
            result["ignored"] = (
                f"不认识的条件，没用上：{', '.join(ignored)}；可用 minutes、since、until、task_id、kinds、"
                "keywords、limit"
            )
        msg.answer(Reply(True, data={"result": result, **({"frames": frames} if frames else {})}))

    async def _query_eyes(self, msg: Msg, task: Task, args: dict[str, Any]) -> None:
        """慢脑看一眼：核心经本体的 camera.* 取一帧、留进记忆，
        画面附在回复里由慢脑自己看。"""
        view = args.get("view")
        if view is not None and not isinstance(view, str):
            msg.answer(Reply.error("invalid_args", "view 要是视角 id（例如 front），不写用默认视角"))
            return
        view = view or self.config.vision.default_view
        try:
            frame = await self.executor.capture(view or None)
        except RemoteError as e:
            why = {"unsupported": f"没有这个视角 {view}" if view else "这台机器人没有相机",
                   "busy": "相机正忙，等一下再看", "not_ready": "相机还没准备好"}.get(e.reply.code,
                                                                          e.reply.message or e.reply.code)
            msg.answer(Reply.error("unavailable", f"眼睛这会儿用不了：{why}"))
            return
        except Unknown as e:
            msg.answer(Reply.error("unavailable", f"相机没有回复：{e}"))
            return
        image = frame["image"]
        seen = {"source": "camera", "view_id": frame.get("view_id"), "question": str(args.get("question") or "")}
        try:
            image = await self.memory.keep_frame(image, seen, task=task.task_id)
        except MemoryUnavailable as e:
            log.warning("看到的画面没记进记忆：%s", e)
        msg.answer(Reply(True, data={"result": {"view_id": frame.get("view_id"), "time": _now(),
                                                "note": "画面附在后面"}, "frames": [image]}))

    def _done(self, args: dict[str, Any]) -> Reply:
        task = self._current(args)
        if task is None:
            return Reply.error("stale_plan", "不是当前任务的当前一轮")
        keys = [str(k) for k in args.get("steps") or []]
        status, reason = self.tasks.judge_done(task, str(args.get("outcome", "")), keys)
        if status is None:
            return Reply.error("done_rejected", reason)
        state = {"completed": COMPLETED, "completed_unverified": COMPLETED, "failed": FAILED,
                 "abandoned": ABANDONED}[status]
        self.tasks.finish(task, state, unverified=status == "completed_unverified", note=str(args.get("summary", "")))
        self._end_round()
        reply = str(args.get("reply") or "").strip()
        if reply:
            self._say(reply, task, who="planner")  # 核心接受 done 后说出 reply
        elif task.said_round != task.plan_id and status in ("failed", "abandoned"):
            self._say(self.config.lines.failed, task)  # 这一轮用户什么都没听到
        if args.get("resume") is True:
            if status == "completed" and not task.steps:
                self._resume_on_done(task)
            else:
                # 只认提示词里说的那一种：答应一句、自己什么动作都没做、结论是做成了。别的情况
                # （没做成、放弃、这句话自己让身体动过）不直接接着做，照常由核心问一次
                log.info(
                    "done 带了 resume，但结论是 %s%s：不直接接着做，照常问",
                    status,
                    "、这个任务自己做过动作" if task.steps else "",
                )
        return Reply(True, data={"status": status})

    def _resume_on_done(self, task: Task) -> None:
        """慢脑在 done 里写了 resume：插进来的这句话只是让挂起的任务接着做、或者给它加了一个要求。

        reply 已经交给嘴，这里直接恢复，不问用户。没有挂起的任务（或者结束的就是它）时当普通的 done。
        只在这个 done 的结论是做成了、任务自己没做过动作时才到这里（_done 里挡）。
        """
        held = self.suspended
        if held is None or held.ended or held is task:
            log.info("done 带了 resume，但没有挂起的任务，按普通的 done 处理")
            return
        log.info("慢脑要接着做挂起的任务 %s（done 带 resume），不问用户", held.task_id)
        self._resume(task.utterance, added=True)

    # ---- 慢脑的事件 ----

    def _planner_say(self, data: dict[str, Any]) -> None:
        task = self._current(data)
        if task is None:
            log.info("丢掉过时的 say：%s/%s", data.get("task_id"), data.get("plan_id"))
            return
        self._say(str(data.get("text", "")), task, who="planner")

    def _planner_ask(self, data: dict[str, Any]) -> None:
        task = self._current(data)
        if task is None:
            log.info("丢掉过时的 ask：%s/%s", data.get("task_id"), data.get("plan_id"))
            return
        if self.ask is not None and self.ask.timer is not None:
            self.ask.timer.cancel()  # 同一轮又问了一句：前一问的计时作废
        self.ask = Ask(task.task_id, task.plan_id or "", str(data.get("call_id", "")))
        if self.config.ask_timeout_s > 0:
            self._arm_ask(self.ask, self.config.ask_timeout_s)
        self._say(str(data.get("question", "")), task, who="planner")

    def _arm_ask(self, a: Ask, delay: float) -> None:
        a.timer = asyncio.get_running_loop().call_later(delay, self.inbox.put, "ask.timeout", {"call_id": a.call_id})

    def _ask_timeout(self, a: Ask) -> None:
        """慢脑问了问题，问句播完 ask_timeout_s 没人开口：不等了。

        过期的澄清问题可能误收旁人交谈。和动作确认一样，从提问播完
        算起，嘴一直不停最多等到发问后 confirm_speech_max_s + ask_timeout_s。到点：这一轮取消、任务按打断记
        （慢脑下一轮知道问了没人答），说一句，追问窗口到下一次唤醒之前不开——没人回答就是没人在和它说话。
        有动作在做时不动任务，过一会儿再看。
        """
        now = time.monotonic()
        left = a.asked + self.config.confirm_speech_max_s + self.config.ask_timeout_s - now
        if left > 0:
            if self.expression.busy():
                self._arm_ask(a, min(self.config.tick_s, left))
                return
            quiet = self.expression.quiet_since()
            wait = min(quiet + self.config.ask_timeout_s - now, left) if quiet is not None else 0.0
            if wait > 0.01:
                self._arm_ask(a, wait)
                return
        if self.executor.motion_sequence() is not None or self.executor.unresolved:
            self._arm_ask(a, self.config.ask_timeout_s)
            return
        log.info("问了没人回答，不等了")
        task = self.task
        if task is not None and not task.ended and task.task_id == a.task_id:
            self._cancel_round()
            self.tasks.interrupt(task, note="问了用户一个问题，没人回答，这件事先不做了", tell=True)
        self._clear_pending()
        self.dismissed = True
        self._say(self.config.lines.ask_timeout)

    def _planner_state(self, state: dict[str, Any]) -> None:
        phase = str(state.get("phase", "idle"))
        if phase == "thinking" and self.planner_phase != "thinking":
            self.thinking_since = time.monotonic()
        self.planner_phase = phase
        task = self.task
        rnd = state.get("round")
        if task is None or task.ended or not self.round_active or not self.round_seen:
            return  # plan 的回复到之前，收到的状态可能还是上一轮结束时的
        if rnd is None or (rnd.get("task_id"), rnd.get("plan_id")) != (task.task_id, task.plan_id):
            if self.planner_phase == "idle" and rnd is None:
                # 慢脑那边这一轮已经没了（例如慢脑重启），却没收到 done
                log.warning("慢脑这一轮结束了但没有 done：%s/%s", task.task_id, task.plan_id)
                self._end_round()
                self.tasks.finish(task, ABANDONED, note="慢脑这一轮没有正常结束")
                if task.said_round != task.plan_id:
                    self._say(self.config.lines.failed, task)

    def _planner_lost(self) -> None:
        self.planner_phase = "idle"
        self._drop_suspended("和慢脑断开，接不着做")
        task = self.task
        if task is not None and not task.ended and self.round_active:
            self._end_round()
            self.tasks.finish(task, ABANDONED, note="和慢脑断开")
            self._say(self.config.lines.planner_offline, task)

    # ---- 执行器的结果 ----

    def _step_start(self, data: dict[str, Any]) -> None:
        key = data["action_key"]
        try:
            self.tasks.step_state(key, "running")
        except TaskError as e:
            log.warning("%s", e)
        task = self.tasks.by_key.get(key)
        if task is not None and key in task.steps:
            task.steps[key].started = True
            step = task.steps[key]
            if step.look_near and key not in self._near and self.executor.views():
                watch = self._near[key] = {"place": step.look_near, "why": "这一步结束时还没问到位置", "image": None}
                watch["job"] = self._spawn(self._watch_near(task, step, watch))
        if data.get("announce") and task is not None and task.state not in (INTERRUPTED, ABANDONED):
            self._say(
                str(data["announce"]), task, who="planner"
            )  # 核心在提交这一步时说出来；被新话取代的任务照常做、照常说

    def _step_end(self, data: dict[str, Any]) -> None:
        key = data["action_key"]
        result = {k: data[k] for k in ("state", "code", "verdict", "effects", "message") if k in data}
        task = self.tasks.by_key.get(key)
        notify = (task is not None and task is self.task and not task.ended and self.round_active
                  and data.get("plan_id") == task.plan_id)
        try:
            # 那一轮已经不在了，或者是快脑的任务：结果随下一次 plan 的 events 给慢脑
            self.tasks.step_state(key, data["state"], tell=not notify,
                                  **{k: v for k, v in result.items() if k != "state"})
        except TaskError as e:
            log.warning("%s", e)
        note = {"call_id": data.get("call_id", ""), "action_key": key, **result}
        if data.get("output") is not None:
            note["output"] = data["output"]
        near = self._near.pop(key, None)
        if near is not None and not near["job"].done():
            near["job"].cancel()             # 这一步结束了还没路过：不看了
        if notify and task is not None:
            self._notify_step(task, note, self._worth_a_look(task.steps.get(key), data), near)
        self._fast_done(task)  # 快脑的任务没有慢脑：所有步骤结束，仲裁器按动作结果定终态

    def _worth_a_look(self, step: Step | None, data: dict[str, Any]) -> Step | None:
        """这一步要不要替慢脑看一眼：运动动作真做了、没成功（失败，或者效果被测量
        否定），又有眼睛。提交就被本体拒掉的不看（机器人没为它动过，原因在回复里）；被取消的不看（是人或系统叫停的）。

        慢脑自己要的那一眼（propose 这一步的 look）反过来：这一步做成了才看。"""
        if step is None or not self.executor.views():
            return None
        if self._asked_look(step, data):
            return step
        failed = data.get("state") == "failed" or (
            data.get("state") == "succeeded" and data.get("verdict") == "contradicted"
        )
        if (not step.motion or not failed or not data.get("submitted", True)
                or data.get("code") == "outcome_unknown" or self.config.look_on_failure_s <= 0):
            return None
        return step

    @staticmethod
    def _asked_look(step: Step, data: dict[str, Any]) -> bool:
        return step.look and data.get("state") == "succeeded" and data.get("verdict") != "contradicted"

    def _notify_step(self, task: Task, note: dict[str, Any], look: Step | None,
                     near: dict[str, Any] | None = None) -> None:
        """"动作结束"发给慢脑，按结束的先后一条一条发：前一条还在等那一眼时，后面的（同一段里被取消的步骤）排在它
        后面，慢脑收到的顺序和发生的顺序一样。"""
        prev, ids = self._step_tail, (task.task_id, task.plan_id or "")

        async def send() -> None:
            if prev is not None and not prev.done():
                await asyncio.wait({prev})
            if near is not None:
                await asyncio.wait({near["job"]})
                if near["image"] is not None:
                    self._attach(note, LOOKED_NEAR.format(place=near["place"], d=near["distance"]), near["image"])
                else:
                    self._attach(note, LOOK_NEAR_MISSED.format(place=near["place"], why=near["why"]))
            if look is not None:
                await self._look(task, look, note)
            await self._quiet(self.planner.notify(*ids, "step.end", note))

        self._step_tail = self._spawn(send())

    async def _look(self, task: Task, step: Step, note: dict[str, Any]) -> None:
        """运动动作没成功：取默认视角的画面，附在这条通知里、留进记忆。
        核心不看懂画面，只是省掉慢脑"先申请看、再等一轮"；取不到、超时就照常发通知，不附。

        慢脑要的那一眼（这一步的 look）走同一条路：做成了就看，画面随通知到；这时执行器已经在做
        下一步，机器人不用停下来等慢脑。没取到要告诉它（它在等这张画面）。"""
        views = self.executor.views()
        if not views:
            return
        asked = self._asked_look(step, note)
        why, wait = (
            ("做成了，慢脑要的那一眼", LOOK_ASKED_S) if asked else ("没成功，自动看一眼", self.config.look_on_failure_s)
        )
        shot = self._spawn(self.executor.capture(self.config.vision.default_view or views[0]["view_id"]))
        done, _ = await asyncio.wait({shot}, timeout=wait)
        if not done:
            shot.add_done_callback(lambda t: t.cancelled() or t.exception())   # 结果不要了；相机慢不拖通知
            log.warning("%s %s等了 %g s 没取到，不附画面", step.action_key, why, wait)
            if asked:
                self._attach(note, LOOK_MISSED)
            return
        try:
            frame = shot.result()
        except (RemoteError, Unknown) as e:
            log.warning("%s %s没看成：%s", step.action_key, why,
                        e.reply.message or e.reply.code if isinstance(e, RemoteError) else e)
            if asked:
                self._attach(note, LOOK_MISSED)
            return
        image = frame["image"]
        title = step.title or step.capability_id
        seen = {"source": "camera", "view_id": frame.get("view_id"),
                "question": f"{title}做成后按计划看的" if asked else f"{title}没成功，系统自动看的"}
        try:
            image = await self.memory.keep_frame(image, seen, task=task.task_id)
        except MemoryUnavailable as e:
            log.warning("看到的画面没记进记忆：%s", e)
        self._attach(note, LOOKED_ASKED if asked else LOOKED, image)

    @staticmethod
    def _attach(note: dict[str, Any], words: str, image: dict[str, Any] | None = None) -> None:
        """往"动作结束"通知里加一眼：说明接在 look 后面，画面按先后排在 frames 里（路过时看的在前，做成后看的在后）。"""
        note["look"] = f"{note['look']}；{words}" if note.get("look") else words
        if image is not None:
            note.setdefault("frames", []).append(image)

    async def _watch_near(self, task: Task, step: Step, watch: dict[str, Any]) -> None:
        """这一步的路上路过一个地名时替慢脑看一眼，不停（propose 的 look_near）。

        将路过取图设为独立站点会导致导航减速、停车、核验和重新起步。
        定期查询 location.get，第一次进入配置的距离范围就取一帧，留进记忆。
        这一步结束时随通知给慢脑，没路过或取不到就在通知里写明原因。"""
        vision = self.config.vision
        place, closest = watch["place"], None
        while True:
            try:
                location = await self.executor.location()
            except Exception:  # noqa: BLE001 — 这一眼只是顺便的，问出错不能影响这一步
                log.exception("路过取图时位置查询失败")
                location = None
            if location is None:
                watch["why"] = "问不到现在的位置"
            elif not location["known"]:
                watch["why"] = f"路上不知道自己在哪（{location.get('reason') or '不知道原因'}）"
            else:
                d = next((p.get("distance_m") for p in location["places"]
                          if isinstance(p, dict) and p.get("place") == place), None)
                if not isinstance(d, (int, float)) or isinstance(d, bool):
                    watch["why"] = f"位置里没有「{place}」这个地名"
                else:
                    closest = d if closest is None else min(closest, d)
                    watch["why"] = f"这一步的路上最近只到离它 {closest:.1f} m（要 {vision.look_near_m:g} m 以内）"
                    if d <= vision.look_near_m:
                        break
            await asyncio.sleep(vision.look_near_poll_s)
        views = self.executor.views()
        if not views:
            watch["why"] = "路过的时候没有眼睛"
            return
        try:
            view = vision.default_view or views[0]["view_id"]
            frame = await asyncio.wait_for(self.executor.capture(view), LOOK_ASKED_S)
        except (RemoteError, Unknown, asyncio.TimeoutError) as e:
            watch["why"] = "路过的时候相机没取到画面"
            log.warning("%s 路过取图失败（%s）", step.action_key,
                        e.reply.code if isinstance(e, RemoteError) else type(e).__name__)
            return
        image = frame["image"]
        seen = {"source": "camera", "view_id": frame.get("view_id"),
                "question": f"{step.title or step.capability_id}的路上路过{place}时按计划看的"}
        try:
            image = await self.memory.keep_frame(image, seen, task=task.task_id)
        except MemoryUnavailable as e:
            log.warning("看到的画面没记进记忆：%s", e)
        watch.update(image=image, distance=float(d))
        log.info("%s 路过取图成功", step.action_key)

    def _fast_done(self, task: Task | None) -> bool:
        """快脑直接执行的任务：步骤全部结束就定终态，不经过慢脑。

        打断不是失败：唤醒打断的任务留在"被打断"，不说"没办成"；
        被取消的（听不到唤醒了）记作废，也不说。只有真的失败、或者效果被测量否定才说话。
        """
        if task is None or task.source != "fast" or task.ended or task.pending():
            return False
        if task.state == INTERRUPTED:
            return True
        steps = list(task.steps.values())
        canceled = [s for s in steps if s.state == "canceled"]
        failed = [s for s in steps
                  if s.state not in ("succeeded", "canceled") or s.verdict == "contradicted"
                  or any(e.get("verdict") == "contradicted" for e in s.effects)]
        unverified = any(s.verdict == "unverified" or any(e.get("verdict") == "unverified" for e in s.effects)
                         for s in steps)
        if failed:
            self.tasks.finish(task, FAILED, note="快脑直接执行的动作没成功")
            self._say(self.config.lines.failed, task)  # 这一轮用户只听到过"好的"
        elif canceled:
            self.tasks.finish(task, ABANDONED, note="快脑直接执行的动作被取消")
        else:
            self.tasks.finish(task, COMPLETED, unverified=unverified)
        return True

    def _review(self, data: dict[str, Any]) -> None:
        task = self.task
        if (task is None or task.ended or not self.round_active or task.task_id != data["task_id"]
                or task.plan_id != data["plan_id"]):
            return
        current = next((s.current for s in self.executor.sequences if s.current in data["keys"]), None)
        if current is None:
            return  # 已经结束
        note: dict[str, Any] = {"call_id": data["call_id"], "action_key": current,
                                "elapsed_s": round(time.monotonic() - data["started"], 1)}
        if current in self.executor.progress:
            note["progress"] = self.executor.progress[current]
        self._notify(task.task_id, task.plan_id or "", "step.review", note)

    # ---- 快照、沉默兜底 ----

    def _snapshot(self) -> dict[str, Any]:
        """慢脑的运行时快照：能不能动、能不能看、能力目录、时间。只放会影响规划、又不常变的；动作进度走通知。
        现在在哪走着就一直在变，和时间一样不算快照的内容：每轮规划发出去之前由 `_locate` 现问，慢脑写在这一轮
        输入的开头，不记进快照。"""
        blockers = self.executor.blockers()
        state: dict[str, Any] = {"can_move": not blockers}
        if blockers:
            state["blockers"] = blockers
        posture = self.executor.posture()   # 契约的词原样给（standing / sitting / lying）：怎么说随身体，由慢脑按档案说
        if posture:   # 没有它慢脑只能按以前的对话猜
            state["posture"] = posture
        # 能不能看每次都写明：慢脑的会话里可能记着以前"没有相机"，要靠最新的快照改过来
        views = [{"view": v["view_id"], "label": str(v.get("label") or "")} for v in self.executor.views()]
        eyes: dict[str, Any] = {"can_see": bool(views)}
        if views:
            eyes["views"] = views
            eyes["default_view"] = self.config.vision.default_view or views[0]["view"]
            eyes["look_near_m"] = self.config.vision.look_near_m
        snap: dict[str, Any] = {"state": state, "eyes": eyes, "capabilities": self.catalog.snapshot(), "time": _now()}
        task = self.suspended
        if task is not None and not task.ended:
            snap["task"] = {
                "task_id": task.task_id,
                "state": "suspended",
                "utterance": (task.utterance or {}).get("text", ""),
                "unfinished": self._unfinished(task),
                "note": "被唤醒打断、挂起了；眼前的事做完后系统会问用户要不要接着做，不要自己重新提这些步骤。"
                "用户这句话只是让它接着做、或者是给它加一个要求的：done 里写 resume: true，系统接着做、不再问",
            }
        return snap

    def _push_snapshot(self) -> None:
        task = self.task
        if task is None or task.ended or not self.round_active:
            return
        snap = self._snapshot()
        if self.last_snapshot is not None and _settled(snap) == _settled(self.last_snapshot):
            return
        self.last_snapshot = snap
        self._notify(task.task_id, task.plan_id or "", "snapshot", snap)

    async def _locate(self, snapshot: dict[str, Any]) -> None:
        """这一轮规划带上"现在在哪"：现问本体，到各个地名的直线距离，近的在前；不知道
        时带原因。这台不报位置、问不到就不带。只有地名和距离，没有坐标。和时间一样随 plan 的
        snapshot 送过去（`location`），慢脑写在这一轮输入的开头、不记进快照：走着每问一句都变，记进快照的话每轮
        多一份。

        动作结束时的读数可能已经过期，每一轮都要重新查询位置。"""
        try:
            location = await self.executor.location()
        except Exception:  # noqa: BLE001 — 位置只是快照里的一项，问出错不能拦住这一轮规划
            log.exception("问现在在哪出错")
            return
        if location is None:
            return
        if not location["known"]:
            snapshot["location"] = {"known": False, "reason": str(location.get("reason") or "不知道原因")}
            return
        places = [{"place": p["place"], "distance_m": p["distance_m"]} for p in location["places"]
                  if isinstance(p, dict) and isinstance(p.get("place"), str)
                  and isinstance(p.get("distance_m"), (int, float)) and not isinstance(p.get("distance_m"), bool)]
        places.sort(key=lambda p: p["distance_m"])
        snapshot["location"] = {"known": True, "places": places[:MAX_LOCATION_PLACES]}

    def _say(self, text: str, task: Task | None = None, who: str = "core") -> None:
        """核心说的真话（不含兜底话）：记下这一轮说过话，沉默从这里重新算。who：core 是核心自己的固定的话，
        planner 是慢脑的。"""
        if not text.strip():
            return
        if task is not None:
            task.said, task.said_round = True, task.plan_id
        self.heard_at = time.monotonic()
        self.stall_said = 0
        self.expression.say(text)
        self.memory.record("said", {"kind": "said", "source": who, "text": text,
                                    **({"task_id": task.task_id} if task is not None else {})},
                           source=who, task=task.task_id if task is not None else None)

    def _check_stall(self) -> None:
        """慢脑在想、用户很久没听到声音：说一句固定的话。

        两句都从同一个起点算：开始想或上次说真话，取较晚的；等动作的时间不算。嘴还在播、还有话排着时不算沉默，
        从嘴停下来重新算：合成比说话慢，一句长话要播十几秒，这期间再排一句"我想一下"只会把后面的真话挤掉
        """
        task = self.task
        if task is None or task.ended or not self.round_active or self.planner_phase != "thinking":
            return
        if self.expression.busy():
            self.heard_at = time.monotonic()
            return
        quiet = time.monotonic() - max(self.heard_at, self.thinking_since)
        lines = self.config.lines
        if self.stall_said == 0 and quiet >= self.config.stall_after_s:
            self.stall_said = 1
            self.expression.say(lines.thinking)
        elif self.stall_said == 1 and quiet >= self.config.stall_again_s:
            self.stall_said = 2
            self.expression.say(lines.thinking_long)
