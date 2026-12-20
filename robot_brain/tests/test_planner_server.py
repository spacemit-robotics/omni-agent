"""信封连接，以及慢脑服务端端到端：假核心经 Unix 套接字连进来。"""

import asyncio
import os
import shutil
import socket
import stat
import tempfile
import unittest
from pathlib import Path

from robot_brain.envelope import MAX_LINE, Connection, RemoteError, Reply, Unknown
from robot_brain.planner import Planner, load_config

from fakes.planner import ScriptedModel, calls, say

SNAP = {"state": {}, "capabilities": [{"id": "body:move_relative"}]}


async def pair(on_cmd_a=None, on_cmd_b=None, on_event_b=None):
    sa, sb = socket.socketpair()
    ra, wa = await asyncio.open_connection(sock=sa)
    rb, wb = await asyncio.open_connection(sock=sb)
    a = Connection(ra, wa, on_cmd=on_cmd_a, id_prefix="a")
    b = Connection(rb, wb, on_cmd=on_cmd_b, on_event=on_event_b, id_prefix="b")
    tasks = [asyncio.create_task(a.run()), asyncio.create_task(b.run())]
    return a, b, tasks


class ConnectionTest(unittest.IsolatedAsyncioTestCase):
    async def test_three_outcomes(self):
        async def provider(name, args):
            if name == "ok":
                return Reply(True, data={"echo": args["x"]})
            if name == "deny":
                return Reply.error("denied", "不行")
            if name == "slow":
                await asyncio.sleep(1)
                return Reply(True)
            raise RuntimeError("坏了")

        events = []

        async def on_event(name, data):
            events.append((name, data))

        a, b, tasks = await pair(on_cmd_b=provider, on_event_b=on_event)
        self.assertEqual(await a.cmd("ok", {"x": 1}, 1), {"echo": 1})
        with self.assertRaises(RemoteError) as cm:
            await a.cmd("deny", {}, 1)
        self.assertEqual(cm.exception.reply.code, "denied")
        with self.assertLogs("robot_brain.envelope", "ERROR"):
            with self.assertRaises(Unknown):  # internal：结果未知
                await a.cmd("boom", {}, 1)
        with self.assertRaises(Unknown):      # 超时：结果未知
            await a.cmd("slow", {}, 0.01)
        with self.assertRaises(RemoteError) as cm:
            await b.cmd("anything", {}, 1)    # a 没有处理指令的函数
        self.assertEqual(cm.exception.reply.code, "unsupported")
        await a.event("say", {"text": "1"})
        await a.event("say", {"text": "2"})
        await asyncio.sleep(0.01)
        self.assertEqual(events, [("say", {"text": "1"}), ("say", {"text": "2"})])
        b.writer.close()
        await asyncio.wait_for(a.closed.wait(), 1)
        with self.assertRaises(Unknown):      # 断开：结果未知
            await a.cmd("ok", {"x": 1}, 1)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def test_disconnect_fails_pending(self):
        async def never(name, args):
            await asyncio.Event().wait()

        a, b, tasks = await pair(on_cmd_b=never)
        pending = asyncio.create_task(a.cmd("x", {}, 5))
        await asyncio.sleep(0.01)
        b.writer.close()
        with self.assertRaises(Unknown):
            await pending
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class FakeCoreClient:
    """假核心：连慢脑，处理 propose / done 等指令，收事件。"""

    def __init__(self):
        self.events = []
        self.cmds = []
        self.hello = asyncio.get_running_loop().create_future()

    async def connect(self, path):
        reader, writer = await asyncio.open_unix_connection(path, limit=MAX_LINE + 1)
        self.conn = Connection(reader, writer, on_cmd=self.on_cmd, on_event=self.on_event,
                               on_hello=self.on_hello, id_prefix="core")
        self.task = asyncio.create_task(self.conn.run())
        await asyncio.wait_for(self.hello, 1)

    async def on_hello(self, data):
        self.hello.set_result(data["state"])

    async def on_event(self, name, data):
        self.events.append((name, data))

    async def on_cmd(self, name, args):
        self.cmds.append((name, args))
        if name == "propose":
            return Reply(True, data={"decision": "accepted", "action_keys": ["k1"]})
        return Reply(True, data={"status": "completed"})

    async def close(self):
        self.conn.writer.close()
        await asyncio.gather(self.task, return_exceptions=True)


class ServerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.mkdtemp(dir="/tmp")  # Unix 套接字路径有长度上限，macOS 的默认临时目录太长
        self.addCleanup(shutil.rmtree, tmp, True)
        self.sock = Path(tmp) / "planner.sock"
        config = load_config({"model": {"base_url": "http://unused", "model": "m1", "context_window": 131072},
                              "robot": {"name": "小狗"},
                              "socket": str(self.sock), "state_dir": str(Path(tmp) / "state")})
        self.model = ScriptedModel()
        self.planner = Planner(config, model=self.model)
        await self.planner.start()

    async def asyncTearDown(self):
        await self.planner.stop()

    async def until(self, pred):
        for _ in range(2000):
            if pred():
                return
            await asyncio.sleep(0.001)
        raise AssertionError("等不到条件成立")

    async def test_end_to_end_round(self):
        self.assertEqual(stat.S_IMODE(os.stat(self.sock).st_mode), 0o600)
        self.model.steps += [
            calls(("propose", {"steps": [{"capability_id": "body:move_relative", "args": {}}]}), text="我去"),
            calls(("done", {"outcome": "succeeded", "steps": ["k1"], "reply": "好了"})),
        ]
        core = FakeCoreClient()
        await core.connect(str(self.sock))
        self.assertEqual((core.hello.result()["protocol"], core.hello.result()["phase"]), ("planner/1", "idle"))
        ids = {"task_id": "t1", "plan_id": "p1"}
        await core.conn.cmd("plan", {**ids, "source": "user", "utterance": {"text": "往前走"}, "snapshot": SNAP}, 1)
        await self.until(lambda: self.planner.harness.phase == "waiting")
        self.assertEqual(core.cmds[0][0], "propose")
        await core.conn.cmd(
            "notify",
            {
                **ids,
                "kind": "step.end",
                "data": {"call_id": "x", "action_key": "k1", "state": "succeeded", "code": "ok"},
            },
            1,
        )
        await self.until(lambda: self.planner.harness.round is None)
        self.assertEqual([c[0] for c in core.cmds], ["propose", "done"])
        names = [n for n, _ in core.events]
        self.assertIn("say", names)
        self.assertEqual(core.events[names.index("say")][1]["text"], "我去")
        self.assertIn("state.changed", names)
        with self.assertRaises(RemoteError) as cm:
            await core.conn.cmd("notify", {**ids, "kind": "step.end", "data": {}}, 1)
        self.assertEqual(cm.exception.reply.code, "stale_plan")
        status = await core.conn.cmd("status", {}, 1)
        self.assertEqual(status["phase"], "idle")
        await core.close()

    async def test_bad_requests(self):
        core = FakeCoreClient()
        await core.connect(str(self.sock))
        for name, args in [
            ("plan", {"task_id": "t"}),
            ("notify", {"task_id": "t", "plan_id": "p", "kind": "x", "data": {}}),
            ("cancel", {}),
        ]:
            with self.assertRaises(RemoteError) as cm:
                await core.conn.cmd(name, args, 1)
            self.assertEqual(cm.exception.reply.code, "bad_request")
        with self.assertRaises(RemoteError) as cm:
            await core.conn.cmd("observe", {}, 1)
        self.assertEqual(cm.exception.reply.code, "unsupported")
        await core.close()

    async def test_core_disconnect_aborts_round(self):
        self.model.steps.append(lambda messages, on_text: asyncio.Event().wait())
        core = FakeCoreClient()
        await core.connect(str(self.sock))
        await core.conn.cmd("plan", {"task_id": "t1", "plan_id": "p1", "source": "user", "snapshot": SNAP}, 1)
        await self.until(lambda: self.planner.harness.phase == "thinking")
        with self.assertLogs("robot_brain.planner.server", "WARNING"):
            await core.close()
            await self.until(lambda: self.planner.harness.round is None)
        ends = [e.data["reason"] for e in self.planner.log.entries if e.type == "round.end"]
        self.assertEqual(ends, ["core_lost"])

    async def test_new_connection_replaces_old(self):
        first, second = FakeCoreClient(), FakeCoreClient()
        await first.connect(str(self.sock))
        with self.assertLogs("robot_brain.planner.server", "WARNING"):
            await second.connect(str(self.sock))
            await asyncio.wait_for(first.conn.closed.wait(), 1)
        self.assertEqual((await second.conn.cmd("status", {}, 1))["protocol"], "planner/1")
        await second.close()

    async def test_session_survives_restart(self):
        self.model.steps.append(say("你好"))
        core = FakeCoreClient()
        await core.connect(str(self.sock))
        await core.conn.cmd("plan", {"task_id": "t1", "plan_id": "p1", "source": "user",
                                     "utterance": {"text": "你好"}, "snapshot": SNAP}, 1)
        await self.until(lambda: self.planner.harness.round is None)
        await core.close()
        await self.planner.stop()
        self.planner = Planner(self.planner.config, model=self.model)
        await self.planner.start()
        self.model.steps.append(say("还是我"))
        core = FakeCoreClient()
        await core.connect(str(self.sock))
        await core.conn.cmd("plan", {"task_id": "t2", "plan_id": "p1", "source": "user",
                                     "utterance": {"text": "你是谁"}, "snapshot": SNAP}, 1)
        await self.until(lambda: self.planner.harness.round is None)
        history = str(self.model.calls[-1].messages)
        self.assertIn("你好", history)  # 滚动会话：重启后接着上次
        self.assertIn("你是谁", history)
        await core.close()


if __name__ == "__main__":
    unittest.main()
