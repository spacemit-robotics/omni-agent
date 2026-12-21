"""假语音前端：经 Unix 套接字说耳朵和嘴的契约，给核心的测试用。

- 嘴：say 起一轮，say_s 秒后 turn.end（completed）；正在播时回 busy；busy_next 让接下来几次 say 回
busy（例如启动问候在播）。
- 耳朵：测试调 wake() / asr() 推事件；时间戳和 speech_start_ns 用本进程的单调时钟，和事件的 stamp_ns 同一个钟。
- 唤醒时正在播就打断这一轮（turn.end interrupted，耳朵契约 SE-4）；end_on_wake_s 让 turn.end
晚一点到（前端要等播放收尾），
  end_before_wake_s 反过来让 turn.end 先到、隔这么久再发 wake（两条消息出自不同线程时都可能）。
- say_delay_s：收到 say 之后过这么久才开播并回复（期间可能有唤醒）。
- received：收到的每条指令的原始消息，测试拿来对着契约校验大脑发的东西。
- 收音：set_hearing() 推 `hearing` 事件，hello 里也带（采集流停了 / 又有了，耳朵契约 SE-5）。
"""

from __future__ import annotations

import asyncio
import itertools
import time
from pathlib import Path
from typing import Any

from robot_brain.envelope import MAX_LINE, Connection, Reply


class FakeVoice:
    def __init__(self, path: Path, *, say_s: float = 0.1) -> None:
        self.path = path
        self.say_s = say_s
        self.busy_next = 0
        self.said: list[str] = []
        self.cancels = 0
        self.current: int | None = None       # 正在播的 turn_id
        self.hearing_ok = True
        self.end_on_wake_s = 0.0
        self.end_before_wake_s: float | None = None
        self.say_delay_s = 0.0
        self.received: list[dict[str, Any]] = []
        self.turn_end_ns: int | None = None   # 最近一轮结束的时刻
        self.conns: list[Connection] = []
        self._turn_ids = itertools.count(1)
        self._wake_ids = itertools.count(1)
        self._ender: asyncio.Task[None] | None = None
        self._server: asyncio.base_events.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_unix_server(self._accept, path=str(self.path), limit=MAX_LINE + 1)

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
        await self.drop()
        if self._server is not None:
            await self._server.wait_closed()

    async def drop(self) -> None:
        """断开所有连接（模拟语音前端重启）。"""
        for conn in list(self.conns):
            conn.writer.close()
        while self.conns:
            await asyncio.sleep(0.01)

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        conn = _Recording(reader, writer, on_cmd=self._on_cmd, id_prefix="v")
        conn.received = self.received
        self.conns.append(conn)
        try:
            await conn.hello({"role": "controller", "ready": True, "state": "speaking" if self.current else "idle",
                              "playing": self.current is not None, "turn_id": self.current or 0, "wake_id": 0,
                              "hearing": self.hearing_ok})
            await conn.run()
        finally:
            self.conns.remove(conn)

    async def _emit(self, name: str, data: dict[str, Any]) -> None:
        for conn in list(self.conns):
            try:
                await conn.event(name, data)
            except ConnectionError:
                pass

    # ---- 嘴 ----

    async def _on_cmd(self, name: str, args: dict[str, Any]) -> Reply:
        if name == "say":
            if self.say_delay_s:
                await asyncio.sleep(self.say_delay_s)
            if self.busy_next > 0:
                self.busy_next -= 1
                return Reply.error("busy", "startup greeting is playing")
            if self.current is not None:
                return Reply.error("busy", "a turn or playback is in progress")
            tid = next(self._turn_ids)
            self.current = tid
            self.said.append(args["text"])
            await self._emit("turn.start", {"turn_id": tid, "kind": "say", "text": args["text"]})
            self._ender = asyncio.create_task(self._end_after(tid))
            return Reply(True, data={"turn_id": tid})
        if name == "cancel":
            self.cancels += 1
            was = self.current is not None
            if was:
                await self._end("interrupted")
            return Reply(True, data={"cancelled": was})
        if name == "status":
            return Reply(True, data={"role": "controller", "ready": True, "turn_id": self.current or 0, "wake_id": 0,
                                     "hearing": self.hearing_ok})
        return Reply.error("unsupported", f"unknown command: {name}")

    async def _end_after(self, tid: int) -> None:
        await asyncio.sleep(self.say_s)
        if self.current == tid:
            self._ender = None
            await self._end("completed")

    async def _end(self, status: str) -> None:
        tid, self.current = self.current, None
        if self._ender is not None and self._ender is not asyncio.current_task():
            self._ender.cancel()
        self._ender = None
        self.turn_end_ns = time.monotonic_ns()
        await self._emit("turn.end", {"turn_id": tid, "kind": "say", "status": status})

    # ---- 耳朵（测试调） ----

    async def wake(self, source: str = "kws") -> int:
        wake_id = next(self._wake_ids)
        interrupted = self.current is not None
        if interrupted and self.end_before_wake_s is not None:
            await self._end("interrupted")
            await asyncio.sleep(self.end_before_wake_s)
        await self._emit("wake", {"wake_id": wake_id, "source": source, "interrupted": interrupted})
        if interrupted:
            await self._emit("barge_in", {"by": "wake", "turn_id": self.current})
            if self.end_on_wake_s:
                await asyncio.sleep(self.end_on_wake_s)
            if self.current is not None:
                await self._end("interrupted")
        return wake_id

    async def set_hearing(self, ok: bool) -> None:
        self.hearing_ok = ok
        await self._emit("hearing", {"ok": True} if ok else {"ok": False, "reason": "no_audio", "silent_ms": 1000})

    async def asr(self, text: str, *, wake_id: int = 0, speech_start_ns: int | None = None,
                  dropped: str | None = None, with_start: bool = True) -> None:
        """with_start=False：不带开口时刻（这个字段是可选的）。"""
        data: dict[str, Any] = {"wake_id": wake_id, "text": "" if dropped else text, "raw_text": text, "speaker": ""}
        if with_start:
            data["speech_start_ns"] = time.monotonic_ns() if speech_start_ns is None else speech_start_ns
        if dropped:
            data["dropped"] = dropped
        await self._emit("asr.final", data)


class _Recording(Connection):
    received: list[dict[str, Any]]

    async def _dispatch(self, msg: dict[str, Any]) -> None:
        if msg.get("type") == "cmd":
            self.received.append(msg)
        await super()._dispatch(msg)
