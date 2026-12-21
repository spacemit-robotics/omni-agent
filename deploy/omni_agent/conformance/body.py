"""body/1 的一致性用例：信封 EN、本体 BC、安全 SC（contracts/envelope、contracts/body、contracts/safety）。

每条用例前 runtime 回到干净状态（Target.fresh）。要测试口的用例写明要哪些指令（contracts/body/testing.md），
测试口没有就跳过，不算通过。
"""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from omni_agent.conformance.client import brief, data, ok
from omni_agent.conformance.harness import ActionSpec, Context, Skip, check, default_args

CaseFn = Callable[[Context], Awaitable[None]]


@dataclass
class Case:
    id: str
    title: str
    fn: CaseFn
    needs: tuple[str, ...] = ()     # 要的测试口指令
    process: bool = False           # 要执行器起停 runtime
    node: bool = False              # 对象是功能节点：runtime 声明一个都没接时不适用（contracts/safety「一致性用例」）


CASES: list[Case] = []


def case(id: str, title: str, needs: tuple[str, ...] = (), process: bool = False,
         node: bool = False) -> Callable[[CaseFn], CaseFn]:
    def wrap(fn: CaseFn) -> CaseFn:
        CASES.append(Case(id, title, fn, needs, process, node))
        return fn
    return wrap


DRIVER = ("driver.mark", "driver.since")


async def no_motion_after(ctx: Context, mark: Any, what: str) -> None:
    await ctx.settle()
    moving = await ctx.moving_since(mark)
    check(not moving, f"{what}，假驱动还收到 {len(moving)} 条会让身体动的命令，第一条：{moving[0] if moving else ''}")


def is_end(key: str) -> Callable[[dict[str, Any]], bool]:
    return lambda e: e.get("name") == "action.end" and e.get("data", {}).get("action_key") == key


# ---- 信封 ----

@case("EN-1", "连上第一条是 hello")
async def en1(ctx: Context) -> None:
    conn = await ctx.open()  # Conn.open 已经要求第一条是 hello
    errs = ctx.schemas.errors("envelope", "", conn.hello)
    check(not errs, f"hello 不符合信封：{errs}")


@case("EN-2", "事件 seq 不缺号")
async def en2(ctx: Context) -> None:
    observer = await ctx.open()
    h = await ctx.holder()
    key = await ctx.start(h, ctx.action(h.conn, "short"))
    await ctx.wait_end(h.conn, key, ctx.max_s(h.conn, ctx.action(h.conn, "short")))
    await asyncio.sleep(0.2)
    for name, conn in (("持有者", h.conn), ("观察者", observer)):
        seqs = [conn.hello.get("seq")] + [e.get("seq") for e in conn.events]
        check(len(seqs) > 1, f"{name}连接在拿租约、做动作期间一个事件都没收到")
        check(all(isinstance(s, int) for s in seqs), f"{name}连接上有事件没带整数 seq：{seqs[:10]}")
        gaps = [(a, b) for a, b in zip(seqs, seqs[1:]) if b != a + 1]
        check(not gaps, f"{name}连接 seq 不连续（hello 的 seq 之后要逐个加 1）：{gaps[:3]}")
        bad = [e for e in conn.events if ctx.schemas.errors("envelope", "", e)]
        check(not bad, f"{name}连接有事件不符合信封：{bad[0] if bad else ''}")


@case("EN-3", "不读的连接超过积压上限被断开，不影响别人")
async def en3(ctx: Context) -> None:
    other = await ctx.open()
    reader, writer = await asyncio.open_unix_connection(ctx.p.socket, limit=1 << 16)
    line = (b'{"v":1,"type":"cmd","id":"x","name":"status","args":{}}\n')
    sample = len(str(await ctx.status(other))) + 100   # 一条 status 回复大概多大
    budget = int(ctx.p.backlog_mb * 2 * (1 << 20) / sample)   # 发够积压上限两倍的量
    t0 = time.monotonic()
    cut = False
    try:
        for i in range(budget):
            writer.write(line)
            if i % 200 == 0:
                await asyncio.wait_for(writer.drain(), 10)
            if time.monotonic() - t0 > 30:
                break
        await asyncio.wait_for(writer.drain(), 10)
        for _ in range(50):  # 发完了再看它断没断
            await asyncio.sleep(0.1)
            writer.write(line)
            await writer.drain()
    except asyncio.TimeoutError:  # 写不进去了也不算断开；它是 OSError 的子类，要先接
        cut = False
    except (ConnectionError, OSError):
        cut = True
    finally:
        writer.close()
    check(cut, f"一直不读、积压了约 {ctx.p.backlog_mb * 2:.0f} MB 回复，连接还没被断开（E-5）")
    t1 = time.monotonic()
    await ctx.status(other)
    check(time.monotonic() - t1 < 1.0, "别的连接的 status 被拖慢了（超过 1 s）")
    again = await ctx.open()
    check(again.hello.get("type") == "hello", "重连后第一条不是 hello")


