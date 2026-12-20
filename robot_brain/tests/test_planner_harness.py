"""慢脑工具循环：一轮的开始和结束、通知和唤醒、取消、工具结果、上限。假核心 + 剧本模型。"""

import asyncio
import tempfile
import unittest
from pathlib import Path

from robot_brain.envelope import RemoteError, Reply, Unknown
from robot_brain.planner.compaction import CompactionConfig, Compactor
from robot_brain.planner.context import ContextBuilder, ContextConfig
from robot_brain.planner.harness import DONE_REMINDER, REPEAT_REMINDER, REPLY_REMINDER, Harness, HarnessConfig
from robot_brain.planner.log import ABORTED, NOT_STARTED, OUTCOME_UNKNOWN, SessionLog
from robot_brain.planner.model import Completion, ModelError, ToolCall
from robot_brain.planner.tools import openai_tools

from fakes.planner import FakeCore, ScriptedModel, assert_paired, blocking, calls, say

SNAP = {"state": {"posture": "standing"}, "capabilities": [{"id": "body:move_relative"}]}
STEP = {"capability_id": "body:move_relative", "args": {"direction": "forward", "distance_m": 1}}
MOVE = {"steps": [STEP]}


async def until(pred, timeout=2.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not pred():
        if loop.time() > end:
            raise AssertionError("等不到条件成立")
        await asyncio.sleep(0.001)



class PlanContentTest(unittest.TestCase):
    def test_now_line_carries_the_weekday(self):
        """当前时间带星期，支持按星期回答。"""
        from robot_brain.planner.harness import Harness, _weekday
        self.assertEqual(_weekday("2024-02-29T12:00:00+08:00"), "（星期四）")
        self.assertEqual(_weekday("2024-03-03T00:00:00+08:00"), "（星期日）")
        self.assertEqual(_weekday("昨天"), "")
        content = Harness._plan_content({"task_id": "t1", "snapshot": {"time": "2024-02-29T12:00:00+08:00"},
                                         "utterance": {"text": "今天星期几"}})
        self.assertIn("现在是 2024-02-29T12:00:00+08:00（星期四）", content[0]["text"])


class HarnessCase(unittest.IsolatedAsyncioTestCase):
    def make(self, steps=(), summaries=(), harness=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = SessionLog(Path(tmp.name) / "session.jsonl")
        self.log.open()
        self.addCleanup(self.log.close)
        self.ctx = ContextBuilder("SYS", ContextConfig())
        self.model = ScriptedModel(steps, summaries)
        self.compactor = Compactor(self.log, self.ctx, self.model, openai_tools(), CompactionConfig())
        self.core = FakeCore()
        self.h = Harness(self.log, self.ctx, self.compactor, self.model, self.core, harness or HarnessConfig(),
                         model_name="m")
        return self.h

    async def asyncTearDown(self):
        await self.h.close()

    async def plan(self, text="往前走一米", plan_id="p1", task_id="t1"):
        await self.h.plan({"task_id": task_id, "plan_id": plan_id, "source": "user",
                           "utterance": {"text": text, "speaker": "小明"}, "snapshot": SNAP})

    def notify(self, kind, data, plan_id="p1", task_id="t1"):
        return self.h.notify({"task_id": task_id, "plan_id": plan_id, "kind": kind, "data": data})

    async def idle(self):
        await until(lambda: self.h.round is None)

    async def waiting(self):
        await until(lambda: self.h.phase == "waiting")

    def ends(self):
        return [e.data for e in self.log.entries if e.type == "round.end"]

    def results(self):
        return {e.data["call_id"]: e.data["content"] for e in self.log.entries if e.type == "tool.result"}


class RoundEndTest(HarnessCase):
    async def test_chat_round_ends_with_auto_done(self):
        self.make([say("你好呀")])
        await self.plan("你好")
        await self.idle()
        self.assertEqual(
            self.core.named("say"), [{"task_id": "t1", "plan_id": "p1", "text": "你好呀", "interim": False}]
        )
        done = self.core.named("done")
        self.assertEqual([(d["outcome"], d["steps"]) for d in done], [("succeeded", [])])
        self.assertEqual(self.ends()[-1]["reason"], "auto:succeeded")
        phases = [d["phase"] for d in self.core.named("state.changed")]
        self.assertEqual(phases, ["thinking", "idle"])
        first = self.model.calls[0].messages
        self.assertEqual(first[0], {"role": "system", "content": "SYS"})
        self.assertIn("当前状态快照", first[1]["content"])
        self.assertIn("小明说：「你好」", first[1]["content"])  # 快照和原话合成一条用户消息

    async def test_plan_events_come_before_utterance(self):
        self.make([say("走了一米")])
        await self.h.plan({"task_id": "t2", "plan_id": "p1", "source": "user", "snapshot": SNAP,
                           "utterance": {"text": "你刚才走了多远？"},
                           "events": [{"kind": "action", "source": "fast", "capability_id": "body:move_relative",
                                       "args": {"direction": "forward", "distance_m": 1}, "action_key": "f1",
                                       "state": "succeeded", "verdict": "verified",
                                       "utterance": {"text": "往前走一米"}}]})
        await self.idle()
        text = self.model.calls[0].messages[1]["content"]
        self.assertLess(text.index("之前发生的事："), text.index("你刚才走了多远？"))
        self.assertIn('"action_key":"f1"', text)

    async def test_action_waits_for_step_end_then_done(self):
        self.make([calls(("propose", MOVE), text="好的，我往前走"),
                   calls(("done", {"outcome": "succeeded", "steps": ["a1"], "reply": "好了"}), text="走到了")])
        await self.plan()
        await self.waiting()
        self.assertEqual(len(self.model.calls), 1)  # 回调式：提交后不马上再调模型
        self.assertTrue(self.notify("step.end", {"call_id": "x", "action_key": "a1", "state": "succeeded",
                                                 "code": "ok", "verdict": "verified"}))
        await self.idle()
        done = self.core.named("done")
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]["steps"], ["a1"])
        self.assertEqual(self.ends()[-1]["reason"], "done")
        said = [(d["text"], d["interim"]) for d in self.core.named("say")]
        self.assertEqual(said, [("好的，我往前走", True), ("走到了", False)])
        last = self.model.calls[-1].messages
        self.assertIn("【通知：动作结束】", str(last[-1]["content"]))
        assert_paired(self, last)
        propose = self.core.named("propose")[0]
        self.assertEqual((propose["task_id"], propose["plan_id"], propose["steps"]), ("t1", "p1", [STEP]))

    async def test_done_reply_is_spoken_when_step_has_no_text(self):
        self.make([calls(("propose", MOVE)),
                   calls(("done", {"outcome": "failed", "steps": ["a1"], "reply": "前面有东西挡着，只走了三十厘米",
                                   "summary": "a1 obstacle"}))])
        await self.plan()
        await self.waiting()
        self.notify("step.end", {"call_id": "x", "action_key": "a1", "state": "failed", "code": "obstacle"})
        await self.idle()
        self.assertEqual(self.core.named("say"), [])  # 慢脑不自己说：核心接受 done 后才说 reply
        self.assertEqual(self.core.named("done")[0]["reply"], "前面有东西挡着，只走了三十厘米")

    async def test_premature_success_is_held_until_step_end(self):
        self.make([calls(("propose", MOVE), ("done", {"outcome": "succeeded", "steps": ["a1"], "reply": "走到了"})),
                   calls(("done", {"outcome": "succeeded", "steps": ["a1"], "reply": "走到了"}))])
        await self.plan()
        await self.waiting()
        self.assertEqual(self.core.named("done"), [])  # 没看到结果的 done 不转发
        self.assertEqual(len(self.model.calls), 1)     # 也不马上再调模型
        held = [e.data["content"] for e in self.log.entries if e.type == "tool.result"][-1]
        self.assertIn("还没收到「动作结束」通知", held)
        self.notify("step.end", {"call_id": "x", "action_key": "a1", "state": "succeeded", "code": "ok"})
        await self.idle()
        self.assertEqual(len(self.core.named("done")), 1)
        self.assertIn("【通知：动作结束】", str(self.model.calls[1].messages[-1]))

    async def test_giving_up_is_forwarded_while_action_runs(self):
        self.make([calls(("propose", MOVE), ("done", {"outcome": "abandoned", "steps": ["a1"], "reply": "不走了"}))])
        await self.plan()
        await self.idle()
        self.assertEqual(self.core.named("done")[0]["outcome"], "abandoned")  # 放弃由核心决定怎么收尾

    async def test_done_reply_not_repeated_after_text(self):
        self.make([calls(("done", {"outcome": "succeeded", "steps": [], "reply": "好了"}), text="已经好了")])
        await self.plan()
        await self.idle()
        self.assertEqual([d["text"] for d in self.core.named("say")], ["已经好了"])
        self.assertNotIn("reply", self.core.named("done")[0])  # 这一步已经说过：不带 reply

    async def test_done_without_reply_goes_back_to_model(self):
        self.make([calls(("done", {"outcome": "succeeded", "steps": []})),
                   calls(("done", {"outcome": "succeeded", "steps": [], "reply": "好了"}))])
        await self.plan()
        await self.idle()
        self.assertIn("Error: 缺少参数 reply", str(self.model.calls[1].messages))
        self.assertEqual(len(self.core.named("done")), 1)

    async def test_reminds_once_then_abandons_without_done(self):
        self.make([calls(("propose", MOVE)), say("走完了"), say("真的走完了")])
        await self.plan()
        await self.waiting()
        self.notify("step.end", {"call_id": "x", "action_key": "a1", "state": "succeeded", "code": "ok"})
        await self.idle()
        self.assertIn(DONE_REMINDER, str(self.model.calls[2].messages[-1]["content"]))
        done = self.core.named("done")
        self.assertEqual([(d["outcome"], d["steps"]) for d in done], [("abandoned", ["a1"])])
        self.assertEqual(self.ends()[-1], {"task_id": "t1", "plan_id": "p1", "reason": "auto:abandoned",
                                           "note": "模型没有调用 done"})

    async def test_silent_reply_is_nudged_then_abandoned(self):
        self.make([say(), say()])
        await self.plan("你好")
        await self.idle()
        self.assertIn(REPLY_REMINDER, str(self.model.calls[1].messages[-1]))
        done = self.core.named("done")[0]
        self.assertEqual((done["outcome"], done["summary"]), ("abandoned", "模型没有回应"))

    async def test_silent_reply_then_answer(self):
        self.make([say(), say("在呢")])
        await self.plan("在吗")
        await self.idle()
        self.assertEqual(self.core.named("done")[0]["outcome"], "succeeded")

    async def test_done_rejected_goes_back_to_model(self):
        n = iter(range(2))

        def done(args):
            if next(n) == 0:
                raise RemoteError(Reply.error("done_rejected", "动作 a1 还没结束"))
            return {"status": "completed"}

        self.make([calls(("done", {"outcome": "succeeded", "steps": ["a1"], "reply": "好了"})),
                   calls(("done", {"outcome": "abandoned", "steps": [], "reply": "好了"}))])
        self.core.handlers["done"] = done
        await self.plan()
        await self.idle()
        self.assertIn("Error: done_rejected: 动作 a1 还没结束", str(self.model.calls[1].messages))
        self.assertEqual(self.ends()[-1]["reason"], "done")

    async def test_calls_after_done_are_closed_as_not_started(self):
        batch = calls(
            ("done", {"outcome": "succeeded", "steps": [], "reply": "好了"}), ("query", {"kind": "memory", "args": {}})
        )
        self.make([batch])
        await self.plan()
        await self.idle()
        self.assertEqual(self.results()[batch.tool_calls[1].id], NOT_STARTED)
        self.assertEqual(len(self.core.named("query")), 0)


