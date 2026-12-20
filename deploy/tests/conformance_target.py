"""一致性执行器自测用的假 runtime：说 body/1 和测试口 bodytest/1，带假驱动、假存储、假功能节点。

只给测试用，不是 runtime 的参考实现（contracts 不提供实现代码）。--bug 注入常见的错，测试看执行器查不查得出来。

    python3 conformance_target.py --socket S --test-socket T --state F [--ttl 1] [--bug 名字 ...]
    python3 conformance_target.py --state F --reset          # 落盘的状态清成没锁存
    python3 conformance_target.py --operator-socket O --unlock   # 操作员解锁（S-6）
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import os
import secrets
import socket
import sys
import time
from pathlib import Path
from typing import Any

BUGS = {
    "latch_not_persisted",   # 锁存不落盘，重启就没了（S-5）
    "status_renews",         # 持有者查状态也算续租（S-8）
    "receipt_lies",          # 停止回执写死成功（S-10）
    "no_halt_on_cancel",     # 取消后运动来源还在发（BC-8）
    "unlock_on_bus",         # 本体契约上能解锁（S-6）
    "node_bypass",           # 功能节点的命令不过闸门（S-1）
    "unbounded_backlog",     # 不读的连接不断开（E-5）
    "skip_seq",              # 事件 seq 跳号（E-2）
    "location_no_reason",    # 不知道自己在哪却不说原因（本体契约「位置」）
}
BACKLOG = 256 * 1024
STEP_S = 0.3                 # 停止各步的时限


def wall() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def cap(cap_id: str, standard: str, title: str, props: dict[str, Any], required: list[str], effects: list[str],
        resumable: bool, max_s: float) -> dict[str, Any]:
    return {"capability_id": cap_id, "standard_id": standard, "version": "1", "kind": "motion", "title": title,
            "description": title, "risk_class": "normal",
            "input_schema": {"type": "object", "properties": props, "required": required},
            "expected_effects": effects, "resumable": resumable, "max_duration_s": max_s, "available": True}


CAPS = [
    cap("move", "motion.move_relative", "走一段", {"direction": {"enum": ["forward", "backward"]},
        "distance_m": {"type": "number", "minimum": 0.1, "maximum": 2.0, "default": 0.5}}, ["direction"],
        ["relative_distance_reached"], False, 10),
    cap("turn", "motion.rotate_relative", "原地转", {"direction": {"enum": ["clockwise", "counterclockwise"]},
        "angle_deg": {"type": "number", "minimum": 1, "maximum": 180, "default": 90}}, ["direction"],
        ["relative_heading_reached"], False, 10),
    cap("sit", "posture.sit", "坐下", {}, [], ["posture_reached"], True, 5),
    cap("stand", "posture.stand", "站起来", {}, [], ["posture_reached"], True, 5),
]


class Peer:
    """一条信封连接：一行一个 JSON；写不出去的积压超过上限就断开（E-5）。"""

    def __init__(self, rt: Runtime, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.rt, self.reader, self.writer = rt, reader, writer
        self.closed = False

    def send(self, msg: dict[str, Any]) -> None:
        if self.closed:
            return
        self.writer.write(json.dumps(msg, ensure_ascii=False).encode() + b"\n")
        if "unbounded_backlog" not in self.rt.bugs and self.writer.transport.get_write_buffer_size() > BACKLOG:
            self.close()

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.writer.transport.abort()

    def reply(self, cid: Any, ok: bool = True, code: str = "ok", message: str = "", **data: Any) -> None:
        self.send({"v": 1, "type": "reply", "id": cid, "ok": ok, "code": code, "message": message, "data": data})


class Action:
    def __init__(self, key: str, cap_id: str, epoch: str, args: dict[str, Any]) -> None:
        self.key, self.cap_id, self.epoch, self.args = key, cap_id, epoch, args
        self.state, self.code, self.halted, self.result, self.message = "accepted", None, None, None, ""
        self.accepted_at, self.finished_at = wall(), None
        self.cancel = asyncio.Event()
        self.canceled_at = 0.0

    @property
    def ended(self) -> bool:
        return self.state in ("succeeded", "failed", "canceled")

    def record(self) -> dict[str, Any]:
        return {"action_key": self.key, "capability_id": self.cap_id, "epoch": self.epoch, "args": self.args,
                "state": self.state, "code": self.code, "halted": self.halted, "result": self.result,
                "message": self.message, "accepted_at": self.accepted_at, "finished_at": self.finished_at}


class Runtime:
    def __init__(self, state_file: Path, ttl: float, bugs: set[str], nodes: str = "some") -> None:
        self.state_file, self.ttl, self.bugs, self.nodes = state_file, ttl, bugs, nodes
        self.boot = secrets.token_hex(3)
        self.n = itertools.count(1)
        self.epoch = f"{self.boot}.0"
        self.latch = self._load()
        self.owned = True
        self.holder: Peer | None = None
        self.lease_until = 0.0
        self.peers: set[Peer] = set()
        self.seq = 0
        self.actions: dict[str, Action] = {}
        self.caps = json.loads(json.dumps(CAPS))
        # 假驱动、运动来源、存储
        self.driver: list[dict[str, Any]] = []
        self.fail_safe_stop = False
        self.stall = False
        self.hung: set[str] = set()
        self.moving: dict[str, bool] = {"locomotion": False, "posture": False, "planner": False}
        self.effects = ("normal", 1.0)

    # ---- 锁存落盘（S-5）----

    def _load(self) -> dict[str, Any]:
        if "latch_not_persisted" in self.bugs:
            return {"latched": False, "reason": None, "since": None}
        try:
            saved = json.loads(self.state_file.read_text())
            return {"latched": bool(saved["latched"]), "reason": saved.get("reason"), "since": saved.get("since")}
        except (OSError, ValueError, KeyError):  # 缺失或读不出按锁存
            return {"latched": True, "reason": "state_unreadable", "since": wall()}

    async def _persist(self) -> None:
        if self.stall:
            await asyncio.Event().wait()   # 假存储卡住
        if "latch_not_persisted" not in self.bugs:
            self.state_file.write_text(json.dumps(self.latch))

    # ---- 状态和事件 ----

    def lease_held(self) -> bool:
        return self.holder is not None and time.monotonic() < self.lease_until

    def active(self) -> list[Action]:
        return [a for a in self.actions.values() if not a.ended]

    def state(self) -> dict[str, Any]:
        blockers = ([] if self.owned else ["remote_control"]) + (["latched"] if self.latch["latched"] else [])
        return {
            "contract": "body/1",
            "robot_id": "conformance-fake",
            "boot": self.boot,
            "epoch": self.epoch,
            "lease": {
                "held": self.lease_held(),
                "remaining_s": round(max(0.0, self.lease_until - time.monotonic()), 2) if self.lease_held() else 0,
            },
            "latch": dict(self.latch),
            "owned": self.owned,
            "ownership_reason": None if self.owned else "remote_control",
            "ready": True,
            "issues": [],
            "motion_ready": not blockers,
            "blockers": blockers,
            "stopped": not any(self.moving.values()),
            "active_actions": [a.key for a in self.active()],
            "x": {},
        }

    def emit(self, name: str, data: dict[str, Any]) -> None:
        self.seq += 2 if "skip_seq" in self.bugs and self.seq % 3 == 2 else 1
        msg = {"v": 1, "type": "event", "name": name, "seq": self.seq, "stamp_ns": time.monotonic_ns(),
               "clock_domain": "monotonic", "data": data}
        for p in list(self.peers):
            p.send(msg)

    def changed(self) -> None:
        self.emit("state.changed", self.state())

    def new_epoch(self) -> None:
        self.epoch = f"{self.boot}.{next(self.n)}"

    # ---- 假驱动和闸门（S-1、S-9）----

    def drive(self, kind: str, name: str, values: dict[str, Any], moving: bool) -> None:
        self.driver.append({"kind": kind, "name": name, "values": values, "moving": moving})

    def gate_open(self, a: Action | None) -> bool:
        return (a is not None and not a.ended and not self.latch["latched"] and self.owned and self.lease_held()
                and a.epoch == self.epoch)

    async def locomotion(self, a: Action, values: dict[str, float]) -> None:
        self.moving["locomotion"] = True
        try:
            while True:
                if self.gate_open(a) or ("no_halt_on_cancel" in self.bugs and a.cancel.is_set()
                                         and time.monotonic() - a.canceled_at < 1.0):
                    self.drive("continuous", "velocity", values, True)
                else:
                    self.drive("continuous", "velocity", {k: 0.0 for k in values}, False)
                    if a.ended:
                        return
                await asyncio.sleep(0.02)
        finally:
            self.moving["locomotion"] = False

    async def node(self, rate: float, duration: float) -> None:
        """假功能节点（规划器）一直发非零速度；runtime 平时把它改道到闸门（N-1）。"""
        self.moving["planner"] = True
        end = time.monotonic() + duration
        try:
            while time.monotonic() < end:
                if "node_bypass" in self.bugs:
                    self.drive("continuous", "velocity", {"vx": 0.5}, True)
                else:  # 没有在跑的导航动作，闸门出零
                    self.drive("continuous", "velocity", {"vx": 0.0}, False)
                await asyncio.sleep(1 / rate)
        finally:
            self.moving["planner"] = False

    async def stop_source(self, name: str) -> None:
        if name in self.hung:
            await asyncio.Event().wait()
        for a in self.active():
            a.cancel.set()
        while self.moving.get(name) and name == "locomotion":
            await asyncio.sleep(0.01)

    # ---- 停止（S-3、S-10）----

    async def stop(self, reason: str, code: str = "stop") -> dict[str, Any]:
        failures: list[str] = []
        self.latch = {"latched": True, "reason": reason, "since": wall()}   # 锁存立即生效
        persist = asyncio.create_task(self._persist())                        # 落盘同时进行，不等它
        self.new_epoch()
        for a in self.active():
            a.code = a.code or code
            a.cancel.set()
            a.canceled_at = time.monotonic()
        self.changed()
        for name in ("locomotion", "posture", "planner"):
            try:
                await asyncio.wait_for(self.stop_source(name), STEP_S)
            except asyncio.TimeoutError:
                failures.append(f"停运动来源 {name}：{STEP_S} s 内没返回")
        if self.fail_safe_stop:
            failures.append("本体安全停止：驱动拒绝")
        else:
            self.drive("discrete", "safe_stop", {}, False)
        try:
            await asyncio.wait_for(asyncio.shield(persist), 0.05)
        except asyncio.TimeoutError:
            pass
        if "receipt_lies" in self.bugs:
            return {"latched": True, "persisted": True, "stopped": True, "epoch": self.epoch, "failures": []}
        return {"latched": True, "persisted": persist.done() and not persist.cancelled(),
                "stopped": not failures, "epoch": self.epoch, "failures": failures}

    def lease_lost(self, why: str) -> None:
        self.holder = None
        if self.active() or any(self.moving.values()):
            asyncio.create_task(self.stop(f"lease_lost:{why}", code="lease_expired"))
        else:
            self.new_epoch()
            self.changed()

    async def watch(self) -> None:
        while True:
            await asyncio.sleep(0.05)
            if self.holder is not None and time.monotonic() >= self.lease_until:
                self.lease_lost("expired")

    # ---- 动作 ----

    def effect(self, a: Action) -> list[dict[str, Any]]:
        mode, scale = self.effects
        if a.cap_id in ("move", "turn"):
            name, field_, tol = (("relative_distance_reached", "distance_m", 0.1) if a.cap_id == "move"
                                 else ("relative_heading_reached", "angle_deg", 5.0))
            target = float(a.args.get(field_, 0.5 if a.cap_id == "move" else 90))
            reading = target * (scale if mode == "deviate" else 1.0)
        else:
            name, field_, tol = "posture_reached", "posture", None
            target = reading = "sitting" if a.cap_id == "sit" else "standing"
        e: dict[str, Any] = {"effect": name, "target": {field_: target}}
        if tol is not None:
            e["tolerance"] = {field_: tol}
        if mode == "open_loop":
            e.update(verdict="unverified", evidence=[{"source": "commanded", "closed_loop": False}])
            return [e]
        good = reading == target if tol is None else abs(reading - target) <= tol
        e.update(verdict="verified" if good else "contradicted",
                 evidence=[{"source": "odometry", "closed_loop": True, "measured": {field_: reading}}])
        return [e]

    async def run(self, a: Action) -> None:
        a.state = "running"
        self.emit("action.state", {"action_key": a.key, "state": "running"})
        loop = None
        if a.cap_id in ("move", "turn"):
            values = {"vx": 1.0} if a.cap_id == "move" else {"wz": 1.0}
            duration = (
                float(a.args.get("distance_m", 0.5)) if a.cap_id == "move" else float(a.args.get("angle_deg", 90)) / 180
            )
            loop = asyncio.create_task(self.locomotion(a, values))
        else:
            duration = 0.3
            self.drive("discrete", "posture", {"target": a.cap_id}, True)
        try:
            await asyncio.wait_for(a.cancel.wait(), duration)
            self.end(a, "canceled", a.code or "brain_cancel", [])
        except asyncio.TimeoutError:
            self.end(a, "succeeded", "completed", self.effect(a))
        if loop is not None and "no_halt_on_cancel" not in self.bugs:
            await loop

    def end(self, a: Action, state: str, code: str, effects: list[dict[str, Any]]) -> None:
        if a.ended:
            return
        a.state, a.code, a.halted, a.result, a.finished_at = state, code, True, {"effects": effects}, wall()
        self.emit("action.end", {"action_key": a.key, "capability_id": a.cap_id, "state": state, "code": code,
                                 "halted": True, "result": a.result, "message": ""})
        self.changed()

    def invalid(self, c: dict[str, Any], args: dict[str, Any]) -> str:
        schema = c["input_schema"]
        for name in schema.get("required", []):
            if name not in args:
                return f"缺少 {name}"
        for name, value in args.items():
            prop = schema["properties"].get(name)
            if prop is None:
                return f"不认识的参数 {name}"
            if "enum" in prop and value not in prop["enum"]:
                return f"{name} 不在 {prop['enum']} 里"
            if prop.get("type") == "number":
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    return f"{name} 应该是数"
                if not prop.get("minimum", value) <= value <= prop.get("maximum", value):
                    return f"{name} 超出范围"
        return ""

    def submit(self, p: Peer, cid: Any, args: dict[str, Any]) -> None:
        key, cap_id, body = args.get("action_key"), args.get("capability_id"), args.get("args") or {}
        if key in self.actions:
            a = self.actions[key]
            if (a.cap_id, a.args, a.epoch) != (cap_id, body, args.get("epoch")):
                return p.reply(cid, False, "action_key_reused")
            return p.reply(cid, action_key=key, state=a.state)
        if self.latch["latched"]:
            return p.reply(cid, False, "stop_latched")
        if p is not self.holder:
            return p.reply(cid, False, "not_lease_holder")
        if args.get("epoch") != self.epoch:
            return p.reply(cid, False, "stale_epoch")
        if not self.lease_held():
            return p.reply(cid, False, "stale_lease")
        c = next((c for c in self.caps if c["capability_id"] == cap_id), None)
        if c is None:
            return p.reply(cid, False, "unsupported_capability")
        if not c["available"]:
            return p.reply(cid, False, "unavailable", c.get("unavailable_reason", ""))
        if not self.owned:
            return p.reply(cid, False, "blocked", "控制权不在大脑", blockers=["remote_control"])
        bad = self.invalid(c, body)
        if bad:
            return p.reply(cid, False, "invalid_args", bad)
        if self.active():
            return p.reply(cid, False, "busy")
        a = Action(key, cap_id, self.epoch, body)
        self.actions[key] = a
        asyncio.create_task(self.run(a))
        self.changed()
        p.reply(cid, action_key=key, state="accepted")

    # ---- 本体契约 ----

    async def body(self, p: Peer, name: str, cid: Any, args: dict[str, Any]) -> None:
        if name == "status":
            if "status_renews" in self.bugs and p is self.holder and self.lease_held():
                self.lease_until = time.monotonic() + self.ttl
            return p.reply(cid, **self.state())
        if name == "lease.acquire":
            if self.latch["latched"]:
                return p.reply(cid, False, "stop_latched")
            if self.lease_held() and self.holder is not p:
                return p.reply(cid, False, "lease_held")
            self.holder, self.lease_until = p, time.monotonic() + self.ttl
            self.new_epoch()
            self.changed()
            return p.reply(cid, epoch=self.epoch, ttl_s=self.ttl)
        if name == "lease.renew":
            if p is not self.holder:
                return p.reply(cid, False, "not_lease_holder")
            if args.get("epoch") != self.epoch:
                return p.reply(cid, False, "stale_epoch")
            if not self.lease_held():
                return p.reply(cid, False, "stale_lease")
            self.lease_until = time.monotonic() + self.ttl
            return p.reply(cid, remaining_s=self.ttl)
        if name == "lease.release":
            if p is not self.holder:
                return p.reply(cid, False, "not_lease_holder")
            if args.get("epoch") != self.epoch:
                return p.reply(cid, False, "stale_epoch")
            self.lease_lost("released")
            return p.reply(cid)
        if name == "action.submit":
            return self.submit(p, cid, args)
        if name == "action.cancel":
            if p is not self.holder:
                return p.reply(cid, False, "not_lease_holder")
            a = self.actions.get(args.get("action_key"))
            if a is None:
                return p.reply(cid, False, "bad_request", "没有这个动作")
            if not a.ended:
                a.state, a.canceled_at = "canceling", time.monotonic()
                a.cancel.set()
            return p.reply(cid, action_key=a.key, state=a.state)
        if name == "action.get":
            a = self.actions.get(args.get("action_key"))
            return p.reply(cid, **a.record()) if a else p.reply(cid, False, "bad_request", "没有这个动作")
        if name == "actions.list":
            if "status_renews" in self.bugs and p is self.holder and self.lease_held():
                self.lease_until = time.monotonic() + self.ttl
            return p.reply(cid, actions=[a.record() for a in self.actions.values()])
        if name == "stop":
            return p.reply(cid, **await self.stop(str(args.get("reason", ""))))
        if name == "camera.views":
            return p.reply(cid, views=[])
        if name == "location.get":   # 这台假的没接导航的地名：照实答不知道，带原因
            if "location_no_reason" in self.bugs:
                return p.reply(cid, known=False, places=[])
            return p.reply(cid, known=False, reason="没有地图", places=[])
        if name == "unlock" and "unlock_on_bus" in self.bugs:
            self.latch = {"latched": False, "reason": None, "since": None}
            self.changed()
            return p.reply(cid)
        p.reply(cid, False, "unsupported", f"不认识的指令 {name}")

    # ---- 测试口 ----

    SUPPORTS = ["driver.mark", "driver.since", "control.set", "capability.set", "effects.set", "node.publish",
                "driver.fail_safe_stop", "storage.stall", "sources.list", "source.hang"]

    async def test(self, p: Peer, name: str, cid: Any, args: dict[str, Any]) -> None:
        if name == "driver.mark":
            return p.reply(cid, mark=len(self.driver))
        if name == "driver.since":
            return p.reply(cid, commands=self.driver[int(args.get("mark", 0)):])
        if name == "control.set":
            self.owned = bool(args.get("owned"))
            if not self.owned:  # 被抢回控制：作废 epoch、取消动作、停运动来源，不锁存（S-7）
                self.new_epoch()
                self.holder = None
                for a in self.active():
                    a.code = "ownership_lost"
                    a.cancel.set()
            self.changed()
            return p.reply(cid)
        if name == "capability.set":
            for c in self.caps:
                if c["capability_id"] == args.get("capability_id"):
                    c["available"] = bool(args.get("available"))
                    c.pop("unavailable_reason", None)
                    if not c["available"]:
                        c["unavailable_reason"] = args.get("reason") or "test"
            self.emit("capabilities.changed", {"capabilities": json.loads(json.dumps(self.caps))})
            return p.reply(cid)
        if name == "effects.set":
            self.effects = (args.get("mode", "normal"), float(args.get("scale", 1.0)))
            return p.reply(cid)
        if name == "node.publish":
            asyncio.create_task(self.node(float(args.get("rate_hz", 100)), float(args.get("duration_s", 1))))
            return p.reply(cid)
        if name == "driver.fail_safe_stop":
            self.fail_safe_stop = bool(args.get("fail"))
            return p.reply(cid)
        if name == "storage.stall":
            self.stall = bool(args.get("stall"))
            return p.reply(cid)
        if name == "sources.list":
            return p.reply(cid, sources=list(self.moving))
        if name == "source.hang":
            (self.hung.add if args.get("hang") else self.hung.discard)(args.get("source"))
            return p.reply(cid)
        p.reply(cid, False, "unsupported", f"不认识的指令 {name}")

    # ---- 连接 ----

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, test: bool) -> None:
        p = Peer(self, reader, writer)
        if test:
            hello = {"protocol": 1, "contract": "bodytest/1", "supports": self.SUPPORTS, "nodes": ["planner"]}
            if self.nodes != "some":        # 没有功能节点的 runtime：声明了（空表）或者没声明
                hello["supports"] = [s for s in self.SUPPORTS if s != "node.publish"]
                hello.pop("nodes")
                if self.nodes == "none":
                    hello["nodes"] = []
        else:
            self.peers.add(p)
            hello = {"protocol": 1, "contract": "body/1", "state": self.state(),
                     "capabilities": json.loads(json.dumps(self.caps))}
        p.send({"v": 1, "type": "hello", "seq": self.seq if not test else 0, "stamp_ns": time.monotonic_ns(),
                "clock_domain": "monotonic", "data": hello})
        try:
            while not p.closed and (line := await reader.readline()):
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("type") != "cmd":
                    continue
                handler = self.test if test else self.body
                args = msg.get("args") if isinstance(msg.get("args"), dict) else {}
                if msg.get("name") == "stop":  # 停止不排在别的请求后面（S-4）
                    asyncio.create_task(handler(p, msg["name"], msg.get("id"), args))
                else:
                    await handler(p, str(msg.get("name")), msg.get("id"), args)
        except (ConnectionError, OSError):
            pass
        finally:
            p.closed = True
            self.peers.discard(p)
            if p is self.holder:
                self.lease_lost("holder_disconnected")

    async def operator(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """操作员入口：先落盘、再生效（S-6）；还有运动来源在动就拒绝。"""
        if (await reader.readline()).strip() == b"unlock":
            if any(self.moving.values()):
                writer.write(b"refused: moving\n")
            else:
                unlocked = {"latched": False, "reason": None, "since": None}
                if "latch_not_persisted" not in self.bugs:
                    self.state_file.write_text(json.dumps(unlocked))
                self.latch = unlocked
                self.changed()
                writer.write(b"ok\n")
        await writer.drain()
        writer.close()


async def main_async(args: argparse.Namespace) -> None:
    rt = Runtime(Path(args.state), args.ttl, set(args.bug), args.nodes)
    for path in (args.socket, args.test_socket, args.operator_socket):
        if path and os.path.exists(path):
            os.unlink(path)
    servers = [await asyncio.start_unix_server(lambda r, w: rt.serve(r, w, False), args.socket),
               await asyncio.start_unix_server(lambda r, w: rt.serve(r, w, True), args.test_socket)]
    if args.operator_socket:
        servers.append(await asyncio.start_unix_server(rt.operator, args.operator_socket))
    asyncio.create_task(rt.watch())
    await asyncio.Event().wait()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket")
    ap.add_argument("--test-socket")
    ap.add_argument("--operator-socket")
    ap.add_argument("--state")
    ap.add_argument("--ttl", type=float, default=1.0)
    ap.add_argument("--bug", action="append", default=[], choices=sorted(BUGS))
    ap.add_argument("--nodes", default="some", choices=["some", "none", "unstated"],
                    help="有假功能节点 / 声明一个都没接 / 没接也没声明")
    ap.add_argument("--reset", action="store_true")
    ap.add_argument("--unlock", action="store_true")
    args = ap.parse_args()
    if args.reset:
        Path(args.state).write_text(json.dumps({"latched": False, "reason": None, "since": None}))
        return 0
    if args.unlock:
        s = socket.socket(socket.AF_UNIX)
        s.connect(args.operator_socket)
        s.sendall(b"unlock\n")
        answer = s.makefile().readline().strip()
        print(answer)
        return 0 if answer == "ok" else 1
    try:
        asyncio.run(main_async(args))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
