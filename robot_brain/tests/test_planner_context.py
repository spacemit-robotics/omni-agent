"""会话日志、上下文组装、双缓冲压缩。"""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from robot_brain.planner.compaction import DROPPED_NOTE, CompactionConfig, Compactor
from robot_brain.planner.context import ContextBuilder, ContextConfig, estimate_text
from robot_brain.planner.log import NOT_STARTED, OUTCOME_UNKNOWN, SessionLog
from robot_brain.planner.model import Completion, ToolCall
from robot_brain.planner.tools import openai_tools

from fakes.planner import ScriptedModel, assert_paired, blocking, say


def text(t):
    return [{"type": "text", "text": t}]


def new_log(test, **kw) -> SessionLog:
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    log = SessionLog(Path(tmp.name) / "session.jsonl", **kw)
    log.open()
    test.addCleanup(log.close)
    return log


def exchange(log: SessionLog, n: int, *, size: int = 400, images: bool = False) -> list[str]:
    """往日志里写 n 组「用户 → 调工具 → 结果 → 回答」，返回调用 id。"""
    ids = []
    for i in range(n):
        cid = f"c{log.next_seq}"
        log.append("user", {"content": text(f"第 {i} 个问题")})
        log.append("assistant", {"text": "", "reasoning": "想" * 50,
                                 "tool_calls": [{"id": cid, "name": "query", "arguments": "{}"}]})
        log.append("tool.start", {"call_id": cid, "name": "query"})
        data = {"call_id": cid, "content": "结" * size, "is_error": False}
        if images:
            data["images"] = [{"kind": "file", "path": f"/tmp/{i}.jpg"}]
        log.append("tool.result", data)
        log.append("assistant", {"text": f"回答 {i}", "tool_calls": []})
        ids.append(cid)
    return ids