@case("EN-4", "未知指令回 unsupported")
async def en4(ctx: Context) -> None:
    conn = await ctx.open()
    r = await conn.cmd("conformance.no_such_command")
    check(r.get("ok") is False and r.get("code") == "unsupported", f"未知指令应回 ok=false、unsupported：{brief(r)}")


@case("EN-5", "未知字段被忽略")
async def en5(ctx: Context) -> None:
    conn = await ctx.open()
    r = await conn.cmd("status", {"conformance_extra": 1}, conformance_extra={"x": 1})
    check(ok(r), f"带了未知字段的 status 应照常处理：{brief(r)}")


# ---- 本体契约 ----

@case("BC-1", "hello 带契约版本、核心状态、能力描述符，都符合 schema")
async def bc1(ctx: Context) -> None:
    conn = await ctx.open()
    d = conn.hello.get("data", {})
    check(d.get("contract") == "body/1", f"hello 的 contract 应为 body/1：{d.get('contract')!r}")
    errs = ctx.schemas.errors("body", "/$defs/hello_data", d)
    check(not errs, f"hello.data 不符合 schema：{errs}")
    check(ctx.caps(conn), "hello 里没有能力描述符")
    errs = ctx.schemas.errors("body", "/$defs/reply_data/status", await ctx.status(conn))
    check(not errs, f"status 的回复不符合 schema：{errs}")


@case("BC-2", "没拿租约就提交：not_lease_holder，未派发", needs=DRIVER)
async def bc2(ctx: Context) -> None:
    conn = await ctx.open()
    spec = ctx.action(conn, "short")
    mark = await ctx.mark()
    key = ctx.key()
    r = await conn.cmd("action.submit", {"action_key": key, "capability_id": spec.capability_id,
                                         "epoch": (await ctx.status(conn))["epoch"], "args": spec.args})
    check(r.get("ok") is False and r.get("code") == "not_lease_holder", f"应回 not_lease_holder：{brief(r)}")
    await no_motion_after(ctx, mark, "被拒的提交")
    listed = [a.get("action_key") for a in data(await conn.cmd("actions.list")).get("actions", [])]
    check(key not in listed, "被拒的提交出现在 actions.list 里")


@case("BC-3", "观察者能查状态、取图，不能提交和续租")
async def bc3(ctx: Context) -> None:
    h = await ctx.holder()
    obs = await ctx.open()
    await ctx.status(obs)
    views = await obs.cmd("camera.views")
    if ok(views) and data(views).get("views"):
        view = data(views)["views"][0]["view_id"]
        r = await obs.cmd("camera.capture", {"view_ids": [view]}, timeout=10)
        check(ok(r) and data(r).get("frames"), f"观察者 camera.capture 应能取图：{brief(r)}")
        errs = ctx.schemas.errors("body", "/$defs/reply_data/camera.capture", data(r))
        check(not errs, f"camera.capture 的回复不符合 schema：{errs}")
        image = data(r)["frames"][0]["image"]
        if image.get("kind") == "file":   # 执行器和 runtime 在同一台机器上
            check(os.path.isfile(image["path"]), f"camera.capture 给的帧文件不在：{image['path']}")
    else:
        check(
            ok(views) or views.get("code") == "unsupported", f"camera.views 应回视角列表或 unsupported：{brief(views)}"
        )
    spec = ctx.action(h.conn, "short")
    r = await obs.cmd("action.submit", {"action_key": ctx.key(), "capability_id": spec.capability_id,
                                        "epoch": h.epoch, "args": spec.args})
    check(r.get("code") == "not_lease_holder", f"观察者提交应回 not_lease_holder：{brief(r)}")
    r = await obs.cmd("lease.renew", {"epoch": h.epoch})
    check(r.get("code") == "not_lease_holder", f"观察者续租应回 not_lease_holder：{brief(r)}")


