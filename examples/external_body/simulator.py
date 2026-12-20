"""Try an installed Omni Agent with a virtual robot. Python 3.11+, no robot or model.

Only the body/1 subset needed for this exercise. Timers simulate motion, the latch is
in memory and no hardware is opened. Never wire this example to a real actuator.
"""

import asyncio
import json
import secrets
import signal
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

TTL = 2.0
MOVE = {
    "capability_id": "move", "standard_id": "motion.move_relative", "version": "1",
    "kind": "motion", "title": "模拟前进", "description": "在虚拟直线上前进", "risk_class": "normal",
    "input_schema": {"type": "object", "required": ["direction"], "properties": {
        "direction": {"enum": ["forward"]},
        "distance_m": {"type": "number", "minimum": 0.1, "maximum": 2, "default": 1.0},
    }},
    "expected_effects": ["relative_distance_reached"], "resumable": False, "max_duration_s": 10, "available": True,
}


def now():
    return datetime.now(timezone.utc).isoformat()


def send(peer, **fields):
    peer.write(json.dumps({"v": 1, **fields}).encode() + b"\n")


class SimBody:
    """One virtual axis, one lease holder and an independent connection for stop."""

    def __init__(self):
        self.peers = set()
        self.seq = 0
        self.boot = self.epoch = secrets.token_hex(8)
        self.owner = None
        self.deadline = 0.0
        self.latch = {"latched": False, "reason": None, "since": None}
        self.actions = {}
        self.active = None
        self.position = 0.0
        self.start = self.target = 0.0

    def state(self):
        return {
            "contract": "body/1", "robot_id": "simulator", "boot": self.boot, "epoch": self.epoch,
            "lease": {"held": self.owner is not None, "remaining_s": max(0.0, self.deadline - time.monotonic())},
            "latch": self.latch, "owned": True, "ownership_reason": None, "ready": True, "issues": [],
            "motion_ready": not self.latch["latched"], "blockers": ["latched"] if self.latch["latched"] else [],
            "stopped": self.active is None, "active_actions": [self.active] if self.active else [],
        }

    def emit(self, name, data):
        self.seq += 1
        for peer in self.peers:
            send(peer, type="event", name=name, seq=self.seq, stamp_ns=time.monotonic_ns(),
                 clock_domain="monotonic", data=data)

    def finish(self, code):
        if not self.active:
            return
        action = self.actions[self.active]
        self.active = None
        effects = []
        if code == "completed":
            effects.append({"effect": "relative_distance_reached", "target": {"distance_m": self.target},
                            "tolerance": {"distance_m": 0.01}, "verdict": "verified",
                            "evidence": [{"source": "simulator", "closed_loop": True,
                                          "measured": {"distance_m": self.position - self.start}}]})
        action.update(state="succeeded" if effects else "canceled", code=code, halted=True,
                      result={"effects": effects}, finished_at=now())
        self.emit("action.end", action)
        self.emit("state.changed", self.state())
        print(f"[模拟本体] {action['state']} halted={action['halted']}  位置 {self.position:.2f} m", flush=True)

    def revoke(self, reason):
        self.owner, self.deadline, self.epoch = None, 0.0, secrets.token_hex(8)
        if self.active or reason == "stop":
            self.latch = {"latched": True, "reason": reason, "since": now()}
        if self.active:
            self.finish(reason)
        else:
            self.emit("state.changed", self.state())

    def expire(self):
        if self.owner and time.monotonic() >= self.deadline:
            self.revoke("lease_expired")

    async def tick(self):
        while True:
            await asyncio.sleep(0.05)
            self.expire()
            if self.active:
                action = self.actions[self.active]
                if action["state"] == "accepted":
                    action["state"] = "running"
                    self.emit("action.state", {"action_key": self.active, "state": "running"})
                    print(f"[模拟本体] running  前进 {self.target:g} m", flush=True)
                self.position = min(self.start + self.target, self.position + 0.025)
                if self.position >= self.start + self.target:
                    self.finish("completed")

    def command(self, peer, name, args):
        self.expire()
        key = args.get("action_key")
        if name.startswith("action.") and (not isinstance(key, str) or not key):
            return "bad_request", {}
        if name == "status":
            return "ok", self.state()
        if name == "camera.views":
            return "ok", {"views": []}
        if name == "stop":
            self.revoke("stop")
            return "ok", {"latched": True, "persisted": False, "stopped": True, "epoch": self.epoch, "failures": []}
        if name == "action.get":
            return ("ok", self.actions[key]) if key in self.actions else ("bad_request", {})
        if name == "actions.list":
            return "ok", {"actions": list(self.actions.values())}
        if name == "lease.acquire":
            if self.latch["latched"]:
                return "stop_latched", {}
            if self.owner is not None:
                return "lease_held", {}
            self.owner, self.deadline, self.epoch = peer, time.monotonic() + TTL, secrets.token_hex(8)
            self.emit("state.changed", self.state())
            return "ok", {"epoch": self.epoch, "ttl_s": TTL}
        if peer is not self.owner:
            return "not_lease_holder", {}
        if name == "action.cancel":
            if key not in self.actions:
                return "bad_request", {}
            if key == self.active:
                self.finish("brain_cancel")
            return "ok", {"action_key": key, "state": self.actions[key]["state"]}
        if name not in ("lease.renew", "lease.release", "action.submit"):
            return "unsupported", {}
        if args.get("epoch") != self.epoch:
            return "stale_epoch", {}
        if name == "lease.renew":
            self.deadline = time.monotonic() + TTL
            return "ok", {"remaining_s": TTL}
        if name == "lease.release":
            self.revoke("lease_expired")
            return "ok", {}
        return self.submit(key, args)

    def submit(self, key, args):
        if args.get("capability_id") != MOVE["capability_id"]:
            return "unsupported_capability", {}
        params = args.get("args", {})
        if not isinstance(params, dict):
            return "invalid_args", {}
        if key in self.actions:
            old = self.actions[key]
            if params != old["args"] or args["epoch"] != old["epoch"]:
                return "action_key_reused", {}
            return "ok", {"action_key": key, "state": old["state"]}
        if self.active:
            return "busy", {}
        distance = params.get("distance_m", 1.0)
        if (params.get("direction") != "forward" or type(distance) not in (float, int)
                or params.keys() - {"direction", "distance_m"}
                or not 0.1 <= distance <= 2):
            return "invalid_args", {}
        self.active, self.start, self.target = key, self.position, distance
        self.actions[key] = dict(args, state="accepted", accepted_at=now(), finished_at=None,
                                 code=None, result=None, halted=None, message="")
        self.emit("state.changed", self.state())
        return "ok", {"action_key": key, "state": "accepted"}

    async def serve(self, reader, peer):
        self.peers.add(peer)
        try:
            send(peer, type="hello", seq=self.seq, stamp_ns=time.monotonic_ns(), clock_domain="monotonic",
                 data={"protocol": 1, "contract": "body/1", "state": self.state(), "capabilities": [MOVE]})
            while line := await reader.readline():
                msg = json.loads(line)
                if (not isinstance(msg, dict) or msg.get("v") != 1 or msg.get("type") != "cmd"
                        or not isinstance(msg.get("name"), str) or not isinstance(msg.get("args", {}), dict)
                        or not msg.get("id")):
                    break
                code, data = self.command(peer, msg["name"], msg.get("args", {}))
                send(peer, type="reply", id=msg["id"], ok=code == "ok", code=code, message="", data=data)
                await peer.drain()
        except (ConnectionError, ValueError):
            pass
        finally:
            self.peers.remove(peer)
            if self.owner is peer:
                self.revoke("lease_expired")
            peer.close()