class LogTest(unittest.TestCase):
    def test_recover_closes_open_calls_and_round(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "s.jsonl"
        log = SessionLog(path)
        log.open()
        log.append("round.start", {"task_id": "t", "plan_id": "p"})
        log.append("assistant", {"text": "", "tool_calls": [{"id": "c1", "name": "propose", "arguments": "{}"},
                                                            {"id": "c2", "name": "query", "arguments": "{}"}]})
        log.append("tool.start", {"call_id": "c1", "name": "propose"})
        log.close()
        with open(path, "a", encoding="utf-8") as f:
            f.write('{"seq": 99, "type": "user", "da')  # 写到一半断电
        again = SessionLog(path)
        with self.assertLogs("robot_brain.planner.log", "WARNING"):
            again.open()
        self.addCleanup(again.close)
        results = {e.data["call_id"]: e.data["content"] for e in again.entries if e.type == "tool.result"}
        self.assertEqual(results, {"c1": OUTCOME_UNKNOWN, "c2": NOT_STARTED})
        self.assertEqual(again.entries[-1].data["reason"], "interrupted")
        self.assertIsNone(again.active_round())
        again.close()
        lines = path.read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(x)["seq"] for x in lines], [1, 2, 3, 4, 5, 6])  # 坏尾巴截掉了

    def test_prune_and_roll(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "session.jsonl"
        log = SessionLog(path)
        log.open()
        log.append("snapshot", {"snapshot": {"v": 1}})
        log.append("round.start", {"task_id": "t", "plan_id": "p"})
        exchange(log, 3)
        upto = log.entries[-1].seq
        log.append("round.end", {"task_id": "t", "plan_id": "p", "reason": "done"})
        log.append("user", {"content": text("新问题")})
        log.append("summary", {"upto": upto, "text": "摘要"})
        log.prune(upto)
        kept = [(e.type, e.seq <= upto) for e in log.entries]
        self.assertEqual(kept, [("snapshot", True), ("round.start", True), ("round.end", False),
                                ("user", False), ("summary", False)])
        log.close()
        rolled = SessionLog(path, max_file_bytes=100)
        rolled.open()
        self.addCleanup(rolled.close)
        self.assertEqual(len(list(Path(tmp.name).glob("session.*.jsonl"))), 1)
        self.assertEqual([e.seq for e in rolled.entries], [e.seq for e in log.entries])
        self.assertEqual(rolled.append("user", {"content": text("x")}).seq, log.entries[-1].seq + 1)


def round_(log: SessionLog, task: str, n: int, *, size: int = 400, open_: bool = False) -> None:
    """一轮：round.start、n 组问答（n=0 时只有一句话和回答），没结束（open_）时不写 round.end。"""
    log.append("round.start", {"task_id": task, "plan_id": "p1", "source": "user"})
    if n:
        exchange(log, n, size=size)
    else:
        log.append("user", {"content": text("你好")})
        log.append("assistant", {"text": "好", "tool_calls": []})
    if not open_:
        log.append("round.end", {"task_id": task, "plan_id": "p1", "reason": "done"})


class ContextTest(unittest.TestCase):
    def test_estimate_counts_cjk(self):
        self.assertEqual(estimate_text("你好"), 2)
        self.assertEqual(estimate_text("abcd"), 1)

    def test_images_after_tool_results(self):
        log = new_log(self)
        exchange(log, 1, images=True)
        ctx = ContextBuilder("SYS", ContextConfig(vision=True), load_image=lambda ref: "data:image/jpeg;base64,AAA")
        msgs = ctx.build(log.entries)
        roles = [m["role"] for m in msgs]
        self.assertEqual(roles, ["system", "user", "assistant", "tool", "user", "assistant"])
        self.assertEqual(msgs[4]["content"][1]["image_url"]["url"], "data:image/jpeg;base64,AAA")
        self.assertEqual(msgs[2]["reasoning_content"], "想" * 50)
        assert_paired(self, msgs)
        estimate = ctx.build(log.entries, render=False)
        self.assertEqual(estimate[4]["content"][1]["image_url"]["url"], "")  # 只估算：不读文件

    def test_latest_snapshot_survives_summary(self):
        log = new_log(self)
        log.append("snapshot", {"snapshot": {"v": 1}})
        log.append("snapshot", {"snapshot": {"v": 2}})
        exchange(log, 1)
        upto = log.entries[-1].seq
        log.append("user", {"content": text("新问题")})
        log.append("summary", {"upto": upto, "text": "之前聊过"})
        msgs = ContextBuilder("SYS", ContextConfig()).build(log.entries)
        self.assertEqual(len(msgs), 2)
        self.assertIn("之前聊过", msgs[1]["content"])
        self.assertIn('{"v":2}', msgs[1]["content"])
        self.assertNotIn('{"v":1}', msgs[1]["content"])
        self.assertTrue(msgs[1]["content"].endswith("新问题"))

    def test_file_image_loader_caches_by_file_version(self):
        import base64
        import os
        from robot_brain.planner.context import file_image_loader
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "f.png"
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
        )
        path.write_bytes(png)
        load = file_image_loader()
        first = load({"kind": "file", "path": str(path)})
        self.assertTrue(first.startswith("data:image/"))
        self.assertIs(load({"kind": "file", "path": str(path)}), first)
        os.utime(path, ns=(1, 1))
        self.assertIsNot(load({"kind": "file", "path": str(path)}), first)  # 文件变了：重新编码
        with self.assertLogs("robot_brain.planner.context", "WARNING"):
            self.assertIsNone(load({"kind": "file", "path": str(path) + ".missing"}))
        self.assertIsNone(load({"kind": "url", "url": "http://x"}))

    def test_build_repairs_misordered_log(self):
        log = new_log(self)
        log.append("assistant", {"text": "", "tool_calls": [{"id": "c1", "name": "query", "arguments": "{}"},
                                                            {"id": "c2", "name": "query", "arguments": "{}"}]})
        log.append("snapshot", {"snapshot": {"v": 1}})            # 落在调用和结果之间
        log.append("tool.result", {"call_id": "c1", "content": "r1"})
        log.append("tool.result", {"call_id": "zz", "content": "孤立"})
        log.append("tool.result", {"call_id": "c2", "content": "r2"})
        log.append("tool.result", {"call_id": "c2", "content": "重复"})
        log.append("assistant", {"text": "", "tool_calls": [{"id": "c3", "name": "query", "arguments": "{}"}]})
        log.append("assistant", {"text": "好", "tool_calls": []})  # c3 没有结果
        msgs = ContextBuilder("SYS", ContextConfig()).build(log.entries)
        assert_paired(self, msgs)
        self.assertEqual([m.get("content") for m in msgs if m["role"] == "tool"], ["r1", "r2", OUTCOME_UNKNOWN])
        self.assertIn('{"v":1}', msgs[4]["content"])  # 快照推迟到结果之后

    def test_calibration_counts_fixed_tool_definitions(self):
        log = new_log(self)
        log.append("user", {"content": text("你好")})
        ctx = ContextBuilder("SYS", ContextConfig(), fixed_tokens=800)
        msgs = ctx.build(log.entries)
        ctx.calibrate(msgs, prompt_tokens=int(ctx.measure(log.entries)))  # 估算准确时系数是 1
        self.assertAlmostEqual(ctx.calibration, 1.0, places=2)
        bare = ContextBuilder("SYS", ContextConfig())
        bare.calibrate(msgs, prompt_tokens=int(ctx.measure(log.entries)))
        self.assertEqual(bare.calibration, 3.0)  # 不算工具定义：系数被放大到上限

    def test_retired_content(self):
        log = new_log(self)
        exchange(log, 1)
        result = next(e for e in log.entries if e.type == "tool.result")
        thought = next(e for e in log.entries if e.type == "assistant")
        log.append("retire", {"seq": result.seq, "what": "tool_result", "placeholder": "回执"})
        log.append("retire", {"seq": thought.seq, "what": "reasoning", "placeholder": ""})
        msgs = ContextBuilder("SYS", ContextConfig()).build(log.entries)
        self.assertEqual(msgs[3]["content"], "回执")
        self.assertNotIn("reasoning_content", msgs[2])