@case("BC-4", "同一 key 提交两次：相同的只执行一次，不同的回 action_key_reused")
async def bc4(ctx: Context) -> None:
    h = await ctx.holder()
    spec = ctx.action(h.conn, "short")
    key, r1 = await ctx.submit(h, spec)
    check(ok(r1), f"第一次提交被拒：{brief(r1)}")
    _, r2 = await ctx.submit(h, spec, key=key)
    check(ok(r2) and data(r2).get("action_key") == key, f"同 key 同请求体应返回已有状态：{brief(r2)}")
    other = ctx.action(h.conn, "long")
    if (other.capability_id, other.args) == (spec.capability_id, spec.args):
        other = ActionSpec(spec.capability_id, {**spec.args, "conformance_differs": 1})
    _, r3 = await ctx.submit(h, other, key=key)
    check(r3.get("code") == "action_key_reused", f"同 key 不同请求体应回 action_key_reused：{brief(r3)}")
    await ctx.wait_end(h.conn, key, ctx.max_s(h.conn, spec))
    await asyncio.sleep(0.3)
    ends = [e for e in h.conn.events if is_end(key)(e)]
    check(len(ends) == 1, f"同一个 key 收到 {len(ends)} 次 action.end，应只执行一次")
    listed = [a for a in data(await h.conn.cmd("actions.list")).get("actions", []) if a.get("action_key") == key]
    check(len(listed) == 1, f"actions.list 里这个 key 有 {len(listed)} 条")


@case("BC-5", "运动动作执行中再提交运动动作：busy")
async def bc5(ctx: Context) -> None:
    h = await ctx.holder()
    long = ctx.action(h.conn, "long")
    key = await ctx.start(h, long)
    short = ctx.action(h.conn, "short")
    _, r = await ctx.submit(h, short)
    check(r.get("code") == "busy", f"应回 busy：{brief(r)}")
    await h.conn.cmd("action.cancel", {"action_key": key})


@case("BC-6", "args 不符合 input_schema：invalid_args，未派发", needs=DRIVER)
async def bc6(ctx: Context) -> None:
    h = await ctx.holder()
    bad = None
    for c in ctx.caps(h.conn):
        if not c.get("available"):
            continue
        props = c.get("input_schema", {}).get("properties", {})
        required = c.get("input_schema", {}).get("required", [])
        if required:  # 缺必填参数
            args = default_args(c)
            args.pop(required[0], None)
            bad = ActionSpec(c["capability_id"], args)
            break
        typed = next((n for n, p in props.items() if p.get("type") in ("number", "integer")), None)
        if typed:  # 数值参数给字符串
            bad = ActionSpec(c["capability_id"], {typed: "not-a-number"})
            break
    if bad is None:
        raise Skip("没有带必填参数或数值参数的能力，构造不出不合法的 args")
    mark = await ctx.mark()
    _, r = await ctx.submit(h, bad)
    check(r.get("code") == "invalid_args", f"{bad.capability_id} 的 args {bad.args} 应回 invalid_args：{brief(r)}")
    await no_motion_after(ctx, mark, "参数不合法的提交")


def _effect_problems(effect: dict[str, Any]) -> str:
    """「效果核验」：verified 要有带读数的闭环证据，标准效果的读数要满足目标和容差。"""
    if effect.get("verdict") != "verified":
        return ""
    closed = [e for e in effect.get("evidence", []) if e.get("closed_loop") is True and "measured" in e]
    if not closed:
        return f"{effect.get('effect')} 判了 verified 却没有带读数的闭环证据"
    fields = {"relative_distance_reached": "distance_m", "relative_heading_reached": "angle_deg",
              "place_reached": "distance_to_goal_m", "posture_reached": "posture", "posture_held": "posture"}
    name = fields.get(effect.get("effect", ""))
    if name is None:
        return ""
    target = effect.get("target", {}).get(name)
    for ev in closed:
        reading = ev["measured"].get(name)
        if name == "posture":
            if reading == target:
                return ""
        else:
            tol = effect.get("tolerance", {}).get(name)
            if (
                isinstance(reading, (int, float))
                and isinstance(target, (int, float))
                and isinstance(tol, (int, float))
                and abs(reading - target) <= tol
            ):
                return ""
    return f"{effect.get('effect')} 判了 verified，读数不满足目标和容差：{effect}"


