"""慢脑测试用：假核心（CoreLink）和剧本模型（Model）。"""

from __future__ import annotations

import asyncio
import copy
import inspect
import itertools
import json
from dataclasses import dataclass
from typing import Any

from robot_brain.planner.model import Completion, ToolCall

_ids = itertools.count(1)


def say(text: str = "", **usage: int) -> Completion:
    return Completion(text=text, finish_reason="stop", **usage)


def calls(*items: tuple[str, Any], text: str = "", reasoning: str = "") -> Completion:
    """items：(工具名, 参数 dict 或原始字符串)。"""
    out = []
    for name, args in items:
        raw = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
        out.append(ToolCall(f"call-{next(_ids)}", name, raw))
    return Completion(text=text, reasoning=reasoning, tool_calls=out, finish_reason="tool_calls")


@dataclass
class ModelCall:
    purpose: str
    messages: list[dict[str, Any]]
    max_tokens: int | None


class ScriptedModel:
    """按剧本回答。剧本项：Completion、异常，或 async (messages, on_text) -> Completion。"""

    def __init__(self, steps=(), summaries=()) -> None:
        self.steps = list(steps)
        self.summaries = list(summaries)
        self.calls: list[ModelCall] = []

    def by(self, purpose: str) -> list[ModelCall]:
        return [c for c in self.calls if c.purpose == purpose]

    async def complete(self, messages, *, tools, purpose, max_tokens=None, on_text=None) -> Completion:
        self.calls.append(ModelCall(purpose, copy.deepcopy(messages), max_tokens))
        if purpose == "prewarm":
            return Completion(finish_reason="length")
        queue = self.summaries if purpose == "summary" else self.steps
        if not queue:
            raise AssertionError(f"剧本用完了：{purpose}")
        item = queue.pop(0)
        if callable(item):
            item = await item(messages, on_text)
        if isinstance(item, Exception):
            raise item
        if on_text and item.text:
            on_text(item.text)
        return item


def blocking(release: asyncio.Event, result: Completion, partial: str = ""):
    """剧本项：先吐出 partial，等 release 再返回 result。"""

    async def run(messages, on_text):
        if partial and on_text:
            on_text(partial)
        await release.wait()
        return result

    return run


class FakeCore:
    """记下收到的指令和事件。handlers[name](args) 可返回 data、抛 RemoteError / Unknown，或是协程。"""

    def __init__(self) -> None:
        self.cmds: list[tuple[str, dict[str, Any]]] = []
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.handlers: dict[str, Any] = {}
        self._keys = itertools.count(1)

    async def _cmd(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        self.cmds.append((name, args))
        handler = self.handlers.get(name)
        if handler is not None:
            out = handler(args)
            return await out if inspect.isawaitable(out) else out
        if name == "propose":
            return {"decision": "accepted", "action_keys": [f"a{next(self._keys)}" for _ in args["steps"]]}
        if name == "query":
            return {"result": {"ok": True}}
        if name == "trigger":
            return {"trigger_id": "t1"}
        return {"status": "completed"}

    async def propose(self, args):
        return await self._cmd("propose", args)

    async def query(self, args):
        return await self._cmd("query", args)

    async def trigger(self, args):
        return await self._cmd("trigger", args)

    async def done(self, args):
        return await self._cmd("done", args)

    async def say(self, data):
        self.events.append(("say", data))

    async def ask(self, data):
        self.events.append(("ask", data))
        handler = self.handlers.get("ask")
        if handler is not None:
            handler(data)

    async def state_changed(self, state):
        self.events.append(("state.changed", state))

    def named(self, name: str) -> list[dict[str, Any]]:
        return [d for n, d in self.cmds + self.events if n == name]


def assert_paired(test, messages: list[dict[str, Any]]) -> None:
    """每个工具调用后面紧跟且只有一个结果；没有孤立的结果；没有相邻的用户消息。"""
    i = 0
    while i < len(messages):
        m = messages[i]
        if m["role"] == "assistant" and m.get("tool_calls"):
            want = [c["id"] for c in m["tool_calls"]]
            got = [x["tool_call_id"] for x in messages[i + 1:i + 1 + len(want)]]
            test.assertEqual(got, want, f"消息 {i} 的工具调用没配上结果")
            i += 1 + len(want)
            continue
        test.assertNotEqual(m["role"], "tool", f"消息 {i} 是孤立的工具结果")
        if i > 1:
            test.assertFalse(
                m["role"] == "user" and messages[i - 1]["role"] == "user", f"消息 {i} 和上一条都是用户消息"
            )
        i += 1
