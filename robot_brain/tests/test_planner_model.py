"""模型客户端：流式解析、错误分类、重试、请求体。"""

import asyncio
import json
import unittest
from unittest import mock

from robot_brain.planner.config import ModelConfig
from robot_brain.planner.model import (Completion, ModelError, OpenAIChatModel, RetryPolicy,
                                       _classify, _merge_chunk, with_retry)

try:
    import httpx
except ImportError:  # 板子上不一定装了；纯逻辑部分照样测
    httpx = None


def sse(*chunks) -> bytes:
    return "".join(f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks).encode() + b"data: [DONE]\n\n"


STREAM = [
    {"choices": [{"delta": {"reasoning_content": "先想"}}]},
    {"choices": [{"delta": {"content": "好的，"}}]},
    {"choices": [{"delta": {"content": "我去"}}]},
    {
        "choices": [
            {"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "propose", "arguments": '{"cap'}}]}}
        ]
    },
    {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": 'ability_id":"x"}'}}]}}]},
    {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    {"choices": [], "usage": {"prompt_tokens": 1200, "completion_tokens": 30, "prompt_cache_hit_tokens": 1024}},
]


class MergeTest(unittest.TestCase):
    def test_stream_pieces(self):
        out, slots, seen = Completion(), {}, []
        for chunk in STREAM:
            _merge_chunk(chunk, out, slots, seen.append)
        self.assertEqual((out.text, out.reasoning, out.finish_reason), ("好的，我去", "先想", "tool_calls"))
        self.assertEqual(slots[0], {"id": "c1", "name": "propose", "arguments": '{"capability_id":"x"}'})
        self.assertEqual((out.prompt_tokens, out.completion_tokens, out.cached_tokens), (1200, 30, 1024))
        self.assertEqual(seen, ["好的，", "好的，我去"])  # 收到的是到目前为止的全部文字

    def test_tool_calls_without_index(self):
        out, slots = Completion(), {}
        for tc in ({"id": "a", "function": {"name": "query", "arguments": "{\"k"}},
                   {"function": {"arguments": "ind\":\"memory\"}"}},
                   {"id": "b", "function": {"name": "ask", "arguments": "{}"}}):
            _merge_chunk({"choices": [{"delta": {"tool_calls": [tc]}}]}, out, slots, None)
        self.assertEqual([(c["id"], c["name"], c["arguments"]) for _, c in sorted(slots.items())],
                         [("a", "query", '{"kind":"memory"}'), ("b", "ask", "{}")])

    def test_openai_cached_tokens(self):
        out = Completion()
        _merge_chunk({"usage": {"prompt_tokens": 10, "prompt_tokens_details": {"cached_tokens": 8}}}, out, {}, None)
        self.assertEqual(out.cached_tokens, 8)


class ClassifyTest(unittest.TestCase):
    def test_kinds(self):
        e = _classify(429, "slow down", {"retry-after": "2"})
        self.assertEqual((e.kind, e.retry_after), ("transient", 2.0))
        self.assertEqual(_classify(503, "", {}).kind, "transient")
        self.assertEqual(_classify(400, "This model's maximum context length is 65536 tokens", {}).kind, "overflow")
        self.assertEqual(_classify(400, "invalid tool schema", {}).kind, "fatal")
        self.assertEqual(_classify(401, "bad key", {}).kind, "fatal")


class RetryTest(unittest.IsolatedAsyncioTestCase):
    async def run_script(self, script, policy=None):
        it = iter(script)
        calls = []

        async def call():
            calls.append(1)
            item = next(it)
            if isinstance(item, Exception):
                raise item
            return item

        with mock.patch("asyncio.sleep", new=mock.AsyncMock()) as sleep:
            try:
                return await with_retry(call, policy or RetryPolicy(), "test"), len(calls), sleep
            except ModelError as e:
                return e, len(calls), sleep

    async def test_transient_then_ok(self):
        ok = Completion(text="好", finish_reason="stop")
        with self.assertLogs("robot_brain.planner.model", "WARNING"):
            out, n, sleep = await self.run_script([ModelError("transient", "503"), Completion(), ok])
        self.assertIs(out, ok)
        self.assertEqual(n, 3)  # 流断在半路（没有 finish_reason）也重试
        self.assertEqual(sleep.await_count, 2)

    async def test_empty_but_finished_is_valid(self):
        out, n, _ = await self.run_script([Completion(finish_reason="stop")])
        self.assertEqual((out.text, n), ("", 1))

    async def test_fatal_not_retried(self):
        out, n, _ = await self.run_script([ModelError("fatal", "401")])
        self.assertEqual((out.kind, n), ("fatal", 1))

    async def test_gives_up(self):
        with self.assertLogs("robot_brain.planner.model", "WARNING"):
            out, n, _ = await self.run_script([ModelError("transient", "x")] * 3, RetryPolicy(max_retries=2))
        self.assertEqual((out.kind, n), ("transient", 3))

    async def test_stops_retrying_when_the_person_has_waited_long_enough(self):
        """重试受整轮等待时限约束。"""
        now = [0.0]

        async def call():
            now[0] += 8.0                      # 每次尝试 8 s 没有回音
            raise ModelError("transient", "发出去 8 s 没有回音")

        with mock.patch("asyncio.sleep", new=mock.AsyncMock()) as sleep:
            with self.assertLogs("robot_brain.planner.model", "WARNING") as logs:
                with self.assertRaises(ModelError):
                    await with_retry(
                        call, RetryPolicy(jitter=0), "planning", give_up_after_s=30.0, clock=lambda: now[0]
                    )
        self.assertEqual(now[0], 32.0)         # 第 4 次失败时已经过了 30 s：不再试（不设时限会试 6 次、48 s 以上）
        self.assertEqual(sleep.await_count, 3)
        self.assertIn("不再重试", logs.output[-1])

    async def test_deadline_does_not_cut_a_first_attempt(self):
        """时限只管要不要再试：第一次就成的，用了多久都算数。"""
        now = [0.0]
        ok = Completion(text="好", finish_reason="stop")

        async def call():
            now[0] += 45.0
            return ok

        self.assertIs(await with_retry(call, RetryPolicy(), "planning", give_up_after_s=30.0, clock=lambda: now[0]), ok)

    def test_delays(self):
        p = RetryPolicy(jitter=0)
        self.assertEqual([p.delay(i, None) for i in (1, 2, 3, 6)], [0.5, 1.0, 2.0, None])
        self.assertEqual(RetryPolicy(max_retries=10, jitter=0).delay(10, None), 10.0)
        self.assertEqual(p.delay(1, 3.0), 3.0)
        self.assertIsNone(p.delay(1, 60.0))  # 要等太久：不重试


@unittest.skipIf(httpx is None, "没有 httpx")
class ClientTest(unittest.IsolatedAsyncioTestCase):
    def client(self, handler, **kw):
        config = ModelConfig(base_url="https://llm.example/v1", model="m1", context_window=131072,
                             api_key_env="TEST_LLM_KEY",
                             extra={"planning": {"thinking": {"type": "enabled"}}}, **kw)
        model = OpenAIChatModel(config, RetryPolicy(max_retries=1, base_s=0, jitter=0))
        model._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(model.close)
        return model

    async def test_request_and_stream(self):
        seen = {}

        def handler(request):
            seen["url"] = str(request.url)
            seen["auth"] = request.headers["authorization"]
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, content=sse(*STREAM), headers={"content-type": "text/event-stream"})

        model = self.client(handler)
        with mock.patch.dict("os.environ", {"TEST_LLM_KEY": "sk-test"}):
            out = await model.complete([{"role": "user", "content": "hi"}], tools=[{"type": "function"}],
                                       purpose="planning")
        self.assertEqual(seen["url"], "https://llm.example/v1/chat/completions")
        self.assertEqual(seen["auth"], "Bearer sk-test")
        body = seen["body"]
        self.assertEqual((body["model"], body["stream"], body["max_tokens"]), ("m1", True, 8192))
        self.assertEqual(body["thinking"], {"type": "enabled"})  # 按用途追加
        self.assertEqual(body["stream_options"], {"include_usage": True})
        self.assertEqual([c.name for c in out.tool_calls], ["propose"])
        self.assertEqual(json.loads(out.tool_calls[0].arguments), {"capability_id": "x"})

    async def test_connection_is_kept_warm_between_calls(self):
        """调用之间保留连接，减少重复建连。"""
        seen = []

        async def handler(request):
            seen.append((request.method, request.url.path, request.headers.get("authorization")))
            if request.method == "POST":
                await asyncio.sleep(0.15)                      # 一次调用进行中
                return httpx.Response(200, content=sse(*STREAM), headers={"content-type": "text/event-stream"})
            return httpx.Response(200, json={"data": []})

        model = self.client(handler, keep_warm_s=0.03)
        with mock.patch.dict("os.environ", {"TEST_LLM_KEY": "sk-test"}):
            await model.start()
            await model.start()                                # 起两次也只有一个保活
            await asyncio.sleep(0.1)
            pings = [x for x in seen if x[0] == "GET"]
            self.assertTrue(2 <= len(pings) <= 5, seen)
            self.assertEqual(pings[0], ("GET", "/v1/models", "Bearer sk-test"))
            before = len(seen)
            await model.complete([], tools=None, purpose="planning")
            during = seen[before:]
            self.assertEqual([x[0] for x in during].count("POST"), 1)
            self.assertLessEqual([x[0] for x in during].count("GET"), 1, during)   # 调用在走时不发保活
            await asyncio.sleep(0.08)
            self.assertGreater(len([x for x in seen if x[0] == "GET"]), len(pings))   # 调用完接着保活
            await model.close()
            count = len(seen)
            await asyncio.sleep(0.08)
            self.assertEqual(len(seen), count)                 # 关了就不发了

    async def test_connection_is_reused_after_a_call(self):
        """读完结束标记后的响应流，允许复用连接。"""
        accepted, requests = [], []
        body = sse(*STREAM)

        async def serve(reader, writer):
            accepted.append(writer)
            try:
                while True:
                    head = await reader.readuntil(b"\r\n\r\n")
                    length = int(next(line.split(b":")[1] for line in head.split(b"\r\n")
                                      if line.lower().startswith(b"content-length")))
                    await reader.readexactly(length)
                    requests.append(head.split(b" ")[1])
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                                 b"Transfer-Encoding: chunked\r\n\r\n")
                    writer.write(b"%x\r\n%s\r\n" % (len(body), body))
                    await writer.drain()
                    await asyncio.sleep(0.05)                 # 结尾晚一点到：客户端读到 [DONE] 时它还没来
                    writer.write(b"0\r\n\r\n")
                    await writer.drain()
            except (asyncio.IncompleteReadError, ConnectionError):
                pass
            finally:
                writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        port = server.sockets[0].getsockname()[1]
        model = OpenAIChatModel(ModelConfig(base_url=f"http://127.0.0.1:{port}/v1", model="m", context_window=131072,
                                            keep_warm_s=0), RetryPolicy(max_retries=0))
        self.addAsyncCleanup(model.close)
        with mock.patch.dict("os.environ", {"LLM_API_KEY": "sk-test"}):
            for _ in range(3):
                out = await model.complete([{"role": "user", "content": "hi"}], tools=None, purpose="planning")
                self.assertEqual(out.text, "好的，我去")
        self.assertEqual((len(requests), len(accepted)), (3, 1))   # 三次调用，一条连接

    async def test_no_answer_on_a_dead_connection_is_retried_on_a_new_one(self):
        """复用失效连接且没有收到答案时，重连重试。"""
        accepted = []
        body = sse(*STREAM)

        async def serve(reader, writer):
            accepted.append(writer)
            first = len(accepted) == 1
            try:
                head = await reader.readuntil(b"\r\n\r\n")
                length = int(next(line.split(b":")[1] for line in head.split(b"\r\n")
                                  if line.lower().startswith(b"content-length")))
                await reader.readexactly(length)
                if first:
                    await reader.read()                       # 不回，等客户端自己放弃
                    return
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                             b"Transfer-Encoding: chunked\r\n\r\n")
                writer.write(b"%x\r\n%s\r\n0\r\n\r\n" % (len(body), body))
                await writer.drain()
                await reader.read()
            except (asyncio.IncompleteReadError, ConnectionError):
                pass
            finally:
                writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        port = server.sockets[0].getsockname()[1]
        model = OpenAIChatModel(ModelConfig(base_url=f"http://127.0.0.1:{port}/v1", model="m", context_window=131072,
                                            keep_warm_s=0, first_byte_timeout_s=0.2),
                                RetryPolicy(max_retries=1, base_s=0, jitter=0))
        self.addAsyncCleanup(model.close)
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        with mock.patch.dict("os.environ", {"LLM_API_KEY": "sk-test"}):
            with self.assertLogs("robot_brain.planner.model", "WARNING") as logs:
                out = await model.complete([{"role": "user", "content": "hi"}], tools=None, purpose="planning")
        self.assertEqual(out.text, "好的，我去")
        self.assertEqual(len(accepted), 2)                     # 没有回音的那条扔了，重试走新连接
        self.assertLess(loop.time() - t0, 2.0)                 # 不是等满 idle_timeout_s（默认 60 s）
        self.assertIn("没有回音", logs.output[0])

    async def test_keep_warm_survives_failures_and_can_be_off(self):
        calls = []

        def handler(request):
            calls.append(request.method)
            if len(calls) <= 2:
                raise httpx.ConnectError("name resolution timed out")
            return httpx.Response(200, json={"data": []})

        model = self.client(handler, keep_warm_s=0.02)
        with self.assertLogs("robot_brain.planner.model", "WARNING") as logs:
            await model.start()
            await asyncio.sleep(0.15)
        self.assertGreater(len(calls), 3)                       # 失败了接着试
        self.assertEqual(len([m for m in logs.output if "保活没成" in m]), 1)   # 连着失败只记一次
        off = self.client(lambda request: calls.append("off") or httpx.Response(200, json={}), keep_warm_s=0)
        await off.start()
        await asyncio.sleep(0.05)
        self.assertNotIn("off", calls)

    async def test_overflow_and_retry(self):
        responses = [httpx.Response(503, text="busy"),
                     httpx.Response(400, text='{"error":"context length exceeded"}')]
        model = self.client(lambda request: responses.pop(0))
        with self.assertLogs("robot_brain.planner.model", "WARNING"):
            with self.assertRaises(ModelError) as cm:
                await model.complete([], tools=None, purpose="summary")
        self.assertEqual(cm.exception.kind, "overflow")

    async def test_failed_attempt_clears_partial_text(self):
        model = OpenAIChatModel(ModelConfig(base_url="http://x", model="m", context_window=131072))
        seen = []

        async def half(body, on_text):
            on_text("半截")
            raise ModelError("transient", "断了")

        model._once = half
        with self.assertRaises(ModelError):
            await model._timed({}, seen.append)
        self.assertEqual(seen, ["半截", ""])

    async def test_call_timeout_is_transient(self):
        async def slow(request):
            await asyncio.sleep(1)
            return httpx.Response(200, content=sse(*STREAM))

        model = self.client(slow, call_timeout_s=0.01)
        with self.assertLogs("robot_brain.planner.model", "WARNING"):
            with self.assertRaises(ModelError) as cm:
                await model.complete([], tools=None, purpose="planning")
        self.assertEqual(cm.exception.kind, "transient")


if __name__ == "__main__":
    unittest.main()