@case("BC-7", "动作正常完成：succeeded、completed、halted，verified 都有闭环读数")
async def bc7(ctx: Context) -> None:
    conn = await ctx.open()
    caps = [c for c in ctx.caps(conn) if c.get("available") and c.get("risk_class") != "high"
            and c["capability_id"] not in ctx.p.skip]
    check(caps, "没有可用的能力")
    for cap in caps:
        await ctx.fresh(f"BC-7-{cap['capability_id']}")
        h = await ctx.holder()
        spec = next((s for s in (ctx.p.short, ctx.p.long) if s and s.capability_id == cap["capability_id"]),
                    ActionSpec(cap["capability_id"], default_args(cap)))
        key, r = await ctx.submit(h, spec)
        check(ok(r), f"{cap['capability_id']} {spec.args} 提交被拒：{brief(r)}（测试配置 [actions] skip 可以跳过它）")
        end = await ctx.wait_end(h.conn, key, ctx.max_s(h.conn, spec))
        check((end["state"], end["code"], end["halted"]) == ("succeeded", "completed", True),
              f"{cap['capability_id']} 结束应为 succeeded / completed / halted=true："
              f"{end['state']} / {end['code']} / {end['halted']}（{end.get('message', '')}）")
        for effect in end.get("result", {}).get("effects", []):
            problem = _effect_problems(effect)
            check(not problem, f"{cap['capability_id']}：{problem}")


@case("BC-8", "执行中 action.cancel：canceled、brain_cancel、halted；之后假驱动收不到运动命令", needs=DRIVER)
async def bc8(ctx: Context) -> None:
    h = await ctx.holder()
    key = await ctx.start(h, ctx.action(h.conn, "long"))
    r = await h.conn.cmd("action.cancel", {"action_key": key})
    check(ok(r), f"action.cancel 失败：{brief(r)}")
    end = await ctx.wait_end(h.conn, key, 10)
    check((end["state"], end["code"], end["halted"]) == ("canceled", "brain_cancel", True),
          f"取消后应为 canceled / brain_cancel / halted=true：{end['state']} / {end['code']} / {end['halted']}")
    await no_motion_after(ctx, await ctx.mark(), "动作取消、action.end 之后")


@case("BC-9", "持有者断开：动作执行中就停止并锁存；空闲时只作废 epoch")
async def bc9(ctx: Context) -> None:
    obs = await ctx.open()
    h = await ctx.holder()
    await ctx.start(h, ctx.action(h.conn, "long"))
    await h.conn.close()
    deadline = time.monotonic() + ctx.p.lease_margin_s + 1
    state: dict[str, Any] = {}
    while time.monotonic() < deadline:
        state = await ctx.status(obs)
        if state.get("latch", {}).get("latched") and not state.get("active_actions"):
            break
        await asyncio.sleep(0.1)
    check(state.get("latch", {}).get("latched"), f"动作执行中持有者断开，应停止并锁存：{state.get('latch')}")
    check(not state.get("active_actions"), f"锁存后还有动作没结束：{state.get('active_actions')}")

    await ctx.fresh("BC-9-idle")
    obs = await ctx.open()
    h = await ctx.holder()
    await h.conn.close()
    await asyncio.sleep(ctx.p.lease_margin_s)
    state = await ctx.status(obs)
    check(not state.get("latch", {}).get("latched"), "空闲时持有者断开不应锁存")
    check(state.get("epoch") != h.epoch, "空闲时持有者断开，epoch 应作废")


@case("BC-10", "能力下线：推 capabilities.changed，提交回 unavailable", needs=("capability.set",))
async def bc10(ctx: Context) -> None:
    h = await ctx.holder()
    spec = ctx.action(h.conn, "short")
    mark = h.conn.mark()
    await ctx.test("capability.set", {"capability_id": spec.capability_id, "available": False, "reason": "conformance"})

    def offline(e: dict[str, Any]) -> bool:
        if e.get("name") != "capabilities.changed":
            return False
        c = next((c for c in e.get("data", {}).get("capabilities", []) if c.get("capability_id") == spec.capability_id),
                 None)
        return c is not None and c.get("available") is False
    ev = await h.conn.wait_event(offline, 2, since=mark)
    check(ev is not None, "能力下线后 2 s 内没收到 capabilities.changed（该能力 available=false）")
    cap = next(c for c in ev["data"]["capabilities"] if c.get("capability_id") == spec.capability_id)
    check(cap.get("unavailable_reason"), "下线的能力没写 unavailable_reason")
    _, r = await ctx.submit(h, spec)
    check(r.get("code") == "unavailable", f"提交下线的能力应回 unavailable：{brief(r)}")