@asynccontextmanager
async def simulate(socket):
    body = SimBody()
    async with await asyncio.start_unix_server(body.serve, socket):
        clock = asyncio.create_task(body.tick())
        try:
            yield body
        finally:
            clock.cancel()
            await asyncio.gather(clock, return_exceptions=True)


async def close(proc):
    if proc is not None and proc.returncode is None:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), 4)
        except TimeoutError:
            proc.kill()
            await proc.wait()


async def demo(root):
    # Generate a private configuration. Never read a site file or connect to a configured robot.
    site = root / "demo.toml"
    site.write_text(f'''interaction = "text"
stop_sources = ["estop"]  # simulated only
[runtime]
socket = "{root}/body.sock"
[core.fast.judge_labels]
stop = "停下"
none = "以上都不是"
"body:move" = "往前走"
''', encoding="utf-8")
    agent = [sys.executable, "-m", "omni_agent", "--root", str(root)]
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    async with simulate(root / "body.sock") as body:
        log = root / "core.log"
        with log.open("w") as output:
            core = await asyncio.create_subprocess_exec(*agent, "run", "core", "--config", str(site),
                                                       cwd=root, stderr=output)
        chat = None
        try:
            async with asyncio.timeout(10):
                while not body.owner or not (root / "run/omni-agent/text.sock").is_socket():
                    if core.returncode is not None:
                        raise SystemExit("核心启动失败，请确认当前 Python 已安装 spacemit-omni-agent。")
                    await asyncio.sleep(0.02)
            print(f"已连接模拟本体 body/1，快脑动作 body:move。核心日志 {log}", flush=True)
            print("输入「往前走一米」，完成后输入「往前走两米」并在运行中输入 /stop。", flush=True)
            chat = await asyncio.create_subprocess_exec(*agent, "chat", cwd=root)
            result = await chat.wait()
            return result or core.returncode or 0
        finally:
            await close(chat)
            await close(core)
            if core.returncode:
                print(log.read_text(encoding="utf-8"), file=sys.stderr)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="omni-demo-", dir="/tmp") as folder:
        try:
            sys.exit(asyncio.run(demo(Path(folder))))
        except (KeyboardInterrupt, asyncio.CancelledError):
            sys.exit(130)
