"""Intent 插件：假引擎 + 真的套接字，按判断服务契约对一遍。不需要装 spacemit_intent。

真引擎只做转换，行为由引擎本身决定；这里验的是插件这一侧：题目和答案的映射、错误码、
hello 的字段、串行和 busy，以及 JG-1～6 这几条一致性用例。
"""

import asyncio
import json
import shutil
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]  # 仓库根
sys.path.insert(0, str(ROOT / "deploy"))
from omni_agent.plugins import intent  # noqa: E402

LIMITS = {"max_questions": 8, "max_options": 64, "max_request_bytes": 65536,
          "question_types": ["choice", "score", "yes_no"]}


class FakeEngine:
    """照 Intent 的返回结构答：choice / score 的概率是对象，noul 回 prob，每题带 action.act_probability。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.delay_s = 0.0

    def call(self, request):
        self.calls.append(request)
        if self.delay_s:
            time.sleep(self.delay_s)
        answers = {}
        for qid, q in request["questions"].items():
            if q["type"] == "noul":
                answers[qid] = {"type": "noul", "noul": 0.9, "confidence": 0.9, "action": {"act_probability": 0.8}}
            elif q["type"] == "choice":
                labels = list(q["criteria"])
                answers[qid] = {"type": "choice", "choice": labels[0],
                                "probabilities": {k: round(1 / len(labels), 4) for k in labels},
                                "confidence": 0.5, "action": {"act_probability": 0.7}}
            else:
                # Intent 的 score：legend、probabilities 都是按下标作键的对象（frontend.cpp）
                k = len(q["criteria"])
                answers[qid] = {"type": "score", "score": round(0.25 * (k - 1), 4),
                                "legend": {str(i): c for i, c in enumerate(q["criteria"])},
                                "probabilities": {str(i): 0.75 if i == 0 else round(0.25 / (k - 1), 4)
                                                  for i in range(k)},
                                "confidence": 0.5, "action": {"act_probability": 0.6}}
        return {"model": "laya-rl-agent", "answers": answers,
                "usage": {"input_tokens": 1, "output_tokens": 1}}


class JudgeCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp(dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.engine = FakeEngine()
        self.socket = str(Path(self.tmp) / "judge.sock")
        self.config = intent.JudgeConfig(socket=self.socket, max_queued=2)
        self.service = intent.JudgeService(self.engine, LIMITS, self.config)
        self.server = asyncio.create_task(intent.serve(self.service, self.socket))
        self.addCleanup(self.server.cancel)
        await self.until(lambda: Path(self.socket).exists())
        self.reader, self.writer = await asyncio.open_unix_connection(self.socket, limit=intent.MAX_LINE + 1)

    async def asyncTearDown(self):
        self.writer.close()

    async def until(self, pred, timeout=2.0):
        loop = asyncio.get_running_loop()
        end, start = loop.time() + timeout, loop.time()
        while not pred():
            if loop.time() > end:
                raise AssertionError(f"等不到条件成立（{timeout}s，从 {start}）")
            await asyncio.sleep(0.01)

    async def read(self):
        line = await asyncio.wait_for(self.reader.readline(), 2)
        return json.loads(line)

    async def send(self, msg):
        self.writer.write((json.dumps(msg, ensure_ascii=False) + "\n").encode())
        await self.writer.drain()

    async def ask(self, cid="j-1", **args):
        await self.send({"v": 1, "type": "cmd", "id": cid, "name": "ask", "args": args})
        return await self.read()


class HelloTest(JudgeCase):
    async def test_jg1_hello_carries_contract_and_limits(self):
        msg = await self.read()
        self.assertEqual(msg["type"], "hello")
        state = msg["data"]["state"]
        self.assertEqual(state["contract"], "judge/1")
        self.assertTrue(state["ready"])
        self.assertEqual(state["limits"], LIMITS)
        self.assertNotIn("model_id", state)

    async def test_running_listener_is_not_replaced(self):
        with self.assertRaises(FileExistsError):
            await asyncio.wait_for(intent.serve(self.service, self.socket), 1)
        reader, writer = await asyncio.open_unix_connection(self.socket)
        try:
            self.assertEqual(json.loads(await reader.readline())["type"], "hello")
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_shutdown_allows_restart_without_removing_a_replacement(self):
        await self.read()
        self.server.cancel()
        await asyncio.wait_for(asyncio.gather(self.server, return_exceptions=True), 2)
        self.assertEqual(await asyncio.wait_for(self.reader.read(), 2), b"")
        path = Path(self.socket)
        self.assertFalse(path.exists())
        done = asyncio.Event()
        runner = asyncio.create_task(intent.serve(self.service, self.socket, shutdown=done))
        self.addCleanup(runner.cancel)
        await self.until(path.is_socket)
        path.unlink()
        path.write_text("replacement")
        done.set()
        await asyncio.wait_for(runner, 2)
        self.assertEqual(path.read_text(), "replacement")
        with self.assertRaises(FileExistsError):
            await intent.serve(self.service, self.socket)

    async def test_shutdown_drains_clients_and_allows_rebind(self):
        path = Path(self.tmp) / "shutdown.sock"
        for _ in range(2):
            done = asyncio.Event()
            server = asyncio.create_task(intent.serve(self.service, str(path), shutdown=done))
            self.addCleanup(server.cancel)
            await self.until(path.is_socket)
            clients = [await asyncio.open_unix_connection(path) for _ in range(2)]
            try:
                for reader, _writer in clients:
                    self.assertEqual(json.loads(await asyncio.wait_for(reader.readline(), 2))["type"], "hello")
                done.set()
                await asyncio.wait_for(server, 2)
                for reader, _writer in clients:
                    self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")
                self.assertFalse(path.exists())
            finally:
                for _reader, writer in clients:
                    writer.close()

    async def test_sigterm_while_the_core_is_connected(self):
        path = Path(self.tmp) / "term.sock"
        script = """
