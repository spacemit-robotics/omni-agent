"""本机文字控制。一次只接一个客户端，断开和 /stop 都使队列中尚未处理的指令作废。"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from robot_brain.senses import Senses

log = logging.getLogger(__name__)


class TextPort:
    def __init__(self, senses: Senses, path: Path) -> None:
        self.senses = senses
        self.path = path
        self.generation = 0
        self.stopping = False
        self._writer: asyncio.StreamWriter | None = None
        self._server: asyncio.AbstractServer | None = None
        self._lock = None

    @property
    def ready(self) -> bool:
        return self._writer is not None and not self._writer.is_closing() and not self.stopping

    async def start(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # start_unix_server 会清理旧套接字。先持锁，避免第二个核心替换正在使用的控制端。
        lock = self.path.with_suffix(".lock").open("a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            old = os.umask(0o177)
            try:
                self._server = await asyncio.start_unix_server(self._accept, str(self.path), limit=4096)
            finally:
                os.umask(old)
        except BaseException:
            lock.close()
            raise
        self._lock = lock
        log.info("文字控制已就绪 %s", self.path)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
            if self._writer is not None:
                self._writer.close()
                self._writer = None
            self.path.unlink(missing_ok=True)
        if self._lock is not None:
            self._lock.close()
            self._lock = None

    def say(self, text: str) -> None:
        writer = self._writer
        if writer is not None and not writer.is_closing():
            # 慢客户端不能阻塞仲裁器或让输出无限积压。
            if writer.transport.get_write_buffer_size() > 65536:
                writer.transport.abort()
                self.request_stop()
            else:
                writer.write((text + "\n").encode())

    def request_stop(self) -> None:
        if not self.stopping:
            self.stopping = True
            self.generation += 1
            self.senses.inbox.put("text.stop", urgent=True)

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._server is None or self._writer is not None or self.stopping:
            writer.write("BUSY 文字控制端已占用或仍在停止中\n".encode())
            writer.close()
            return
        self._writer = writer
        self.senses.inbox.put("snapshot.changed")
        try:
            self.say("OK 已连接。输入 /stop 叫停，/quit 退出并取消任务。")
            while line := await reader.readline():
                if not line.endswith(b"\n"):  # 断开时丢弃最后半行
                    break
                text = line.decode().strip()
                if text == "/quit":
                    break
                if text in ("/stop", "停", "停下", "停止", "别动", "站住"):
                    self.request_stop()
                elif text and self.ready:
                    self.senses.hear(text)
                elif text:
                    self.say("正在叫停，指令已丢弃。请等停止确认后再发。")
        except (OSError, ValueError) as e:
            log.warning("文字控制连接异常，取消任务：%s", e)
        finally:
            if self._writer is writer:
                self._writer = None
                self.request_stop()
            writer.close()
