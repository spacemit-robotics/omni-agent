"""模型客户端：OpenAI 兼容的 Chat Completions，流式。见 ADR-0007 第 1、9 条。

只有这里和厂商打交道。厂商专属的优化（例如文件接口复用图片）以后也放在这一层，不进循环。
配置（地址、模型、窗口、超时等）是 deploy 的 [planner.model]，定义在 config.py。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from robot_brain.planner.config import ModelConfig

log = logging.getLogger(__name__)

WARM_TIMEOUT_S = 15.0    # 一次保活请求的时限（重连时要查域名、握手）
WARM_SLOW_S = 1.0        # 保活用了这么久就记一条日志：那是在重连
WARM_WAIT_S = 1.0        # 提问时保活请求正占着连接：最多等它这么久
DRAIN_S = 0.5            # 收到 [DONE] 以后把流读到结尾最多用这么久


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass
class Completion:
    text: str = ""
    reasoning: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0

    @property
    def empty(self) -> bool:
        return not self.text and not self.tool_calls


class ModelError(Exception):
    """kind：transient（可重试）/ overflow（上下文超长）/ fatal（鉴权、参数等，不重试）。"""

    def __init__(self, kind: str, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.retry_after = retry_after


class Model(Protocol):
    """purpose：planning（主循环）/ summary（后台摘要）/ prewarm（预热）。
    on_text 收到的是本次尝试到目前为止的全部文字；重试时从空字符串重新开始（失败的尝试不算数）。"""

    async def complete(self, messages: list[dict[str, Any]], *, tools: list[dict[str, Any]] | None,
                       purpose: str, max_tokens: int | None = None,
                       on_text: Callable[[str], None] | None = None) -> Completion: ...


@dataclass
class RetryPolicy:
    """只重试临时错误。参数参考 DeepSeek Harness（MIT）的 llm-retry。"""

    max_retries: int = 5
    base_s: float = 0.5
    max_s: float = 10.0
    jitter: float = 0.1

    def delay(self, attempt: int, retry_after: float | None) -> float | None:
        """第 attempt 次重试前等多久；None 表示不再重试。"""
        if attempt > self.max_retries:
            return None
        if retry_after is not None:
            return retry_after if retry_after <= self.max_s else None
        d = min(self.max_s, self.base_s * 2 ** (attempt - 1))
        return d * (1 + random.uniform(-self.jitter, self.jitter))


async def with_retry(call: Callable[[], Any], policy: RetryPolicy, what: str,
                     give_up_after_s: float | None = None, clock: Callable[[], float] = time.monotonic) -> Completion:
    """give_up_after_s：从第一次尝试算起过了这么久就不再重试（正在走的那次不打断）。"""
    attempt = 0
    started = clock()
    while True:
        try:
            result = await call()
            if not result.finish_reason:  # 流断在半路；正常结束但没有内容是合法的（例如通知后决定继续等）
                raise ModelError("transient", "流式输出没有正常结束")
            return result
        except ModelError as e:
            if e.kind != "transient":
                raise
            attempt += 1
            wait = policy.delay(attempt, e.retry_after)
            if wait is None:
                raise
            if give_up_after_s is not None and clock() - started + wait >= give_up_after_s:
                log.warning("%s 试了 %d 次、%.0f s 还没成，不再重试：%s", what, attempt, clock() - started, e)
                raise
            log.warning("%s 第 %d 次重试，%.1f s 后：%s", what, attempt, wait, e)
            await asyncio.sleep(wait)


def _classify(status: int, body: str, headers: dict[str, str]) -> ModelError:
    retry_after = None
    if "retry-after" in headers:
        try:
            retry_after = float(headers["retry-after"])
        except ValueError:
            pass
    text = body[:500]
    if status == 429 or status >= 500:
        return ModelError("transient", f"HTTP {status}: {text}", retry_after)
    lowered = text.lower()
    if status in (400, 413) and ("context" in lowered and ("length" in lowered or "exceed" in lowered)):
        return ModelError("overflow", f"HTTP {status}: {text}")
    return ModelError("fatal", f"HTTP {status}: {text}")


class OpenAIChatModel:
    """OpenAI 兼容 /chat/completions。用 httpx（纯 Python，ADR-0006 第 7 条随发布物带）。"""

    def __init__(self, config: ModelConfig, retry: RetryPolicy | None = None) -> None:
        self.config = config
        self.retry = retry or RetryPolicy()
        self._client = None
        self._warm: asyncio.Task[None] | None = None
        self._calls = 0                    # 正在走的调用数：有调用在走就不发保活
        self._quiet = asyncio.Event()      # 没有保活请求在走
        self._quiet.set()

    def _http(self):
        if self._client is None:
            import httpx
            c = self.config
            # 空着的连接默认 5 s 就关（httpx）：两句话隔得比这久，每问一句都要重新查域名、握手。留长一点，由保活撑着
            keep = max(4 * c.keep_warm_s, 60.0) if c.keep_warm_s > 0 else 5.0
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(c.idle_timeout_s, connect=c.connect_timeout_s),
                                             limits=httpx.Limits(keepalive_expiry=keep))
        return self._client

    async def start(self) -> None:
        """进程起来就连上厂商，之后每 keep_warm_s 在同一条连接上发一次小请求把它留住（`keep_warm_s = 0` 不做）。

        保留连接可以避免在每一轮提问时重新解析域名和握手，断开后由保活任务重新连接。"""
        if self.config.keep_warm_s > 0 and self._warm is None:
            self._warm = asyncio.create_task(self._keep_warm())

    async def _keep_warm(self) -> None:
        import httpx
        url = self.config.base_url.rstrip("/") + "/models"   # OpenAI 兼容接口里最轻的一个
        failing = False
        while True:
            if not self._calls:
                self._quiet.clear()
                began = time.monotonic()
                try:
                    key = os.environ.get(self.config.api_key_env, "")
                    await self._http().get(url, headers={"Authorization": f"Bearer {key}"} if key else {},
                                           timeout=httpx.Timeout(WARM_TIMEOUT_S))
                    took = time.monotonic() - began
                    if failing or took > WARM_SLOW_S:
                        log.info("到模型的连接保活用了 %.1f s（多半是重连、查域名慢；没耽误提问）", took)
                    failing = False
                except (httpx.HTTPError, OSError) as e:
                    if not failing:
                        log.warning("到模型的连接保活没成，下次再试：%s: %s", type(e).__name__, e)
                    failing = True
                finally:
                    self._quiet.set()
            await asyncio.sleep(self.config.keep_warm_s)

    async def close(self) -> None:
        if self._warm is not None:
            self._warm.cancel()
            await asyncio.gather(self._warm, return_exceptions=True)
            self._warm = None
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def complete(self, messages, *, tools, purpose, max_tokens=None, on_text=None) -> Completion:
        body: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
            "max_tokens": max_tokens or self.config.max_output_tokens,
        }
        if tools:
            body["tools"] = tools
        body.update(self.config.extra.get(purpose, {}))
        return await with_retry(lambda: self._timed(body, on_text), self.retry, purpose,
                                give_up_after_s=self.config.give_up_after_s)

    async def _timed(self, body: dict[str, Any], on_text) -> Completion:
        try:
            async with asyncio.timeout(self.config.call_timeout_s):
                return await self._once(body, on_text)
        except TimeoutError as e:
            if on_text:
                on_text("")  # 失败的尝试不算数：退避期间被取消也不留半截文字
            raise ModelError("transient", f"一次调用超过 {self.config.call_timeout_s} s") from e
        except ModelError:
            if on_text:
                on_text("")
            raise

    async def _once(self, body: dict[str, Any], on_text) -> Completion:
        import httpx
        key = os.environ.get(self.config.api_key_env, "")
        url = self.config.base_url.rstrip("/") + "/chat/completions"
        out = Completion()
        calls: dict[int, dict[str, str]] = {}
        if on_text:
            on_text("")
        if not self._quiet.is_set():   # 保活请求正占着那条连接：等它一下，不然这次调用要另开一条（又查一次域名）
            try:
                await asyncio.wait_for(self._quiet.wait(), WARM_WAIT_S)
            except asyncio.TimeoutError:
                pass
        self._calls += 1
        try:
            client = self._http()
            request = client.build_request("POST", url, json=body, headers={"Authorization": f"Bearer {key}"})
            # 发出去到收到响应头单独计时：留着的连接断在半路时（换了接入点、对端悄悄关了）没有人会回，
            # 不单独计时就要等满 idle_timeout_s。超时把这条连接扔掉，重试走新连接
            try:
                async with asyncio.timeout(self.config.first_byte_timeout_s):
                    resp = await client.send(request, stream=True)
            except TimeoutError as e:
                raise ModelError("transient", f"发出去 {self.config.first_byte_timeout_s:g} s 没有回音") from e
            async with contextlib.aclosing(resp):
                if resp.status_code != 200:
                    raw = (await resp.aread()).decode("utf-8", "replace")
                    raise _classify(resp.status_code, raw, {k.lower(): v for k, v in resp.headers.items()})
                lines = resp.aiter_lines()
                async for line in lines:
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    chunk = json.loads(data)
                    _merge_chunk(chunk, out, calls, on_text)
                # [DONE] 后面还有分块传输的结尾没读：不读完，这条连接就不能接着用，httpx 会直接关掉它，下一句又要
                # 新建连接、查域名。厂商迟迟不结束的不等，照旧关掉
                try:
                    async with asyncio.timeout(DRAIN_S):
                        async for _ in lines:
                            pass
                except TimeoutError:
                    pass
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise ModelError("transient", f"{type(e).__name__}: {e}") from e
        except ValueError as e:
            raise ModelError("transient", f"流式数据解析失败：{e}") from e
        finally:
            self._calls -= 1
        # 厂商没给 id 时留空，由循环分配会话内唯一的 id
        out.tool_calls = [ToolCall(c["id"], c["name"], c["arguments"] or "{}") for _, c in sorted(calls.items())]
        return out


def _merge_chunk(chunk: dict[str, Any], out: Completion, calls: dict[int, dict[str, str]], on_text) -> None:
    usage = chunk.get("usage")
    if usage:
        out.prompt_tokens = usage.get("prompt_tokens", 0) or 0
        out.completion_tokens = usage.get("completion_tokens", 0) or 0
        out.cached_tokens = (usage.get("prompt_cache_hit_tokens")
                             or (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    for choice in chunk.get("choices") or []:
        delta = choice.get("delta") or {}
        if delta.get("content"):
            out.text += delta["content"]
            if on_text:
                on_text(out.text)
        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
        if reasoning:
            out.reasoning += reasoning
        for tc in delta.get("tool_calls") or []:
            index = tc.get("index")
            if index is None:  # 有的厂商不给 index：带新 id 的算新调用，不带 id 的接着上一个
                last = max(calls) if calls else None
                new_call = last is None or (tc.get("id") and tc["id"] != calls[last]["id"])
                index = len(calls) if new_call else last
            slot = calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
            if tc.get("id"):
                slot["id"] = tc["id"]
            fn = tc.get("function") or {}
            if fn.get("name"):
                slot["name"] += fn["name"]
            if fn.get("arguments"):
                slot["arguments"] += fn["arguments"]
        if choice.get("finish_reason"):
            out.finish_reason = choice["finish_reason"]
