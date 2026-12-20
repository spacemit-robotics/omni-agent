"""核心一侧和慢脑进程的连接：发 plan / cancel / notify，收 propose / query / trigger / done 和 say / ask /
state.changed，
都投进收件箱由仲裁器处理。

慢脑是服务端，这里是连它的客户端（ADR-0007 第 3 条）；断开后按间隔重连。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from robot_brain.component import Component
from robot_brain.envelope import MAX_LINE, Connection, Reply, Unknown

if TYPE_CHECKING:
    from robot_brain.arbiter.inbox import Inbox

log = logging.getLogger(__name__)

PLANNER_CMDS = frozenset({"propose", "query", "trigger", "done"})
PLANNER_EVENTS = frozenset({"say", "ask", "state.changed"})


@dataclass
class PlannerLinkConfig:
    socket: str = "/run/omni-agent/planner.sock"
    cmd_timeout_s: float = 3.0
    reconnect_s: float = 1.0


class PlannerLink(Component):
    """慢脑挂了核心照常跑：快脑和停止不依赖它。"""

    name = "planner_link"

    def __init__(self, inbox: Inbox, config: PlannerLinkConfig | None = None) -> None:
        self.inbox = inbox
        self.config = config or PlannerLinkConfig()
        self.conn: Connection | None = None
        self.online = False
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._maintain())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        if self.conn is not None:
            self.conn.writer.close()

    async def _maintain(self) -> None:
        while True:
            try:
                reader, writer = await asyncio.open_unix_connection(self.config.socket, limit=MAX_LINE + 1)
            except OSError as e:
                log.debug("连不上慢脑 %s：%s", self.config.socket, e)
                await asyncio.sleep(self.config.reconnect_s)
                continue
            conn = Connection(reader, writer, on_cmd=self._on_cmd, on_event=self._on_event,
                              on_hello=self._on_hello, id_prefix="core")
            self.conn = conn
            try:
                await conn.run()
            finally:
                self.conn = None
                if self.online:
                    self.online = False
                    log.warning("和慢脑断开")
                    self.inbox.put("planner.lost")
            await asyncio.sleep(self.config.reconnect_s)

    async def _on_hello(self, data: dict[str, Any]) -> None:
        self.online = True
        log.info("连上慢脑：%s", data.get("state"))
        self.inbox.put("planner.online", {"state": data.get("state") or {}})

    async def _on_cmd(self, name: str, args: dict[str, Any]) -> Reply:
        if name not in PLANNER_CMDS:
            return Reply.error("unsupported", f"核心不处理 {name}")
        return await self.inbox.request(f"planner.{name}", args)

    async def _on_event(self, name: str, data: dict[str, Any]) -> None:
        if name in PLANNER_EVENTS:
            self.inbox.put(f"planner.{name}", data)

    async def _cmd(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        conn = self.conn
        if conn is None or not self.online:
            raise Unknown("慢脑没有连上")
        return await conn.cmd(name, args, self.config.cmd_timeout_s)

    async def plan(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self._cmd("plan", args)

    async def cancel(self, task_id: str, plan_id: str) -> dict[str, Any]:
        return await self._cmd("cancel", {"task_id": task_id, "plan_id": plan_id})

    async def notify(self, task_id: str, plan_id: str, kind: str, data: dict[str, Any]) -> dict[str, Any]:
        return await self._cmd("notify", {"task_id": task_id, "plan_id": plan_id, "kind": kind, "data": data})