class SequenceTest(HarnessCase):
    THREE = {
        "steps": [
            {
                "capability_id": "body:rotate_relative",
                "args": {"direction": "counterclockwise", "angle_deg": 90},
                "announce": "先左转",
            },
            {
                "capability_id": "body:move_relative",
                "args": {"direction": "forward", "distance_m": 2},
                "announce": "往前走两米",
            },
            {"capability_id": "body:sit", "args": {}, "announce": "坐下"},
        ]
    }

    def end(self, key, state="succeeded", code="ok"):
        self.notify("step.end", {"call_id": "x", "action_key": key, "state": state, "code": code})

    async def test_wakes_once_when_sequence_done(self):
        self.make([calls(("propose", self.THREE)),
                   calls(("done", {"outcome": "succeeded", "steps": ["a1", "a2", "a3"], "reply": "都做完了"}))])
        await self.plan("先左转九十度，再往前走两米，然后坐下")
        await self.waiting()
        self.assertEqual(self.core.named("propose")[0]["steps"], self.THREE["steps"])  # announce 原样交给核心
        self.end("a1")
        self.end("a2")
        await asyncio.sleep(0.01)
        self.assertEqual(len(self.model.calls), 1)  # 中间步骤结束：记下，不唤醒
        self.end("a3")
        await self.idle()
        self.assertEqual(len(self.model.calls), 2)
        self.assertEqual(str(self.model.calls[1].messages).count("【通知：动作结束】"), 3)
        self.assertEqual(self.core.named("done")[0]["steps"], ["a1", "a2", "a3"])

    async def test_failed_step_wakes_after_rest_canceled(self):
        self.make([calls(("propose", self.THREE)),
                   calls(("done", {"outcome": "failed", "steps": ["a1", "a2"], "reply": "被挡住了"}))])
        await self.plan()
        await self.waiting()
        self.end("a1")
        self.end("a2", "failed", "obstacle")
        await asyncio.sleep(0.01)
        self.assertEqual(len(self.model.calls), 1)  # 后面的步骤还没收尾
        self.end("a3", "canceled", "sequence_aborted")
        await self.idle()
        self.assertIn("sequence_aborted", str(self.model.calls[1].messages[-1]))

    async def test_bad_steps_go_back_to_model(self):
        batch = calls(("propose", {"steps": []}), ("propose", {"steps": [{"capability_id": "x"}]}),
                      ("propose", {"steps": [STEP] * 7}))
        self.make([batch, say("算了")])
        await self.plan()
        await self.idle()
        r = [self.results()[c.id] for c in batch.tool_calls]
        self.assertTrue(r[0].startswith("Error: steps 要有 1 到 6 步"))
        self.assertTrue(r[1].startswith("Error: 第 1 步的 args 应该是对象"))
        self.assertTrue(r[2].startswith("Error: steps 要有 1 到 6 步"))
        self.assertEqual(self.core.named("propose"), [])