class CompactionCase(unittest.IsolatedAsyncioTestCase):
    def make(self, config: CompactionConfig, summaries=(), pinned=None, now=None):
        self.log = new_log(self)
        self.ctx = ContextBuilder("SYS", ContextConfig())
        self.model = ScriptedModel(summaries=summaries)
        self.now = now or [0.0]
        self.c = Compactor(self.log, self.ctx, self.model, openai_tools(), config,
                           pinned_from=pinned or (lambda: None), clock=lambda: self.now[0])
        self.addAsyncCleanup(self.c.close)
        return self.c

    async def wait_job(self):
        while self.c.job is not None:
            await asyncio.sleep(0.001)


class CleanupTest(CompactionCase):
    async def test_cleanup_keeps_recent_and_pinned(self):
        self.make(CompactionConfig(keep_tool_results=2, keep_frames=1))
        ids = exchange(self.log, 5, images=True)
        self.log.append("snapshot", {"snapshot": {"v": 1}})
        self.log.append("snapshot", {"snapshot": {"v": 2}})
        pinned_seq = next(e.seq for e in self.log.entries if e.type == "assistant"
                          and any(c["id"] == ids[0] for c in e.data["tool_calls"]))
        self.c.pinned_from = lambda: pinned_seq  # 第一组的调用还在等结果：不能动
        self.c.cleanup(hard=False)
        retired = self.ctx.retired(self.log.entries)
        results = [e for e in self.log.entries if e.type == "tool.result"]
        self.assertEqual([(e.seq, "tool_result") in retired for e in results], [False, False, False, False, False])
        self.c.pinned_from = lambda: None
        self.c.cleanup(hard=False)
        retired = self.ctx.retired(self.log.entries)
        self.assertEqual([(e.seq, "tool_result") in retired for e in results], [True, True, True, False, False])
        self.assertEqual([(e.seq, "tool_images") in retired for e in results], [True, True, True, True, False])
        snaps = [e for e in self.log.entries if e.type == "snapshot"]
        self.assertEqual([(e.seq, "snapshot") in retired for e in snaps], [True, False])
        msgs = self.ctx.build(self.log.entries)
        self.assertEqual(str(msgs).count("【当前状态快照】"), 1)
        assert_paired(self, msgs)

    async def test_choose_cut_keeps_call_with_result(self):
        self.make(CompactionConfig())
        exchange(self.log, 4)
        result = [e for e in self.log.entries if e.type == "tool.result"][2]
        retired = self.ctx.retired(self.log.entries)
        tokens = sum(self.ctx.entry_tokens(e, retired) for e in self.log.entries if e.seq >= result.seq)
        cut = self.c.choose_cut(tokens)  # 正好切在调用和结果之间
        kept = [e for e in self.log.entries if e.seq > cut and e.type != "tool.start"]
        self.assertEqual(kept[0].type, "assistant")
        self.assertTrue(kept[0].data["tool_calls"])


