"""假 runtime：经 Unix 套接字说本体契约 body/1，给核心的测试和回放用。只按契约行为，不模拟真实机器人。

- 能力：走、转、去地名、坐、站，外加一个 elevated 的跳（测确认）。
- 租约、epoch、锁存、控制权、运动互斥按契约；动作按 delay 秒完成，效果带闭环读数。
- 锁存只在给了 state_file 时落盘（S-5，缺失或读不出按锁存）；没给只在内存里，停止回执的 persisted 照实为假。
- 剧本：outcomes[能力 id] 改结果（失败、读数偏离）；hang_cancel 让取消不确认（测升级 stop）。
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from robot_brain.envelope import MAX_LINE, Connection, Reply

PLACES = ["客厅", "厨房", "门口", "充电桩"]
# 1×1 的 JPEG：假相机每次都写这一张
TINY_JPEG = bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000ffdb004300080606070605080707070909080a0c140d0c0b0b0c1912130f141d1a1f"
    "1e1d1a1c1c20242e2720222c231c1c2837292c30313434341f27393d38323c2e333432ffc0000b080001000101011100ffc4001f0000"
    "010501010101010100000000000000000102030405060708090a0bffc400b5100002010303020403050504040000017d01020300041105"
    "122131410613516107227114328191a1082342b1c11552d1f02433627282090a161718191a25262728292a3435363738393a434445464748"
    "494a535455565758595a636465666768696a737475767778797a838485868788898a92939495969798999aa2a3a4a5a6a7a8a9aab2b3b4"
    "b5b6b7b8b9bac2c3c4c5c6c7c8c9cad2d3d4d5d6d7d8d9dae1e2e3e4e5e6e7e8e9eaf1f2f3f4f5f6f7f8f9faffda0008010100003f00"
    "fbd3ffd9")


def _cap(cap_id: str, standard: str | None, title: str, description: str, props: dict[str, Any],
         required: list[str], effects: list[str], *, risk: str = "normal", resumable: bool = False,
         max_s: float = 30, checks: list[str] | None = None) -> dict[str, Any]:
    d: dict[str, Any] = {"capability_id": cap_id, "version": "1", "kind": "motion", "title": title,
                         "description": description, "risk_class": risk,
                         "input_schema": {"type": "object", "properties": props, "required": required},
                         "expected_effects": effects, "resumable": resumable, "max_duration_s": max_s,
                         "available": True}
    if standard:
        d["standard_id"] = standard
    if checks:
        d["operator_checks"] = checks
    return d


def default_capabilities() -> list[dict[str, Any]]:
    return [
        _cap("move_relative", "motion.move_relative", "走一段距离", "沿当前朝向前后走或横移一段距离后停下",
             {"direction": {"enum": ["forward", "backward", "left", "right"]},
              "distance_m": {"type": "number", "minimum": 0.1, "maximum": 3.0, "default": 1.0}},
             ["direction"], ["relative_distance_reached"]),
        _cap("rotate_relative", "motion.rotate_relative", "原地转身", "原地转一个角度",
             {"direction": {"enum": ["clockwise", "counterclockwise"]},
              "angle_deg": {"type": "number", "minimum": 1, "maximum": 360, "default": 90}},
             ["direction"], ["relative_heading_reached"]),
        _cap("navigate_place", "motion.navigate_place", "去一个地方", "自己导航到已知地点",
             {"place": {"enum": PLACES}}, ["place"], ["place_reached"], resumable=True, max_s=120),
        _cap("sit", "posture.sit", "坐下", "坐下", {}, [], ["posture_reached"], resumable=True),
        _cap("stand", "posture.stand", "站起来", "站起来", {}, [], ["posture_reached"], resumable=True),
        _cap("jump", None, "原地跳一下", "原地跳起来再落下", {}, [], ["skill_completed"], risk="elevated",
             resumable=True, checks=["周围一米内没有人"]),
    ]


def _effects(cap_id: str, args: dict[str, Any], measured: Any = None) -> list[dict[str, Any]]:
    def one(effect: str, field_: str, target: Any, tol: Any, reading: Any) -> dict[str, Any]:
        e: dict[str, Any] = {"effect": effect, "verdict": "verified", "target": {field_: target},
                             "evidence": [{"source": "fake", "closed_loop": True, "measured": {field_: reading}}]}
        if tol is not None:
            e["tolerance"] = {field_: tol}
            if abs(reading - target) > tol:
                e["verdict"] = "contradicted"
        elif reading != target:
            e["verdict"] = "contradicted"
        return e

    if cap_id == "move_relative":
        d = float(args.get("distance_m", 1.0))
        return [one("relative_distance_reached", "distance_m", d, 0.1, d if measured is None else measured)]
    if cap_id == "rotate_relative":
        a = float(args.get("angle_deg", 90))
        return [one("relative_heading_reached", "angle_deg", a, 5, a if measured is None else measured)]
    if cap_id == "navigate_place":
        return [one("place_reached", "distance_to_goal_m", 0, 0.3, 0.1 if measured is None else measured)]
    if cap_id in ("sit", "stand"):
        target = "sitting" if cap_id == "sit" else "standing"
        return [one("posture_reached", "posture", target, None, target if measured is None else measured)]
    return [{"effect": "skill_completed", "verdict": "unverified",
             "evidence": [{"source": "fake", "closed_loop": False}]}]


@dataclass
class Action:
    key: str
    cap_id: str
    epoch: str
    args: dict[str, Any]
    state: str = "accepted"
    code: str | None = None
    halted: bool | None = None
    result: dict[str, Any] | None = None
    message: str = ""
    accepted_at: str = field(default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    finished_at: str | None = None
    runner: asyncio.Task[None] | None = None
    canceled: asyncio.Event = field(default_factory=asyncio.Event)

    def record(self) -> dict[str, Any]:
        return {"action_key": self.key, "capability_id": self.cap_id, "epoch": self.epoch, "args": self.args,
                "state": self.state, "code": self.code, "halted": self.halted, "result": self.result,
                "message": self.message, "accepted_at": self.accepted_at, "finished_at": self.finished_at}

    @property
    def ended(self) -> bool:
        return self.state in ("succeeded", "failed", "canceled")


class FakeRuntime:
    def __init__(self, path: str | Path, *, delay: float = 0.05, ttl_s: float = 2.0,
                 state_file: str | Path | None = None) -> None:
        self.path = str(path)
        self.state_file = Path(state_file) if state_file is not None else None
        self.delay = delay
        self.ttl_s = ttl_s
        self.boot = secrets.token_hex(2)
        self._epochs = itertools.count(1)
        self.epoch = f"{self.boot}.0"
        self.capabilities = default_capabilities()
        self.latch: dict[str, Any] = self._load_latch()
        self.owned = True
        self.holder: Connection | None = None
        self.lease_until = 0.0
        self.actions: dict[str, Action] = {}
        self.submitted: list[tuple[str, str, dict[str, Any]]] = []   # (key, 能力, 参数)
        self.stops: list[str] = []
        self.outcomes: dict[str, dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any]]] = {}
        self.delays: dict[str, float] = {}
        self.hang_cancel = False
        self.cancel_halted = True    # 取消结束时的 halted（测 halted=false 升级 stop）
        self.drop_submit_reply = 0   # 接下来几次 action.submit 照常受理但不回复（测结果未知）
        self.lose_submit = 0         # 接下来几次 action.submit 当作没收到：不受理也不回复
        self.hang_get = False        # action.get 不回复
        self.hang_cancel_reply = False  # action.cancel 不回复（也不取消）
        # 能力 id → 最长还要多久：这个能力的动作停不下来，action.cancel 回 not_interruptible，动作照常做完
        self.uninterruptible: dict[str, Any] = {}
        self.conns: set[Connection] = set()
        self.posture: str | None = None   # 状态里报的姿势（standing / sitting / lying）；None = 这台不报
        self.camera: Path | None = None   # 取图（camera.*）写帧的目录；None = 这台没有相机
        self.camera_views = {"front": "前方"}
        self.captured_views: list[str] = []
        self.camera_error: str | None = None  # camera.capture 回这个错误码（busy / not_ready）
        self.camera_delay = 0.0      # camera.capture 过这么久才回（导航没在跑时 runtime 自己开相机取一张约 2 s）
        self.captures = 0
        self.location: dict[str, Any] | None = None   # location.get 的回复（本体契约「位置」）；None = 这台不报位置
        self.location_asked = 0
        self.hang_location = False   # location.get 不回复
        self.server: asyncio.AbstractServer | None = None
        self._tasks: set[asyncio.Task[Any]] = set()

    # ---- 锁存落盘 ----

    def _load_latch(self) -> dict[str, Any]:
        if self.state_file is None:
            return {"latched": False, "reason": None, "since": None}
        try:
            saved = json.loads(self.state_file.read_text(encoding="utf-8"))
            return {"latched": bool(saved["latched"]), "reason": saved.get("reason"), "since": saved.get("since")}
        except (OSError, ValueError, KeyError, TypeError):  # 缺失或读不出按锁存（S-5）
            return {"latched": True, "reason": "state_unreadable", "since": time.strftime("%Y-%m-%dT%H:%M:%S%z")}

    def _persist(self, latch: dict[str, Any]) -> bool:
        if self.state_file is None:
            return False
        self.state_file.write_text(json.dumps(latch), encoding="utf-8")
        return True

    # ---- 服务 ----

    async def start(self) -> None:
        self.server = await asyncio.start_unix_server(self._accept, self.path, limit=MAX_LINE + 1)
        self._spawn(self._watch_lease())

    async def close(self) -> None:
        for t in list(self._tasks):
            t.cancel()
        for a in self.actions.values():
            if a.runner is not None:
                a.runner.cancel()
        for c in list(self.conns):
            c.writer.close()
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()

    def _spawn(self, coro: Any) -> asyncio.Task[Any]:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        conn: Connection

        async def on_cmd(name: str, args: dict[str, Any]) -> Reply:
            return await self._cmd(conn, name, args)

        conn = Connection(reader, writer, on_cmd=on_cmd, id_prefix="rt")
        self.conns.add(conn)
        await conn.hello(self.state(), contract="body/1", capabilities=copy.deepcopy(self.capabilities))
        try:
            await conn.run()
        finally:
            self.conns.discard(conn)
            if conn is self.holder:
                self.holder = None
                self._lease_lost("holder_disconnected")

    async def _broadcast(self, name: str, data: dict[str, Any]) -> None:
        for c in list(self.conns):
            try:
                await c.event(name, data)
            except (ConnectionError, RuntimeError):
                pass

    def _emit(self, name: str, data: dict[str, Any]) -> None:
        self._spawn(self._broadcast(name, data))

    # ---- 状态 ----

    def motion_active(self) -> list[Action]:
        return [a for a in self.actions.values() if not a.ended]

    def state(self) -> dict[str, Any]:
        held = self.holder is not None and time.monotonic() < self.lease_until
        return {
            "contract": "body/1",
            "robot_id": "fake-1",
            "boot": self.boot,
            "epoch": self.epoch,
            "lease": {
                "held": held,
                "remaining_s": max(0.0, round(self.lease_until - time.monotonic(), 2)) if held else 0,
            },
            "latch": dict(self.latch),
            "owned": self.owned,
            "ownership_reason": None if self.owned else "遥控接管",
            "ready": True,
            "issues": [],
            "motion_ready": not self.latch["latched"] and self.owned,
            "blockers": [] if self.owned else ["遥控接管"],
            "stopped": not self.motion_active(),
            "active_actions": [a.key for a in self.motion_active()],
            "x": {},
            **({"posture": self.posture} if self.posture is not None else {}),
        }

    def _state_changed(self) -> None:
        self._emit("state.changed", self.state())

    def _new_epoch(self) -> None:
        self.epoch = f"{self.boot}.{next(self._epochs)}"

    # ---- 指令 ----

    async def _cmd(self, conn: Connection, name: str, args: dict[str, Any]) -> Reply:
        if name == "status":
            return Reply(True, data=self.state())
        if name == "lease.acquire":
            if self.latch["latched"]:
                return Reply.error("stop_latched", "锁存中")
            if self.holder is not None and self.holder is not conn and time.monotonic() < self.lease_until:
                return Reply.error("lease_held", "别人持有租约")
            self.holder = conn
            self._new_epoch()
            self.lease_until = time.monotonic() + self.ttl_s
            self._state_changed()
            return Reply(True, data={"epoch": self.epoch, "ttl_s": self.ttl_s})
        if name == "lease.renew":
            if conn is not self.holder:
                return Reply.error("not_lease_holder")
            if args.get("epoch") != self.epoch:
                return Reply.error("stale_epoch")
            if time.monotonic() >= self.lease_until:
                return Reply.error("stale_lease")
            self.lease_until = time.monotonic() + self.ttl_s
            return Reply(True, data={"remaining_s": self.ttl_s})
        if name == "lease.release":
            if conn is not self.holder:
                return Reply.error("not_lease_holder")
            self.holder = None
            self._lease_lost("released")
            return Reply(True)
        if name == "action.submit":
            if self.lose_submit:
                self.lose_submit -= 1
                await asyncio.sleep(3600)
            return await self._submit(conn, args)
        if name == "action.cancel":
            if conn is not self.holder:
                return Reply.error("not_lease_holder")
            if self.hang_cancel_reply:
                await asyncio.sleep(3600)
            a = self.actions.get(args.get("action_key", ""))
            if a is None:
                return Reply.error("bad_request", "没有这个动作")
            if not a.ended and a.cap_id in self.uninterruptible:
                left = self.uninterruptible[a.cap_id]
                return Reply.error("not_interruptible", "这个动作要做完，中途停不下来",
                                   **({} if left is None else {"remaining_s": left}))
            if not a.ended and not self.hang_cancel:
                a.state = "canceling"
                a.canceled.set()
            return Reply(True, data={"action_key": a.key, "state": a.state})
        if name == "action.get":
            if self.hang_get:
                await asyncio.sleep(3600)
            a = self.actions.get(args.get("action_key", ""))
            if a is None:
                return Reply.error("bad_request", "没有这个动作")
            return Reply(True, data=a.record())
        if name == "actions.list":
            return Reply(True, data={"actions": [a.record() for a in self.actions.values()]})
        if name == "stop":
            return Reply(True, data=self._stop(str(args.get("reason", ""))))
        if name == "location.get":
            self.location_asked += 1
            if self.hang_location:
                await asyncio.sleep(3600)
            if self.location is None:
                return Reply.error("unsupported", "这台不报位置")
            return Reply(True, data=self.location)
        if name == "camera.views":
            views = [{"view_id": key, "label": label} for key, label in self.camera_views.items()]
            return Reply(True, data={"views": views if self.camera else []})
        if name == "camera.capture":
            await asyncio.sleep(self.camera_delay)
            return self._capture(args)
        return Reply.error("unsupported", f"不认识的指令 {name}")

    def _capture(self, args: dict[str, Any]) -> Reply:
        """取图不要租约，锁存时照样能取（本体契约「取图」）。"""
        if self.camera is None:
            return Reply.error("unsupported", "没有相机")
        if self.camera_error:
            return Reply.error(self.camera_error, "相机这会儿取不了")
        views = args.get("view_ids") or []
        if len(views) != 1 or views[0] not in self.camera_views:
            return Reply.error("unsupported", f"没有视角 {views}")
        view = views[0]
        self.captured_views.append(view)
        self.captures += 1
        path = self.camera / f"{view}-{self.captures:06d}.jpg"
        path.write_bytes(TINY_JPEG)
        return Reply(True, data={"frames": [{"view_id": view, "image": {"kind": "file", "path": str(path)},
                                             "stamp_ns": time.monotonic_ns(), "clock_domain": "monotonic"}]})

    async def _submit(self, conn: Connection, args: dict[str, Any]) -> Reply:
        key, cap_id, body = args.get("action_key", ""), args.get("capability_id", ""), args.get("args") or {}
        if key in self.actions:
            a = self.actions[key]
            if (a.cap_id, a.args) != (cap_id, body):
                return Reply.error("action_key_reused")
            return Reply(True, data={"action_key": key, "state": a.state})
        if self.latch["latched"]:
            return Reply.error("stop_latched")
        if conn is not self.holder:
            return Reply.error("not_lease_holder")
        if args.get("epoch") != self.epoch:
            return Reply.error("stale_epoch")
        cap = next((c for c in self.capabilities if c["capability_id"] == cap_id), None)
        if cap is None:
            return Reply.error("unsupported_capability")
        if not cap["available"]:
            return Reply.error("unavailable", cap.get("unavailable_reason") or "")
        if not self.owned:
            return Reply.error("blocked", "控制权不在大脑", blockers=["遥控接管"])
        if self.motion_active():
            return Reply.error("busy", "已有运动动作在执行")
        for name in cap["input_schema"].get("required", []):
            if name not in body:
                return Reply.error("invalid_args", f"缺少 {name}")
        a = Action(key, cap_id, self.epoch, body)
        self.actions[key] = a
        self.submitted.append((key, cap_id, body))
        a.runner = self._spawn(self._execute(a))
        self._state_changed()
        if self.drop_submit_reply:
            self.drop_submit_reply -= 1
            await asyncio.sleep(3600)  # 不回复：调用方超时，结果未知
        return Reply(True, data={"action_key": key, "state": "accepted"})

    async def _execute(self, a: Action) -> None:
        a.state = "running"
        self._emit("action.state", {"action_key": a.key, "state": "running"})
        try:
            await asyncio.wait_for(a.canceled.wait(), self.delays.get(a.cap_id, self.delay))
            self._end(a, "canceled", a.code or "brain_cancel", halted=self.cancel_halted or a.code == "stop")
            return
        except asyncio.TimeoutError:
            pass
        out = self.outcomes.get(a.cap_id)
        out = out(a.args) if callable(out) else dict(out or {})
        state = out.get("state", "succeeded")
        effects = _effects(a.cap_id, a.args, out.get("measured"))
        self._end(a, state, out.get("code", "completed" if state == "succeeded" else "blocked"),
                  halted=out.get("halted", True), effects=effects, message=out.get("message", ""))

    def _end(self, a: Action, state: str, code: str, *, halted: bool, effects: list[dict[str, Any]] | None = None,
             message: str = "") -> None:
        if a.ended:
            return
        a.state, a.code, a.halted, a.message = state, code, halted, message
        a.result = {"effects": effects or []}
        a.finished_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        self._emit("action.end", {"action_key": a.key, "capability_id": a.cap_id, "state": state, "code": code,
                                  "halted": halted, "result": a.result, "message": message})
        self._state_changed()

    def _stop(self, reason: str) -> dict[str, Any]:
        self.stops.append(reason)
        self.latch = {"latched": True, "reason": reason, "since": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        persisted = self._persist(self.latch)
        self._new_epoch()
        for a in self.motion_active():
            a.code = "stop"
            a.canceled.set()
            if self.hang_cancel:  # 取消卡住时，stop 仍然要停下（S-3）
                self._end(a, "canceled", "stop", halted=True)
        self._state_changed()
        return {"latched": True, "persisted": persisted, "stopped": True, "epoch": self.epoch, "failures": []}

    def _lease_lost(self, why: str) -> None:
        if self.motion_active():
            self._stop(f"lease_lost:{why}")
        else:
            self._new_epoch()
            self._state_changed()

    async def _watch_lease(self) -> None:
        while True:
            await asyncio.sleep(0.05)
            if self.holder is not None and time.monotonic() >= self.lease_until:
                self.holder = None
                self._lease_lost("expired")

    # ---- 测试用的操作员入口 ----

    def unlatch(self) -> None:
        unlocked = {"latched": False, "reason": None, "since": None}
        self._persist(unlocked)  # 先落盘、再生效（S-6）
        self.latch = unlocked
        self._state_changed()

    def set_owned(self, owned: bool) -> None:
        self.owned = owned
        if not owned:  # 被外部接管：作废 epoch、取消动作，不锁存（S-7）
            self._new_epoch()
            self.holder = None
            for a in self.motion_active():
                a.code = "ownership_lost"
                a.canceled.set()
        self._state_changed()

    def set_available(self, cap_id: str, available: bool, reason: str = "") -> None:
        for c in self.capabilities:
            if c["capability_id"] == cap_id:
                c["available"] = available
                if available:
                    c.pop("unavailable_reason", None)
                else:
                    c["unavailable_reason"] = reason
        self._emit("capabilities.changed", {"capabilities": copy.deepcopy(self.capabilities)})