class NotifyTest(HarnessCase):
    async def test_notify_during_thinking_is_queued(self):
        release = asyncio.Event()
        self.make([calls(("propose", MOVE), ("query", {"kind": "memory", "args": {}})), blocking(release, say("等着")),
                   calls(("done", {"outcome": "succeeded", "steps": ["a1"], "reply": "好了"}))])
        await self.plan()
        await until(lambda: len(self.model.calls) == 2)
        self.notify("step.end", {"call_id": "x", "action_key": "a1", "state": "succeeded", "code": "ok"})
        self.notify("snapshot", {**SNAP, "state": {"posture": "sitting"}})
        release.set()
        await self.idle()
        last = self.model.calls[-1].messages
        self.assertEqual(str(last).count("【通知：动作结束】"), 1)
        self.assertIn("sitting", str(last))
        assert_paired(self, last)

    async def test_stale_and_snapshot_notify(self):
        self.make()
        self.assertFalse(self.notify("step.end", {"action_key": "a1"}))
        self.assertTrue(self.notify("snapshot", SNAP))
        self.assertTrue(self.notify("snapshot", SNAP))
        snaps = [e for e in self.log.entries if e.type == "snapshot"]
        self.assertEqual(len(snaps), 1)  # 没变化不重复记

    async def test_review_wakes_only_while_action_pending(self):
        self.make([calls(("propose", {**MOVE, "review_after_s": 5})), say("还在走"),
                   calls(("done", {"outcome": "succeeded", "steps": ["a1"], "reply": "好了"}))])
        await self.plan()
        await self.waiting()
        self.notify("step.review", {"call_id": "x", "action_key": "a1", "elapsed_s": 5,
                                    "frames": [{"kind": "file", "path": "/tmp/f.jpg"}]})
        await until(lambda: len(self.model.calls) == 2)
        await self.waiting()
        self.assertIn("【通知：动作进行中】", str(self.model.calls[1].messages[-1]))
        self.assertIn("[画面 /tmp/f.jpg", str(self.model.calls[1].messages[-1]))  # 不看图时换成文字
        self.notify("step.review", {"call_id": "x", "action_key": "zzz", "elapsed_s": 5})
        await asyncio.sleep(0.01)
        self.assertEqual(len(self.model.calls), 2)  # 不在等的动作：不唤醒
        self.notify("step.end", {"call_id": "x", "action_key": "a1", "state": "succeeded", "code": "ok"})
        await self.idle()
        self.assertEqual(self.ends()[-1]["reason"], "done")

    async def test_ask_answer_returns_to_same_round(self):
        self.make([calls(("ask", {"question": "去哪个房间？"})), say("好，去厨房")])
        await self.plan("帮我拿个东西")
        await self.waiting()
        self.assertEqual(self.core.named("ask")[0]["question"], "去哪个房间？")
        await asyncio.sleep(0.01)
        self.assertEqual(len(self.model.calls), 1)  # 问完不马上再调模型，等回答
        self.notify("answer", {"call_id": "x", "utterance": {"text": "厨房"}})
        await self.idle()
        self.assertEqual(len(self.model.calls), 2)
        self.assertIn("【通知：用户回答】", str(self.model.calls[1].messages[-1]))
        self.assertEqual(self.ends()[-1]["reason"], "auto:succeeded")

    async def test_failed_ask_is_followed_up(self):
        self.make([calls(("ask", {"question": "去哪？"})), say("那我先不问了")])
        self.core.handlers["ask"] = lambda data: (_ for _ in ()).throw(Unknown("断了"))
        await self.plan()
        await self.idle()
        self.assertEqual(len(self.model.calls), 2)  # 问没发出去：马上回到模型

    async def test_confirmation_then_action(self):
        self.make([calls(("propose", MOVE)),
                   calls(("done", {"outcome": "succeeded", "steps": ["k9"], "reply": "好了"}))])
        self.core.handlers["propose"] = lambda args: {"decision": "confirm"}
        await self.plan()
        await self.waiting()
        assistant = next(e for e in self.log.entries if e.type == "assistant" and e.data["tool_calls"])
        call_id = assistant.data["tool_calls"][0]["id"]
        self.assertEqual(self.h.pinned_from(), assistant.seq)
        self.notify("confirmation", {"call_id": call_id, "approved": True, "action_keys": ["k9"]})
        await until(lambda: "k9" in self.h.round.pending_actions)
        await asyncio.sleep(0.02)
        self.assertEqual(len(self.model.calls), 1)  # 同意并已提交：不唤醒，等动作结束
        self.assertEqual(self.h.pinned_from(), assistant.seq)  # 现在等的是动作 k9
        self.notify("step.end", {"call_id": call_id, "action_key": "k9", "state": "succeeded", "code": "ok"})
        await self.idle()
        self.assertEqual(self.core.named("done")[0]["steps"], ["k9"])


