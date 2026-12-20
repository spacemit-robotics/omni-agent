"""judge/1 的一致性用例 JG-1～6（contracts/judge）：对任何判断服务都能跑，不管用什么引擎、什么语言写的。

判断服务无状态（J-4），执行器只起一次被测服务；JG-6 要看模型加载中的那段时间，单独重起一次。
测试配置的写法见 deploy/README.md「一致性用例」。
"""

from __future__ import annotations

import asyncio
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from omni_agent.conformance.body import Case
from omni_agent.conformance.client import Conn, brief, data, ok
from omni_agent.conformance.harness import Expect, Schemas, Skip, Target, check, expectations

CONTRACT = "judge/1"
TYPES = ("choice", "score", "yes_no")


# ---- 测试配置 ----

@dataclass
class JudgeProfile:
    """字段名和本体的测试配置对得上，起停沿用 harness.Target。"""

    base: Path
    socket: str
    start: list[str] = field(default_factory=list)
    ready_timeout_s: float = 60.0       # 加载模型要多久；Intent 加载加预热约 7 s
    test_socket: str = ""
    reset: list[str] = field(default_factory=list)
    expect: Expect | None = None

    @property
    def managed(self) -> bool:
        return bool(self.start)


_SECTIONS = {"": {"socket", "process", "expect"}, "process": {"start", "ready_timeout_s"}}


def load_profile(path: Path) -> JudgeProfile:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    for section, keys in _SECTIONS.items():
        table = raw.get(section, {}) if section else raw
        unknown = sorted(set(table) - keys)
        if unknown:
            raise ValueError(f"测试配置 {path} 的 [{section or '顶层'}] 不认识：{', '.join(unknown)}")
    if not raw.get("socket"):
        raise ValueError(f"测试配置 {path} 要写 socket（判断服务的套接字）")
    base = path.resolve().parent
    proc = raw.get("process", {})
    return JudgeProfile(base=base, socket=str(base / raw["socket"]), start=list(proc.get("start", [])),
                        ready_timeout_s=float(proc.get("ready_timeout_s", 60)), expect=expectations(raw))


# ---- 用例共用的操作 ----

class Context:
    def __init__(self, target: Target, schemas: Schemas) -> None:
        self.target = target
        self.p = target.p
        self.schemas = schemas
        self.conns: list[Conn] = []

    async def cleanup(self) -> None:
        for c in self.conns:
            await c.close()
        self.conns.clear()

    async def open(self, timeout: float = 5.0) -> Conn:
        conn = await Conn.open(self.p.socket, timeout=timeout)
        self.conns.append(conn)
        return conn

    async def ready(self) -> Conn:
        """连上并等到能答题：hello 里没就绪就等 state.changed，也看 status，免得 JG-6 之外的用例被它连累。"""
        conn = await self.open()
        deadline = time.monotonic() + self.p.ready_timeout_s
        while not state(conn.hello).get("ready"):
            if any(e.get("name") == "state.changed" and e.get("data", {}).get("ready") for e in conn.events):
                break
            if time.monotonic() > deadline:
                raise Skip(f"{self.p.ready_timeout_s} s 内没就绪（ready 一直是假）")
            r = await conn.cmd("status")
            if ok(r) and data(r).get("ready"):
                break
            await asyncio.sleep(0.2)
        return conn

    async def ask(self, conn: Conn, questions: dict[str, Any], context: Any = "用户说：往前走两米。") -> dict[str, Any]:
        return await conn.cmd("ask", {"context": context, "questions": questions}, timeout=30)


def state(hello: dict[str, Any]) -> dict[str, Any]:
    return hello.get("data", {}).get("state", {}) if isinstance(hello.get("data"), dict) else {}


def limits(conn: Conn) -> dict[str, Any]:
    return state(conn.hello).get("limits", {})


def sample(conn: Conn) -> dict[str, Any]:
    """三种题型各一道，只出服务声明支持的；选项数不超过它的 max_options。"""
    supported = [t for t in TYPES if t in limits(conn).get("question_types", [])]
    check(supported, f"limits.question_types 里一种契约的题型都没有：{limits(conn).get('question_types')}")
    n = max(2, min(3, int(limits(conn).get("max_options", 3))))
    choice = dict(list({"move": "往前走", "sit": "坐下", "none": "以上都不是"}.items())[:n])
    score = ["不急", "有点急", "很急"][:n]
    all_questions = {
        "q_choice": {"type": "choice", "instructions": "用户要机器人做什么？", "criteria": choice},
        "q_score": {"type": "score", "instructions": "用户有多着急？", "criteria": score},
        "q_yes_no": {"type": "yes_no", "instructions": "用户是不是要求现在做一个动作？",
                     "criteria": {"false": "不是", "true": "是"}},
    }
    return {qid: q for qid, q in all_questions.items() if q["type"] in supported}


