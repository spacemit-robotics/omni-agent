"""记忆（ADR-0008）：SQLite 在专用线程里，写不等、读带超时，坏了也不拖住事件循环。"""

import asyncio
import shutil
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from robot_brain.memory import Memory, MemoryConfig, MemoryUnavailable


class MemoryCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = str(self.dir / "core" / "memory.db")
        self.opened: list[Memory] = []

    async def asyncTearDown(self):
        for m in self.opened:
            await m.stop()

    async def open(self, **kw) -> Memory:
        m = Memory(MemoryConfig(**{"path": self.path, **kw}))
        await m.start()
        self.opened.append(m)
        return m

    async def reopen(self, m: Memory, **kw) -> Memory:
        await m.stop()
        self.opened.remove(m)
        return await self.open(**kw)

    def action(self, m: Memory, task: str, cap: str, state: str | None = None, *, planner=True, **more):
        data = {"kind": "action", "task_id": task, "source": "fast", "capability_id": cap, **more}
        if state:
            data["state"] = state
        m.record("action", data, source="fast", task=task, planner=planner)


class QueryTest(MemoryCase):
    async def test_filters(self):
        m = await self.open()
        m.record("heard", {"kind": "heard", "source": "user", "utterance": {"text": "把椅子推到门口"}}, source="user")
        self.action(m, "t1", "body:sit", title="坐下")
        self.action(m, "t1", "body:sit", "failed", message="地上有水")
        await asyncio.sleep(0.02)
        mid = time.time()
        await asyncio.sleep(0.02)
        self.action(m, "t2", "body:wave", "succeeded", title="打招呼")
        m.record("said", {"kind": "said", "source": "planner", "text": "椅子推不动"}, source="planner", task="t2")

        items, more = await m.query()
        self.assertEqual([i["kind"] for i in items], ["heard", "action", "action", "action", "said"])
        self.assertFalse(more)
        self.assertTrue(all("time" in i for i in items))
        items, _ = await m.query(kinds=["action"], task="t1")
        self.assertEqual([i.get("state") for i in items], [None, "failed"])
        # 两个字的中文词：trigram 全文索引查不到，LIKE 查得到（ADR-0008 实测）
        items, _ = await m.query(keywords=["椅子"])
        self.assertEqual([i["kind"] for i in items], ["heard", "said"])
        items, _ = await m.query(keywords=["椅子", "门口"])
        self.assertEqual([i["kind"] for i in items], ["heard"])
        items, _ = await m.query(keywords=["地上有水"])
        self.assertEqual([i["capability_id"] for i in items], ["body:sit"])
        items, _ = await m.query(since=mid)
        self.assertEqual([i["kind"] for i in items], ["action", "said"])
        items, _ = await m.query(until=mid)
        self.assertEqual(len(items), 3)

    async def test_limit_keeps_the_newest_in_order(self):
        m = await self.open()
        for i in range(5):
            m.record("said", {"kind": "said", "text": f"第{i}句"}, source="core")
        items, more = await m.query(limit=2)
        self.assertEqual([i["text"] for i in items], ["第3句", "第4句"])
        self.assertTrue(more)
        items, more = await m.query(limit=5)
        self.assertFalse(more)

    async def test_wildcards_in_keywords_are_literal(self):
        m = await self.open()
        for text in ("电量 100%", "电量 1000", "a_b", "axb"):
            m.record("said", {"kind": "said", "text": text}, source="core")
        self.assertEqual([i["text"] for i in (await m.query(keywords=["100%"]))[0]], ["电量 100%"])
        self.assertEqual([i["text"] for i in (await m.query(keywords=["a_b"]))[0]], ["a_b"])


