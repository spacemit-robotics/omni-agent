"""执行器：向本体提交动作的唯一出口，取消确认、核验、失败处理。

- 动作序列：按顺序一步步提交；某一步没成功或效果被测量否定，
  后面的步骤以 canceled / sequence_aborted 结束。含运动的序列同一时间只有一段。
  做到一半听不到唤醒了（语音前端断开、收音停了），后面的运动步骤以 canceled / voice_lost 结束，不再提交。
- 每一步开始、结束都投回收件箱（step.start / step.end），由仲裁器记任务、说 announce、通知慢脑。
- 取消（唤醒、抢占）：发 action.cancel，等 runtime 确认结束；超时没确认就升级为本体契约的 stop。
  runtime 回 not_interruptible（这个动作现在停不下来，硬件要把它做完）不算没确认：不升级 stop，等它自己做完，
  后面的步骤照样取消，抢占它的新序列等它做完再提交；过了它说的时间还没结束才升级。
- 核验：按本体契约「效果核验」复查 runtime 给的 verdict，不满足的按 unverified。
- 结果未知：同一个 key 查 action.get 或原样重提交，不换 key。
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from robot_brain.blockers import UNRESOLVED, Blocker
from robot_brain.component import Component
from robot_brain.envelope import RemoteError, Reply, Unknown
from robot_brain.ids import boot_tag

if TYPE_CHECKING:
    from robot_brain.arbiter.inbox import Inbox
    from robot_brain.body import Body
    from robot_brain.catalog import Capability, Catalog
    from robot_brain.senses import Senses

log = logging.getLogger(__name__)


@dataclass
class ExecutorConfig:
    cancel_timeout_s: float = 2.0  # 发 cancel 后等 runtime 确认停下的时限，超时升级 stop（待实测）
    end_grace_s: float = 5.0       # 超过 max_duration_s 这么久还没收到 action.end，就去查 action.get


@dataclass
class Planned:
    """序列里的一步。"""

    key: str
    cap: Capability
    args: dict[str, Any]
    announce: str | None = None
    look: bool = False           # 做成以后替慢脑看一眼（仲裁器在 step.end 时做，执行器不管）
    look_near: str | None = None  # 路过这个地名时替慢脑看一眼（仲裁器在这一步进行中做，执行器不管）


@dataclass
class Sequence:
    task_id: str
    steps: list[Planned]
    tag: dict[str, Any] = field(default_factory=dict)  # 原样带回 step.start / step.end（慢脑的 call_id、plan_id）
    index: int | None = None   # 等待抢占时还没开始第一步
    cancel_from: int | None = None  # 从这一步起不再提交，前面的步骤不受影响
    abort_code: str | None = None
    runner: asyncio.Task[None] | None = None

    @property
    def current(self) -> str | None:
        return self.steps[self.index].key if self.index is not None else None

    @property
    def motion(self) -> bool:
        return any(p.cap.motion for p in self.steps)


CONFIRMED, STOPPED, STOP_FAILED = "confirmed", "stopped", "stop_failed"
STOP_UNPERSISTED = "stop_unpersisted"
RUNS_ON = "runs_on"  # 本体回 not_interruptible，动作要自己做完，其余动作都确认停了
ENDED = ("succeeded", "failed", "canceled")
_MAX_REMAINING_S = 120.0  # not_interruptible 说的"最长还要多久"超过这个不认：那不是一个马上自己做完的动作


def _refused(e: RemoteError) -> dict[str, Any]:
    """本体没收这一步（提交被拒）：按失败记，`submitted` 为假——机器人没为它动过。"""
    return {
        "state": "failed",
        "code": e.reply.code,
        "verdict": "failed",
        "message": e.reply.message,
        "submitted": False,
    }


def _unknown(message: str) -> dict[str, Any]:
    return {"state": "failed", "code": "outcome_unknown", "verdict": "failed", "message": message}


class Executor(Component):
    """唯一出口：本体能力、眼睛查询（MCP 工具待接）。动作结果投回收件箱。"""

    name = "executor"

    def __init__(self, body: Body, senses: Senses, catalog: Catalog, inbox: Inbox,
                 config: ExecutorConfig | None = None, *, tag: str | None = None) -> None:
        self.body = body
        self.senses = senses
        self.catalog = catalog
        self.inbox = inbox
        self.config = config or ExecutorConfig()
        self.tag = tag or boot_tag()
        self._keys = itertools.count(1)
        self.sequences: list[Sequence] = []
        self._ends: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self.unresolved: set[str] = set()   # 结果未知的动作：弄清之前不提交别的运动
        self.running_on: set[str] = set()   # 取消被拒（not_interruptible）、还在自己做完的动作
        self.progress: dict[str, dict[str, Any]] = {}
        self.listeners: list[Callable[[str], None]] = []  # 本体状态、连接变化（仲裁器据此推快照），不交出本体连接
        self._bg: set[asyncio.Task[Any]] = set()
        self._awaiting_latch = False
        self._stop_task: asyncio.Task[str] | None = None
        self._link = body.link
        body.action_listeners.append(self._on_action)
        body.listeners.append(self._body_changed)

    @property
    def stop_pending(self) -> bool:
        return self._awaiting_latch or (self._stop_task is not None and not self._stop_task.done())

    def _body_changed(self, what: str) -> None:
        if what == "state" and (self.body.state.get("latch") or {}).get("latched") is True:
            # 主连接已看到锁存，之后由本体的锁存和操作员解锁流程接管。
            self._awaiting_latch = False
        if what == "link":
            if self.body.link == "up" and self._link == "down":
                self._spawn(self._reconcile())  # 重连：断开期间的 action.end 可能丢了
            self._link = self.body.link
        for fn in list(self.listeners):
            fn(what)

    def _spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)
        return task

    async def stop(self) -> None:
        """核心停止：取消还在执行的动作，等它停下。"""
        if self.sequences or self.unresolved:
            await self.cancel_all("shutdown")
        if self._stop_task is not None and not self._stop_task.done():
            await asyncio.shield(self._stop_task)
        for seq in list(self.sequences):
            if seq.runner is not None:
                seq.runner.cancel()
        for t in list(self._bg):
            t.cancel()

    # ---- 查询 ----

    def new_keys(self, n: int) -> list[str]:
        return [f"a{next(self._keys)}-{self.tag}" for _ in range(n)]

    def motion_sequence(self) -> Sequence | None:
        """最新的运动序列（抢占时旧的还在收尾）。"""
        return next((s for s in reversed(self.sequences) if s.motion), None)

    def blockers(self) -> list[str]:
        """现在不能提交运动动作的原因（本体的锁存、控制权、租约、连接，结果未知的动作，听不到唤醒），空表示可以。"""
        out = [*self.body.blockers(), *self.senses.blockers()]
        if self.stop_pending:
            out.append(Blocker(UNRESOLVED, "急停尚未确认，禁止运动"))
        if self.unresolved:
            out = [*out, Blocker(UNRESOLVED, f"动作 {', '.join(sorted(self.unresolved))} 的结果还不清楚，正在核实")]
        return out

    def body_state(self) -> dict[str, Any]:
        return self.body.state

    def posture(self) -> str | None:
        """本体报的姿势（standing / sitting / lying）；没报、没连上是 None。"""
        value = self.body.state.get("posture") if self.body.link == "up" else None
        return value if value in ("standing", "sitting", "lying") else None

    async def location(self) -> dict[str, Any] | None:
        """现在在哪：到各个地名的直线距离（本体契约「位置」）；这台不报、问不到是 None。"""
        return await self.body.location()

    # ---- 眼睛查询 ----

    def views(self) -> list[dict[str, Any]]:
        """现在能取图的视角（本体连上时问到的）；空的是没有相机或者本体没连上。"""
        return list(self.body.views)

    async def capture(self, view_id: str | None = None) -> dict[str, Any]:
        """取一帧：没有视觉插件，由本体的 camera.* 提供。不动，不占运动互斥，
        锁存时照样能取。

        没给视角用 camera.views 的第一个。返回 camera.capture 的那一帧；拒绝抛 RemoteError，没回复抛 Unknown。
        """
        if view_id is None:
            views = (await self.body.camera("camera.views")).get("views") or []
            if not views:
                raise RemoteError(Reply.error("unsupported", "这台机器人没有相机"))
            view_id = str(views[0].get("view_id", ""))
        data = await self.body.camera("camera.capture", {"view_ids": [view_id]})
        frames = [f for f in data.get("frames") or [] if isinstance(f, dict)
                  and f.get("view_id") == view_id and isinstance(f.get("image"), dict)]
        if not frames:
            raise Unknown(f"camera.capture 没带回视角 {view_id} 的画面")
        return frames[0]

    # ---- 提交 ----

    def run(self, task_id: str, steps: list[Planned], tag: dict[str, Any] | None = None, *,
            preempt: bool = False) -> Sequence:
        """开始执行一段。已有运动序列时，preempt=True 先取消它、runtime 确认停下后再提交，
        否则报错（调用方应先回 busy）。"""
        seq = Sequence(task_id, steps, dict(tag or {}))
        old = self.motion_sequence() if seq.motion else None
        if old is not None and not preempt:
            raise RuntimeError("已有运动序列在执行")
        self.sequences.append(seq)
        seq.runner = asyncio.create_task(self._run(seq, old))
        return seq

    async def _run(self, seq: Sequence, old: Sequence | None) -> None:
        try:
            if old is not None:
                how = await self.cancel_sequence(old, "preempted")
                if how is None:  # 旧动作没确认停下：升级为 stop，不提交新的
                    seq.abort_code = "preempt_failed"
                    self.inbox.put("cancel.unconfirmed", {"result": await self._escalate()})
                else:
                    if how == RUNS_ON:
                        # 旧动作停不下来、要自己做完：新的等它做完再提交（照样是确认结束了才提交），先告诉用户要等。
                        # 等的时候被唤醒、叫停、再被抢占，这一段照常取消（abort_code），一步都不会提交
                        self.inbox.put("cancel.unconfirmed", {"result": RUNS_ON, "queued": True})
                    if old.runner is not None:
                        await asyncio.gather(old.runner, return_exceptions=True)  # 等它把后面的步骤记完
                        if old.runner.cancelled() or old.runner.exception() is not None:
                            seq.abort_code = "preempt_failed"
                            self._request_stop("preempt_failed")
            for index, step in enumerate(seq.steps):
                if index == seq.cancel_from and seq.abort_code is None:
                    seq.abort_code = "user_cancel"
                if seq.abort_code is None and step.cap.motion and (reasons := self.senses.blockers()):
                    # 交互端断开或正在叫停，后续运动不再提交。仲裁器负责取消当前动作。
                    log.error("%s，%s 和后面的步骤不做了", reasons[0], step.key)
                    seq.abort_code = "text_stop" if self.senses.text else "voice_lost"
                if seq.abort_code is None and step.cap.motion and self.blockers():
                    seq.abort_code = "motion_blocked"
                if seq.abort_code is not None:
                    self._post_end(seq, step, {"state": "canceled", "code": seq.abort_code, "verdict": "failed"})
                    continue
                seq.index = index
                self.inbox.put("step.start", {"task_id": seq.task_id, "action_key": step.key,
                                              "capability_id": step.cap.id, "announce": step.announce, **seq.tag})
                result = await self._execute(seq, step)
                seq.index = None
                self._post_end(seq, step, result)
                if result["state"] != "succeeded" or result["verdict"] == "contradicted":
                    seq.abort_code = seq.abort_code or "sequence_aborted"
        finally:
            seq.index = None
            if seq in self.sequences:
                self.sequences.remove(seq)

    def _post_end(self, seq: Sequence, step: Planned, result: dict[str, Any]) -> None:
        self.progress.pop(step.key, None)
        self.inbox.put("step.end", {"task_id": seq.task_id, "action_key": step.key, "capability_id": step.cap.id,
                                    **seq.tag, **result})

    async def _execute(self, seq: Sequence, step: Planned) -> dict[str, Any]:
        """提交一步并等它结束，返回 step.end 的结果字段。"""
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._ends[step.key] = fut  # 先登记：action.end 可能先于提交的回复到达（信封 E-4）
        try:
            try:
                await self.body.submit(step.key, step.cap.local_id, step.args)
            except RemoteError as e:
                return _refused(e)
            except Unknown as e:
                outcome = await self._resolve_unknown(seq, step, str(e))
                if outcome is not None:
                    return outcome
            if seq.abort_code is not None and not fut.done():
                # 等提交回复期间被取消（唤醒、抢占）：那时 runtime 可能还没登记这个动作，cancel 落空了，再发一次
                self._spawn(self._send_cancel(step.key))
            end = await self._wait_end(step, fut)
            # 本体重启后查不到动作时保留未知结果。若有后续动作等它停下，仍须撤销并升级。
            if end.get("code") == "outcome_unknown" and not end.get("action_key") and step.key not in self.running_on:
                return _unknown(end["message"])
            # 取消过的一步（唤醒、抢占）：halted 为假由取消那边升级 stop（_cancel_key），这里不再叠一次。
            # 取消被拒、自己做完的一步没人替它升级，照没取消过的办
            return self._judge(step.cap, end, escalate=seq.abort_code is None or step.key in self.running_on)
        finally:
            self._ends.pop(step.key, None)
            self.running_on.discard(step.key)

    async def _resolve_unknown(self, seq: Sequence, step: Planned, why: str) -> dict[str, Any] | None:
        """提交结果未知：查同一个 key；runtime 没有这个动作、也没被取消，就原样重提交一次。

        返回 None 表示 runtime 已受理、接着等结束。查也查不清的记进 unresolved，弄清之前不提交别的运动。
        """
        log.warning("提交 %s 结果未知：%s", step.key, why)
        try:
            record = await self.body.get_action(step.key)
            fut = self._ends.get(step.key)
            if record.get("state") in ENDED and fut is not None and not fut.done():
                fut.set_result(record)
            return None
        except RemoteError:
            pass  # 没有这个动作：没派发出去
        except Unknown:
            self._unresolved(step.key)
            return _unknown("提交后没有回复，也查不到动作状态，结果未知")
        if seq.abort_code is not None:  # 已经被唤醒或抢占取消：不再重提交
            return {"state": "canceled", "code": seq.abort_code, "verdict": "failed",
                    "message": "提交没有到达本体，已取消，没有重提交"}
        try:
            await self.body.submit(step.key, step.cap.local_id, step.args)
            return None
        except RemoteError as e:
            return _refused(e)
        except Unknown:
            self._unresolved(step.key)
            return _unknown("重提交也没有回复，结果未知")

    def _unresolved(self, key: str) -> None:
        self.unresolved.add(key)
        self._spawn(self._settle(key))
        self._body_changed("state")  # 能不能动变了

    async def _settle(self, key: str) -> None:
        """隔一会儿查一次结果未知的动作，直到弄清：已结束，或 runtime 没有它。"""
        while key in self.unresolved:
            await asyncio.sleep(self.config.end_grace_s / 5)
            try:
                record = await self.body.get_action(key)
                if record.get("state") not in ENDED:
                    continue
            except RemoteError:
                record = {}  # runtime 没有这个动作
            except Unknown:
                continue
            if key in self.unresolved:  # 等回复期间 action.end 可能已经到了
                self._resolved(key, record)

    def _resolved(self, key: str, end: dict[str, Any]) -> None:
        """结果未知的动作弄清了。正在取消它的，交给 _cancel_key 看 halted；没人等它结束的，halted 为假在这里升级 stop
        （本体契约 action.end）。"""
        self.unresolved.discard(key)
        fut = self._ends.get(key)
        if fut is not None:
            if not fut.done():
                fut.set_result(end)
        elif end and end.get("halted") is not True:
            log.error("结果未知的 %s 结束了但运动来源没停下，升级为 stop", key)
            self._request_stop("not_halted")
        self._body_changed("state")

    async def _wait_end(self, step: Planned, fut: asyncio.Future[dict[str, Any]]) -> dict[str, Any]:
        limit = step.cap.max_duration_s + self.config.end_grace_s
        while True:
            try:
                async with asyncio.timeout(limit):
                    return await asyncio.shield(fut)
            except TimeoutError:
                log.warning("%s 超过 %.0fs 没收到 action.end，去查状态", step.key, limit)
            try:
                record = await self.body.get_action(step.key)
                if record.get("state") in ENDED:
                    return record
            except RemoteError as e:  # runtime 没有这个动作了（例如重启过）
                return {
                    **_unknown(f"本体查不到这个动作（{e.reply.message or e.reply.code}），结果未知"),
                    "halted": None,
                }
            except Unknown as e:
                log.warning("查 %s 没有回复：%s", step.key, e)
            limit = self.config.end_grace_s

    async def _reconcile(self) -> None:
        """重连后按动作 key 对账：断开期间结束的补上结果，runtime 没有的按结果未知结束。"""
        for key, fut in list(self._ends.items()):
            if fut.done():
                continue
            try:
                record = await self.body.get_action(key)
                if record.get("state") in ENDED and not fut.done():
                    fut.set_result(record)
            except RemoteError as e:
                if not fut.done():
                    fut.set_result({**_unknown(f"重连后本体查不到这个动作（{e.reply.message or e.reply.code}），"
                                               "可能重启过，结果未知"), "halted": None})
            except Unknown as e:
                log.warning("对账 %s 没有回复：%s", key, e)

    def _on_action(self, name: str, data: dict[str, Any]) -> None:
        key = data.get("action_key", "")
        if name == "action.state":
            if data.get("progress") is not None:
                self.progress[key] = data["progress"]
        elif name == "action.end":
            fut = self._ends.get(key)
            if fut is not None and not fut.done():
                fut.set_result(data)
            if key in self.unresolved:
                self._resolved(key, data)

    # ---- 取消 ----

    async def cancel_all(self, code: str) -> str:
        """唤醒即停、核心停止：取消所有序列，以及结果未知、runtime 报还在执行但不在序列里的动作。

        都在时限内确认结束返回 CONFIRMED。未确认的升级为 stop，区分成功、未确认写盘和停止失败。
        本体明确拒绝中断并给出剩余时间时返回 RUNS_ON，暂不升级。
        """
        epoch = self.body.epoch
        latched = (self.body.state.get("latch") or {}).get("latched")
        if self.stop_pending or (code in ("voice_stop", "text_stop") and latched):
            return await self._escalate()
        seqs = list(self.sequences)
        tracked = {s.current for s in seqs if s.current}
        extra = (set(self.unresolved) | set(self.body.state.get("active_actions") or [])) - tracked
        results = await asyncio.gather(*(self.cancel_sequence(s, code) for s in seqs),
                                       *(self._cancel_key(k) for k in extra))
        if not all(results):
            return await self._escalate()
        if RUNS_ON in results:
            return RUNS_ON
        if code == "text_stop":
            if epoch is None or epoch != self.body.epoch:
                return STOP_FAILED
            if not await self.body.confirm_stopped(self.config.cancel_timeout_s):
                if epoch != self.body.epoch or self.body.link != "up":
                    return STOP_FAILED
                return await self._escalate()
        return CONFIRMED

    def cancel_motion(self, cid: str) -> str | None:
        """从第一个还没完成的匹配步骤起取消，返回该步的 key。只向本体撤销正在执行的匹配动作。"""
        seq = self.motion_sequence()
        if seq is None or seq.abort_code is not None:
            return None
        limit = seq.cancel_from if seq.cancel_from is not None else len(seq.steps)
        for index in range(seq.index or 0, limit):
            step = seq.steps[index]
            if step.cap.id != cid or not step.cap.motion:
                continue
            if index == seq.index:
                end = self._ends[step.key]  # _execute 在首次让出事件循环前就已登记
                if end.done():
                    continue  # 本体已报结束，序列协程还没来得及切换到下一步
                seq.abort_code = "user_cancel"
                self._spawn(self._cancel_motion(step.key, end, skips_tail=index + 1 < limit))
            else:
                # 不能提前设置 abort_code，否则会取消或跳过前面不相关的动作。
                seq.cancel_from = index
                self.inbox.put("cancel.confirmed", {"action_key": step.key})
            return step.key
        return None

    async def _cancel_motion(self, key: str, end: asyncio.Future[dict[str, Any]], *, skips_tail: bool) -> None:
        if end.done():  # 发撤销前已收到终态，沿用同一步的停稳证据
            result = CONFIRMED if end.result().get("halted") is True else None
        else:
            result = await self._cancel_key(key)
        if result == CONFIRMED:
            # 停稳也可能是正常完成。只有真撤掉了当前动作或后续步骤才说已取消。
            if skips_tail or (end.done() and end.result().get("state") == "canceled"):
                self.inbox.put("cancel.confirmed", {"action_key": key})
        else:
            if result is None:
                result = await self._escalate()
            self.inbox.put("cancel.unconfirmed", {"result": result, "asked_stop": True})

    async def cancel_sequence(self, seq: Sequence, code: str) -> str | None:
        """取消一段：当前一步发 cancel，后面的步骤以 canceled / code 结束。runtime 在时限内确认结束返回 CONFIRMED；
        当前一步停不下来、要自己做完返回 RUNS_ON（后面的步骤照样不做了）；没确认返回 None。"""
        if seq.abort_code is None:
            seq.abort_code = code
        key = seq.current
        if key is None:
            return CONFIRMED
        return await self._cancel_key(key)

    async def _cancel_key(self, key: str) -> str | None:
        """发 cancel 并等 action.end；时限从发出 cancel 时算起（含等 cancel 的回复）。结束了但 halted 为假也算没确认。

        返回 CONFIRMED（确认停下）、RUNS_ON（runtime 回 not_interruptible：现在停不下来，它自己做完）或 None（没确认）。
        """
        fut = self._ends.get(key)
        own = fut is None
        if fut is None:
            fut = asyncio.get_running_loop().create_future()
            self._ends[key] = fut
        refused: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        self._spawn(self._send_cancel(key, refused))
        keep = False
        try:
            await asyncio.wait({fut, refused}, timeout=self.config.cancel_timeout_s,
                               return_when=asyncio.FIRST_COMPLETED)
            if not fut.done():
                if not refused.done():
                    log.error("取消 %s 超过 %.1fs 没确认停下", key, self.config.cancel_timeout_s)
                    return None
                remaining = refused.result()
                log.warning("取消 %s：本体说现在停不下来，最长还要 %.0f s 自己做完；不急停，等它做完", key, remaining)
                if key not in self.running_on:
                    self.running_on.add(key)
                    keep = True
                    self._spawn(self._outlast(key, fut, own, remaining))
                return RUNS_ON
            end = fut.result()
        finally:
            refused.cancel()
            if own and not keep and self._ends.get(key) is fut:
                del self._ends[key]
        if end.get("halted") is not True:  # 不把缺失或未知的 halted 当作已停
            log.error("取消 %s 结束了但运动来源没停下", key)
            return None
        return CONFIRMED

    async def _outlast(self, key: str, fut: asyncio.Future[dict[str, Any]], own: bool, remaining: float) -> None:
        """停不下来的动作：本体说了最长还要多久。过了这个时间（加上等 action.end 的宽限）还没结束，说明它说的不算数，
        升级为 stop。按时结束的由等它的那一步照常判（_execute）；没人等它的（不在序列里的），halted 为假在这里升级。"""
        try:
            async with asyncio.timeout(remaining + self.config.end_grace_s):
                end = await asyncio.shield(fut)
        except TimeoutError:
            log.error("%s 过了本体说的 %.0f s（加 %.0f s 宽限）还没结束，升级为 stop", key, remaining,
                      self.config.end_grace_s)
            self.inbox.put("cancel.unconfirmed", {"result": await self._escalate()})
            return
        finally:
            if own:
                self.running_on.discard(key)
                if self._ends.get(key) is fut:
                    del self._ends[key]
        if own and end.get("halted") is not True:
            log.error("%s 自己做完了但运动来源没停下，升级为 stop", key)
            self._request_stop("not_halted")

    async def _send_cancel(self, key: str, refused: asyncio.Future[float] | None = None) -> None:
        try:
            data = await self.body.cancel(key)
        except RemoteError as e:  # 例如动作已经结束、runtime 没有它：看 action.end 或查状态
            if e.reply.code == "not_interruptible" and refused is not None and not refused.done():
                left = (e.reply.data or {}).get("remaining_s")
                ok = isinstance(left, (int, float)) and not isinstance(left, bool) and 0 < left <= _MAX_REMAINING_S
                if ok:
                    refused.set_result(float(left))
                    return
                log.error("取消 %s 回 not_interruptible，但没说最长还要多久（remaining_s=%r）：按没确认处理", key, left)
            log.info("取消 %s 被拒：%s", key, e)
            return
        except Unknown as e:
            log.warning("取消 %s 没有回复：%s", key, e)
            return
        fut = self._ends.get(key)
        if data.get("state") in ENDED and fut is not None and not fut.done():
            try:
                record = await self.body.get_action(key)
            except (RemoteError, Unknown):
                record = {"action_key": key, "state": data["state"], "code": "already_ended"}
            if not fut.done():  # 查询期间可能先收到 action.end
                fut.set_result(record)

    async def _escalate(self) -> str:
        log.error("取消没有确认，升级为 stop")
        return await asyncio.shield(self._request_stop("cancel_timeout", notify=False))

    def _request_stop(self, reason: str, *, notify: bool = True) -> asyncio.Task[str]:
        """先同步禁止运动、作废所有排队序列，再走停止连接。不能等 stop 回来才拦。"""
        for seq in self.sequences:
            if seq.motion:
                seq.abort_code = seq.abort_code or "stop_requested"
        if self._stop_task is None or self._stop_task.done():
            self._awaiting_latch = (self.body.state.get("latch") or {}).get("latched") is not True
            self._stop_task = self._spawn(self._stop_receipt(reason, notify))
        return self._stop_task

    async def _stop_receipt(self, reason: str, notify: bool) -> str:
        reply = await self.emergency_stop(reason)
        if not reply or reply.get("latched") is not True or reply.get("stopped") is not True or reply.get("failures"):
            result = STOP_FAILED
        elif reply.get("persisted") is not True:
            result = STOP_UNPERSISTED
        else:
            result = STOPPED
        if result != STOPPED:
            log.error("急停回执未确认全部步骤：%s", reply)
        if notify:
            self.inbox.put("cancel.unconfirmed", {"result": result})
        return result

    async def emergency_stop(self, reason: str) -> dict[str, Any] | None:
        try:
            return await self.body.emergency_stop(reason)
        except (RemoteError, Unknown) as e:
            log.error("stop 失败：%s", e)
            return None

    # ---- 核验 ----

    def _judge(self, cap: Capability, end: dict[str, Any], *, escalate: bool = True) -> dict[str, Any]:
        state = end.get("state", "failed")
        effects = [check_effect(e) for e in (end.get("result") or {}).get("effects") or []]
        out: dict[str, Any] = {"state": state, "code": end.get("code") or ("completed" if state == "succeeded" else
                                                                             "unknown"),
                               "effects": effects, "message": end.get("message") or ""}
        if (end.get("result") or {}).get("output") is not None:
            out["output"] = end["result"]["output"]
        if end.get("halted") is not True:
            if escalate:
                log.error("%s 结束了但运动来源没停下，升级为 stop", end.get("action_key"))
                self._request_stop("not_halted")
            out.update(state="failed", code="not_halted", verdict="failed")
            out["message"] = (out["message"] + "；" if out["message"] else "") + "动作结束时没完全停下，正在请求急停"
            return out
        if state != "succeeded":
            out["verdict"] = "failed"
        elif any(e.get("verdict") == "contradicted" for e in effects):
            out["verdict"] = "contradicted"
        elif effects and all(e.get("verdict") == "verified" for e in effects) and \
                {e.get("effect") for e in effects} >= set(cap.expected_effects):
            out["verdict"] = "verified"
        else:
            out["verdict"] = "unverified"
        return out


# 标准效果 → 读数字段；容差为 None 的按相等比较（本体契约「效果核验」）
_STANDARD = {
    "relative_distance_reached": "distance_m",
    "relative_heading_reached": "angle_deg",
    "place_reached": "distance_to_goal_m",
    "posture_reached": "posture",
    "posture_held": "posture",
}


def check_effect(effect: dict[str, Any]) -> dict[str, Any]:
    """复查一条效果的 verdict：verified 要有带读数的闭环证据，标准效果还要有目标、容差且读数满足。不满足按
    unverified。"""
    out = dict(effect)
    if out.get("verdict") != "verified":
        return out
    closed = [ev for ev in out.get("evidence") or [] if ev.get("closed_loop") and ev.get("measured")]
    if not closed:
        out["verdict"] = "unverified"
        return out
    name = out.get("effect", "")
    field_ = _STANDARD.get(name)
    if field_ is None:
        return out
    target = (out.get("target") or {}).get(field_)
    if target is None:
        out["verdict"] = "unverified"
        return out
    readings = [ev["measured"].get(field_) for ev in closed if ev["measured"].get(field_) is not None]
    if not readings:
        out["verdict"] = "unverified"
        return out
    if field_ == "posture":
        ok = any(r == target for r in readings)
    else:
        tol = (out.get("tolerance") or {}).get(field_)
        if tol is None:
            out["verdict"] = "unverified"
            return out
        ok = any(isinstance(r, (int, float)) and abs(r - target) <= tol for r in readings)
    if not ok:
        out["verdict"] = "unverified"
    return out