class SummaryTest(CompactionCase):
    def config(self, **kw):
        base = dict(soft_tokens=600, hard_tokens=100_000, retain_tokens=300, min_span_tokens=50,
                    keep_tool_results=100, keep_frames=100)
        base.update(kw)
        return CompactionConfig(**base)

    async def test_background_summary_does_not_block_and_swaps_at_boundary(self):
        release = asyncio.Event()
        self.make(self.config(), summaries=[blocking(release, say("## 用户和目标\n- 问了问题"))])
        exchange(self.log, 5)
        before = self.ctx.measure(self.log.entries)
        self.c.before_step()
        self.assertTrue(self.c.summarizing)
        current = self.ctx.build(self.log.entries)
        await asyncio.sleep(0.01)
        self.c.before_step()  # 摘要没好：不等
        self.assertEqual(self.ctx.summary_state(self.log.entries), (0, None))
        exchange(self.log, 1)  # 摘要期间主循环继续
        release.set()
        await self.wait_job()
        req = self.model.by("summary")[0]
        self.assertEqual(req.messages[:-1], current[:len(req.messages) - 1])  # 当前上下文的前缀 → 命中缓存
        self.assertIn("请把上面的对话整理成一份摘要", str(req.messages[-1]["content"]))
        self.assertEqual(self.model.by("prewarm")[0].max_tokens, 1)
        self.assertTrue(self.c.swap_if_ready())
        upto, summary = self.ctx.summary_state(self.log.entries)
        self.assertEqual(summary, "## 用户和目标\n- 问了问题")
        self.assertLess(self.ctx.measure(self.log.entries), before)
        self.assertIn(self.model.by("prewarm")[0].messages[1]["content"],
                      self.ctx.build(self.log.entries)[1]["content"])  # 预热的就是换入后的前缀
        self.assertTrue(all(e.seq > upto or e.type in ("snapshot", "round.start", "round.end")
                            for e in self.log.entries))
        assert_paired(self, self.ctx.build(self.log.entries))

    async def test_summary_request_is_prefix_even_with_retired_snapshots(self):
        self.make(self.config(), summaries=[say("摘要")])
        self.log.append("snapshot", {"snapshot": {"v": 1}})
        exchange(self.log, 5)
        self.log.append("snapshot", {"snapshot": {"v": 2}})
        self.c.before_step()  # 清理隐去 v1，再开始后台摘要
        current = self.ctx.build(self.log.entries)
        await self.wait_job()
        req = self.model.by("summary")[0].messages
        self.assertEqual(req[:-1], current[:len(req) - 1])
        self.assertNotIn('{"v":1}', str(req))
        self.assertIn('{"v":2}', str(req[-1]))  # 摘要也看得到最新状态

    async def test_bad_summary_is_dropped_with_backoff(self):
        truncated = Completion(text="半截", finish_reason="length")
        with_tool = Completion(text="x", tool_calls=[ToolCall("c", "done", "{}")], finish_reason="tool_calls")
        self.make(self.config(max_failures=3), summaries=[say(""), truncated, with_tool])
        exchange(self.log, 5)
        for expected in (1, 2, 3):
            with self.assertLogs("robot_brain.planner.compaction", "WARNING"):
                self.c.before_step()
                await self.wait_job()
            self.assertEqual(self.c.failures, expected)
            self.c.before_step()
            self.assertFalse(self.c.summarizing)  # 退避期内不重试
            self.now[0] += 1000
        self.c.before_step()
        self.assertFalse(self.c.summarizing)  # 到了次数上限
        self.assertEqual(self.ctx.summary_state(self.log.entries), (0, None))

    async def test_hard_limit_drops_without_waiting(self):
        release = asyncio.Event()
        self.make(self.config(hard_tokens=900), summaries=[blocking(release, say("摘要"))])
        exchange(self.log, 8)
        with self.assertLogs("robot_brain.planner.compaction", "WARNING"):
            self.c.before_step()
        upto, summary = self.ctx.summary_state(self.log.entries)
        self.assertGreater(upto, 0)
        self.assertEqual(summary, DROPPED_NOTE)
        self.assertLessEqual(self.ctx.measure(self.log.entries), 900)
        assert_paired(self, self.ctx.build(self.log.entries))
        release.set()
        await self.wait_job()
        self.assertFalse(self.c.swap_if_ready())  # 基础变了：作废
        self.assertEqual(self.ctx.summary_state(self.log.entries)[1], DROPPED_NOTE)

    async def test_overflow_always_shrinks(self):
        self.make(self.config(soft_tokens=100_000))  # 估算远低于阈值，但模型说超长了
        exchange(self.log, 6)
        before = self.ctx.measure(self.log.entries)
        self.c.on_overflow()
        self.assertLess(self.ctx.measure(self.log.entries), before * 0.7)
        assert_paired(self, self.ctx.build(self.log.entries))

    async def test_prewarm_skips_call_in_flight(self):
        release = asyncio.Event()
        self.make(self.config(), summaries=[blocking(release, say("摘要"))])
        exchange(self.log, 5)
        self.c.before_step()
        self.log.append("assistant", {"text": "", "tool_calls": [{"id": "fly", "name": "propose", "arguments": "{}"}]})
        self.log.append("tool.start", {"call_id": "fly", "name": "propose"})  # 正在转发
        release.set()
        await self.wait_job()
        warm = self.model.by("prewarm")[0].messages
        assert_paired(self, warm)
        self.assertNotIn("fly", str(warm))

    async def test_vision_keeps_only_recent_frames(self):
        self.make(self.config(soft_tokens=100_000, keep_frames=2))
        self.ctx.config.vision = True
        exchange(self.log, 4, images=True)
        self.c.before_step()
        retired = self.ctx.retired(self.log.entries)
        results = [e for e in self.log.entries if e.type == "tool.result"]
        self.assertEqual([(e.seq, "tool_images") in retired for e in results], [True, True, False, False])

    async def test_cleanup_syncs_once_per_batch(self):
        from unittest import mock
        self.make(self.config(keep_tool_results=0))
        exchange(self.log, 6)
        with mock.patch("robot_brain.planner.log.os.fsync") as fsync:
            self.assertEqual(self.c.cleanup(hard=False), 6)
        self.assertEqual(fsync.call_count, 1)

    async def test_summary_never_cuts_into_pending_call(self):
        self.make(self.config(retain_tokens=10), summaries=[say("摘要")])
        ids = exchange(self.log, 5)
        pending = next(e.seq for e in self.log.entries if e.type == "assistant"
                       and any(c["id"] == ids[1] for c in e.data["tool_calls"]))
        self.c.pinned_from = lambda: pending
        self.c.before_step()
        await self.wait_job()
        self.c.swap_if_ready()
        upto, _ = self.ctx.summary_state(self.log.entries)
        self.assertLess(upto, pending)


    async def test_cut_backs_off_to_round_end(self):
        self.make(self.config(), summaries=[say("摘要")])
        for task in ("r1", "r2", "r3"):
            round_(self.log, task, 1, size=200)
        round_(self.log, "r4", 1, size=200, open_=True)
        mid = self.c.choose_cut(self.c.config.retain_tokens)
        self.assertNotEqual(next(e.type for e in self.log.entries if e.seq == mid), "round.end")
        self.c.before_step()
        await self.wait_job()
        instruction = self.model.by("summary")[0].messages[-1]["content"]
        self.assertNotIn("## 下一步", instruction)  # 切在一轮结束处：没有进行中的事和下一步
        self.assertNotIn("## 进行中的事", instruction)
        self.assertTrue(self.c.swap_if_ready())
        summary = self.ctx.summary_entry(self.log.entries).data
        end = next(e for e in self.log.entries if e.seq == summary["upto"])
        self.assertLess(summary["upto"], mid)
        self.assertEqual((end.type, end.data["task_id"]), ("round.end", summary["as_of"]))
        self.assertFalse(summary["round_open"])
        self.assertIn(f"到任务 {summary['as_of']} 结束为止", self.ctx.build(self.log.entries)[1]["content"])

    async def test_long_round_cuts_in_the_middle(self):
        self.make(self.config(), summaries=[say("摘要")])
        round_(self.log, "r1", 0)  # 前一轮太短：退到它的结尾摘不出什么
        r1_end = self.log.entries[-1].seq
        round_(self.log, "r2", 5, open_=True)
        self.c.before_step()
        await self.wait_job()
        self.assertIn("## 下一步", self.model.by("summary")[0].messages[-1]["content"])
        self.assertTrue(self.c.swap_if_ready())
        summary = self.ctx.summary_entry(self.log.entries).data
        self.assertGreater(summary["upto"], r1_end)
        self.assertEqual((summary["as_of"], summary["round_open"]), ("r2", True))
        self.assertIn("截到任务 r2 进行到一半", self.ctx.build(self.log.entries)[1]["content"])


if __name__ == "__main__":
    unittest.main()