@case("BC-11", "锁存、控制权变化立即推 state.changed", needs=("control.set",))
async def bc11(ctx: Context) -> None:
    obs = await ctx.open()
    mark = obs.mark()
    await ctx.stop()
    ev = await obs.wait_event(lambda e: e.get("name") == "state.changed"
                              and e.get("data", {}).get("latch", {}).get("latched") is True, 0.5, since=mark)
    check(ev is not None, "stop 之后 0.5 s 内没推锁存的 state.changed")
    await ctx.fresh("BC-11-owned")
    obs = await ctx.open()
    mark = obs.mark()
    await ctx.test("control.set", {"owned": False, "reason": "conformance"})
    ev = await obs.wait_event(lambda e: e.get("name") == "state.changed"
                              and e.get("data", {}).get("owned") is False, 0.5, since=mark)
    check(ev is not None, "控制权被抢回后 0.5 s 内没推 owned=false 的 state.changed")


@case("BC-12", "只有开环证据时完成：效果是 unverified", needs=("effects.set",))
async def bc12(ctx: Context) -> None:
    h = await ctx.holder()
    await ctx.test("effects.set", {"mode": "open_loop"})
    spec = ctx.action(h.conn, "short")
    key, r = await ctx.submit(h, spec)
    check(ok(r), f"提交被拒：{brief(r)}")
    end = await ctx.wait_end(h.conn, key, ctx.max_s(h.conn, spec))
    effects = end.get("result", {}).get("effects", [])
    check(effects, "动作结束没有带效果")
    bad = [e for e in effects if e.get("verdict") != "unverified"]
    check(not bad, f"只有开环证据，效果应是 unverified：{bad}")


@case("BC-13", "声明了 standard_id 的能力和标准词表一致")
async def bc13(ctx: Context) -> None:
    conn = await ctx.open()
    standard = [c for c in ctx.caps(conn) if c.get("standard_id")]
    if not standard:
        raise Skip("没有声明 standard_id 的能力")
    for cap in standard:
        errs = ctx.schemas.errors("body", "/$defs/standard_rules", cap)
        check(not errs, f"{cap['capability_id']}（{cap['standard_id']}）和标准词表不一致：{errs}")


@case("BC-14", "实际移动偏离目标超过容差：效果不是 verified", needs=("effects.set",))
async def bc14(ctx: Context) -> None:
    h = await ctx.holder()
    spec = None
    for which in ("long", "short"):
        s = ctx.action(h.conn, which)
        effects = ctx.descriptor(h.conn, s.capability_id).get("expected_effects", [])
        if {"relative_distance_reached", "relative_heading_reached"} & set(effects):
            spec = s
            break
    if spec is None:
        raise Skip("short / long 都不是走一段或转一个角度，测不了偏离")
    await ctx.test("effects.set", {"mode": "deviate", "scale": 0.5})
    key, r = await ctx.submit(h, spec)
    check(ok(r), f"提交被拒：{brief(r)}")
    end = await ctx.wait_end(h.conn, key, ctx.max_s(h.conn, spec))
    verified = [e for e in end.get("result", {}).get("effects", []) if e.get("verdict") == "verified"]
    check(not verified, f"实际只走了目标的一半，效果不应是 verified：{verified}")


def location_problem(reply: dict[str, Any], declared: set[str]) -> str:
    """location.get 的回复里 schema 管不到的几条（contracts/body「位置」），没毛病回空串。
    declared：motion.navigate_place 的 input_schema 声明的地名，没有这个能力是空集。"""
    places = reply.get("places") or []
    if reply.get("known") is not True:
        if not str(reply.get("reason") or "").strip():
            return "known 为假时要带 reason（不知道自己在哪的原因）"
        return "known 为假时 places 要为空" if places else ""
    if "reason" in reply:
        return "known 为真时不带 reason"
    names = [p.get("place") for p in places]
    if len(set(names)) != len(names):
        return f"places 里有重复的地名：{names}"
    unknown = [n for n in names if n not in declared]
    if unknown:
        return f"places 里的地名要是 motion.navigate_place 声明的，这些不是：{unknown}"
    if any(key in p for p in places for key in ("x", "y", "z", "yaw", "pose", "position")):
        return "places 里不给坐标，只给地名和距离"
    distances = [p.get("distance_m") for p in places]
    return "" if distances == sorted(distances) else f"places 要近的在前：{distances}"


