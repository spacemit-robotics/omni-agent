"""语音端口：连说耳朵和嘴契约的语音前端（不限哪个实现），一条连接同时是耳朵和嘴。见 contracts/sense。

- 耳朵：`wake` 插队交给仲裁器（kws / hid 唤醒即停）；`asr.final` 带上 `wake_id` 和开口时刻交给仲裁器，收不收由听的门定。
- 嘴：一次只说一句。要说的话排队，上一轮的 `turn.end` 到了再发下一句；回 `busy` / `not_ready` 就过一会儿再试。
  唤醒、停嘴之后，之前发出去的话不再播：排着的清掉，被打断的那一轮之后不接着说，回复晚于唤醒到的那一轮自己停掉。
- 记下每一轮播报的起止（对方的单调时钟），听的门据此判断一句话是不是在机器人刚说完时开口的。
- 连接断了大脑就听不到唤醒：断开、重连都告诉仲裁器（禁止运动，ADR-0004 补充）。前端报收音停了（`hearing`
ok=false）同样。
  断开时这条连接上的播报记录和排着的话都作废（前端可能已经重启）。
- 对方发来格式不对的消息只忽略这一条，不让端口停掉。

语音前端是服务端，这里是连它的客户端；断开后按间隔重连。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from robot_brain.component import Component
from robot_brain.envelope import MAX_LINE, Connection, RemoteError, Unknown

if TYPE_CHECKING:
    from robot_brain.senses import Senses

log = logging.getLogger(__name__)


@dataclass
class VoiceConfig:
    socket: str
    cmd_timeout_s: float = 2.0
    reconnect_s: float = 1.0
    retry_s: float = 0.3         # say 回 busy / not_ready 后多久再试
    max_wait_s: float = 15.0     # 一句话排队超过这么久还没说出去就丢掉（嘴卡住了，说出来也过时了）
    max_queue: int = 8


@dataclass
class _Turn:
    start_ns: int | None         # 对方的单调时钟
    end_ns: int | None = None    # None：还在播
    start_local: float = 0.0     # 本机 time.monotonic()，对方没给开口时刻时用
    end_local: float | None = None


class VoicePort(Component):
    name = "voice"

    def __init__(self, senses: Senses, config: VoiceConfig) -> None:
        self.senses = senses
        self.config = config
        self.conn: Connection | None = None
        self.up = False
        self.hearing = False                  # 握手后使用语音服务报告的实际收音状态
        self.speaking = False                 # 语音前端有一轮在播（谁发起的都算）
        self.front_interrupted = False  # 这一轮前端唤醒时已经自己打断了（耳朵契约 SE-4），不用再 cancel
        self._gen = 0  # 停嘴的代数：kws / hid 唤醒和 silence() 各加一；say 的回复晚于它到，那一轮就过时了
        self._cancel_sent = False             # 大脑发了 cancel、还没等到这一轮结束：那时已经清过队列，之后排的话是新的
        self._stopping = False
        self.queue: deque[tuple[str, float]] = deque()   # (要说的话, 排队时刻)
        self.turns: deque[_Turn] = deque(maxlen=16)
        self._ended: deque[Any] = deque(maxlen=16)        # 最近结束的 turn_id：回复晚于 turn.end 时用
        self._wakeup = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._bg: set[asyncio.Task[Any]] = set()

    # ---- 生命周期 ----

    async def start(self) -> None:
        self._tasks = [asyncio.create_task(self._maintain()), asyncio.create_task(self._speaker())]

    async def stop(self) -> None:
        self._stopping = True
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self.conn is not None:
            self.conn.writer.close()

    async def _maintain(self) -> None:
        while True:
            try:
                reader, writer = await asyncio.open_unix_connection(self.config.socket, limit=MAX_LINE + 1)
            except OSError as e:
                log.debug("连不上语音前端 %s：%s", self.config.socket, e)
                await asyncio.sleep(self.config.reconnect_s)
                continue
            conn = Connection(reader, writer, on_event=self._on_event, on_hello=self._on_hello, id_prefix="brain")
            self.conn = conn
            try:
                await conn.run()
            except Exception:
                log.exception("和语音前端的连接出错，断开重连")
            finally:
                self.conn = None
                self._reset()
                if self.up:
                    self.up = False
                    if not self._stopping:
                        log.error("和语音前端断开：听不到唤醒，不能动")
                        self.senses.voice_changed()
            await asyncio.sleep(self.config.reconnect_s)

    def _reset(self) -> None:
        """连接断了：这条连接上的播报状态作废。不清的话，播到一半断开的那一轮一直算"在播"，追问窗口就一直开着。"""
        self.speaking = False
        self.front_interrupted = False
        self._cancel_sent = False
        self.turns.clear()
        self._ended.clear()
        if self.queue:
            log.warning("和语音前端断开，没说出去的 %d 句丢掉", len(self.queue))  # ADR-0004 补充：没连上时要说的话丢掉
            self.queue.clear()

    # ---- 耳朵 ----

    async def _on_hello(self, data: dict[str, Any]) -> None:
        state = data.get("state") if isinstance(data, dict) else None
        if not isinstance(state, dict):
            log.error("语音前端的 hello 没有有效的 state，断开重连")
            raise ConnectionError
        # 只能播通知的连接也能收到 hearing，不能据此认定能收到 wake。
        if state.get("role") != "controller":
            log.error("语音前端没有授予 controller 权限（role=%r），断开重连", state.get("role"))
            raise ConnectionError
        if type(state.get("hearing")) is not bool:
            log.error("语音前端的 hello 缺少有效的 hearing，断开重连")
            raise ConnectionError
        self.speaking = bool(state.get("turn_id"))
        self.hearing = state["hearing"]
        self.up = True
        log.info("连上语音前端（hearing=%s，speaking=%s）", self.hearing, self.speaking)
        if not self.hearing:
            log.error("语音前端收不到声音：听不到唤醒，不能动")
        self.senses.voice_changed()
        self._wakeup.set()

    async def _on_event(self, name: str, data: dict[str, Any]) -> None:
        if not self.up:  # hello 通过之前不接收语音指令
            return
        try:
            self._handle(name, data)
        except Exception as exc:
            log.error("处理语音前端的事件 %s 出错（%s），已忽略", name, type(exc).__name__)

    def _handle(self, name: str, data: dict[str, Any]) -> None:
        stamp = self.conn.stamp_ns if self.conn is not None else None
        if type(stamp) is not int:
            stamp = None  # 没给或格式不对：按没给开口时刻处理，退回本机时刻
        if not isinstance(data, dict):
            log.warning("语音前端的事件 %s 的 data 不是对象，已忽略", name)
            return
        if name == "wake":
            source = str(data.get("source") or "")
            if data.get("interrupted") is True:
                self.front_interrupted = True
            if source in ("kws", "hid"):
                self._gen += 1
                self.queue.clear()  # 唤醒即停嘴；不等仲裁器，免得 turn.end 一到就把排着的话发出去
            # wake_id 不对也照样停：唤醒即停不能因为一个字段丢掉
            self.senses.wake(source, wake_id=_id(data.get("wake_id")), stamp_ns=stamp)
        elif name == "asr.final":
            start = data.get("speech_start_ns")
            self.senses.hear(str(data.get("text") or ""), speaker=str(data.get("speaker") or ""),
                             dropped=bool(data.get("dropped")), via="voice",
                             wake_id=_id(data.get("wake_id")),  # 不对就当没唤醒，交给听的门
                             speech_start_ns=start if type(start) is int else None)
        elif name == "hearing":
            ok = data.get("ok")
            if type(ok) is not bool:
                log.warning("hearing 事件没有 ok，已忽略")  # 安全信号格式不对，不当恢复
                return
            if ok != self.hearing:
                self.hearing = ok
                if ok:
                    log.info("语音前端的收音恢复了")
                else:
                    log.error("语音前端收不到声音（%s，%s ms）：听不到唤醒，不能动",
                              data.get("reason"), data.get("silent_ms"))
                self.senses.voice_changed()
        elif name == "turn.start":
            self.speaking = True
            self.front_interrupted = False
            self.turns.append(_Turn(stamp, start_local=time.monotonic()))
        elif name == "turn.end":
            self.speaking = False
            self.front_interrupted = False
            self._ended.append(data.get("turn_id"))
            ours, self._cancel_sent = self._cancel_sent, False
            if data.get("status") == "interrupted" and not ours and self.queue:
                # 前端自己打断的（唤醒、用户插话）：排着的话不接着说。唤醒的消息可能晚于这条到，不能等它来清
                log.info("播报被打断，排着的 %d 句不说了", len(self.queue))
                self.queue.clear()
            turn = self.turns[-1] if self.turns and self.turns[-1].end_ns is None else None
            if turn is None:  # 连上时这一轮已经在播
                turn = _Turn(stamp, start_local=time.monotonic())
                self.turns.append(turn)
            turn.end_ns, turn.end_local = stamp, time.monotonic()
            if data.get("status") == "failed":
                log.warning("播报失败（turn %s）", data.get("turn_id"))
            self._wakeup.set()
        else:
            log.debug("语音前端事件 %s", name)

    @property
    def can_hear(self) -> bool:
        """连着、收音也活着：说唤醒词能停下。"""
        return self.up and self.hearing

    def spoke_within(self, speech_start_ns: int | None, window_s: float) -> bool:
        """这句话是不是在机器人说话时、或者说完 window_s 之内开口的（听的门第 3 条）。

        有开口时刻就和播报起止比（同是对方的时钟）；没有就退一步，用本机收到识别结果的时刻比，更严。
        """
        local_now = time.monotonic()
        for turn in reversed(self.turns):
            if speech_start_ns is not None and turn.start_ns is not None:
                if speech_start_ns < turn.start_ns:
                    continue  # 这一轮在开口之后才开始
                return turn.end_ns is None or speech_start_ns - turn.end_ns <= window_s * 1e9
            if local_now < turn.start_local:
                continue
            return turn.end_local is None or local_now - turn.end_local <= window_s
        return False

    def quiet_since(self) -> float | None:
        """嘴是什么时候停下来的（本机 time.monotonic()）。还在播、还有话排着，或者没连上、没播过：None。"""
        if not self.up or self.speaking or self.queue or not self.turns:
            return None
        return self.turns[-1].end_local

    # ---- 嘴 ----

    def say(self, text: str) -> None:
        if not self.up:
            log.warning("语音前端没连上，无法播报")
            return
        self.queue.append((text, time.monotonic()))
        while len(self.queue) > self.config.max_queue:
            self.queue.popleft()
            log.warning("播报队列已满，丢弃最早的一句")
        self._wakeup.set()

    def silence(self) -> None:
        """不再说：清掉排队的话，正在播的取消。

        前端唤醒时已经自己打断了这一轮（耳朵契约 SE-4），不再发 cancel。多发的一条碰上不守嘴契约 SM-2 的前端，
        会把唤醒提示音一起停掉。
        """
        self.queue.clear()
        self._gen += 1
        conn = self.conn
        if conn is not None and self.up and self.speaking and not self.front_interrupted:
            self._spawn_cancel(conn)

    def _spawn_cancel(self, conn: Connection) -> None:
        self._cancel_sent = True
        task = asyncio.create_task(self._cancel(conn))
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    async def _cancel(self, conn: Connection) -> None:
        try:
            data = await conn.cmd("cancel", {}, self.config.cmd_timeout_s)
        except (RemoteError, Unknown) as e:
            log.warning("取消播报失败（%s）", e.reply.code if isinstance(e, RemoteError) else type(e).__name__)
            return
        if isinstance(data, dict) and data.get("cancelled") is False:
            self._cancel_sent = False  # 没停下什么，不会有对应的 turn.end

    async def _speaker(self) -> None:
        while True:
            await self._wakeup.wait()
            self._wakeup.clear()
            try:
                await self._drain()
            except Exception:
                log.exception("说话出错，排着的话丢掉")
                self.queue.clear()

    async def _drain(self) -> None:
        while self.queue and self.up and not self.speaking:
            item = self.queue[0]
            text, queued_at = item
            if time.monotonic() - queued_at > self.config.max_wait_s:
                self.queue.popleft()
                log.warning("播报排队超时，已丢弃")
                continue
            conn = self.conn
            if conn is None:
                break
            gen = self._gen
            try:
                data = await conn.cmd("say", {"text": text}, self.config.cmd_timeout_s)
            except RemoteError as e:
                if e.reply.code in ("busy", "not_ready"):
                    await asyncio.sleep(self.config.retry_s)
                    continue
                self._pop(item)
                log.warning("播报失败（%s）", e.reply.code)
                continue
            except Unknown:
                self._pop(item)
                log.warning("say 没有回复，未确认播报")
                continue
            self._pop(item)
            # turn.start 可能先于回复到，turn.end 也可能（立刻失败的播报）：已经结束的就不算在播
            if (data.get("turn_id") if isinstance(data, dict) else None) in self._ended:
                continue
            self.speaking = True
            if gen != self._gen and not self.front_interrupted:
                # 发出去之后才唤醒或停嘴，前端当时还没开播、没打断它：这一轮过时了，自己停掉（嘴契约 SM-1）
                log.info("播报发出后再次唤醒，停止播报")
                self._spawn_cancel(conn)

    def _pop(self, item: tuple[str, float]) -> None:
        if self.queue and self.queue[0] is item:  # 等回复期间 silence() 可能已经清了队列，又排进同样的话
            self.queue.popleft()


def _id(value: Any) -> int:
    """wake_id 这类非负整数；格式不对按 0（没唤醒）处理。"""
    if type(value) is int and value >= 0:
        return value
    if value is not None:
        log.warning("语音前端发来的 id 格式不对，按 0 处理")
    return 0