def check_answers(ctx: Context, questions: dict[str, Any], reply: dict[str, Any]) -> dict[str, Any]:
    """J-2、J-3：每道题都答、题号和选项顺序和请求一致、概率合法。返回 answers。"""
    check(ok(reply), f"ask 被拒：{brief(reply)}")
    errs = ctx.schemas.errors("judge", "/$defs/reply_data/ask", data(reply))
    check(not errs, f"ask 的回复不符合 schema：{errs}")
    answers = data(reply)["answers"]
    check(list(answers) == list(questions), f"题号对不上或顺序变了：问 {list(questions)}，答 {list(answers)}")
    for qid, q in questions.items():
        a = answers[qid]
        check(a.get("type") == q["type"], f"{qid} 问的是 {q['type']}，答的是 {a.get('type')}")
        if q["type"] == "choice":
            probs = a["probabilities"]
            check(list(probs) == list(q["criteria"]),
                  f"{qid} 的选项对不上或顺序变了：问 {list(q['criteria'])}，答 {list(probs)}")
            check(a["choice"] in q["criteria"], f"{qid} 选了不在选项里的 {a['choice']!r}")
            total = sum(probs.values())
            check(abs(total - 1) <= 0.001, f"{qid} 的概率和是 {total:.4f}，要是 1（误差 ≤ 0.001，J-3）")
        elif q["type"] == "score":
            check(len(a["probabilities"]) == len(q["criteria"]),
                  f"{qid} 有 {len(q['criteria'])} 档，答了 {len(a['probabilities'])} 个概率")
            check(0 <= a["score"] <= len(q["criteria"]) - 1,
                  f"{qid} 的 score {a['score']} 不在 0～{len(q['criteria']) - 1} 之间（下标的概率期望）")
    return answers


def close(a: Any, b: Any, tol: float = 0.001) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= tol
    if isinstance(a, dict) and isinstance(b, dict):
        return list(a) == list(b) and all(close(a[k], b[k], tol) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(close(x, y, tol) for x, y in zip(a, b))
    return a == b


# ---- 用例 ----

CASES: list[Case] = []


def case(id: str, title: str, process: bool = False):
    def wrap(fn):
        CASES.append(Case(id, title, fn, (), process))
        return fn
    return wrap


@case("JG-1", "连上先发 hello，带 contract 和 limits")
async def jg1(ctx: Context) -> None:
    conn = await ctx.open()
    errs = ctx.schemas.errors("envelope", "", conn.hello)
    check(not errs, f"hello 不符合信封：{errs}")
    errs = ctx.schemas.errors("judge", "/$defs/state", state(conn.hello))
    check(not errs, f"hello 的 state 不符合 schema：{errs}")
    check(state(conn.hello)["contract"] == CONTRACT, f"contract 是 {state(conn.hello)['contract']!r}，要是 {CONTRACT}")


@case("JG-2", "三种题型各一道：每道都答，题号和选项顺序一致，概率合法")
async def jg2(ctx: Context) -> None:
    conn = await ctx.ready()
    questions = sample(conn)
    check_answers(ctx, questions, await ctx.ask(conn, questions))


@case("JG-3", "选项数超过 max_options 回 bad_request")
async def jg3(ctx: Context) -> None:
    conn = await ctx.ready()
    kinds = limits(conn).get("question_types", [])
    n = int(limits(conn).get("max_options", 64)) + 1
    if "choice" in kinds:
        q = {"type": "choice", "instructions": "选一个", "criteria": {f"o{i}": f"选项{i}" for i in range(n)}}
    elif "score" in kinds:
        q = {"type": "score", "instructions": "打个分", "criteria": [f"档{i}" for i in range(n)]}
    else:
        raise Skip("不支持 choice 和 score，没有选项数可超")
    r = await ctx.ask(conn, {"q": q})
    check(
        not ok(r) and r.get("code") == "bad_request",
        f"{n} 个选项（max_options + 1）要回 bad_request，回的是 {brief(r)}",
    )


@case("JG-4", "未知题型回 unsupported")
async def jg4(ctx: Context) -> None:
    conn = await ctx.ready()
    r = await ctx.ask(conn, {"q": {"type": "x_ranking", "instructions": "排个序", "criteria": ["a", "b"]}})
    check(not ok(r) and r.get("code") == "unsupported", f"题型 x_ranking 要回 unsupported，回的是 {brief(r)}")


@case("JG-5", "同一请求连发两次，答案相同（无状态）")
async def jg5(ctx: Context) -> None:
    conn = await ctx.ready()
    questions = sample(conn)
    one = check_answers(ctx, questions, await ctx.ask(conn, questions))
    two = check_answers(ctx, questions, await ctx.ask(conn, questions))
    check(close(one, two), f"两次答案不同（误差超过 0.001，J-4）：{one} / {two}")


@case("JG-6", "模型加载中 ask 回 not_ready，加载完推 state.changed", process=True)
async def jg6(ctx: Context) -> None:
    ctx.target.label = "JG-6"
    await ctx.target.restart()
    conn = await ctx.open()
    if state(conn.hello).get("ready"):
        raise Skip("连上时已经就绪：这个实现先加载完模型再开套接字，没有加载中的窗口")
    r = await ctx.ask(conn, sample(conn))
    check(not ok(r) and r.get("code") == "not_ready", f"加载中 ask 要回 not_ready，回的是 {brief(r)}")
    ev = await conn.wait_event(lambda e: e.get("name") == "state.changed" and e.get("data", {}).get("ready"),
                               ctx.p.ready_timeout_s)
    check(ev is not None, f"{ctx.p.ready_timeout_s} s 内没收到 ready 为真的 state.changed（J-1）")
    errs = ctx.schemas.errors("judge", "/$defs/event_data/state.changed", ev["data"])
    check(not errs, f"state.changed 不符合 schema：{errs}")
    questions = sample(conn)
    check_answers(ctx, questions, await ctx.ask(conn, questions))


async def prepare(target: Target) -> None:
    """起被测服务（配了 start），等到套接字连得上。"""
    if target.p.managed:
        await target._start()
    else:
        await target._wait_ready()