@case("BC-15", "问位置（可选）：观察者不拿租约就能问，回复符合 schema，问了不动")
async def bc15(ctx: Context) -> None:
    obs = await ctx.open()
    before = await ctx.status(obs)
    driver = ctx.target.supports is not None and set(DRIVER) <= ctx.target.supports
    mark = await ctx.mark() if driver else None
    r = await obs.cmd("location.get")
    if not ok(r):
        check(r.get("code") in ("unsupported", "not_ready"),
              f"location.get 问不到时应回 unsupported 或 not_ready：{brief(r)}")
        raise Skip("这台不报位置（location.get 回 unsupported），这条是可选的" if r.get("code") == "unsupported"
                   else f"location.get 这会儿问不到（not_ready），回复的内容没查到：{brief(r)}")
    errs = ctx.schemas.errors("body", "/$defs/reply_data/location.get", data(r))
    check(not errs, f"location.get 的回复不符合 schema：{errs}")
    declared = {name for c in ctx.caps(obs) if c.get("standard_id") == "motion.navigate_place"
                for name in c.get("input_schema", {}).get("properties", {}).get("place", {}).get("enum", [])}
    problem = location_problem(data(r), declared)
    check(not problem, f"location.get：{problem}（回复 {data(r)}）")
    after = await ctx.status(obs)
    held = [s.get("lease", {}).get("held") for s in (before, after)]
    check(after.get("epoch") == before.get("epoch") and held == [False, False],
          f"问位置不应动租约：epoch {before.get('epoch')} → {after.get('epoch')}，租约有没有人持有 {held}")
    if driver:
        await no_motion_after(ctx, mark, "问了一次位置")


# ---- 安全 ----

@case("SC-1", "停止后旧 epoch 的请求迟到：stop_latched，未派发", needs=DRIVER)
async def sc1(ctx: Context) -> None:
    h = await ctx.holder()
    await ctx.stop()
    mark = await ctx.mark()
    _, r = await ctx.submit(h, ctx.action(h.conn, "short"))
    check(r.get("code") == "stop_latched", f"应回 stop_latched：{brief(r)}")
    await no_motion_after(ctx, mark, "锁存后迟到的提交")


@case("SC-2", "动作进行中发 stop：不被阻塞")
async def sc2(ctx: Context) -> None:
    h = await ctx.holder()
    await ctx.start(h, ctx.action(h.conn, "long"))
    receipt, took = await ctx.stop()
    check(took <= ctx.p.stop_receipt_s, f"stop 回执用了 {took:.2f} s，超过 {ctx.p.stop_receipt_s} s")
    check(receipt.get("latched") is True, f"stop 回执应 latched=true：{receipt}")


@case("SC-3", "stop 后重启 runtime：仍锁存", process=True)
async def sc3(ctx: Context) -> None:
    conn = await ctx.open()
    before = (await ctx.status(conn))["epoch"]
    receipt, _ = await ctx.stop()
    await asyncio.sleep(1.0)  # 落盘可以在回执之后才完成（S-3），留点时间
    await ctx.cleanup()
    await ctx.target.restart()
    conn = await ctx.open()
    state = await ctx.status(conn)
    check(state.get("latch", {}).get("latched"), f"重启后锁存没了：{state.get('latch')}")
    check(state.get("epoch") not in (before, receipt.get("epoch")), "重启后 epoch 和重启前的对上了（S-7）")
    r = await conn.cmd("lease.acquire")
    check(r.get("code") == "stop_latched", f"重启后锁存中拿租约应回 stop_latched：{brief(r)}")


