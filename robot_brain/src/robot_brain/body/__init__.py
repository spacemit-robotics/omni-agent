"""本体契约客户端：主连接、停止连接、租约续租。见 contracts/body。

- 主连接：hello（状态、能力描述符）→ 获取租约 → 提交 / 取消动作 → 收事件。
- 停止连接：另开一条，只发 stop 和查状态，不排在动作流量后面（S-4）。只读主连接上的事件，停止连接上的不重复处理。
- 租约：能拿就拿（没锁存、控制权在大脑），每 ttl/4 续一次；连续续租失败把链路记为未知，拒绝运动（执行器第 2 条）。
- 断开后按间隔重连；重连后从 hello 重新开始。
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from robot_brain.blockers import LATCH, LINK, OWNER, READY, Blocker
from robot_brain.component import Component
from robot_brain.envelope import MAX_LINE, Connection, RemoteError, Reply, Unknown

log = logging.getLogger(__name__)

CONTRACT = "body/1"


def _valid_state(state: Any) -> bool:
    """热路径只检查本体身份、控制和停止所需的状态，不依赖可选的 jsonschema。"""
    if not isinstance(state, dict) or state.get("contract") != CONTRACT:
        return False
    lease, latch = state.get("lease"), state.get("latch")
    if not isinstance(lease, dict) or not isinstance(latch, dict):
        return False
    remaining = lease.get("remaining_s")
    return (
        all(isinstance(state.get(k), str) and state[k] for k in ("robot_id", "boot", "epoch"))
        and all(type(state.get(k)) is bool for k in ("owned", "ready", "motion_ready", "stopped"))
        and all(isinstance(state.get(k), list) and all(isinstance(v, str) and v for v in state[k])
                for k in ("issues", "blockers", "active_actions"))
        and "ownership_reason" in state and isinstance(state["ownership_reason"], (str, type(None)))
        and type(lease.get("held")) is bool and type(remaining) in (int, float) and 0 <= remaining < math.inf
        and type(latch.get("latched")) is bool
        and all(k in latch and isinstance(latch[k], (str, type(None))) for k in ("reason", "since"))
    )


def _same_body(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return a["robot_id"] == b["robot_id"] and a["boot"] == b["boot"]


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
        self.link = "down"  # 主连接状态。停止连接重连时保留主连接供取消和急停，禁止新动作。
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
        tasks = list(self._runners)
        if self._renewer is not None:
            tasks.append(self._renewer)
            self._renewer = None
        for conn in (self.main, self.stopper):
            if conn is not None:
                conn.writer.close()
        self.main = self.stopper = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._acquiring = False
        self.epoch = None

    async def _maintain(self) -> None:
        while True:
            try:
                await self._connect()
                await self._watch()
                log.warning("本体主连接断开")
            except (OSError, asyncio.TimeoutError) as e:
                log.info("连不上本体 %s：%s", self.config.socket, e)
            await self._close()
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
            try:
                await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for w in waits:
                    w.cancel()
            if self.main.closed.is_set():
                return
            log.warning("本体停止连接断开，重开")
            self.stopper = None
            self._notify("state")
            while self.stopper is None and not self.main.closed.is_set():
                try:
                    self.stopper = await self._open(stop=True)
                    self._notify("state")
                    self._maybe_acquire()
                except OSError as e:
                    log.warning("重开停止连接失败：%s", e)
                    await asyncio.sleep(self.config.reconnect_s)

    async def _open(self, *, stop: bool) -> Connection:
        reader, writer = await asyncio.open_unix_connection(self.config.socket, limit=MAX_LINE + 1)
        hello = asyncio.Event()

        async def on_hello(data: dict[str, Any]) -> None:
            state, caps = data.get("state"), data.get("capabilities")
            if data.get("contract") != CONTRACT or not _valid_state(state) or not isinstance(caps, list):
                log.error("本体 hello 缺少有效的 body/1 契约、状态或能力列表，断开连接")
                raise ConnectionError
            if stop:
                if not _same_body(state, self.state):
                    log.error("停止连接的 robot_id 或 boot 与主连接不一致，断开连接")
                    raise ConnectionError
            else:
                # 在收下一条事件前保存快照，不能用旧 hello 覆盖握手期间收到的状态变化。
                self.state = state
                self.capabilities = caps
            hello.set()

        conn = Connection(reader, writer, on_event=None if stop else self._on_event,
                          on_hello=on_hello, id_prefix="b")
        task = asyncio.create_task(conn.run())
        task.add_done_callback(lambda _: hello.set())  # 握手前断开也要唤醒等待方
        self._runners.add(task)
        task.add_done_callback(self._runners.discard)
        try:
            async with asyncio.timeout(self.config.cmd_timeout_s):
                await hello.wait()
            if conn.closed.is_set():
                raise ConnectionError("本体握手失败")
            return conn
        except (OSError, asyncio.CancelledError):
            writer.close()
            task.cancel()
            raise

    async def _connect(self) -> None:
        self.main = await self._open(stop=False)
        self.stopper = await self._open(stop=True)
        if self.main.closed.is_set():
            raise ConnectionError("等待停止连接期间主连接已断开")
        self._notify("capabilities")
        self._set_link("up")
        self._notify("state")
        self._maybe_acquire()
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
        if not _valid_state(state) or not _same_body(state, self.state):
            log.error("本体状态无效或设备身份变化，重新握手")
            raise ConnectionError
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

    def _connected(self) -> bool:
        return all(c is not None and not c.closed.is_set() and not c.writer.is_closing()
                   for c in (self.main, self.stopper))

    def _maybe_acquire(self) -> None:
        if (self.epoch is None and not self._acquiring and self._connected()
                and self.state["latch"]["latched"] is False and self.state["owned"] is True):
            self._acquiring = True
            task = asyncio.create_task(self._acquire())
            self._runners.add(task)
            task.add_done_callback(self._runners.discard)

    async def _acquire(self) -> None:
        try:
            conn = self.main
            if conn is None or not self._connected():
                return
            data = await conn.cmd("lease.acquire", {}, self.config.cmd_timeout_s)
            epoch, ttl = (data.get("epoch"), data.get("ttl_s")) if isinstance(data, dict) else (None, None)
            if not (isinstance(epoch, str) and epoch and type(ttl) in (int, float) and 0 < ttl < math.inf):
                log.error("租约回复缺少有效的 epoch 或 ttl_s，断开连接")
                conn.writer.close()
                return
            self.epoch, self._ttl = epoch, ttl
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
        if self.main is None or self.main.closed.is_set() or self.link == "down":
            return [Blocker(LINK, "本体没有连上")]
        if not self._connected():
            return [Blocker(LINK, "本体停止连接尚未就绪")]
        if self.link == "unknown":
            return [Blocker(LINK, "和本体的连接状况未知（续租没有回复）")]
        latch = self.state.get("latch") or {}
        if latch.get("latched") is not False:
            return [Blocker(LATCH, f"急停锁存中（{latch.get('reason') or '原因未知'}），要操作员解锁")]
        if self.state.get("ready") is not True:
            # 身体不健康排在控制权前面（runtime 的 blockers 也是先根因）：真机上 go2 节点没起时，
            # 控制权同时报 not_handed_over，念成"控制权还没交给我"会让人去拨遥控
            return [Blocker(READY, str(b)) for b in self.state.get("issues") or []] or [Blocker(READY, "身体不健康")]
        if self.state.get("owned") is not True:
            return [Blocker(OWNER, f"控制权不在大脑（{self.state.get('ownership_reason') or '例如遥控接管'}）")]
        lease = self.state.get("lease") or {}
        if self.epoch is None or self.state.get("epoch") != self.epoch or lease.get("held") is not True:
            return [Blocker(READY, "还没拿到租约")]
        if self.state.get("motion_ready") is not True:
            return [Blocker(READY, str(b)) for b in self.state.get("blockers") or []] or [
                Blocker(READY, "身体现在不能动")
            ]
        return []

    async def submit(self, action_key: str, capability_id: str, args: dict[str, Any]) -> dict[str, Any]:
        """提交动作。拒绝抛 RemoteError，结果未知抛 Unknown（信封的三种结果）。"""
        conn = self.main
        if conn is None or not self._connected() or self.link != "up":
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
                    if (not _valid_state(status) or not _same_body(status, self.state)
                            or self.main is not conn or self.link != "up" or self.epoch != epoch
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