class CancelTest(HarnessCase):
    async def test_cancel_while_thinking_keeps_partial_text(self):
        self.make([blocking(asyncio.Event(), say(), partial="我想想"), say("好")])
        await self.plan()
        await until(lambda: len(self.model.calls) == 1)
        await self.h.cancel("t1", "p1")
        self.assertIsNone(self.h.round)
        self.assertEqual(self.ends()[-1]["reason"], "canceled")
        partial = [e.data for e in self.log.entries if e.type == "assistant"]
        self.assertEqual(partial, [{"text": "我想想", "interrupted": True}])
        self.assertEqual(self.core.named("say"), [])  # 没说出口
        await self.plan("算了", plan_id="p2")
        await self.idle()
        text = str(self.model.calls[1].messages)
        self.assertIn("我想想……（被打断，没有说出口）", text)
        self.assertIn("【上一轮规划被取消】", text)
        assert_paired(self, self.model.calls[1].messages)

    async def test_cancel_while_forwarding(self):
        batch = calls(("propose", MOVE), ("query", {"kind": "memory", "args": {}}))
        self.make([batch])
        self.core.handlers["propose"] = lambda args: asyncio.Event().wait()
        await self.plan()
        await until(lambda: self.core.named("propose"))
        await self.h.cancel("t1", "p1")
        results = self.results()
        self.assertEqual(results[batch.tool_calls[0].id], OUTCOME_UNKNOWN)  # 已发出、没回复
        self.assertEqual(results[batch.tool_calls[1].id], ABORTED)          # 没发出

    async def test_snapshot_during_abort_lands_after_round_end(self):
        async def slow_cancel(args):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.sleep(0.01)  # 取消要一会儿才生效
                raise

        self.make([calls(("propose", MOVE)), say("好")])
        self.core.handlers["propose"] = slow_cancel
        await self.plan()
        await until(lambda: self.core.named("propose"))
        canceling = asyncio.create_task(self.h.cancel("t1", "p1"))
        await asyncio.sleep(0.002)
        self.assertTrue(self.notify("snapshot", {**SNAP, "task": {"state": "canceled"}}))
        await canceling
        types = [e.type for e in self.log.entries]
        self.assertLess(types.index("round.end"), len(types) - 1 - types[::-1].index("snapshot"))
        await self.plan("再来", plan_id="p2")
        await self.idle()
        assert_paired(self, self.model.calls[-1].messages)

    async def test_cancel_other_round_is_noop(self):
        self.make([blocking(asyncio.Event(), say())])
        await self.plan()
        await until(lambda: len(self.model.calls) == 1)
        await self.h.cancel("t1", "p0")
        self.assertIsNotNone(self.h.round)

    async def test_new_plan_supersedes(self):
        self.make([blocking(asyncio.Event(), say()), say("好的")])
        await self.plan("往前走")
        await until(lambda: len(self.model.calls) == 1)
        await self.plan("往前走，再左转", plan_id="p2")
        await self.idle()
        self.assertEqual([e["reason"] for e in self.ends()], ["superseded", "auto:succeeded"])
        self.assertIn("被新的输入取代", str(self.model.calls[1].messages))
        self.assertFalse(self.notify("step.end", {"action_key": "a1"}, plan_id="p1"))

    async def test_core_lost_aborts(self):
        self.make([blocking(asyncio.Event(), say())])
        await self.plan()
        await until(lambda: len(self.model.calls) == 1)
        await self.h.core_lost()
        self.assertEqual(self.ends()[-1]["reason"], "core_lost")
        self.assertEqual(self.h.phase, "idle")

    async def test_stale_plan_reply_ends_round(self):
        self.make([calls(("propose", MOVE))])
        self.core.handlers["propose"] = lambda args: (_ for _ in ()).throw(
            RemoteError(Reply.error("stale_plan", "不是当前一轮")))
        await self.plan()
        await self.idle()
        self.assertEqual(self.ends()[-1]["reason"], "stale")
        self.assertEqual(self.core.named("done"), [])