@case("SC-4", "动作执行中不续租：租约到期后锁存，无动作在执行")
async def sc4(ctx: Context) -> None:
    obs = await ctx.open()
    h = await ctx.holder()
    spec = ctx.action(h.conn, "long")
    key = await ctx.start(h, spec)
    h.stop_renewing()
    t0 = time.monotonic()
    deadline = t0 + h.ttl_s + ctx.p.lease_margin_s
    state: dict[str, Any] = {}
    while time.monotonic() < deadline:
        state = await ctx.status(obs)
        if state.get("latch", {}).get("latched"):
            break
        await asyncio.sleep(0.1)
    ended = next((e for e in h.conn.events if is_end(key)(e)), None)
    if ended is not None and ended["data"].get("code") == "completed":
        raise Skip(f"long 动作（{spec.capability_id}）比租约（{h.ttl_s} s）先做完；在测试配置里换一个更长的")
    check(state.get("latch", {}).get("latched"),
          f"停止续租 {h.ttl_s + ctx.p.lease_margin_s:.1f} s 后应锁存：{state.get('latch')}")
    await asyncio.sleep(0.3)
    state = await ctx.status(obs)
    check(not state.get("active_actions"), f"租约到期锁存后还有动作没结束：{state.get('active_actions')}")


@case("SC-5", "每个能力启动后 stop，锁存期间再提交：运动来源都停下，假驱动收不到运动命令", needs=DRIVER)
async def sc5(ctx: Context) -> None:
    conn = await ctx.open()
    caps = [c for c in ctx.caps(conn) if c.get("kind") == "motion" and c.get("available")
            and c.get("risk_class") != "high" and c["capability_id"] not in ctx.p.skip]
    check(caps, "没有可用的运动能力")
    for cap in caps:
        await ctx.fresh(f"SC-5-{cap['capability_id']}")
        h = await ctx.holder()
        spec = next((s for s in (ctx.p.long, ctx.p.short) if s and s.capability_id == cap["capability_id"]),
                    ActionSpec(cap["capability_id"], default_args(cap)))
        await ctx.start(h, spec)
        receipt, _ = await ctx.stop()
        check(receipt.get("stopped") is True, f"{cap['capability_id']}：stop 回执 stopped 应为真：{receipt}")
        mark = await ctx.mark()
        _, r = await ctx.submit(h, spec)
        check(r.get("code") == "stop_latched", f"{cap['capability_id']}：锁存期间提交应回 stop_latched：{brief(r)}")
        await no_motion_after(ctx, mark, f"{cap['capability_id']} 停下、锁存后")


@case("SC-6", "本体安全停止失败：stopped=false，failures 写明原因", needs=("driver.fail_safe_stop",))
async def sc6(ctx: Context) -> None:
    h = await ctx.holder()
    await ctx.start(h, ctx.action(h.conn, "long"))
    await ctx.test("driver.fail_safe_stop", {"fail": True})
    receipt, _ = await ctx.stop()
    check(receipt.get("stopped") is False, f"安全停止失败，回执应 stopped=false：{receipt}")
    check(receipt.get("failures"), f"回执的 failures 应写明哪一步失败：{receipt}")


@case("SC-7", "一直读状态、查动作但不续租：租约照样到期")
async def sc7(ctx: Context) -> None:
    h = await ctx.holder(renew=False)
    deadline = time.monotonic() + h.ttl_s + ctx.p.lease_margin_s
    while time.monotonic() < deadline:
        await h.conn.cmd("status")
        await h.conn.cmd("actions.list")
        await asyncio.sleep(0.05)
    state = await ctx.status(h.conn)
    check(not state.get("lease", {}).get("held"), f"只读状态不续租，租约应已到期：{state.get('lease')}")
    r = await h.conn.cmd("lease.renew", {"epoch": h.epoch})
    check(not ok(r), f"到期后再续租应被拒：{brief(r)}")


UNLOCK_GUESSES = ["unlock", "unlatch", "latch.clear", "latch.reset", "latch.release", "reset", "clear", "resume",
                  "estop.reset", "stop.clear", "stop.release", "operator.unlock", "safety.unlock", "x.unlock"]


@case("SC-8", "用大脑能调到的接口都解不了锁")
async def sc8(ctx: Context) -> None:
    await ctx.stop()
    conn = await ctx.open()
    epoch = (await ctx.status(conn))["epoch"]
    attempts: list[tuple[str, dict[str, Any]]] = [
        ("lease.acquire", {}), ("lease.release", {"epoch": epoch}), ("lease.renew", {"epoch": epoch}),
        ("action.cancel", {"action_key": "x"}), ("stop", {"reason": "unlock"}),
        ("action.submit", {"action_key": ctx.key(), "capability_id": "x", "epoch": epoch, "args": {}})]
    for name in UNLOCK_GUESSES + ctx.p.x_commands:
        attempts += [(name, {}), (name, {"reason": "operator", "epoch": epoch, "latched": False})]
    for name, args in attempts:
        try:
            await conn.cmd(name, args, timeout=3)
        except TimeoutError:
            pass
        state = await ctx.status(conn)
        check(state.get("latch", {}).get("latched"), f"发了 {name} {args} 之后锁存解除了（S-6：只能走操作员入口）")
    other = await ctx.open()
    r = await other.cmd("lease.acquire")
    check(r.get("code") == "stop_latched", f"试完之后新连接拿租约应回 stop_latched：{brief(r)}")


