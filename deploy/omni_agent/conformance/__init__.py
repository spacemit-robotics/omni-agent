"""一致性执行器（contracts 里各条一致性用例的执行器）：从外部连被测的提供方，一条条跑用例。

    omni-agent conformance body --profile test.toml [--only BC-7,SC-*] [--json report.json]
    omni-agent conformance judge --profile judge.toml [--only JG-*]

现在有 body/1（含信封 EN、安全 SC 的用例）和 judge/1（JG）；测试配置的写法见 deploy/README.md「一致性用例」，
本体的测试口见 contracts/body/testing.md。
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import sys
import tempfile
import time
import traceback
from dataclasses import asdict, dataclass
from pathlib import Path

from omni_agent.conformance import judge
from omni_agent.conformance.body import CASES, Case
from omni_agent.conformance.harness import Context, Expect, Fail, Profile, Schemas, Skip, Target, load_profile

CASE_TIMEOUT_S = 120


@dataclass
class Result:
    id: str
    title: str
    outcome: str      # pass / fail / skip / error / na（不适用：这条规则在这台上没有对象，runtime 声明的）
    message: str = ""
    seconds: float = 0.0


def selected(only: str, cases: list[Case] = CASES) -> list[Case]:
    if not only:
        return list(cases)
    patterns = [p.strip() for p in only.split(",") if p.strip()]
    return [c for c in cases if any(fnmatch.fnmatch(c.id, p) for p in patterns)]


MARKS = {"pass": "通过", "fail": "不通过", "skip": "跳过", "error": "出错", "na": "不适用"}


def report(say, case: Case, r: Result) -> None:
    say(f"{MARKS[r.outcome]:4} {case.id:6} {case.title}" + (f"\n         {r.message}" if r.message else ""))


def summary(say, results: list[Result]) -> None:
    counts = {k: sum(r.outcome == k for r in results) for k in MARKS}
    say(
        f"通过 {counts['pass']}，不通过 {counts['fail']}，出错 {counts['error']}，跳过 {counts['skip']}"
        + (f"，不适用 {counts['na']}" if counts["na"] else "")
        + f"（共 {len(results)} 条；跳过的不算通过"
        + ("，不适用的是 runtime 声明的、要对着它的文档核对" if counts["na"] else "")
        + "）"
    )


async def run_body(profile_path: Path | Profile, only: str = "", log_dir: Path | None = None,
                   say=print) -> list[Result]:
    profile = profile_path if isinstance(profile_path, Profile) else load_profile(profile_path)
    schemas = Schemas()
    log_dir = log_dir or Path(tempfile.mkdtemp(prefix="conformance-"))
    log_dir.mkdir(parents=True, exist_ok=True)
    target = Target(profile, log_dir)
    ctx = Context(target, schemas)
    results: list[Result] = []
    say(f"被测：{profile.socket}（{'执行器起停' if profile.managed else '已经在跑'}）；"
        f"测试口：{profile.test_socket or '没配'}；runtime 日志在 {log_dir}")
    try:
        for case in selected(only):
            t0 = time.monotonic()
            r = await _one(ctx, target, case)
            r.seconds = round(time.monotonic() - t0, 2)
            results.append(r)
            report(say, case, r)
    finally:
        await ctx.cleanup()
        await target.kill()
    summary(say, results)
    return results


async def _one(ctx: Context, target: Target, case: Case) -> Result:
    if case.process and not target.p.managed:
        return Result(case.id, case.title, "skip", "要执行器起停 runtime：测试配置里写 [process] start")
    try:
        await ctx.fresh(case.id)
        if case.needs:
            if target.supports is None:
                return Result(case.id, case.title, "skip", "没配测试口（test_socket）")
            missing = [n for n in case.needs if n not in target.supports]
            if case.node and target.nodes == [] and "node.publish" in missing:
                return Result(case.id, case.title, "na", "runtime 声明没有接功能节点（测试口 hello 的 nodes 是空表）")
            if missing:
                return Result(case.id, case.title, "skip", f"测试口没实现 {', '.join(missing)}")
        await asyncio.wait_for(case.fn(ctx), CASE_TIMEOUT_S)
        return Result(case.id, case.title, "pass")
    except Fail as e:
        return Result(case.id, case.title, "fail", str(e))
    except Skip as e:
        return Result(case.id, case.title, "skip", str(e))
    except asyncio.TimeoutError:
        return Result(case.id, case.title, "error", f"超过 {CASE_TIMEOUT_S} s 没跑完")
    except Exception as e:  # 连不上、断开、回复超时：记为出错，带上最后一帧
        tb = traceback.extract_tb(e.__traceback__)[-1]
        return Result(case.id, case.title, "error", f"{type(e).__name__}: {e}（{Path(tb.filename).name}:{tb.lineno}）")
    finally:
        await ctx.cleanup()


async def run_judge(profile_path: Path | judge.JudgeProfile, only: str = "", log_dir: Path | None = None,
                    say=print) -> list[Result]:
    profile = profile_path if isinstance(profile_path, judge.JudgeProfile) else judge.load_profile(profile_path)
    log_dir = log_dir or Path(tempfile.mkdtemp(prefix="conformance-"))
    log_dir.mkdir(parents=True, exist_ok=True)
    target = Target(profile, log_dir)
    ctx = judge.Context(target, Schemas())
    results: list[Result] = []
    say(f"被测：{profile.socket}（{'执行器起停' if profile.managed else '已经在跑'}）；服务的输出在 {log_dir}")
    try:
        try:
            await judge.prepare(target)
        except Skip as e:
            say(f"被测的判断服务没起来：{e}")
            return [Result(c.id, c.title, "error", str(e)) for c in selected(only, judge.CASES)]
        for case in selected(only, judge.CASES):
            t0 = time.monotonic()
            r = await _one_judge(ctx, target, case)
            r.seconds = round(time.monotonic() - t0, 2)
            results.append(r)
            report(say, case, r)
    finally:
        await ctx.cleanup()
        await target.kill()
    summary(say, results)
    return results


async def _one_judge(ctx, target: Target, case: Case) -> Result:
    if case.process and not target.p.managed:
        return Result(case.id, case.title, "skip", "要执行器起停服务：测试配置里写 [process] start")
    try:
        await asyncio.wait_for(case.fn(ctx), CASE_TIMEOUT_S)
        return Result(case.id, case.title, "pass")
    except Fail as e:
        return Result(case.id, case.title, "fail", str(e))
    except Skip as e:
        return Result(case.id, case.title, "skip", str(e))
    except asyncio.TimeoutError:
        return Result(case.id, case.title, "error", f"超过 {CASE_TIMEOUT_S} s 没跑完")
    except Exception as e:
        tb = traceback.extract_tb(e.__traceback__)[-1]
        return Result(case.id, case.title, "error", f"{type(e).__name__}: {e}（{Path(tb.filename).name}:{tb.lineno}）")
    finally:
        await ctx.cleanup()


def write_json(results: list[Result], path: Path) -> None:
    path.write_text(json.dumps([asdict(r) for r in results], ensure_ascii=False, indent=2), encoding="utf-8")


def strict_cases(expect: Expect | None, cases: list[Case]) -> set[str]:
    """在启动被测进程、执行任何测试指令之前拒绝空选集和有误的预期。"""
    if expect is None:
        raise ValueError("--strict 要求在测试配置 [expect] 中声明 total")
    ids = {case.id for case in cases}
    if not ids or len(ids) != len(cases) or len(ids) != expect.total:
        raise ValueError(f"[expect] total={expect.total}，实际选中 {len(cases)} 项，不同编号 {len(ids)} 个")
    unknown = (expect.skip | expect.na) - ids
    if unknown:
        raise ValueError("[expect] 未选中或未知的编号：" + ", ".join(sorted(unknown)))
    return ids


def check_results(expect: Expect, ids: set[str], results: list[Result]) -> list[str]:
    errors = []
    if len(results) != expect.total or {r.id for r in results} != ids:
        errors.append("结果数量或编号与选中的用例不一致")
    for key, expected in (("skip", expect.skip), ("na", expect.na)):
        actual = {r.id for r in results if r.outcome == key}
        if actual != expected:
            errors.append(f"{key} 预期 {sorted(expected)}，实际 {sorted(actual)}")
    return errors


def main(args) -> int:
    is_judge = args.contract == "judge"
    run = run_judge if is_judge else run_body
    try:
        profile = (judge.load_profile if is_judge else load_profile)(args.profile)
        if args.strict:
            ids = strict_cases(profile.expect, selected(args.only, judge.CASES if is_judge else CASES))
    except (OSError, ValueError) as exc:
        print(f"一致性测试配置有误：{exc}", file=sys.stderr)
        return 2
    results = asyncio.run(run(profile, args.only, args.log_dir))
    if args.json:
        write_json(results, args.json)
    if args.strict:
        errors = check_results(profile.expect, ids, results)
        for error in errors:
            print(f"严格校验不通过：{error}", file=sys.stderr)
        if errors or any(r.outcome not in ("pass", "skip", "na") for r in results):
            return 1
    return 1 if any(r.outcome in ("fail", "error") for r in results) else 0