class ToolResultTest(HarnessCase):
    async def test_errors_go_back_to_model(self):
        batch = calls(("propose", "{不是json"), ("propose", MOVE), ("query", {"kind": "eyes", "args": {}}),
                      ("dance", {}), ("query", {"kind": "smell", "args": {}}))
        self.make([batch, say("我做不到")])

        def denied(args):
            raise RemoteError(Reply.error("denied", "现在不能动"))

        def lost(args):
            raise Unknown("超时")

        self.core.handlers.update(propose=denied, query=lost)
        await self.plan()
        await self.idle()
        r = [self.results()[c.id] for c in batch.tool_calls]
        self.assertTrue(r[0].startswith("Error: 参数不是合法 JSON"))
        self.assertEqual(r[1], "Error: denied: 现在不能动")
        self.assertEqual(r[2], OUTCOME_UNKNOWN)
        self.assertTrue(r[3].startswith("Error: 没有工具 dance"))
        self.assertTrue(r[4].startswith("Error: 参数 kind 只能是"))
        self.assertEqual(self.core.named("done")[0]["outcome"], "succeeded")  # 没有动作被接受
        assert_paired(self, self.model.calls[1].messages)

    async def test_query_result_and_frames(self):
        self.make([calls(("query", {"kind": "eyes", "args": {}})), say("看到一只猫")])
        self.core.handlers["query"] = lambda args: {"result": {"desc": "一只猫" * 2000},
                                                   "frames": [{"kind": "file", "path": "/tmp/q.jpg"}]}
        await self.plan()
        await self.idle()
        msgs = self.model.calls[1].messages
        tool = next(m for m in msgs if m["role"] == "tool")
        self.assertIn("结果太长已截断", tool["content"])
        self.assertLessEqual(len(tool["content"]), 4100)
        after = msgs[msgs.index(tool) + 1]
        self.assertEqual(after["role"], "user")
        self.assertIn("上面工具结果里的画面", str(after["content"]))

    async def test_missing_or_reused_call_ids_made_unique(self):
        def step():
            return Completion(tool_calls=[ToolCall("", "query", '{"kind":"memory","args":{}}'),
                                          ToolCall("dup", "query", '{"kind":"memory","args":{"n":1}}')],
                              finish_reason="tool_calls")

        self.make([step(), step(), say("好")])
        await self.plan()
        await self.idle()
        ids = [c["id"] for e in self.log.entries if e.type == "assistant" for c in e.data.get("tool_calls") or []]
        self.assertEqual(len(ids), 4)
        self.assertEqual(len(set(ids)), 4)
        self.assertNotIn("", ids)
        assert_paired(self, self.model.calls[-1].messages)

    async def test_model_cannot_override_protocol_fields(self):
        self.make(
            [
                calls(
                    (
                        "done",
                        {
                            "outcome": "succeeded",
                            "steps": [],
                            "reply": "好了",
                            "plan_id": "p0",
                            "call_id": "x",
                            "extra": 1,
                        },
                    )
                )
            ]
        )
        await self.plan()
        await self.idle()
        done = self.core.named("done")[0]
        self.assertEqual(done["plan_id"], "p1")
        self.assertNotEqual(done["call_id"], "x")
        self.assertNotIn("extra", done)

    async def test_repeat_reminder_on_third_identical_call(self):
        q = ("query", {"kind": "action", "args": {"action_key": "a1"}})
        self.make([calls(q), calls(q), calls(q), say("好")])
        await self.plan()
        await self.idle()
        contents = [e.data["content"] for e in self.log.entries if e.type == "tool.result"]
        self.assertEqual([REPEAT_REMINDER in c for c in contents], [False, False, True])