class PlannerEventsTest(MemoryCase):
    async def test_only_what_the_planner_has_not_seen(self):
        m = await self.open(max_events=3)
        m.record("heard", {"kind": "heard", "text": "坐下"}, source="user")       # 慢脑会话里有的不带
        for i in range(5):
            self.action(m, "t1", f"body:a{i}")
        events, upto, skipped = await m.unsent(0)
        self.assertEqual([e["capability_id"] for e in events], ["body:a2", "body:a3", "body:a4"])
        self.assertEqual(skipped, 2)
        self.assertEqual(upto, 6)
        self.assertEqual(await m.unsent(upto), ([], upto, 0))

    async def test_cursor_and_tasks_survive_a_restart(self):
        m = await self.open()
        self.action(m, "t1", "body:sit")
        _, upto, _ = await m.unsent(0)
        m.planner_saw(upto)
        m.planner_saw(upto - 1)                                                   # 游标不往回挪
        self.action(m, "t1", "body:sit", "succeeded")
        m.save_task("t1", "completed", {"task_id": "t1", "source": "fast", "state": "completed"})
        m.save_task("t2", "active", {"task_id": "t2", "source": "planner", "state": "active",
                                      "utterance": {"text": "去门口"}})
        m = await self.reopen(m)
        self.assertEqual((m.where, m.sent_upto), (self.path, upto))
        events, _, _ = await m.unsent(m.sent_upto)
        # 上次没交的结果还在；没结束的任务记作结果未知，也告诉慢脑
        self.assertEqual([(e["kind"], e.get("state")) for e in events], [("action", "succeeded"), ("task", "unknown")])
        self.assertEqual((events[1]["task_id"], events[1]["utterance"]["text"]), ("t2", "去门口"))
        items, _ = await m.query(task="t2")
        self.assertIn("结果不知道", items[0]["message"])
        m = await self.reopen(m)                                                  # 只记一次
        self.assertEqual(len((await m.query(task="t2"))[0]), 1)


class FrameTest(MemoryCase):
    """看到的画面拷进状态目录，和记录一起按 keep_days 清。"""

    def frame(self, name="front-000001.jpg") -> dict:
        src = self.dir / "go2-frames" / name
        src.parent.mkdir(exist_ok=True)
        src.write_bytes(b"\xff\xd8jpeg\xff\xd9")
        return {"kind": "file", "path": str(src)}

    async def test_frame_is_copied_and_recorded(self):
        m = await self.open()
        image = self.frame()
        kept = await m.keep_frame(image, {"source": "camera", "view_id": "front", "question": "门开着吗"}, task="t1")
        self.assertEqual(Path(kept["path"]).parent, Path(self.path).parent / "frames")
        Path(image["path"]).unlink()                                    # runtime 那边轮换掉了
        self.assertEqual(Path(kept["path"]).read_bytes(), b"\xff\xd8jpeg\xff\xd9")
        items, _ = await m.query(keywords=["门开着"])
        self.assertEqual((items[0]["kind"], items[0]["task_id"], items[0]["image"]), ("seen", "t1", kept))
        self.assertEqual(await m.unsent(0), ([], 0, 0))                 # 慢脑自己看过，不随 plan 带

    async def test_without_a_state_dir_the_reference_stays(self):
        m = await self.open(path="")
        image = self.frame()
        self.assertEqual(await m.keep_frame(image, {"source": "camera"}), image)
        missing = {"kind": "file", "path": str(self.dir / "gone.jpg")}
        m2 = await self.open(path=str(self.dir / "other" / "memory.db"))
        with self.assertLogs("robot_brain.memory", "WARNING"):
            self.assertEqual(await m2.keep_frame(missing, {"source": "camera"}), missing)

    async def test_old_frames_are_trimmed(self):
        m = await self.open(keep_days=0.2 / 86400)
        kept = await m.keep_frame(self.frame(), {"source": "camera"})
        await asyncio.sleep(0.3)
        await self.reopen(m, keep_days=0.2 / 86400)
        self.assertFalse(Path(kept["path"]).exists())


