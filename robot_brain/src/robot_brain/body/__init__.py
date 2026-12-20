"""本体契约客户端：主连接、停止连接、租约续租。见 contracts/body。

- 主连接：hello（状态、能力描述符）→ 获取租约 → 提交 / 取消动作 → 收事件。
- 停止连接：另开一条，只发 stop 和查状态，不排在动作流量后面（S-4）。只读主连接上的事件，停止连接上的不重复处理。
- 租约：能拿就拿（没锁存、控制权在大脑），每 ttl/4 续一次；连续续租失败把链路记为未知，拒绝运动（执行器第 2 条）。
- 断开后按间隔重连；重连后从 hello 重新开始。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from robot_brain.blockers import LATCH, LINK, OWNER, READY, Blocker
from robot_brain.component import Component
from robot_brain.envelope import MAX_LINE, Connection, RemoteError, Reply, Unknown

log = logging.getLogger(__name__)

CONTRACT = "body/1"


@dataclass
class BodyConfig:
    socket: str = "/run/omni-agent/body.sock"
    cmd_timeout_s: float = 2.0
    camera_timeout_s: float = 6.0    # 等 camera.capture 的时限，包含相机冷启动
    location_timeout_s: float = 0.8  # 等 location.get 的时限：每轮规划前问一次，不能拖；runtime 自己最多等 0.5 s
    stop_timeout_s: float = 3.0      # stop 回执的时限待实测（安全标准「未定」）
    renew_failures: int = 3          # 连续这么多次续租没回复，链路记为未知
    reconnect_s: float = 1.0


class Body(Component):
    """主连接（租约、动作、事件）和停止连接。只交给能力目录（读描述符）和执行器。"""

    name = "body"

    def __init__(self, config: BodyConfig | None = None) -> None:
        self.config = config or BodyConfig()
        self.state: dict[str, Any] = {}
        self.capabilities: list[dict[str, Any]] = []
        self.views: list[dict[str, Any]] = []  # 取图的视角（camera.views）：每次连上问一次，断开清空
        self.locates = True                    # 这台报不报位置（location.get）：回过 unsupported 就不再问，重连后重新问
        self.epoch: str | None = None          # 自己持有的租约的 epoch
        self.link = "down"  # down / up / unknown（续租连续失败）
        self.listeners: list[Callable[[str], None]] = []  # "capabilities" / "state" / "link" / "views"
        self.action_listeners: list[Callable[[str, dict[str, Any]], None]] = []  # action.state / action.end
        self.main: Connection | None = None
        self.stopper: Connection | None = None
        self._task: asyncio.Task[None] | None = None
        self._runners: set[asyncio.Task[None]] = set()
        self._renewer: asyncio.Task[None] | None = None
        self._acquiring = False
        self._ttl = 2.0

    # ---- 生命周期 ----

    async def start(self) -> None:
        self._task = asyncio.create_task(self._maintain())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        await self._close()

    async def _close(self) -> None:
        if self._renewer is not None:
            self._renewer.cancel()
            self._renewer = None
        for conn in (self.main, self.stopper):
            if conn is not None:
                conn.writer.close()
        self.main = self.stopper = None

    async def _maintain(self) -> None:
        while True:
            try:
                await self._connect()
                await self._watch()
                log.warning("本体主连接断开")
            except (OSError, asyncio.TimeoutError) as e:
                log.info("连不上本体 %s：%s", self.config.socket, e)
            except _ContractMismatch as e:
                log.error("%s", e)
            await self._close()
            self.epoch = None
            self.views = []
            self.locates = True
            self._set_link("down")
            await asyncio.sleep(self.config.reconnect_s)

    async def _watch(self) -> None:
        """等主连接断开；停止连接单独断了就重开它（stop 不能没有路走）。"""
        while self.main is not None and not self.main.closed.is_set():
            stopper = self.stopper
            waits = [asyncio.ensure_future(self.main.closed.wait())]
            if stopper is not None:
                waits.append(asyncio.ensure_future(stopper.closed.wait()))
            done, pending = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            for w in pending:
                w.cancel()
            if self.main.closed.is_set():
                return
            log.warning("本体停止连接断开，重开")
            self.stopper = None
            while self.stopper is None and not self.main.closed.is_set():
                try:
                    self.stopper = await self._open(None, asyncio.get_running_loop().create_future())
                except OSError as e:
                    log.warning("重开停止连接失败：%s", e)
                    await asyncio.sleep(self.config.reconnect_s)

    async def _open(self, on_event: Any, hello: asyncio.Future[dict[str, Any]]) -> Connection:
        reader, writer = await asyncio.open_unix_connection(self.config.socket, limit=MAX_LINE + 1)

        async def on_hello(data: dict[str, Any]) -> None:
            if not hello.done():
                hello.set_result(data)

        conn = Connection(reader, writer, on_event=on_event, on_hello=on_hello, id_prefix="b")
        task = asyncio.create_task(conn.run())
        self._runners.add(task)  # 留引用，免得被回收
        task.add_done_callback(self._runners.discard)
        return conn

    async def _connect(self) -> None:
        loop = asyncio.get_running_loop()
        hello: asyncio.Future[dict[str, Any]] = loop.create_future()
        self.main = await self._open(self._on_event, hello)
        async with asyncio.timeout(self.config.cmd_timeout_s):
            data = await hello
        contract = str(data.get("contract", ""))
        if contract.split(".")[0] != CONTRACT:  # 只查主版本
            raise _ContractMismatch(f"本体说的契约是 {contract!r}，大脑只认 {CONTRACT}，断开")
        stop_hello: asyncio.Future[dict[str, Any]] = loop.create_future()
        self.stopper = await self._open(None, stop_hello)
        self._set_link("up")
        self.capabilities = list(data.get("capabilities") or [])
        self._notify("capabilities")
        self._update_state(data.get("state") or {})
        task = asyncio.create_task(self._ask_views(self.main))
        self._runners.add(task)
        task.add_done_callback(self._runners.discard)

    async def _ask_views(self, conn: Connection) -> None:
        """这台现在有哪些视角可以取图：进慢脑的状态快照（ADR-0004 补充 2026-11-11）。视角是 runtime 的配置，
        改了要重启 runtime，所以每次连上问一次就够；问不到当没有，取图时执行器还会再问。"""
        try:
            data = await conn.cmd("camera.views", {}, self.config.cmd_timeout_s)
        except (RemoteError, Unknown) as e:
            log.info("问不到取图的视角，当没有相机：%s", e)
            return
        views = [v for v in data.get("views") or [] if isinstance(v, dict) and isinstance(v.get("view_id"), str)]
        if conn is self.main and views != self.views:
            self.views = views
            log.info("取图的视角：%s", "、".join(f"{v['view_id']}（{v.get('label', '')}）" for v in views) or "没有")
            self._notify("views")

    # ---- 事件 ----

    async def _on_event(self, name: str, data: dict[str, Any]) -> None:
        if name == "state.changed":
            self._update_state(data)
        elif name == "capabilities.changed":
            self.capabilities = list(data.get("capabilities") or [])
            self._notify("capabilities")
        elif name in ("action.state", "action.end"):
            for fn in list(self.action_listeners):
                fn(name, data)

    def _update_state(self, state: dict[str, Any]) -> None:
        self.state = state
        if self.epoch is not None and state.get("epoch") != self.epoch:
            log.info("本体 epoch 变了（%s → %s），租约作废", self.epoch, state.get("epoch"))
            self._lose_lease()
        self._notify("state")
        self._maybe_acquire()

    def _notify(self, what: str) -> None:
        for fn in list(self.listeners):
            try:
                fn(what)
            except Exception:
                log.exception("本体状态监听出错")

    def _set_link(self, link: str) -> None:
        if link != self.link:
            self.link = link
            self._notify("link")

    # ---- 租约 ----

    def _maybe_acquire(self) -> None:
        latch = self.state.get("latch") or {}
        if (self.epoch is None and not self._acquiring and self.main is not None and not latch.get("latched")
                and self.state.get("owned", True)):
            self._acquiring = True
            task = asyncio.create_task(self._acquire())
            self._runners.add(task)
            task.add_done_callback(self._runners.discard)

    async def _acquire(self) -> None:
        try:
            conn = self.main
            if conn is None:
                return
            data = await conn.cmd("lease.acquire", {}, self.config.cmd_timeout_s)
            self.epoch, self._ttl = str(data["epoch"]), float(data.get("ttl_s") or 2.0)
            log.info("拿到租约 epoch=%s ttl=%.1fs", self.epoch, self._ttl)
            if self._renewer is not None:
                self._renewer.cancel()
            self._renewer = asyncio.create_task(self._renew(self.epoch))
            self._set_link("up")
            self._notify("state")
        except (RemoteError, Unknown) as e:
            log.info("没拿到租约：%s", e)
        finally:
            self._acquiring = False

    async def _renew(self, epoch: str) -> None:
        failures = 0
        while self.epoch == epoch and self.main is not None:
            await asyncio.sleep(self._ttl / 4)
            try:
                await self.main.cmd("lease.renew", {"epoch": epoch}, self._ttl / 2)
                failures = 0
                self._set_link("up")
            except RemoteError as e:  # stale_epoch / stale_lease / not_lease_holder：租约没了
                log.warning("续租被拒：%s", e)
                self._lose_lease()
                self._maybe_acquire()
                return
            except Unknown as e:
                failures += 1
                log.warning("续租没回复（第 %d 次）：%s", failures, e)
                if failures >= self.config.renew_failures:
                    self._set_link("unknown")

    def _lose_lease(self) -> None:
        self.epoch = None
        if self._renewer is not None and self._renewer is not asyncio.current_task():
            self._renewer.cancel()
        self._renewer = None
        self._notify("state")

    # ---- 给执行器和能力目录 ----

    def blockers(self) -> list[str]:
        """现在不能提交运动动作的原因，空表示可以。"""
        if self.main is None or self.link == "down":
            return [Blocker(LINK, "本体没有连上")]
        if self.link == "unknown":
            return [Blocker(LINK, "和本体的连接状况未知（续租没有回复）")]
        latch = self.state.get("latch") or {}
        if latch.get("latched"):
            return [Blocker(LATCH, f"急停锁存中（{latch.get('reason') or '原因未知'}），要操作员解锁")]
        if not self.state.get("ready", True):
            # 身体不健康排在控制权前面（runtime 的 blockers 也是先根因）：真机上 go2 节点没起时，
            # 控制权同时报 not_handed_over，念成"控制权还没交给我"会让人去拨遥控
            return [Blocker(READY, str(b)) for b in self.state.get("issues") or []] or [Blocker(READY, "身体不健康")]
        if not self.state.get("owned", True):
            return [Blocker(OWNER, f"控制权不在大脑（{self.state.get('ownership_reason') or '例如遥控接管'}）")]
        if self.epoch is None:
            return [Blocker(READY, "还没拿到租约")]
        if not self.state.get("motion_ready", True):
            return [Blocker(READY, str(b)) for b in self.state.get("blockers") or []] or [
                Blocker(READY, "身体现在不能动")
            ]
        return []

    async def submit(self, action_key: str, capability_id: str, args: dict[str, Any]) -> dict[str, Any]:
        """提交动作。拒绝抛 RemoteError，结果未知抛 Unknown（信封的三种结果）。"""
        conn = self.main
        if conn is None or conn.closed.is_set():
            raise RemoteError(Reply.error("unavailable", "本体没有连上"))  # 没发出去：是拒绝，不是结果未知
        if self.epoch is None:
            raise RemoteError(Reply.error("not_lease_holder", "还没拿到租约"))
        return await conn.cmd("action.submit", {"action_key": action_key, "capability_id": capability_id,
                                                "epoch": self.epoch, "args": args}, self.config.cmd_timeout_s)

    async def cancel(self, action_key: str) -> dict[str, Any]:
        conn = self.main
        if conn is None:
            raise Unknown("本体没有连上")
        return await conn.cmd("action.cancel", {"action_key": action_key}, self.config.cmd_timeout_s)

    async def confirm_stopped(self, timeout_s: float) -> bool:
        """action.end 只确认本动作的运动来源已停。另查同一租约的实时状态，允许底盘稍后才静止。"""
        conn, epoch = self.main, self.epoch
        if conn is None or epoch is None or self.link != "up":
            return False
        try:
            async with asyncio.timeout(timeout_s):
                while True:
                    status = await conn.cmd("status", {}, self.config.cmd_timeout_s)
                    if (self.main is not conn or self.link != "up" or self.epoch != epoch
                            or status.get("epoch") != epoch or status.get("owned") is not True
                            or (status.get("lease") or {}).get("held") is not True):
                        return False
                    if status.get("stopped") is True and status.get("active_actions") == []:
                        return True
                    await asyncio.sleep(0.05)
        except (TimeoutError, RemoteError, Unknown) as e:
            log.warning("未能确认本体静止：%r", e)
            return False

    async def get_action(self, action_key: str) -> dict[str, Any]:
        conn = self.main
        if conn is None:
            raise Unknown("本体没有连上")
        return await conn.cmd("action.get", {"action_key": action_key}, self.config.cmd_timeout_s)

    async def camera(self, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        """取图（`camera.views` / `camera.capture`）：任何连接都能调，不要租约，和运动无关（本体契约「取图」）。"""
        conn = self.main
        if conn is None or conn.closed.is_set():
            raise RemoteError(Reply.error("unavailable", "本体没有连上"))
        timeout = self.config.camera_timeout_s if name == "camera.capture" else self.config.cmd_timeout_s
        return await conn.cmd(name, args or {}, timeout)

    async def location(self) -> dict[str, Any] | None:
        """现在在哪（本体契约「位置」）：`{known, reason?, places: [{place, distance_m}]}`。任何连接都能调，不要租约。
        这台不报位置、没连上、这会儿问不到都回 None：调用方当作不知道，不为它等、不为它失败。"""
        conn = self.main
        if conn is None or conn.closed.is_set() or not self.locates:
            return None
        try:
            data = await conn.cmd("location.get", {}, self.config.location_timeout_s)
        except RemoteError as e:
            if e.reply.code == "unsupported":
                self.locates = False
                log.info("这台本体不报位置（%s）", e.reply.message)
            return None
        except Unknown:
            return None
        if not isinstance(data.get("known"), bool) or not isinstance(data.get("places"), list):
            return None
        return data

    async def emergency_stop(self, reason: str) -> dict[str, Any]:
        """本体契约的 stop：经停止连接，锁存急停；之后要操作员解锁。"""
        conns = [c for c in (self.stopper, self.main) if c is not None and not c.closed.is_set()]
        if not conns:
            raise Unknown("本体没有连上")
        last: Exception | None = None
        for conn in conns:  # 停止连接不通就走主连接
            try:
                return await conn.cmd("stop", {"reason": reason}, self.config.stop_timeout_s)
            except Unknown as e:
                log.error("经%s发 stop 没有回复：%s", "停止连接" if conn is self.stopper else "主连接", e)
                last = e
        raise Unknown(f"stop 没有回复：{last}")


class _ContractMismatch(Exception):
    pass
