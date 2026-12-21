"""信封连接：对方不读时不阻塞自己，积压超过上限就断开（contracts/envelope E-5）；正常读的一条不丢；
发指令时被取消就是取消了。"""

import asyncio
import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from robot_brain.envelope import MAX_BACKLOG, MAX_LINE, Connection, Reply, Unknown


class EnvelopeCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp(dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = str(Path(self.tmp) / "e.sock")
        self.accepted: asyncio.Queue[Connection] = asyncio.Queue()

        async def accept(reader, writer):
            conn = Connection(reader, writer)
            await self.accepted.put(conn)
            await conn.run()

        self.server = await asyncio.start_unix_server(accept, self.path, limit=MAX_LINE + 1)

    async def asyncTearDown(self):
        self.server.close()


class SequenceTest(EnvelopeCase):
    async def test_each_connection_checks_its_own_hello_and_event_numbers(self):
        for bad in (44, 42, 0, None, True, 43.0, "43"):
            with self.subTest(bad=bad):
                events = []

                async def hello(data):
                    events.append("hello")

                async def event(name, data):
                    events.append(name)

                reader, writer = await asyncio.open_unix_connection(self.path)
                peer = await self.accepted.get()
                conn = Connection(reader, writer, on_hello=hello, on_event=event)
                peer._seq = 41
                await peer.hello({})
                await peer.event("first", {})
                await peer._write({"v": 1, "type": "event", "seq": bad, "name": "bad", "data": {}})
                await peer.event("after", {})
                await asyncio.wait_for(conn.run(), 1)
                self.assertEqual(events, ["hello", "first"])
                await asyncio.wait_for(peer.closed.wait(), 1)

    async def test_client_rejects_events_before_hello_and_cannot_reset_seq_in_place(self):
        for repeat in (False, True):
            events = []

            async def hello(data):
                events.append("hello")

            async def event(name, data):
                events.append(name)

            reader, writer = await asyncio.open_unix_connection(self.path)
            peer = await self.accepted.get()
            if repeat:
                await peer.hello({})
                await peer.hello({})
            await peer.event("unexpected", {})
            conn = Connection(reader, writer, on_hello=hello, on_event=event)
            await asyncio.wait_for(conn.run(), 1)
            self.assertEqual(events, ["hello"] if repeat else [])


class BacklogTest(EnvelopeCase):
    async def test_slow_reader_is_cut_without_blocking(self):
        _, writer = await asyncio.open_unix_connection(self.path)  # 连上就不读了
        conn = await asyncio.wait_for(self.accepted.get(), 2)
        other_r, other_w = await asyncio.open_unix_connection(self.path, limit=MAX_LINE + 1)
        other = await asyncio.wait_for(self.accepted.get(), 2)
        blob = {"blob": "x" * 10_000}
        sent, t0 = 0, time.monotonic()

        async def flood():
            nonlocal sent
            while sent < 50 * MAX_BACKLOG:
                await conn.event("e", blob)
                sent += 10_000

        with self.assertRaises(ConnectionError):
            await asyncio.wait_for(flood(), 5)                # 等对方读走的写法会卡在这里，超时算不通过
        self.assertLess(time.monotonic() - t0, 2.0)          # 没有被这条慢连接卡住
        self.assertLess(sent, MAX_BACKLOG + (8 << 20))       # 超过上限不久就断了（另有内核和对方的缓冲）
        await asyncio.wait_for(conn.closed.wait(), 2)
        await other.event("still", {})                        # 别的连接照常
        self.assertEqual(json.loads(await asyncio.wait_for(other_r.readline(), 2))["name"], "still")
        writer.close()
        other_w.close()

    async def test_reader_that_keeps_up_gets_everything_in_order(self):
        reader, writer = await asyncio.open_unix_connection(self.path, limit=MAX_LINE + 1)
        conn = await asyncio.wait_for(self.accepted.get(), 2)
        n = 3000  # 一口气写约 3 MB，超过积压上限：对方一直在读就不会断

        async def read_all():
            return [json.loads(await reader.readline()) for _ in range(n)]

        got = asyncio.create_task(read_all())
        for i in range(n):
            await conn.event("e", {"i": i, "blob": "y" * 1000})
        msgs = await asyncio.wait_for(got, 10)
        self.assertEqual([m["data"]["i"] for m in msgs], list(range(n)))
        self.assertEqual([m["seq"] for m in msgs], list(range(1, n + 1)))
        self.assertFalse(conn.closed.is_set())
        writer.close()


class CancelTest(EnvelopeCase):
    async def test_cancel_is_kept_when_the_reply_lands_in_the_same_turn(self):
        """回复（或断开）和取消同一轮到：cmd 要抛取消，不能当成拿到回复接着跑。
        3.11 的 wait_for 会吞掉这个取消，停组件时任务停不下来（语音的说话循环就这样挂住过）。"""
        _, writer = await asyncio.open_unix_connection(self.path)
        conn = await asyncio.wait_for(self.accepted.get(), 2)
        settle = {"回复": lambda f: f.set_result(Reply(True, "ok", "", {})),
                  "断开": lambda f: f.set_exception(ConnectionError("连接断开"))}
        for what, land in settle.items():
            with self.subTest(what):
                task = asyncio.create_task(conn.cmd("say", {"text": "x"}, 5))
                await asyncio.sleep(0.05)               # 指令写出去了，在等回复
                (fut,) = conn._pending.values()
                land(fut)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        writer.close()

    async def test_timeout_is_unknown(self):
        _, writer = await asyncio.open_unix_connection(self.path)  # 对方不回
        conn = await asyncio.wait_for(self.accepted.get(), 2)
        with self.assertRaises(Unknown):
            await conn.cmd("say", {"text": "x"}, 0.1)
        self.assertEqual(conn._pending, {})
        writer.close()


if __name__ == "__main__":
    unittest.main()
