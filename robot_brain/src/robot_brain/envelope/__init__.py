"""信封 v1：每行一个 JSON，hello / event / cmd / reply。见 contracts/envelope。

本模块只管编解码和一条连接上的收发：指令按 id 配回复，事件按 seq 递增。
各条连接的业务（本体、感官、慢脑）在各自模块里。
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)

MAX_LINE = 1 << 20  # 1 MiB：一行消息的上限
MAX_BACKLOG = 2 * MAX_LINE  # 对方没读走的积压超过这么多就断开（E-5）；放得下一条最长的消息


def now_ns() -> int:
    return time.monotonic_ns()


def encode(msg: dict[str, Any]) -> bytes:
    return (json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


@dataclass
class Reply:
    ok: bool
    code: str = "ok"
    message: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def error(cls, code: str, message: str = "", **data: Any) -> Reply:
        return cls(False, code, message, dict(data))


class RemoteError(Exception):
    """对方回了 ok=false：指令被拒绝，没有执行（信封的三种结果）。"""

    def __init__(self, reply: Reply) -> None:
        super().__init__(f"{reply.code}: {reply.message}")
        self.reply = reply


class Unknown(Exception):
    """等不到回复（超时或断开），或对方回 internal：结果未知。"""


CmdHandler = Callable[[str, dict[str, Any]], Awaitable[Reply]]
EventHandler = Callable[[str, dict[str, Any]], Awaitable[None]]


class Connection:
    """一条信封连接。run() 读到断开为止；cmd() 发指令等回复；event() 发事件。"""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        on_cmd: CmdHandler | None = None,
        on_event: EventHandler | None = None,
        on_hello: Callable[[dict[str, Any]], Awaitable[None]] | None = None,  # 收到 hello 的 data
        id_prefix: str = "c",
    ) -> None:
        self.reader = reader
        self.writer = writer
        self.on_cmd = on_cmd
        self.on_event = on_event
        self.on_hello = on_hello
        self._ids = (f"{id_prefix}-{n}" for n in itertools.count(1))
        self._pending: dict[str, asyncio.Future[Reply]] = {}
        self._seq = 0
        self._received_seq: int | None = None  # 对端的序号独立于本端，每条连接从 hello 重新同步
        self._handling: set[asyncio.Task[None]] = set()  # 留引用，免得处理到一半被回收
        self.closed = asyncio.Event()
        self.stamp_ns: int | None = None  # 正在处理的 hello / 事件的 stamp_ns（对方的单调时钟），回调里读

    async def _write(self, msg: dict[str, Any]) -> None:
        """写出去不等对方读走：一条慢连接不阻塞自己（E-5）。积压超过上限就断开，不在中途丢消息；对方重连从
        hello 开始。"""
        if self.writer.is_closing():
            raise ConnectionError("连接已断开")
        self.writer.write(encode(msg))
        backlog = self.writer.transport.get_write_buffer_size()
        if backlog > MAX_BACKLOG:
            log.warning("对方有 %d 字节没读走，超过上限，断开", backlog)
            self.writer.transport.abort()
            raise ConnectionError("积压超过上限，已断开")
        if backlog:  # 有没发出去的：让一下事件循环，好把它冲给对方；一口气写很多时不至于全堆在这边
            await asyncio.sleep(0)

    async def hello(self, state: dict[str, Any], **extra: Any) -> None:
        """extra：各契约在 hello 里另加的字段（例如本体契约的 contract、capabilities）。"""
        await self._write({"v": 1, "type": "hello", "seq": self._seq, "stamp_ns": now_ns(),
                           "clock_domain": "monotonic", "data": {"protocol": 1, "state": state, **extra}})

    async def event(self, name: str, data: dict[str, Any]) -> None:
        self._seq += 1
        await self._write({"v": 1, "type": "event", "name": name, "seq": self._seq, "stamp_ns": now_ns(),
                           "clock_domain": "monotonic", "data": data})

    async def cmd(self, name: str, args: dict[str, Any], timeout: float) -> dict[str, Any]:
        """发指令。ok 返回 data；拒绝抛 RemoteError；超时、断开、internal 抛 Unknown。"""
        if self.closed.is_set():
            raise Unknown("连接已断开")
        cid = next(self._ids)
        fut: asyncio.Future[Reply] = asyncio.get_running_loop().create_future()
        self._pending[cid] = fut
        try:
            await self._write({"v": 1, "type": "cmd", "id": cid, "name": name, "args": args})
            # 不用 wait_for：3.11 的 wait_for 在回复和取消同一轮到时把取消吞掉，被取消的任务接着跑（gh-86296）
            async with asyncio.timeout(timeout):
                reply = await fut
        except (TimeoutError, ConnectionError) as e:
            raise Unknown(f"{name} 没有回复：{e!r}") from e
        finally:
            self._pending.pop(cid, None)
        if reply.ok:
            return reply.data
        if reply.code == "internal":
            raise Unknown(f"{name}: internal: {reply.message}")
        raise RemoteError(reply)

    async def run(self) -> None:
        try:
            while True:
                try:
                    line = await self.reader.readline()
                except ValueError:  # 超过 StreamReader 的 limit（建连时设为 MAX_LINE + 1）
                    log.warning("消息超长，断开")
                    break
                if not line:
                    break
                if len(line) > MAX_LINE:
                    log.warning("消息超长，断开")
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    log.warning("不是 JSON：%r", line[:200])
                    continue
                if not isinstance(msg, dict):
                    log.warning("不是 JSON 对象：%r", line[:200])
                    continue
                await self._dispatch(msg)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self.closed.set()
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionError("连接断开"))
            self.writer.close()

    async def _dispatch(self, msg: dict[str, Any]) -> None:
        kind = msg.get("type")
        if self.on_hello is not None and self._received_seq is None and kind != "hello":
            log.warning("握手前收到 %r，断开连接", kind)
            raise ConnectionError
        if kind in ("hello", "event"):
            seq = msg.get("seq")
            if kind == "hello":
                data = msg.get("data")
                valid = (self._received_seq is None and type(seq) is int and seq >= 0
                         and isinstance(data, dict) and type(data.get("protocol")) is int and data["protocol"] == 1)
            else:
                valid = type(seq) is int and seq == (self._received_seq or 0) + 1
            if not valid or type(msg.get("v")) is not int or msg["v"] != 1:
                log.warning("信封版本或序号异常，断开连接（%s，上一序号 %s，收到 %r）", kind, self._received_seq, seq)
                raise ConnectionError
            self._received_seq = seq
        if kind == "reply":
            fut = self._pending.get(msg.get("id", ""))
            if fut is not None and not fut.done():
                fut.set_result(Reply(bool(msg.get("ok")), msg.get("code", "ok"), msg.get("message", ""),
                                     msg.get("data") or {}))
        elif kind == "cmd":
            task = asyncio.create_task(self._answer(msg))
            self._handling.add(task)
            task.add_done_callback(self._handling.discard)
        elif kind == "event" and self.on_event is not None:
            self.stamp_ns = msg.get("stamp_ns")
            await self.on_event(msg.get("name", ""), msg.get("data") or {})
        elif kind == "hello" and self.on_hello is not None:
            self.stamp_ns = msg.get("stamp_ns")
            await self.on_hello(msg.get("data") or {})

    async def _answer(self, msg: dict[str, Any]) -> None:
        name, cid = msg.get("name", ""), msg.get("id", "")
        if self.on_cmd is None:
            reply = Reply.error("unsupported", f"不认识的指令 {name}")
        else:
            try:
                reply = await self.on_cmd(name, msg.get("args") or {})
            except Exception as e:  # 提供方内部错误：结果未知
                log.exception("处理 %s 出错", name)
                reply = Reply.error("internal", repr(e))
        try:
            await self._write({"v": 1, "type": "reply", "id": cid, "ok": reply.ok, "code": reply.code,
                               "message": reply.message, "data": reply.data})
        except ConnectionError:
            pass
