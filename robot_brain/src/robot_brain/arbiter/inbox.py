"""仲裁器的收件箱：感官事件、动作结果、条件触发、慢脑消息都投到这里，由仲裁器一个个处理。

唤醒插到最前面（唤醒即停优先级最高），其余先来先处理。
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from robot_brain.envelope import Reply


@dataclass
class Msg:
    """一条输入。kind 例如 wake、utterance、planner.propose、step.end；reply 给需要回复的指令（慢脑的 cmd）。"""

    kind: str
    data: dict[str, Any] = field(default_factory=dict)
    reply: asyncio.Future[Reply] | None = None

    def answer(self, reply: Reply) -> None:
        if self.reply is not None and not self.reply.done():
            self.reply.set_result(reply)


class Inbox:
    def __init__(self) -> None:
        self._urgent: deque[Msg] = deque()
        self._normal: deque[Msg] = deque()
        self._ready = asyncio.Event()

    def put(self, kind: str, data: dict[str, Any] | None = None, *, urgent: bool = False,
            reply: asyncio.Future[Reply] | None = None) -> Msg:
        msg = Msg(kind, data or {}, reply)
        (self._urgent if urgent else self._normal).append(msg)
        self._ready.set()
        return msg

    async def request(self, kind: str, data: dict[str, Any]) -> Reply:
        """投一条要回复的消息，等仲裁器回复（慢脑的 propose / query / done）。"""
        fut: asyncio.Future[Reply] = asyncio.get_running_loop().create_future()
        self.put(kind, data, reply=fut)
        return await fut

    async def get(self) -> Msg:
        while not (self._urgent or self._normal):
            self._ready.clear()
            await self._ready.wait()
        return self._urgent.popleft() if self._urgent else self._normal.popleft()

    def __len__(self) -> int:
        return len(self._urgent) + len(self._normal)
