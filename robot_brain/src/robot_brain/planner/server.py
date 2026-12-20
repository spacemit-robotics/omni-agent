"""慢脑一侧的信封服务端：核心连进来，发 plan / cancel / notify / status。见 ADR-0007 第 3 条。

同一时间只认一条核心连接；新连接取代旧的（核心重启）。连接断开时中止当前一轮。
慢脑发给核心的指令和事件都走当前连接；没有连接时指令算结果未知、事件丢掉。
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from robot_brain.envelope import MAX_LINE, Connection, Reply, Unknown
from robot_brain.planner.harness import Harness

log = logging.getLogger(__name__)

NOTIFY_KINDS = frozenset({"step.end", "step.review", "answer", "confirmation", "snapshot"})
PLAN_SOURCES = frozenset({"user", "trigger", "operator", "resume"})


@dataclass
class LinkConfig:
    propose_timeout_s: float = 10.0
    query_timeout_s: float = 30.0    # 眼睛查询要拍照、描述画面
    trigger_timeout_s: float = 10.0
    done_timeout_s: float = 10.0


class CoreSide:
    """Harness 用的 CoreLink：转到当前的核心连接。"""

    def __init__(self, config: LinkConfig) -> None:
        self.config = config
        self.conn: Connection | None = None

    async def _cmd(self, name: str, args: dict[str, Any], timeout: float) -> dict[str, Any]:
        conn = self.conn
        if conn is None or conn.closed.is_set():
            raise Unknown("核心没有连上")
        return await conn.cmd(name, args, timeout)

    async def _event(self, name: str, data: dict[str, Any]) -> None:
        conn = self.conn
        if conn is None or conn.closed.is_set():
            return
        try:
            await conn.event(name, data)
        except (ConnectionError, RuntimeError) as e:
            log.info("事件 %s 没发出去：%s", name, e)

    async def propose(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self._cmd("propose", args, self.config.propose_timeout_s)

    async def query(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self._cmd("query", args, self.config.query_timeout_s)

    async def trigger(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self._cmd("trigger", args, self.config.trigger_timeout_s)

    async def done(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self._cmd("done", args, self.config.done_timeout_s)

    async def say(self, data: dict[str, Any]) -> None:
        await self._event("say", data)

    async def ask(self, data: dict[str, Any]) -> None:
        await self._event("ask", data)

    async def state_changed(self, state: dict[str, Any]) -> None:
        await self._event("state.changed", state)


def _missing(args: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        if not isinstance(args.get(key), str) or not args[key]:
            return key
    return None


class PlannerServer:
    def __init__(self, harness: Harness, link: CoreSide, path: Path) -> None:
        self.harness = harness
        self.link = link
        self.path = path
        self._server: asyncio.AbstractServer | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_socket():
            self.path.unlink()  # 上次没删掉的
        old = os.umask(0o177)  # 创建时就是 0600，不留窗口
        try:
            self._server = await asyncio.start_unix_server(self._accept, path=str(self.path), limit=MAX_LINE + 1)
        finally:
            os.umask(old)
        log.info("慢脑在 %s 等核心连接", self.path)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
        conn = self.link.conn
        if conn is not None:
            conn.writer.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        conn = Connection(reader, writer, on_cmd=self._on_cmd, id_prefix="p")
        old, self.link.conn = self.link.conn, conn
        if old is not None:
            log.warning("新的核心连接取代旧连接")
            old.writer.close()
        try:
            await conn.hello(self.harness.status())
            await conn.run()
        except ConnectionError:
            pass
        finally:
            self._tasks.discard(task)
            if self.link.conn is conn:
                self.link.conn = None
                log.warning("核心断开")
                await self.harness.core_lost()

    async def _on_cmd(self, name: str, args: dict[str, Any]) -> Reply:
        h = self.harness
        if name == "status":
            return Reply(True, data=h.status())
        if name == "plan":
            bad = _missing(args, "task_id", "plan_id")
            if bad or args.get("source") not in PLAN_SOURCES or not isinstance(args.get("snapshot"), dict):
                return Reply.error("bad_request", f"plan 参数不对：{bad or 'source / snapshot'}")
            await h.plan(args)
            return Reply(True)
        if name == "cancel":
            bad = _missing(args, "task_id", "plan_id")
            if bad:
                return Reply.error("bad_request", f"缺少 {bad}")
            await h.cancel(args["task_id"], args["plan_id"])
            return Reply(True)
        if name == "notify":
            bad = _missing(args, "task_id", "plan_id")
            if bad or args.get("kind") not in NOTIFY_KINDS or not isinstance(args.get("data"), dict):
                return Reply.error("bad_request", f"notify 参数不对：{bad or 'kind / data'}")
            if not h.notify(args):
                return Reply.error("stale_plan", "不是慢脑当前的一轮")
            return Reply(True)
        return Reply.error("unsupported", f"不认识的指令 {name}")
