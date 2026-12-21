"""一致性执行器的骨架：测试配置、起停 runtime、按契约的 schema 校验、用例共用的操作。

测试配置由 runtime 作者写（TOML），字段见 deploy/README.md「一致性用例」。
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from omni_agent.conformance.client import Closed, Conn, brief, data, ok


class Fail(Exception):
    pass


class Skip(Exception):
    pass


def check(cond: Any, message: str) -> None:
    if not cond:
        raise Fail(message)


# ---- 测试配置 ----

@dataclass(frozen=True)
class Expect:
    total: int
    skip: frozenset[str]
    na: frozenset[str]


def expectations(raw: dict[str, Any]) -> Expect | None:
    if "expect" not in raw:
        return None
    section = raw["expect"]
    if not isinstance(section, dict) or set(section) - {"total", "skip", "na"}:
        raise ValueError("[expect] 只接受 total、skip、na")
    total = section.get("total")
    if type(total) is not int or total <= 0:
        raise ValueError("[expect] total 必须是正整数")

    def ids(key: str) -> frozenset[str]:
        values = section.get(key, [])
        if (not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values)
                or len(set(values)) != len(values)):
            raise ValueError(f"[expect] {key} 要写不重复的用例编号列表")
        return frozenset(values)

    skip, na = ids("skip"), ids("na")
    if skip & na:
        raise ValueError("[expect] skip 和 na 不能包含相同用例")
    return Expect(total, skip, na)


@dataclass
class ActionSpec:
    capability_id: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass
class Profile:
    base: Path                          # 测试配置所在目录：相对路径、命令的工作目录都按它
    socket: str
    test_socket: str = ""
    x_commands: list[str] = field(default_factory=list)
    start: list[str] = field(default_factory=list)
    reset: list[str] = field(default_factory=list)
    unlock: list[str] = field(default_factory=list)
    ready_timeout_s: float = 30.0
    stop_receipt_s: float = 2.0         # 停止回执最迟多久到（S-3 各步时限之和）
    settle_s: float = 0.5               # 看假驱动还有没有命令的窗口
    lease_margin_s: float = 1.0         # 租约到期后多久之内要看到处理结果
    backlog_mb: float = 8.0             # EN-3：积压到这么多还没断开就算不通过
    short: ActionSpec | None = None     # 一下就做完的动作
    long: ActionSpec | None = None      # 运动动作，要比租约长（SC-4）
    skip: list[str] = field(default_factory=list)   # BC-7、SC-5 不跑的能力
    expect: Expect | None = None

    @property
    def managed(self) -> bool:
        return bool(self.start)


_SECTIONS = {
    "": {"socket", "test_socket", "x_commands", "process", "limits", "actions", "expect"},
    "process": {"start", "reset", "unlock", "ready_timeout_s"},
    "limits": {"stop_receipt_s", "settle_s", "lease_margin_s", "backlog_mb"},
    "actions": {"short", "long", "skip"},
}


def load_profile(path: Path) -> Profile:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    for section, keys in _SECTIONS.items():
        table = raw.get(section, {}) if section else raw
        unknown = sorted(set(table) - keys)
        if unknown:
            raise ValueError(f"测试配置 {path} 的 [{section or '顶层'}] 不认识：{', '.join(unknown)}")
    base = path.resolve().parent
    if not raw.get("socket"):
        raise ValueError(f"测试配置 {path} 要写 socket（本体契约的套接字）")

    def where(p: str) -> str:
        return str(base / p) if p else ""

    def spec(name: str) -> ActionSpec | None:
        v = raw.get("actions", {}).get(name)
        if v is None:
            return None
        if not isinstance(v, dict) or "capability_id" not in v:
            raise ValueError(f"[actions] {name} 要写 capability_id（和 args）")
        return ActionSpec(v["capability_id"], dict(v.get("args", {})))

    proc, lim, acts = raw.get("process", {}), raw.get("limits", {}), raw.get("actions", {})
    return Profile(base=base, socket=where(raw["socket"]), test_socket=where(raw.get("test_socket", "")),
                   x_commands=list(raw.get("x_commands", [])), start=list(proc.get("start", [])),
                   reset=list(proc.get("reset", [])), unlock=list(proc.get("unlock", [])),
                   ready_timeout_s=float(proc.get("ready_timeout_s", 30)),
                   stop_receipt_s=float(lim.get("stop_receipt_s", 2)), settle_s=float(lim.get("settle_s", 0.5)),
                   lease_margin_s=float(lim.get("lease_margin_s", 1)), backlog_mb=float(lim.get("backlog_mb", 8)),
                   short=spec("short"), long=spec("long"), skip=list(acts.get("skip", [])), expect=expectations(raw))


# ---- 契约的 schema ----

def contracts_dir() -> Path:
    here = Path(__file__).resolve()
    for root in (here.parents[1] / "contracts", here.parents[3] / "contracts"):  # 装好的包里 / 仓库里
        if (root / "body/schema/body.json").is_file():
            return root
    raise FileNotFoundError("找不到契约的 schema（contracts/body/schema/body.json）")


class Schemas:
    def __init__(self) -> None:
        try:
            from jsonschema import Draft202012Validator
            from referencing import Registry, Resource
        except ImportError:
            raise SystemExit("请安装 python3-jsonschema (>= 4.18) 或 spacemit-omni-agent[conformance]") from None
        root = contracts_dir()
        self._validator = Draft202012Validator
        self.registry = Registry().with_resources(
            (p.as_uri(), Resource.from_contents(json.loads(p.read_text(encoding="utf-8"))))
            for p in root.rglob("*.json"))
        self.uris = {"body": (root / "body/schema/body.json").as_uri(),
                     "judge": (root / "judge/schema/judge.json").as_uri(),
                     "envelope": (root / "envelope/envelope.json").as_uri()}

    def errors(self, schema: str, pointer: str, instance: Any) -> list[str]:
        v = self._validator({"$ref": f"{self.uris[schema]}#{pointer}"}, registry=self.registry)
        return [f"{'/'.join(map(str, e.absolute_path)) or '（根）'}：{e.message}" for e in v.iter_errors(instance)][:5]


# ---- 起停 runtime ----

class Target:
    """被测的 runtime。配了 [process] start 就由执行器起停：每条用例前复位、重起；没配就连已经在跑的。"""

    def __init__(self, profile: Profile, log_dir: Path) -> None:
        self.p = profile
        self.log_dir = log_dir
        self.proc: asyncio.subprocess.Process | None = None
        self.supports: set[str] | None = None   # 测试口实现了的指令；None = 没配测试口
        self.nodes: list[str] | None = None     # 测试口声明的功能节点；空表 = 声明一个都没接，None = 没声明
        self.label = "start"

    async def _run(self, cmd: list[str], what: str) -> None:
        proc = await asyncio.create_subprocess_exec(*cmd, cwd=self.p.base, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.STDOUT)
        out, _ = await asyncio.wait_for(proc.communicate(), 60)
        if proc.returncode:
            raise Skip(f"{what}命令退出码 {proc.returncode}：{out.decode('utf-8', 'replace').strip()[-300:]}")

    async def _start(self) -> None:
        log = open(self.log_dir / f"{self.label}.log", "ab")
        self.proc = await asyncio.create_subprocess_exec(*self.p.start, cwd=self.p.base, stdout=log, stderr=log,
                                                         start_new_session=True)
        log.close()
        await self._wait_ready()

    async def _wait_ready(self) -> None:
        deadline = time.monotonic() + self.p.ready_timeout_s
        last: Exception | None = None
        for path in [self.p.socket] + ([self.p.test_socket] if self.p.test_socket else []):
            while True:
                if self.proc is not None and self.proc.returncode is not None:
                    raise Skip(
                        f"runtime 启动后退出了（退出码 {self.proc.returncode}），日志 {self.log_dir / self.label}.log"
                    )
                try:
                    conn = await Conn.open(path, timeout=1.0)
                    if path == self.p.test_socket:
                        data = conn.hello.get("data", {})
                        self.supports = set(data.get("supports", []))
                        self.nodes = list(data["nodes"]) if isinstance(data.get("nodes"), list) else None
                    await conn.close()
                    break
                except (OSError, Closed, asyncio.TimeoutError) as e:
                    last = e
                if time.monotonic() > deadline:
                    raise Skip(f"{self.p.ready_timeout_s} s 内连不上 {path}：{last}")
                await asyncio.sleep(0.1)

    async def kill(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None or proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            await asyncio.wait_for(proc.wait(), 5)
        except asyncio.TimeoutError:
            os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
        except ProcessLookupError:
            pass

    async def fresh(self, label: str) -> None:
        """回到干净的状态：没锁存、控制权在大脑、没人持有租约。"""
        self.label = label
        if self.p.managed:
            await self.kill()
            if self.p.reset:
                await self._run(self.p.reset, "复位")
            await self._start()
            return
        await self._wait_ready()
        conn = await Conn.open(self.p.socket)
        try:
            state = data(await conn.cmd("status"))
            if state.get("latch", {}).get("latched"):
                if not self.p.unlock:
                    raise Skip("runtime 锁存着，测试配置没写 [process] unlock（或者让执行器起停它：[process] start）")
                await self._run(self.p.unlock, "解锁")
            if state.get("owned") is False:
                if not self.supports or "control.set" not in self.supports:
                    raise Skip("控制权不在大脑，测试口又没有 control.set")
                test = await Conn.open(self.p.test_socket)
                await test.cmd("control.set", {"owned": True, "reason": "conformance"})
                await test.close()
        finally:
            await conn.close()

    async def restart(self) -> None:
        """不复位地重起（SC-3：落盘的锁存要还在）。"""
        if not self.p.managed:
            raise Skip("要执行器起停 runtime：测试配置里写 [process] start")
        await self.kill()
        await self._start()


# ---- 用例共用的操作 ----

@dataclass
class Holder:
    conn: Conn
    epoch: str
    ttl_s: float
    renewer: asyncio.Task[None] | None = None

    def stop_renewing(self) -> None:
        if self.renewer is not None:
            self.renewer.cancel()
            self.renewer = None


class Context:
    def __init__(self, target: Target, schemas: Schemas) -> None:
        self.target = target
        self.p = target.p
        self.schemas = schemas
        self.conns: list[Conn] = []
        self.tasks: list[asyncio.Task[Any]] = []
        self.keys = 0
        self._test: Conn | None = None

    async def fresh(self, label: str) -> None:
        await self.cleanup()
        await self.target.fresh(label)

    async def cleanup(self) -> None:
        for t in self.tasks:
            t.cancel()
        self.tasks.clear()
        for c in self.conns:
            await c.close()
        self.conns.clear()
        self._test = None

    async def open(self) -> Conn:
        conn = await Conn.open(self.p.socket)
        self.conns.append(conn)
        return conn

    def key(self) -> str:
        self.keys += 1
        return f"cf-{os.getpid()}-{time.monotonic_ns()}-{self.keys}"

    # 状态、租约

    async def status(self, conn: Conn) -> dict[str, Any]:
        r = await conn.cmd("status")
        check(ok(r), f"status 失败：{brief(r)}")
        return data(r)

    async def holder(self, renew: bool = True) -> Holder:
        conn = await self.open()
        r = await conn.cmd("lease.acquire")
        check(ok(r), f"lease.acquire 失败：{brief(r)}")
        h = Holder(conn, data(r)["epoch"], float(data(r)["ttl_s"]))
        if renew:
            h.renewer = asyncio.create_task(self._renew(h))
            self.tasks.append(h.renewer)
        return h

    async def _renew(self, h: Holder) -> None:
        while True:
            await asyncio.sleep(h.ttl_s / 4)
            try:
                await h.conn.cmd("lease.renew", {"epoch": h.epoch}, timeout=h.ttl_s)
            except (TimeoutError, Closed):
                return

    # 能力和动作

    def caps(self, conn: Conn) -> list[dict[str, Any]]:
        return [c for c in conn.hello.get("data", {}).get("capabilities", []) if isinstance(c, dict)]

    def action(self, conn: Conn, which: str) -> ActionSpec:
        """测试配置里写了就用它；没写从能力描述符里挑：short 挑姿态类，long 挑走一段、参数取最大。"""
        spec = getattr(self.p, which)
        if spec is not None:
            return spec
        motions = [c for c in self.caps(conn) if c.get("kind") == "motion" and c.get("available")
                   and c.get("risk_class") == "normal" and c["capability_id"] not in self.p.skip]
        if not motions:
            raise Skip("没有可用的 normal 运动能力；在测试配置 [actions] 里指定")
        order = (("posture.", "gesture."), ("motion.move_relative", "motion.rotate_relative"))[which == "long"]
        cap = next((c for prefix in order for c in motions if str(c.get("standard_id", "")).startswith(prefix)),
                   motions[0])
        return ActionSpec(cap["capability_id"], default_args(cap, biggest=which == "long"))

    def descriptor(self, conn: Conn, cap_id: str) -> dict[str, Any]:
        return next((c for c in self.caps(conn) if c.get("capability_id") == cap_id), {})

    async def submit(self, h: Holder, spec: ActionSpec, key: str | None = None,
                     epoch: str | None = None) -> tuple[str, dict[str, Any]]:
        key = key or self.key()
        r = await h.conn.cmd("action.submit", {"action_key": key, "capability_id": spec.capability_id,
                                               "epoch": epoch or h.epoch, "args": spec.args})
        return key, r

    async def start(self, h: Holder, spec: ActionSpec) -> str:
        """提交一个动作并等它跑起来（或者已经结束）。"""
        mark = h.conn.mark()
        key, r = await self.submit(h, spec)
        check(ok(r), f"提交 {spec.capability_id} 被拒：{brief(r)}")
        ev = await h.conn.wait_event(lambda e: e.get("data", {}).get("action_key") == key and (
            e.get("name") == "action.end" or e.get("data", {}).get("state") == "running"), 5, since=mark)
        check(ev is not None, f"{spec.capability_id} 提交后 5 s 内既没有 running 也没有结束")
        return key

    async def wait_end(self, conn: Conn, key: str, timeout: float) -> dict[str, Any]:
        ev = await conn.wait_event(lambda e: e.get("name") == "action.end"
                                   and e.get("data", {}).get("action_key") == key, timeout)
        check(ev is not None, f"动作 {key} {timeout:.1f} s 内没收到 action.end")
        errs = self.schemas.errors("body", "/$defs/event_data/action.end", ev["data"])
        check(not errs, f"action.end 不符合 schema：{errs}")
        return ev["data"]

    def max_s(self, conn: Conn, spec: ActionSpec) -> float:
        return float(self.descriptor(conn, spec.capability_id).get("max_duration_s", 30)) + 5

    async def stop(self, reason: str = "conformance") -> tuple[dict[str, Any], float]:
        """经单独一条停止连接发 stop（S-4），返回 (回执, 用了几秒)。"""
        conn = await self.open()
        t0 = time.monotonic()
        r = await conn.cmd("stop", {"reason": reason}, timeout=max(10.0, self.p.stop_receipt_s * 3))
        took = time.monotonic() - t0
        check(ok(r), f"stop 失败：{brief(r)}")
        errs = self.schemas.errors("body", "/$defs/reply_data/stop", data(r))
        check(not errs, f"stop 回执不符合 schema：{errs}")
        return data(r), took

    # 测试口

    async def test(self, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._test is None:
            self._test = await Conn.open(self.p.test_socket)
            self.conns.append(self._test)
        r = await self._test.cmd(name, args or {})
        check(ok(r), f"测试口 {name} 失败：{brief(r)}")
        return data(r)

    async def mark(self) -> Any:
        return (await self.test("driver.mark"))["mark"]

    async def moving_since(self, mark: Any) -> list[dict[str, Any]]:
        return [c for c in (await self.test("driver.since", {"mark": mark})).get("commands", []) if c.get("moving")]

    async def settle(self) -> None:
        await asyncio.sleep(self.p.settle_s)


def default_args(cap: dict[str, Any], biggest: bool = False) -> dict[str, Any]:
    """按 input_schema 凑一组合法参数：有默认值用默认值，枚举取第一个；biggest 时数值取最大。"""
    schema = cap.get("input_schema", {})
    props = schema.get("properties", {})
    out: dict[str, Any] = {}
    for name in set(schema.get("required", [])) | (
        {n for n, p in props.items() if "maximum" in p} if biggest else set()
    ):
        prop = props.get(name, {})
        if biggest and "maximum" in prop:
            out[name] = prop["maximum"]
        elif "default" in prop:
            out[name] = prop["default"]
        elif prop.get("enum"):
            out[name] = prop["enum"][0]
        elif prop.get("type") in ("number", "integer"):
            out[name] = prop.get("minimum", 1)
        else:
            out[name] = "x"
    return out