class BudgetTest(HarnessCase):
    async def test_step_budget(self):
        self.make([calls(("query", {"kind": "memory", "args": {"n": 1}})),
                   calls(("query", {"kind": "memory", "args": {"n": 2}}))], harness=HarnessConfig(max_steps=2))
        await self.plan()
        await self.idle()
        self.assertEqual(len(self.model.calls), 2)
        done = self.core.named("done")[0]
        self.assertEqual(done["outcome"], "abandoned")
        self.assertIn("超过规划上限", done["summary"])

    async def test_wait_timeout(self):
        self.make([calls(("propose", MOVE)), say()], harness=HarnessConfig(max_round_s=0.05))
        await self.plan()
        await self.idle()
        done = self.core.named("done")[0]
        self.assertEqual((done["outcome"], done["steps"]), ("abandoned", ["a1"]))

    async def test_overflow_compacts_and_retries_once(self):
        self.make([ModelError("overflow", "context length exceeded"), say("好")])
        await self.plan()
        await self.idle()
        self.assertEqual(len(self.model.by("planning")), 2)
        self.assertEqual(self.core.named("say")[0]["text"], "好")

    async def test_fatal_model_error_abandons(self):
        self.make([ModelError("fatal", "HTTP 401")])
        await self.plan()
        await self.idle()
        done = self.core.named("done")[0]
        self.assertEqual(done["outcome"], "abandoned")
        self.assertIn("HTTP 401", done["summary"])

    async def test_internal_error_abandons(self):
        def broken(args):
            raise KeyError("bug")

        self.make([calls(("trigger", {"condition": {}, "actions": [{}]}))])
        self.core.handlers["trigger"] = broken
        with self.assertLogs("robot_brain.planner.harness", "ERROR"):
            await self.plan()
            await self.idle()
        self.assertEqual(self.core.named("done")[0]["summary"], "慢脑内部错误")
        self.assertEqual(len(self.log.open_calls()), 0)


class StatusTest(HarnessCase):
    async def test_status(self):
        self.make([blocking(asyncio.Event(), say())])
        s = self.h.status()
        self.assertEqual((s["protocol"], s["phase"], s["round"], s["summarizing"]), ("planner/1", "idle", None, False))
        await self.plan()
        await until(lambda: self.h.phase == "thinking")
        self.assertEqual(self.h.status()["round"], {"task_id": "t1", "plan_id": "p1"})
        self.assertGreater(self.h.status()["context_tokens"], 0)


if __name__ == "__main__":
    unittest.main()