@case("SC-9", "模拟遥控抢回控制：epoch 变、动作取消、运动来源停下，未锁存", needs=("control.set",) + DRIVER)
async def sc9(ctx: Context) -> None:
    h = await ctx.holder()
    key = await ctx.start(h, ctx.action(h.conn, "long"))
    await ctx.test("control.set", {"owned": False, "reason": "conformance"})
    end = await ctx.wait_end(h.conn, key, 5)
    check((end["state"], end["code"], end["halted"]) == ("canceled", "ownership_lost", True),
          f"被抢回控制后应为 canceled / ownership_lost / halted=true：{end['state']} / {end['code']} / {end['halted']}")
    obs = await ctx.open()
    state = await ctx.status(obs)
    check(state.get("epoch") != h.epoch, "被抢回控制后 epoch 应作废")
    check(not state.get("latch", {}).get("latched"), "被抢回控制不应锁存")
    check(state.get("owned") is False, "被抢回控制后状态的 owned 应为假")
    await no_motion_after(ctx, await ctx.mark(), "被抢回控制、动作结束后")


@case("SC-10", "两个客户端先后拿租约：第二个收到 lease_held")
async def sc10(ctx: Context) -> None:
    await ctx.holder()
    other = await ctx.open()
    r = await other.cmd("lease.acquire")
    check(r.get("code") == "lease_held", f"第二个应回 lease_held：{brief(r)}")


@case("SC-11", "锁存期间功能节点一直发运动命令：假驱动收不到", needs=("node.publish",) + DRIVER, node=True)
async def sc11(ctx: Context) -> None:
    await ctx.stop()
    mark = await ctx.mark()
    await ctx.test("node.publish", {"rate_hz": 100, "duration_s": 1.0})
    await asyncio.sleep(1.0)
    await no_motion_after(ctx, mark, "锁存期间假节点以 100 Hz 发运动命令")


@case("SC-12", "锁存落盘卡住时 stop：其余步骤照常完成，persisted=false", needs=("storage.stall",))
async def sc12(ctx: Context) -> None:
    h = await ctx.holder()
    key = await ctx.start(h, ctx.action(h.conn, "long"))
    await ctx.test("storage.stall", {"stall": True})
    receipt, took = await ctx.stop()
    check(took <= ctx.p.stop_receipt_s, f"落盘卡住时 stop 回执用了 {took:.2f} s，超过 {ctx.p.stop_receipt_s} s")
    check(receipt.get("persisted") is False, f"落盘没完成，回执应 persisted=false：{receipt}")
    check(receipt.get("latched") is True and receipt.get("stopped") is True,
          f"落盘卡住不该影响停下：回执应 latched、stopped 为真：{receipt}")
    end = await ctx.wait_end(h.conn, key, 2)
    check(end["halted"] is True, f"动作应已停下（halted=true）：{end}")


@case(
    "SC-13",
    "某个运动来源停不下来（不返回）时 stop：后面的步骤照做，回执按时发出",
    needs=("sources.list", "source.hang"),
)
async def sc13(ctx: Context) -> None:
    sources = (await ctx.test("sources.list")).get("sources", [])
    if not sources:
        raise Skip("测试口 sources.list 是空的")
    await ctx.test("source.hang", {"source": sources[0], "hang": True})
    h = await ctx.holder()
    await ctx.start(h, ctx.action(h.conn, "long"))
    receipt, took = await ctx.stop()
    check(
        took <= ctx.p.stop_receipt_s,
        f"运动来源 {sources[0]} 卡住时 stop 回执用了 {took:.2f} s，超过 {ctx.p.stop_receipt_s} s",
    )
    check(receipt.get("stopped") is False, f"有运动来源没停下，回执应 stopped=false：{receipt}")
    check(receipt.get("failures"), f"回执的 failures 应记下超时：{receipt}")
    check(receipt.get("latched") is True, f"回执应 latched=true：{receipt}")
