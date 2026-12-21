"""一致性执行器用的信封客户端：从外部连提供方，读 hello、发指令等回复、收事件。

不用 robot_brain 的连接实现：执行器要站在外面看提供方，也要能发畸形的、带多余字段的消息。
"""

from __future__ import annotations

import asyncio
import itertools
import json
import time
from typing import Any, Callable

MAX_LINE = 1 << 20


class Closed(Exception):
    pass


class Conn:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, hello: dict[str, Any]) -> None:
        self.reader, self.writer = reader, writer
        self.hello = hello
        self.events: list[dict[str, Any]] = []   # 收到的事件，按到达顺序
        self.received: list[float] = []          # 每个事件到达的时刻（monotonic）
        self.junk: list[str] = []                # 解析不了的行
        self._ids = itertools.count(1)
        self._waiting: dict[str, asyncio.Future[dict[str, Any] | None]] = {}
        self._changed = asyncio.Event()
        self.closed = asyncio.Event()
        self._task = asyncio.create_task(self._read())

    @classmethod
    async def open(cls, path: str, timeout: float = 5.0) -> Conn:
        """连上并读第一条消息；第一条必须是 hello（E-1）。"""
        reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(path, limit=MAX_LINE + 1), timeout)
        try:
            line = await asyncio.wait_for(reader.readline(), timeout)
            first = json.loads(line)
        except (asyncio.TimeoutError, ValueError) as e:
            writer.close()
            raise Closed(f"连上 {path} 后 {timeout} s 内没收到能解析的第一条消息：{e!r}") from None
        if not isinstance(first, dict) or first.get("type") != "hello":
            writer.close()
            raise Closed(f"连上 {path} 后第一条不是 hello：{line[:200]!r}")
        return cls(reader, writer, first)

    async def _read(self) -> None:
        try:
            while line := await self.reader.readline():
                try:
                    msg = json.loads(line)
                except ValueError:
                    self.junk.append(line[:200].decode("utf-8", "replace"))
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("type") == "reply":
                    fut = self._waiting.pop(str(msg.get("id")), None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
                elif msg.get("type") == "event":
                    self.events.append(msg)
                    self.received.append(time.monotonic())
                    self._changed.set()
        except (ConnectionError, OSError, ValueError):
            pass
        finally:
            self.closed.set()
            self._changed.set()
            for fut in self._waiting.values():
                if not fut.done():
                    fut.set_result(None)  # 写端也可能同时断开，此时没有人再等待这个回复

    async def send(self, msg: dict[str, Any]) -> None:
        self.writer.write(json.dumps(msg, ensure_ascii=False).encode() + b"\n")
        await self.writer.drain()

    async def cmd(self, name: str, args: dict[str, Any] | None = None, timeout: float = 5.0,
                  **extra: Any) -> dict[str, Any]:
        """发一条指令，返回整条 reply；extra 是信封上多带的字段（测"未知字段忽略"）。"""
        if self.closed.is_set():
            raise Closed("连接断了")
        cid = f"c-{next(self._ids)}"
        fut: asyncio.Future[dict[str, Any] | None] = asyncio.get_running_loop().create_future()
        self._waiting[cid] = fut
        try:
            await self.send({"v": 1, "type": "cmd", "id": cid, "name": name, "args": args or {}, **extra})
            reply = await asyncio.wait_for(fut, timeout)
            if reply is None:
                raise Closed("连接断了")
            return reply
        except ConnectionError as e:
            raise Closed("连接断了") from e
        except asyncio.TimeoutError:
            raise TimeoutError(f"{name} 等了 {timeout} s 没有回复") from None
        finally:
            self._waiting.pop(cid, None)

    def mark(self) -> int:
        return len(self.events)

    async def wait_event(self, pred: Callable[[dict[str, Any]], bool], timeout: float,
                         since: int = 0) -> dict[str, Any] | None:
        """等第 since 条之后第一个满足 pred 的事件；超时返回 None。"""
        deadline = time.monotonic() + timeout
        i = since
        while True:
            while i < len(self.events):
                if pred(self.events[i]):
                    return self.events[i]
                i += 1
            left = deadline - time.monotonic()
            if left <= 0 or self.closed.is_set():
                return None
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), left)
            except asyncio.TimeoutError:
                return None

    async def close(self) -> None:
        self.writer.close()
        self._task.cancel()
        try:
            await self._task
        except (asyncio.CancelledError, Exception):
            pass


def ok(reply: dict[str, Any]) -> bool:
    return reply.get("ok") is True


def data(reply: dict[str, Any]) -> dict[str, Any]:
    d = reply.get("data")
    return d if isinstance(d, dict) else {}


def brief(reply: dict[str, Any]) -> str:
    return f"ok={reply.get('ok')} code={reply.get('code')} message={reply.get('message', '')!r}"