class FailureTest(MemoryCase):
    async def test_corrupt_file_is_set_aside(self):
        Path(self.path).parent.mkdir(parents=True)
        Path(self.path).write_bytes(b"not a database" * 100)
        with self.assertLogs("robot_brain.memory", "ERROR") as logs:
            m = await self.open()
        self.assertIn("坏了", logs.output[0])
        self.assertEqual(m.where, self.path)
        aside = [p.name for p in Path(self.path).parent.iterdir() if ".broken-" in p.name]
        self.assertEqual(len(aside), 1)
        m.record("said", {"kind": "said", "text": "好的"}, source="core")
        self.assertEqual(len((await m.query())[0]), 1)

    async def test_unusable_path_falls_back_to_memory(self):
        blocker = self.dir / "file"
        blocker.write_text("")
        for path in (str(blocker / "memory.db"), str(self.dir)):                   # 建不了目录；路径是个目录
            with self.assertLogs("robot_brain.memory", "ERROR"):
                m = await self.open(path=path)
            self.assertEqual(m.where, ":memory:")
            m.record("said", {"kind": "said", "text": "好的"}, source="core")
            self.assertEqual(len((await m.query())[0]), 1)

    async def test_slow_read_times_out_without_blocking_the_loop(self):
        m = await self.open(timeout_s=0.1)
        loop = asyncio.get_running_loop()
        ticks = []

        async def tick():
            while True:
                ticks.append(loop.time())
                await asyncio.sleep(0.01)

        ticker = asyncio.create_task(tick())
        start = loop.time()
        with self.assertRaises(MemoryUnavailable):
            await m._read(lambda conn: time.sleep(0.4))
        self.assertLess(loop.time() - start, 0.3)
        ticker.cancel()
        self.assertLess(max(b - a for a, b in zip(ticks, ticks[1:])), 0.2)        # 线程查 0.4 s，事件循环照常转
        # 线程忙完了照常能查，排在后面的写也在
        m.record("said", {"kind": "said", "text": "好的"}, source="core")
        await asyncio.sleep(0.4)
        self.assertEqual(len((await m.query())[0]), 1)

    async def test_full_queue_drops_writes_and_refuses_reads(self):
        m = await self.open(queue_size=2, timeout_s=1.0)
        release = asyncio.Event()
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()

        def block(conn):
            loop.call_soon_threadsafe(entered.set)
            asyncio.run_coroutine_threadsafe(release.wait(), loop).result(timeout=2)

        busy = asyncio.create_task(m._read(block))
        try:
            await asyncio.wait_for(entered.wait(), 1)  # 队列空也可能是因为读任务还没有入队
            with self.assertLogs("robot_brain.memory", "WARNING"):
                for i in range(4):
                    m.record("said", {"kind": "said", "text": f"第{i}句"}, source="core")
            self.assertEqual(m._dropped, 2)
            with self.assertRaises(MemoryUnavailable):
                await m.query()
        finally:
            release.set()
            await busy
        self.assertEqual([i["text"] for i in (await m.query())[0]], ["第0句", "第1句"])

    async def test_old_records_are_trimmed(self):
        m = await self.open(keep_days=0.2 / 86400)
        m.record("said", {"kind": "said", "text": "好的"}, source="core")
        m.save_task("t1", "completed", {"task_id": "t1"})
        m.save_task("t2", "active", {"task_id": "t2"})
        await asyncio.sleep(0.3)
        m = await self.reopen(m, keep_days=0.2 / 86400)
        items, _ = await m.query()
        # 旧的都删了；没结束的任务留着，启动时记成结果未知（这一条是新记的）
        self.assertEqual([(i["kind"], i["task_id"]) for i in items], [("task", "t2")])

    async def test_trim_while_running_keeps_the_thread(self):
        # 覆盖记忆线程定时整理的路径。
        with mock.patch("robot_brain.memory.TRIM_EVERY_S", 0.0):
            m = await self.open(keep_days=0.2 / 86400)
            m.record("said", {"kind": "said", "text": "旧的"}, source="core")
            await asyncio.sleep(1.3)                                             # 队列空等 1 s 一轮，其间清过
            m.record("said", {"kind": "said", "text": "新的"}, source="core")
            self.assertEqual([i["text"] for i in (await m.query())[0]], ["新的"])
        self.assertTrue(m._thread.is_alive())

    async def test_trim_error_keeps_the_thread(self):
        def broken(conn):
            conn.execute("begin")
            raise sqlite3.OperationalError("disk I/O error")

        with mock.patch("robot_brain.memory.TRIM_EVERY_S", 0.0):
            m = await self.open()
            with mock.patch.object(m, "_trim", side_effect=broken), self.assertLogs("robot_brain.memory", "ERROR"):
                await asyncio.sleep(1.2)
            m.record("said", {"kind": "said", "text": "好的"}, source="core")
            self.assertEqual(len((await m.query())[0]), 1)
        self.assertTrue(m._thread.is_alive())


if __name__ == "__main__":
    unittest.main()