import asyncio, sys
sys.path.insert(0, sys.argv[1])
from omni_agent.plugins import intent
cfg = intent.JudgeConfig(socket=sys.argv[2])
asyncio.run(intent._run(intent.JudgeService(object(), {}, cfg)))
"""
        proc = await asyncio.create_subprocess_exec(sys.executable, "-B", "-c", script,
                                                    str(ROOT / "deploy"), str(path))
        try:
            await self.until(path.is_socket, timeout=8)
            reader, writer = await asyncio.open_unix_connection(path)
            try:
                self.assertEqual(json.loads(await asyncio.wait_for(reader.readline(), 2))["type"], "hello")
                proc.send_signal(signal.SIGTERM)
                self.assertEqual(await asyncio.wait_for(proc.wait(), 4), 0)
                self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")
                self.assertFalse(path.exists())
            finally:
                writer.close()
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()


class ModelNameTest(unittest.TestCase):
    def test_intent_reports_release_separately_from_the_engine_name(self):
        cfg = intent.JudgeConfig(model_id="pinned")
        service = intent.JudgeService(SimpleNamespace(provider="intent"), LIMITS, cfg, model="laya-rl-agent")
        self.assertEqual(service.state()["model"], "laya-rl-agent")
        self.assertEqual(service.state()["model_id"], "pinned")

    def test_hello_reports_the_loaded_model(self):
        """hello 报实际加载的模型：引擎回复里的名字 > 模型目录名 > 预设名（原来写死成 laya）。"""
        def model(config=None, **kw):
            return intent.JudgeService(
                FakeEngine(), LIMITS, intent.JudgeConfig(**(config or {})), **kw).state()["model"]

        self.assertEqual(model({"model_dir": "/m/laya-ft"}, model="acme-judge-v2"), "acme-judge-v2")
        self.assertEqual(model({"model_dir": "/m/laya-ft"}), "laya-ft")
        self.assertEqual(model({"engine": "laya-small"}), "laya-small")
        self.assertEqual(intent.warm(FakeEngine())["model"], "laya-rl-agent")  # 预热的回复交给 JudgeService


class BacklogTest(JudgeCase):
    async def test_client_that_stops_reading_is_cut(self):
        """一直发 status 却不读回复：积压超过上限被断开（信封 E-5），不卡住桥，别的连接照常。

        上限调小到 64 KiB：回复很短，按 2 MiB 要发上万条，板子上（ke）要十几秒。"""
        old, intent.MAX_BACKLOG = intent.MAX_BACKLOG, 64 << 10
        self.addCleanup(setattr, intent, "MAX_BACKLOG", old)
        await self.read()  # hello
        _, slow = await asyncio.open_unix_connection(self.socket)
        line = b'{"v":1,"type":"cmd","id":"s","name":"status","args":{}}\n'

        async def flood():
            for i in range(400_000):
                slow.write(line)
                if i % 500 == 0:
                    await slow.drain()

        with self.assertRaises(ConnectionError):  # 超时（TimeoutError 也是 OSError）不算断开
            await asyncio.wait_for(flood(), 60)
        await self.send({"v": 1, "type": "cmd", "id": "j-1", "name": "status", "args": {}})
        reply = await self.read()
        self.assertTrue(reply["ok"])
        slow.close()


class AskTest(JudgeCase):
    async def test_jg2_three_question_types(self):
        await self.read()  # hello
        reply = await self.ask(context="用户说：往前走两米。", questions={
            "act_now": {"type": "yes_no", "instructions": "是不是要求现在做动作？"},
            "intent": {"type": "choice", "instructions": "做哪个动作？",
                       "criteria": {"move": "走", "sit": "坐"}},
            "how_sure": {"type": "score", "instructions": "有多确定？", "criteria": ["不确定", "确定"]},
        })
        self.assertTrue(reply["ok"], reply)
        answers = reply["data"]["answers"]
        self.assertEqual(set(answers), {"act_now", "intent", "how_sure"})
        self.assertEqual(answers["act_now"], {"type": "yes_no", "probability": 0.9, "confidence": 0.9})
        self.assertEqual(answers["intent"]["choice"], "move")
        self.assertEqual(set(answers["intent"]["probabilities"]), {"move", "sit"})
        self.assertEqual(answers["how_sure"], {"type": "score", "score": 0.25, "probabilities": [0.75, 0.25],
                                               "confidence": 0.5})
        self.assertGreaterEqual(reply["data"]["latency_ms"], 0)
        self.assertEqual(reply["data"]["x"]["act_probability"]["act_now"], {"act_probability": 0.8})
        # 转过去的样子：yes_no 在引擎那边是 noul，其它原样
        sent = self.engine.calls[-1]["questions"]
        self.assertEqual((sent["act_now"]["type"], sent["intent"]["type"]), ("noul", "choice"))

    async def test_context_object_becomes_text(self):
        await self.read()
        await self.ask(context={"utt": "坐下"}, questions={"q": {"type": "yes_no", "instructions": "?"}})
        self.assertEqual(self.engine.calls[-1]["state"], json.dumps({"utt": "坐下"}, ensure_ascii=False))

    async def test_jg3_too_many_options(self):
        await self.read()
        reply = await self.ask(questions={"q": {"type": "choice", "instructions": "?",
                                                "criteria": {str(i): "x" for i in range(65)}}})
        self.assertEqual((reply["ok"], reply["code"]), (False, "bad_request"))

    async def test_too_many_questions_and_empty(self):
        await self.read()
        many = {str(i): {"type": "yes_no", "instructions": "?"} for i in range(9)}
        self.assertEqual((await self.ask(cid="a", questions=many))["code"], "bad_request")
        self.assertEqual((await self.ask(cid="b", questions={}))["code"], "bad_request")

    async def test_jg4_unknown_question_type(self):
        await self.read()
        reply = await self.ask(questions={"q": {"type": "vote", "instructions": "?", "criteria": {"a": "x", "b": "y"}}})
        self.assertEqual((reply["ok"], reply["code"]), (False, "unsupported"))

    async def test_jg5_same_request_twice(self):
        await self.read()
        q = {"q": {"type": "choice", "instructions": "?", "criteria": {"a": "x", "b": "y"}}}
        one = await self.ask(cid="a", questions=q)
        two = await self.ask(cid="b", questions=q)
        self.assertEqual(one["data"]["answers"], two["data"]["answers"])

    async def test_jg6_not_ready(self):
        await self.read()
        self.service.ready = False
        reply = await self.ask(questions={"q": {"type": "yes_no", "instructions": "?"}})
        self.assertEqual((reply["ok"], reply["code"]), (False, "not_ready"))

    async def test_status(self):
        await self.read()
        await self.send({"v": 1, "type": "cmd", "id": "s", "name": "status", "args": {}})
        reply = await self.read()
        self.assertEqual(reply["data"], self.service.state())

    async def test_unknown_command(self):
        await self.read()
        await self.send({"v": 1, "type": "cmd", "id": "x", "name": "dump", "args": {}})
        self.assertEqual((await self.read())["code"], "unsupported")


class BusyTest(JudgeCase):
    async def test_asks_are_serial_and_overflow_is_busy(self):
        await self.read()
        self.engine.delay_s = 0.2
        q = {"q": {"type": "yes_no", "instructions": "?"}}
        await self.send({"v": 1, "type": "cmd", "id": "1", "name": "ask", "args": {"questions": q}})
        await self.send({"v": 1, "type": "cmd", "id": "2", "name": "ask", "args": {"questions": q}})
        await self.send({"v": 1, "type": "cmd", "id": "3", "name": "ask", "args": {"questions": q}})
        replies = [await self.read(), await self.read(), await self.read()]
        by_id = {r["id"]: r for r in replies}
        self.assertTrue(by_id["1"]["ok"])
        self.assertTrue(by_id["2"]["ok"])
        self.assertEqual(by_id["3"]["code"], "busy")  # max_queued=2
        self.assertEqual(len(self.engine.calls), 2)   # 引擎一次只答一道


class IntentAdapterTest(unittest.TestCase):
    def test_native_sdk_uses_selected_directory(self):
        sdk = SimpleNamespace(IntentConfig=mock.Mock(), IntentEngine=mock.Mock(return_value=FakeEngine()))
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
                sys.modules, {"spacemit_intent": sdk}):
            config = intent.JudgeConfig(model_dir=directory, threads=2, pad_multiple=16)
            adapter = intent.IntentAdapter(config)
            native = sdk.IntentConfig.preset.return_value
            sdk.IntentConfig.preset.assert_called_once_with("laya")
            sdk.IntentEngine.assert_called_once_with(native)
            self.assertEqual((native.model_dir, native.num_threads, native.pad_multiple), (directory, 2, 16))
            service = intent.JudgeService(adapter, adapter.limits, config)
            self.assertEqual(service.state()["engine"], "intent")
            result = service.ask({"context": "你好", "questions": {
                "q": {"type": "choice", "instructions": "选一项", "criteria": ["问候", "其他"]}}})
            self.assertEqual(result["answers"]["q"]["choice"], "问候")

    def test_wrong_model_is_rejected_before_loading(self):
        catalog = mock.Mock()
        catalog.verify_model.side_effect = ValueError("wrong checksum")
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
                sys.modules, {"spacemit_intent.models": catalog}), mock.patch.object(
                intent.IntentAdapter, "bindings") as bind:
            with self.assertRaisesRegex(ValueError, "wrong checksum"):
                intent.IntentAdapter(intent.JudgeConfig(model_dir=directory, model_id="pinned"))
            catalog.verify_model.assert_called_once_with("pinned", directory)
            bind.assert_not_called()

    def test_no_download_or_legacy_fallback(self):
        with mock.patch.object(intent.IntentAdapter, "bindings") as bind:
            with self.assertRaises(ValueError):
                intent.IntentAdapter(intent.JudgeConfig())
            bind.assert_not_called()
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(sys.modules, {"spacemit_intent": None}):
            with self.assertRaises(ModuleNotFoundError):
                intent.IntentAdapter(intent.JudgeConfig(model_dir=directory))

    def test_failed_warmup_never_reports_ready(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(intent.IntentAdapter, "bindings") as bind:
            create = mock.Mock()
            bind.return_value = mock.Mock(), create
            create.return_value.call.side_effect = [RuntimeError("model error"), {"answers": {}}]
            for args in (["--check"], []):
                with self.subTest(args=args), mock.patch.object(intent, "serve") as serve, self.assertLogs(intent.log):
                    rc = intent.main(["--model-dir", directory, *args])
                    self.assertNotEqual(rc, 0)
                    serve.assert_not_called()


class JudgeHandshakeTest(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_contract_is_not_ready(self):
        from robot_brain.fast.judge import JudgeLink

        for state in (None, ["bad"], {"contract": "judge/2", "ready": True}):
            with self.subTest(state=state):
                link = JudgeLink()
                link.conn = mock.Mock()
                with self.assertLogs(level="ERROR"):
                    await link._on_hello({"state": state})
                link.conn.writer.close.assert_called_once()
                self.assertFalse(link.ready)


class WarmTest(unittest.TestCase):
    def test_warm_calls_the_engine_once(self):
        engine = FakeEngine()
        intent.warm(engine)
        self.assertEqual(len(engine.calls), 1)
        self.assertEqual(next(iter(engine.calls[0]["questions"].values()))["type"], "noul")


if __name__ == "__main__":
    unittest.main()


class JudgeStateTest(unittest.IsolatedAsyncioTestCase):
    """J-1：先报没就绪、加载完推 state.changed 的判断服务（别的实现可以这样），大脑要跟着变，不等重连。"""

    async def test_ready_follows_state_changed(self):
        from robot_brain.fast.judge import JudgeConfig, JudgeLink
        tmp = tempfile.mkdtemp(dir="/tmp")
        self.addCleanup(shutil.rmtree, tmp, True)
        path = str(Path(tmp) / "judge.sock")
        state = {"contract": "judge/1", "ready": False, "engine": "fake", "limits": LIMITS}
        peers = []

        def line(kind, seq, data, **extra):
            msg = {"v": 1, "type": kind, **extra, "seq": seq, "stamp_ns": seq + 1, "clock_domain": "monotonic",
                   "data": data}
            return (json.dumps(msg, ensure_ascii=False) + "\n").encode()

        async def serve(reader, writer):
            peers.append(writer)
            writer.write(line("hello", 0, {"protocol": 1, "contract": "judge/1", "state": state}))
            await writer.drain()
            await reader.read()   # 等大脑那头关
            writer.close()

        server = await asyncio.start_unix_server(serve, path=path)
        self.addAsyncCleanup(asyncio.wait_for, server.wait_closed(), 2)
        self.addCleanup(server.close)
        judge = JudgeLink(None, JudgeConfig(socket=path, reconnect_s=10))
        await judge.start()
        self.addAsyncCleanup(judge.stop)
        for _ in range(200):
            if judge.online:
                break
            await asyncio.sleep(0.01)
        self.assertEqual((judge.online, judge.ready), (True, False))
        peers[0].write(line("event", 1, {**state, "ready": True}, name="state.changed"))
        await peers[0].drain()
        for _ in range(200):
            if judge.ready:
                break
            await asyncio.sleep(0.01)
        self.assertTrue(judge.ready)


class StubJudge:
    """快脑那一侧的假判断服务：按设置好的答案回，记下问的是哪些选项。"""

    def __init__(self, choice=None, picked=0.9, ready=True, intent_threshold=0.5):
        from robot_brain.fast.judge import JudgeConfig
        self.choice, self.picked, self.ready = choice, picked, ready
        self.config = JudgeConfig(intent_threshold=intent_threshold)
        self.max_options = 64
        self.asked = []

    async def choose(self, text, criteria):
        from robot_brain.fast.judge import Verdict
        self.asked.append((text, dict(criteria)))
        if not self.ready or self.choice is None:
            return None
        return Verdict(self.choice, self.picked)


def make_plain():
    from test_fast import make_brain
    return make_brain()


class ConsultTest(unittest.IsolatedAsyncioTestCase):
    """接了判断服务之后它是主路径：它选哪个动作就执行哪个，语法只负责抽数值。"""

    def brain(self, judge, labels=None):
        from test_fast import make_brain
        b = make_brain()
        b.judge = judge
        b.labels = dict(labels or {})
        return b

    async def decide(self, b, text):
        d = b.decide(text)
        self.assertEqual(d.kind, "ask", d.reason)
        return await b.consult(d, text)

    async def test_judge_picks_the_action(self):
        judge = StubJudge(choice="坐下")
        got = await self.decide(self.brain(judge), "坐下吧")
        self.assertEqual((got.kind, got.matches[0].cap.id), ("act", "body:sit"))
        asked = judge.asked[0][1]
        self.assertIn("走一段距离", asked)      # 选项的措辞默认用能力目录的标题
        self.assertIn("停下", asked)            # 叫停总在选项里
        self.assertIn("以上都不是", asked)
        # 这一项要盖住"白名单外的事"，不只是闲聊：否则"去会议室"会被硬塞进"往前走"
        self.assertIn("没有列出的事", asked["以上都不是"])
        self.assertEqual(judge.asked[0][0], "坐下吧")  # 不再替机器人编一个"正在原地站着"

    async def test_the_verdict_is_logged(self):
        # 真机实测时日志里看不出快脑问没问判断服务、选了什么，只能事后重放
        with self.assertLogs("robot_brain.fast", "INFO") as logs:
            await self.decide(self.brain(StubJudge(choice="坐下", picked=0.97)), "坐下吧")
            await self.decide(self.brain(StubJudge(choice=None)), "往前走")
        self.assertRegex(logs.output[0], r"判断服务选了「坐下」（0\.97，\d+ ms）$")
        self.assertNotIn("坐下吧", "\n".join(logs.output))
        self.assertRegex(logs.output[1], r"判断服务没给答案（\d+ ms），退回语法$")
        self.assertNotIn("往前走", "\n".join(logs.output))

    async def test_narration_is_not_asked(self):
        # 转述在规则这层就交慢脑，不问判断服务：问了它也只能在动作里硬挑一个
        judge = StubJudge(choice="坐下")
        d = self.brain(judge).decide("我刚才坐下了")
        self.assertEqual((d.kind, d.reason.split("：")[0]), ("slow", "narrate"))
        self.assertEqual(judge.asked, [])

    async def test_judge_alone_decides_even_when_grammar_disagrees(self):
        # 语法说"趴下"，判断服务说"坐下"：以判断服务为准（错误靠微调解决）
        got = await self.decide(self.brain(StubJudge(choice="坐下")), "趴一会吧")
        self.assertEqual(got.matches[0].cap.id, "body:sit")

    async def test_direction_or_quantity_the_pick_cannot_take_goes_slow(self):
        # 横移指令的识别变体不可被高置信度判断改为趴下。
        for text in ("向右横一两米", "向右横于一年", "向右平移半米", "两米", "往后一点"):
            got = await self.decide(self.brain(StubJudge(choice="坐下", picked=1.0)), text)
            self.assertEqual((got.kind, got.reason.split("：")[0]), ("slow", "args"), text)
            self.assertIn("坐下", got.reason)

    async def test_direction_and_quantity_the_pick_takes_still_act(self):
        got = await self.decide(self.brain(StubJudge(choice="走一段距离")), "往前走1.5米")
        self.assertEqual((got.kind, got.matches[0].cap.id), ("act", "body:move_relative"))
        got = await self.decide(self.brain(StubJudge(choice="坐下")), "坐下吧")      # 没有方向和数值：照旧
        self.assertEqual(got.kind, "act")
        got = await self.decide(self.brain(StubJudge(choice="停下")), "别往前走了")   # 叫停不受这条影响
        self.assertEqual(got.kind, "stop")

    async def test_numbers_come_from_the_sentence(self):
        got = await self.decide(self.brain(StubJudge(choice="走一段距离")), "往前走1.5米")
        self.assertEqual((got.matches[0].cap.id, got.matches[0].args["distance_m"]), ("body:move_relative", 1.5))

    async def test_two_step_survives_when_judge_picks_the_walk(self):
        got = await self.decide(self.brain(StubJudge(choice="走一段距离")), "往左走两米")
        self.assertEqual([m.cap.id for m in got.matches], ["body:rotate_relative", "body:move_relative"])
        self.assertEqual(got.matches[1].args["distance_m"], 2.0)

    async def test_stop_option_stops(self):
        got = await self.decide(self.brain(StubJudge(choice="停下")), "到这儿就好")
        self.assertEqual(got.kind, "stop")

    async def test_none_goes_slow(self):
        got = await self.decide(self.brain(StubJudge(choice="以上都不是")), "你好")
        self.assertEqual(got.kind, "slow")
        self.assertIn("以上都不是", got.reason)

    async def test_no_answer_falls_back_to_grammar(self):
        got = await self.decide(self.brain(StubJudge(choice=None)), "往前走")
        self.assertEqual(got.kind, "act")
        self.assertEqual(got.matches[0].cap.id, "body:move_relative")

    async def test_no_answer_keeps_the_rules_the_judge_was_trusted_with(self):
        # 判断服务没答案（超时、断开、重启加载中），要回到离线规则。
        # 原来直接拿语法抽出的动作去做，"不要往前走"会往前走一米，"停下"反而交了慢脑
        cases = {"不要往前走": "slow", "先别坐下": "slow", "往前走": "act"}
        for text, kind in cases.items():
            with self.subTest(text=text):
                got = await self.decide(self.brain(StubJudge(choice=None)), text)
                self.assertEqual(got.kind, kind, got.reason)
                self.assertEqual(kind, make_plain().decide(text).kind)  # 和不接判断服务时一样

    async def test_explicit_stop_never_waits_for_a_judge(self):
        for pick in ("坐下", "站起来", None):
            judge = StubJudge(choice=pick, picked=1.0)
            brain = self.brain(judge)
            for line in ("停", "停下", "别动", "停一下", "站住", "不要动", "停下来", "别走了",
                         "停停停", "快停下", "停住", "定住", "好了别走了", "stop", "请停下！", "STOP."):
                self.assertEqual(brain.decide(line).kind, "stop", line)
                self.assertEqual(make_plain().decide(line).kind, "stop", line)
            self.assertEqual(judge.asked, [])

    async def test_stop_mentioned_in_context_is_not_a_direct_command(self):
        brain = self.brain(StubJudge(choice="以上都不是"))
        for line in ("别停", "不要停下", "站住吗？", "如果我说停下", "先坐下再停下",
                     "他说“站住”", "把“停下”翻译成英文", "别走过去", "不停地走", "停车场"):
            self.assertNotEqual(brain.decide(line).kind, "stop", line)

    async def test_low_pick_falls_back_to_grammar(self):
        # 判断服务自己也没把握：退回语法，语法认得出就照语法执行
        got = await self.decide(self.brain(StubJudge(choice="坐下", picked=0.1)), "往前走")
        self.assertEqual((got.kind, got.matches[0].cap.id), ("act", "body:move_relative"))

    async def test_unknown_answer_falls_back(self):
        got = await self.decide(self.brain(StubJudge(choice="走一段距离")), "往前走两米")
        self.assertEqual(got.matches[0].args["distance_m"], 2.0)

    async def test_deploy_labels_are_the_option_wording(self):
        judge = StubJudge(choice="往前走")
        b = self.brain(judge, {"body:move_relative": "往前走", "body:sit": "蹲下来", "stop": "停", "none": "没让做事"})
        got = await self.decide(b, "往前")
        self.assertEqual(got.matches[0].cap.id, "body:move_relative")
        asked = judge.asked[0][1]
        # 表里没列的（转身、站、趴、招手、环顾、去某个地方）不进选项：那是 S1 的白名单
        self.assertEqual(set(asked), {"往前走", "蹲下来", "停", "没让做事"})

    def dog(self, judge):
        """狗的白名单：前后走、转、站、坐、趴、招手；导航、环顾不在里面。"""
        from robot_brain.fast import NONE_LABEL, STOP_LABEL
        return self.brain(judge, {"body:move_relative": "往前走", "body:rotate_relative": "原地转身",
                                  "body:stand": "站起来", "body:sit": "坐下", "body:lie_down": "趴下",
                                  "body:wave": "打招呼", STOP_LABEL: "停下", NONE_LABEL: "以上都不是"})

    async def test_grammar_outside_the_allowlist_goes_slow_without_asking(self):
        # 语法认出是导航：白名单里没有，不问判断服务（问了它只能在白名单里硬挑一个）
        judge = StubJudge(choice="往前走")
        b = self.dog(judge)
        for text in ("去客厅", "环顾四周"):
            with self.subTest(text=text):
                d = b.decide(text)
                self.assertEqual(d.kind, "slow")
                self.assertIn("scope", d.reason)
        self.assertEqual(judge.asked, [])

    async def test_options_leave_out_what_is_not_allowed(self):
        # 语法认不出的白名单外说法（"带我去会议室看看"）照样问，但选项里没有导航，"以上都不是"兜住
        judge = StubJudge(choice="以上都不是")
        b = self.dog(judge)
        got = await self.decide(b, "带我去会议室看看")
        asked = judge.asked[0][1]
        self.assertNotIn("去一个地方", asked)
        self.assertNotIn("环顾四周", asked)
        self.assertEqual(got.kind, "slow")

    async def test_two_step_needs_every_step_in_the_allowlist(self):
        from robot_brain.fast import NONE_LABEL, STOP_LABEL
        judge = StubJudge(choice="往前走")
        b = self.brain(judge, {"body:move_relative": "往前走", STOP_LABEL: "停下", NONE_LABEL: "以上都不是"})
        d = b.decide("往左走两米")      # 要先转 90°，转向不在白名单
        self.assertEqual(d.kind, "slow")
        self.assertEqual(judge.asked, [])
        self.assertEqual(self.dog(StubJudge()).decide("往左走两米").kind, "ask")  # 都在：照常问

    async def test_shift_needs_the_walk_in_the_allowlist(self):
        # 白名单里只有转向："向左平移"不再算转 90° 能做，不问判断服务，交慢脑
        from robot_brain.fast import NONE_LABEL, STOP_LABEL
        judge = StubJudge()
        b = self.brain(judge, {"body:rotate_relative": "原地转身", STOP_LABEL: "停下", NONE_LABEL: "以上都不是"})
        self.assertEqual(b.decide("向左平移").kind, "slow")
        self.assertEqual(b.decide("往前走").kind, "slow")
        self.assertEqual(judge.asked, [])

    async def test_side_walk_without_turning_takes_the_sidestep_numbers(self):
        # 机器人没有转向：两步做不了，横移能做，照常问；数值按横移填
        from robot_brain.fast import NONE_LABEL, STOP_LABEL
        from test_fast import make_brain, standard_caps
        b = make_brain([c for c in standard_caps() if c["capability_id"] != "rotate_relative"])
        b.judge = StubJudge(choice="走")
        b.labels = {"body:move_relative": "走", STOP_LABEL: "停下", NONE_LABEL: "以上都不是"}
        got = await self.decide(b, "往右走一米")
        self.assertEqual((got.kind, got.matches[0].args), ("act", {"direction": "right", "distance_m": 1.0}))

    async def test_negation_is_left_to_the_judge(self):
        judge = StubJudge(choice="停下")
        b = self.brain(judge)
        d = b.decide("别往前走")
        self.assertEqual(d.kind, "ask")  # 否定不在这里拦：交给判断服务
        self.assertEqual((await b.consult(d, "别往前走")).kind, "stop")

    async def test_multi_step_still_goes_slow_without_asking(self):
        judge = StubJudge(choice="坐下")
        b = self.brain(judge)
        self.assertEqual(b.decide("先站起来再坐下").kind, "slow")
        self.assertEqual(judge.asked, [])  # 一句话几步：判断服务表达不了，不问

    async def test_without_a_judge_grammar_decides(self):
        b = self.brain(None)
        self.assertEqual(b.decide("往前走").matches[0].cap.id, "body:move_relative")
        self.assertEqual(b.decide("停下").kind, "stop")


class JudgeLinkTest(JudgeCase):
    """真的 JudgeLink 连真的桥（假引擎），两边按契约对得上。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        from robot_brain.fast.judge import JudgeConfig, JudgeLink
        from robot_brain.arbiter.inbox import Inbox
        self.inbox = Inbox()
        self.judge = JudgeLink(self.inbox, JudgeConfig(socket=self.socket, timeout_s=1.0,
                                                       intent_threshold=0.2))
        await self.judge.start()
        self.addAsyncCleanup(self.judge.stop)
        await self.until(lambda: self.judge.ready)

    async def test_choose_round_trip(self):
        verdict = await self.judge.choose(
            "往前走", {"走一段距离": "走一段距离", "坐下": "坐下", "以上都不是": "以上都不是"}
        )
        self.assertIsNotNone(verdict)
        self.assertEqual(verdict.choice, "走一段距离")  # 假引擎总选第一个
        self.assertAlmostEqual(verdict.picked, 1 / 3, places=2)  # 假引擎把概率平均分给三个选项

    async def test_not_connected_returns_none(self):
        from robot_brain.fast.judge import JudgeConfig, JudgeLink
        idle = JudgeLink(None, JudgeConfig(socket=str(Path(self.tmp) / "nope.sock"), reconnect_s=10))
        self.assertIsNone(await idle.choose("往前走", {"走": "走"}))

    async def test_engine_error_returns_none(self):
        def boom(request):
            raise RuntimeError("模型炸了")

        self.engine.call = boom
        self.assertIsNone(await self.judge.choose("往前走", {"走": "走"}))
