"""慢脑的工具循环。见 ADR-0007 第 2–5、9 条。

一轮规划：
1. 核心发 plan → 记下快照和输入 → 调模型；
2. 模型的工具调用逐个转发给核心，结果记进日志 → 再调模型；
3. 模型不调工具时：有在等的动作、确认或回答，就等核心的通知（这时后台摘要照常做）；
   通知到了唤醒模型；什么都不等了就结束这一轮（见 _settle）。
模型调用期间到的通知排队，下一步开始时一起放进上下文。
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from robot_brain.envelope import RemoteError, Unknown
from robot_brain.planner.compaction import Compactor
from robot_brain.planner.context import ContextBuilder
from robot_brain.planner.log import OUTCOME_UNKNOWN, SessionLog
from robot_brain.planner.model import Completion, Model, ModelError
from robot_brain.planner.tools import call_key, openai_tools, parse_args

log = logging.getLogger(__name__)

PROTOCOL = "planner/1"
DONE_REMINDER = "这一轮做过动作。请调用 done 结束任务（写明结论和所依据的动作 key），或者继续。"
REPLY_REMINDER = "你还没有回应。请直接回答用户，或者调用工具。"
REPEAT_REMINDER = (
    "（你在用完全相同的参数重复调用同一个工具。先看清上一次的结果：没完成就换个做法或换参数，不要原样再调。）"
)
NOTE_TITLES = {"step.end": "动作结束", "step.review": "动作进行中", "answer": "用户回答", "confirmation": "确认结果"}


WEEKDAYS = "一二三四五六日"


def _weekday(when: Any) -> str:
    """ISO 时刻 → "（星期四）"：只给日期，模型自己算星期几会算错。认不出给空串。"""
    try:
        return f"（星期{WEEKDAYS[datetime.datetime.fromisoformat(str(when)).weekday()]}）"
    except ValueError:
        return ""


def _where(location: Any) -> str:
    """plan 带来的 location → "现在的位置：……"（每轮输入开头的一行，ADR-0004 补充 2026-11-13）；没带、认不出给空串。"""
    if not isinstance(location, dict):
        return ""
    if location.get("known") is not True:
        reason = str(location.get("reason") or "").strip()
        return "现在的位置：不知道" + (f"（{reason}）" if reason else "")
    places = [p for p in location.get("places") or [] if isinstance(p, dict) and isinstance(p.get("place"), str)
              and isinstance(p.get("distance_m"), (int, float)) and not isinstance(p.get("distance_m"), bool)]
    if not places:
        return "现在的位置：不知道"
    return (
        "现在的位置：" + "、".join(f"离{p['place']} {p['distance_m']:g} 米" for p in places) + "（直线距离，近的在前）"
    )


class CoreLink(Protocol):
    """慢脑发给核心的消息。指令被拒绝抛 RemoteError，结果未知抛 Unknown；事件发不出去就丢掉。"""

    async def propose(self, args: dict[str, Any]) -> dict[str, Any]: ...
    async def query(self, args: dict[str, Any]) -> dict[str, Any]: ...
    async def trigger(self, args: dict[str, Any]) -> dict[str, Any]: ...
    async def done(self, args: dict[str, Any]) -> dict[str, Any]: ...
    async def say(self, data: dict[str, Any]) -> None: ...
    async def ask(self, data: dict[str, Any]) -> None: ...
    async def state_changed(self, state: dict[str, Any]) -> None: ...


@dataclass
class HarnessConfig:
    max_steps: int = 40              # 每轮最多调几次模型
    max_round_s: float = 600.0       # 每轮总时长，含等动作结果
    max_wakes: int = 30              # 每轮被通知唤醒的次数
    query_result_chars: int = 4000   # query 结果放进上下文的长度上限
    repeat_reminders: tuple[int, ...] = (3, 5, 8)


@dataclass
class Round:
    task_id: str
    plan_id: str
    source: str
    started: float
    steps: int = 0
    wakes: int = 0
    accepted: dict[str, str] = field(default_factory=dict)   # 动作 key → 提议它的 call_id
    groups: dict[str, list[str]] = field(default_factory=dict)  # call_id → 这一段的动作 key（按顺序）
    pending_actions: set[str] = field(default_factory=set)
    pending_confirms: set[str] = field(default_factory=set)  # call_id
    pending_ask: str | None = None                            # call_id
    call_seq: dict[str, int] = field(default_factory=dict)   # call_id → 发起它的 assistant 事件 seq
    said: bool = False               # 这一轮说过话
    step_said: bool = False          # 当前这一步的输出文字已经说出去了
    reminded_done: bool = False
    reminded_reply: bool = False
    end_reason: str | None = None    # 工具调用导致结束：done / stale
    ended: bool = False              # 不再推进（结束或正在中止）
    closed: bool = False             # 已补齐结果、写了 round.end
    repeat_key: str = ""
    repeat_count: int = 0
    notes: asyncio.Queue[tuple[str, dict[str, Any]]] = field(default_factory=asyncio.Queue)
    runner: asyncio.Task[None] | None = None

    @property
    def ids(self) -> dict[str, str]:
        return {"task_id": self.task_id, "plan_id": self.plan_id}

    @property
    def waiting(self) -> bool:
        return bool(self.pending_actions or self.pending_confirms or self.pending_ask)


def _note_content(kind: str, data: dict[str, Any]) -> list[dict[str, Any]]:
    frames = data.get("frames") or []
    body = json.dumps({k: v for k, v in data.items() if k != "frames"}, ensure_ascii=False, separators=(",", ":"))
    content: list[dict[str, Any]] = [{"type": "text", "text": f"【通知：{NOTE_TITLES.get(kind, kind)}】{body}"}]
    content += [{"type": "image", "ref": ref, "desc": ""} for ref in frames]
    return content


class Harness:
    def __init__(self, log_: SessionLog, ctx: ContextBuilder, compactor: Compactor, model: Model,
                 core: CoreLink, config: HarnessConfig, *, model_name: str = "",
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.log = log_
        self.ctx = ctx
        self.compactor = compactor
        self.model = model
        self.core = core
        self.config = config
        self.model_name = model_name
        self.clock = clock
        self.tools = openai_tools()
        self.round: Round | None = None
        self.phase = "idle"
        self._lock = asyncio.Lock()
        compactor.pinned_from = self.pinned_from
        compactor.on_change = self._push_state

    # ---- 核心发来的指令 ----

    async def plan(self, args: dict[str, Any]) -> None:
        """开新一轮；有进行中的旧一轮先中止它。立即返回，规划在后台跑。"""
        async with self._lock:
            if self.round is not None:
                await self._abort("superseded")
            r = Round(args["task_id"], args["plan_id"], args.get("source", "user"), self.clock())
            self.round = r
            self.log.append("round.start", {**r.ids, "source": r.source})
            self._record_snapshot(args.get("snapshot") or {})
            self.log.append("user", {"content": self._plan_content(args), "origin": "plan"})
            r.runner = asyncio.create_task(self._run(r))

    async def cancel(self, task_id: str, plan_id: str) -> None:
        """取消指定的一轮。不是当前一轮就什么都不做（幂等）。"""
        async with self._lock:
            r = self.round
            if r is not None and (r.task_id, r.plan_id) == (task_id, plan_id):
                await self._abort("canceled")

    async def core_lost(self) -> None:
        """和核心断开：中止当前一轮。核心重连后看 hello 里的状态决定是否重新规划。"""
        async with self._lock:
            if self.round is not None:
                await self._abort("core_lost")

    def notify(self, args: dict[str, Any]) -> bool:
        """放进当前一轮的通知队列。不是当前一轮的返回 False（回 stale_plan）；快照随时都收。

        快照只在没有进行中的一轮时直接记；一轮还没收尾（含正在中止）时排队，收尾后再记，
        免得插进工具调用和它的结果之间。
        """
        kind, data = args["kind"], args.get("data") or {}
        r = self.round
        if kind == "snapshot":
            if r is None or r.closed:
                self._record_snapshot(data)
            else:
                r.notes.put_nowait((kind, data))
            return True
        if r is None or r.ended or (r.task_id, r.plan_id) != (args["task_id"], args["plan_id"]):
            return False
        r.notes.put_nowait((kind, data))
        return True

    def status(self) -> dict[str, Any]:
        r = self.round
        return {"protocol": PROTOCOL, "ready": True, "model": self.model_name, "phase": self.phase,
                "summarizing": self.compactor.summarizing,
                "round": r.ids if r is not None and not r.ended else None,
                "context_tokens": self.ctx.measure(self.log.entries)}

    def pinned_from(self) -> int | None:
        """最早一条还在等结果的工具调用所在的事件：压缩不能动它及以后的内容。"""
        r = self.round
        if r is None:
            return None
        waiting = set(r.pending_confirms)
        waiting.update(r.accepted[k] for k in r.pending_actions if k in r.accepted)
        if r.pending_ask:
            waiting.add(r.pending_ask)
        seqs = [r.call_seq[c] for c in waiting if c in r.call_seq]
        return min(seqs) if seqs else None

    async def close(self) -> None:
        async with self._lock:
            if self.round is not None:
                await self._abort("shutdown")
        await self.compactor.close()

    # ---- 一轮的开始和结束 ----

    async def _abort(self, reason: str) -> None:
        r = self.round
        assert r is not None
        r.ended = True
        if r.runner is not None and not r.runner.done():
            r.runner.cancel()
            try:
                await r.runner
            except (asyncio.CancelledError, Exception):
                pass
        if not r.closed:
            self.log.close_open_calls(aborted=True)
            self.log.append("round.end", {**r.ids, "reason": reason})
            r.closed = True
        self._keep_snapshots(r)
        self.round = None
        await self._set_phase("idle")

    def _end(self, r: Round, reason: str, note: str = "") -> None:
        r.ended = True
        self.log.close_open_calls(aborted=False)
        data: dict[str, Any] = {**r.ids, "reason": reason}
        if note:
            data["note"] = note
        self.log.append("round.end", data)
        r.closed = True
        self._keep_snapshots(r)

    def _keep_snapshots(self, r: Round) -> None:
        """一轮结束时队列里剩下的通知作废，快照除外。"""
        while not r.notes.empty():
            kind, data = r.notes.get_nowait()
            if kind == "snapshot":
                self._record_snapshot(data)

    async def _finish(self, r: Round, outcome: str, note: str) -> None:
        """慢脑代发 done：对话结束、模型不调 done、超限、出错。"""
        args = {**r.ids, "call_id": f"auto-{r.task_id}-{r.plan_id}", "outcome": outcome,
                "steps": list(r.accepted), "summary": note}
        try:
            await self.core.done(args)
        except (RemoteError, Unknown) as e:
            log.warning("代发 done 没被接受：%s", e)
        self._end(r, f"auto:{outcome}", note)

    # ---- 一轮的运行 ----

    async def _run(self, r: Round) -> None:
        try:
            await self._loop(r)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("规划循环出错")
            if not r.ended:
                await self._finish(r, "abandoned", "慢脑内部错误")
        finally:
            if self.round is r and r.closed:  # 正常收尾；被中止时由 _abort 收尾
                self.round = None
                await self._set_phase("idle")

    async def _loop(self, r: Round) -> None:
        need_step = True
        while not r.ended:
            if need_step:
                if self._over_budget(r):
                    await self._finish(r, "abandoned", "超过规划上限（步数、时长或唤醒次数）")
                    return
                out = await self._step(r)
                if out is None:
                    return
                need_step = await self._handle(r, out)
            elif not r.waiting:
                need_step = await self._settle(r)
            else:
                await self._set_phase("waiting")
                remaining = self.config.max_round_s - (self.clock() - r.started)
                try:
                    async with asyncio.timeout(max(0.0, remaining)):
                        kind, data = await r.notes.get()
                except TimeoutError:
                    await self._finish(r, "abandoned", "等动作结果超过规划时长上限")
                    return
                if self._absorb(r, kind, data):
                    r.wakes += 1
                    need_step = True

    def _over_budget(self, r: Round) -> bool:
        c = self.config
        return r.steps >= c.max_steps or r.wakes > c.max_wakes or self.clock() - r.started >= c.max_round_s

    async def _settle(self, r: Round) -> bool:
        """模型不调工具、也不等任何东西了。返回是否再调模型。

        - 没做过动作、说过话：对话结束；
        - 没做过动作、也没说过话：提醒一次回应，还不回应按 abandoned 结束（不把用户的请求悄悄吞掉）；
        - 做过动作：提醒一次 done，还不调用按 abandoned 申请结束。
        在等动作结果时模型不说话是合法的（选择继续等），不走这里。
        """
        if not r.accepted:
            if r.said:
                await self._finish(r, "succeeded", "")
                return False
            if not r.reminded_reply:
                r.reminded_reply = True
                self.log.append("user", {"content": [{"type": "text", "text": REPLY_REMINDER}], "origin": "reminder"})
                return True
            await self._finish(r, "abandoned", "模型没有回应")
            return False
        if not r.reminded_done:
            r.reminded_done = True
            self.log.append("user", {"content": [{"type": "text", "text": DONE_REMINDER}], "origin": "reminder"})
            return True
        await self._finish(r, "abandoned", "模型没有调用 done")
        return False

    # ---- 一步：调一次模型 ----

    async def _step(self, r: Round) -> Completion | None:
        while not r.notes.empty():
            self._absorb(r, *r.notes.get_nowait())
        self.compactor.before_step()
        await self._set_phase("thinking")
        partial = [""]
        out: Completion | None = None
        messages: list[dict[str, Any]] = []
        for attempt in (1, 2):
            messages = self.ctx.build(self.log.entries)
            try:
                out = await self.model.complete(messages, tools=self.tools, purpose="planning",
                                                on_text=lambda text: partial.__setitem__(0, text))
                break
            except asyncio.CancelledError:
                if partial[0]:
                    self.log.append("assistant", {"text": partial[0], "interrupted": True})
                raise
            except ModelError as e:
                if e.kind == "overflow" and attempt == 1:
                    log.warning("模型报上下文超长，压缩后重试一次")
                    self.compactor.on_overflow()
                    continue
                log.error("模型调用失败：%s", e)
                await self._finish(r, "abandoned", f"模型不可用：{e}")
                return None
        assert out is not None
        r.steps += 1
        self.ctx.calibrate(messages, out.prompt_tokens)
        known = {c["id"] for e in self.log.entries if e.type == "assistant" for c in e.data.get("tool_calls") or []}
        for i, c in enumerate(out.tool_calls):  # 厂商没给 id 或 id 重复：换成会话内唯一的
            if not c.id or c.id in known:
                c.id = f"call-{self.log.next_seq}-{i}"
            known.add(c.id)
        calls = [{"id": c.id, "name": c.name, "arguments": c.arguments} for c in out.tool_calls]
        entry = self.log.append("assistant", {
            "text": out.text, "reasoning": out.reasoning, "tool_calls": calls,
            "usage": {"prompt": out.prompt_tokens, "completion": out.completion_tokens, "cached": out.cached_tokens},
        })
        for c in calls:
            r.call_seq[c["id"]] = entry.seq
        text = out.text.strip()
        r.step_said = bool(text)
        if text:
            r.said = True
            interim = r.waiting or any(c["name"] != "done" for c in calls)
            await self.core.say({**r.ids, "text": text, "interim": interim})
        return out

    # ---- 工具调用转发 ----

    async def _handle(self, r: Round, out: Completion) -> bool:
        """逐个转发工具调用、记结果。返回是否马上再调模型。

        这一步只成功问了用户（ask）时不马上再调：问题已经说出去了，马上再调只会在用户回答前
        生成一句过时的话；等回答以通知送来再唤醒。
        """
        if not out.tool_calls:
            return False
        followup = False
        for call in out.tool_calls:
            if r.end_reason:
                break  # 剩下的调用由 _end 补"没有执行"
            args, err = parse_args(call.name, call.arguments)
            if err is not None:
                self._result(call.id, f"Error: {err}", error=True)
                followup = True
                continue
            if call.name == "done" and args["outcome"] == "succeeded" and r.pending_actions:
                # 还没看到动作结果就宣布成功（2026-10-20 回放里常见）：不转发，等结束通知到了再唤醒模型
                keys = ", ".join(sorted(r.pending_actions))
                self.log.append("tool.start", {"call_id": call.id, "name": call.name})
                self._result(call.id, f"Error: 动作 {keys} 还没收到「动作结束」通知，现在不能按成功结束。"
                                      "通知到了会叫你，看了结果再决定。", error=True)
                continue
            text, error, images = await self._forward(r, call.id, call.name, args)
            text += self._repeat_note(r, call_key(call.name, args))
            self._result(call.id, text, error=error, images=images)
            # 回调式：成功问了用户、成功提交了动作，都等通知再唤醒，不马上再调模型
            followup = followup or error or call.name not in ("ask", "propose")
        if r.end_reason:
            self._end(r, r.end_reason)
            return False
        return followup

    def _repeat_note(self, r: Round, key: str) -> str:
        if key == r.repeat_key:
            r.repeat_count += 1
        else:
            r.repeat_key, r.repeat_count = key, 1
        return "\n" + REPEAT_REMINDER if r.repeat_count in self.config.repeat_reminders else ""

    def _result(self, call_id: str, text: str, *, error: bool = False,
                images: list[dict[str, Any]] | None = None) -> None:
        data: dict[str, Any] = {"call_id": call_id, "content": text, "is_error": error}
        if images:
            data["images"] = images
        self.log.append("tool.result", data)

    async def _forward(self, r: Round, call_id: str, name: str, args: dict[str, Any]
                       ) -> tuple[str, bool, list[dict[str, Any]]]:
        """返回 (结果文字, 是否错误, 画面引用)。"""
        msg = {**args, **r.ids, "call_id": call_id}  # 协议字段放最后，模型参数盖不掉
        self.log.append("tool.start", {"call_id": call_id, "name": name})
        try:
            if name == "propose":
                data = await self.core.propose(msg)
                if data.get("decision") == "confirm":
                    r.pending_confirms.add(call_id)
                    return "需要用户确认，系统正在问用户；结果会以通知送来。", False, []
                keys = data.get("action_keys") or []
                if len(keys) != len(args["steps"]):
                    log.error("propose 的回复和步数对不上：%s", data)
                    return OUTCOME_UNKNOWN, True, []
                self._accept(r, call_id, keys)
                return (f"已提交 {len(keys)} 步，动作 key={', '.join(keys)}。整段做完或中途停下时会通知你。",
                        False, [])
            if name == "query":
                data = await self.core.query(msg)
                text = json.dumps(data.get("result"), ensure_ascii=False)
                limit = self.config.query_result_chars
                if len(text) > limit:
                    text = text[:limit] + f"…（结果太长已截断，共 {len(text)} 字）"
                return text, False, list(data.get("frames") or [])
            if name == "trigger":
                data = await self.core.trigger(msg)
                return f"已设条件任务 {data.get('trigger_id', '')}。", False, []
            if name == "ask":
                await self.core.ask({**r.ids, "call_id": call_id, "question": args["question"]})
                r.pending_ask = call_id
                return "已问用户，回答会以通知送来。", False, []
            if name == "done":
                # 思考模型调用 done 时常常不输出文字（2026-10-20 回放），结果写在 reply 里，
                # 由核心在接受 done 之后说出来（被拒绝就不说，免得说了没做到的事）；
                # 这一步已经说过话就不带，避免说两遍。
                if r.step_said or not msg.get("reply", "").strip():
                    msg.pop("reply", None)
                data = await self.core.done(msg)
                r.end_reason = "done"
                return f"任务已结束：{data.get('status', '')}。", False, []
        except RemoteError as e:
            if e.reply.code == "stale_plan":  # 核心那边这一轮已经不是当前的了
                r.end_reason = "stale"
            return f"Error: {e.reply.code}: {e.reply.message}", True, []
        except Unknown as e:
            log.warning("%s 结果未知：%s", name, e)
            return OUTCOME_UNKNOWN, True, []
        return f"Error: 不支持的工具 {name}", True, []

    # ---- 通知 ----

    def _record_snapshot(self, snapshot: dict[str, Any]) -> None:
        """只在内容变了时记一份。时间、现在在哪每次都变，不放进快照（放在每轮的输入里），免得每轮都多一份快照。"""
        snapshot = {k: v for k, v in snapshot.items() if k not in ("time", "location")}
        latest = self.ctx.latest_snapshot(self.log.entries)
        if snapshot and (latest is None or latest.data["snapshot"] != snapshot):
            self.log.append("snapshot", {"snapshot": snapshot})

    def _absorb(self, r: Round, kind: str, data: dict[str, Any]) -> bool:
        """把通知记进上下文。返回是否需要唤醒模型（快照变化、过时的复查不唤醒）。"""
        if kind == "snapshot":
            self._record_snapshot(data)
            return False
        wake = True
        if kind == "step.end":
            key = data.get("action_key", "")
            r.pending_actions.discard(key)
            group = r.groups.get(r.accepted.get(key, ""), [key])
            wake = not any(k in r.pending_actions for k in group)  # 一段里还有没结束的：记下，不唤醒
        elif kind == "answer":
            r.pending_ask = None
        elif kind == "confirmation":
            r.pending_confirms.discard(data.get("call_id", ""))
            if data.get("approved") and data.get("action_keys"):
                self._accept(r, data["call_id"], list(data["action_keys"]))
                wake = False  # 同意并已提交：和 propose 被接受一样，等动作结束再唤醒（回调式）
        elif kind == "step.review" and data.get("action_key") not in r.pending_actions:
            return False  # 动作已经结束，复查作废
        self.log.append("user", {"content": _note_content(kind, data), "origin": "notify", "kind": kind})
        return wake

    @staticmethod
    def _accept(r: Round, call_id: str, keys: list[str]) -> None:
        for key in keys:
            r.accepted[key] = call_id
            r.pending_actions.add(key)
        r.groups[call_id] = keys

    # ---- 输入和状态 ----

    @staticmethod
    def _plan_content(args: dict[str, Any]) -> list[dict[str, Any]]:
        source = args.get("source", "user")
        head = {"user": "新任务", "trigger": "条件任务触发", "operator": "操作员任务", "resume": "恢复任务"}.get(
            source, source
        )
        lines = [f"【{head} {args['task_id']}】"]
        when = (args.get("snapshot") or {}).get("time")
        if when:
            lines.append(f"现在是 {when}{_weekday(when)}")
        where = _where((args.get("snapshot") or {}).get("location"))
        if where:
            lines.append(where)
        if args.get("events"):  # 上次规划之后核心这边发生、会话里没有的事（例如快脑执行的动作）
            lines.append("之前发生的事：")
            lines += [json.dumps(e, ensure_ascii=False, separators=(",", ":")) for e in args["events"]]
        utt = args.get("utterance")
        if utt:
            lines.append(f"{utt.get('speaker') or '用户'}说：「{utt['text']}」")
        if args.get("memory"):
            lines.append("相关记忆：" + json.dumps(args["memory"], ensure_ascii=False, separators=(",", ":")))
        content: list[dict[str, Any]] = [{"type": "text", "text": "\n".join(lines)}]
        content += [{"type": "image", "ref": ref, "desc": ""} for ref in args.get("frames") or []]
        return content

    async def _set_phase(self, phase: str) -> None:
        if phase != self.phase:
            self.phase = phase
            await self._push_state()

    async def _push_state(self) -> None:
        try:
            await self.core.state_changed(self.status())
        except Exception as e:
            log.debug("推状态失败：%s", e)
