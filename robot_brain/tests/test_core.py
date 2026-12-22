"""核心端到端：真的核心 + 假 runtime（body/1）+ 进程内的慢脑（剧本模型），都经 Unix 套接字。"""

import asyncio
import re
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from robot_brain import core as core_mod
from robot_brain.arbiter import LOOK_MISSED, LOOKED, LOOKED_ASKED, ArbiterConfig, _event, parse_yes_no
from robot_brain.authority import CONFIRM, DENY, EXECUTE, Authority
from robot_brain.body import BodyConfig
from robot_brain.catalog import check_args, from_body
from robot_brain.component import run
from robot_brain.executor import ExecutorConfig, check_effect
from robot_brain.envelope import Unknown
from robot_brain.fast import Decision, FastBrain, bare
from robot_brain.memory import MemoryConfig
from robot_brain.planner import Planner, load_config
from robot_brain.planner.link import PlannerLinkConfig
from robot_brain.tasks import Step, Tasks

from fakes.planner import ScriptedModel, blocking, calls, say
from fakes.runtime import FakeRuntime, default_capabilities


def keys_said(messages) -> list[str]:
    """从慢脑上下文里最近一次给出的动作 key（propose 的结果或确认通知）。"""
    for m in reversed(messages):
        found = re.findall(r"a\d+-[a-z]{5}", str(m.get("content")))
        if found and m.get("role") in ("tool", "user"):
            return list(dict.fromkeys(found))
    return []


def done_with_keys(reply: str, outcome: str = "succeeded"):
    """剧本项：用上下文里的动作 key 调 done。"""

    async def step(messages, on_text):
        return calls(("done", {"outcome": outcome, "steps": keys_said(messages), "reply": reply}))

    return step


class SlowOnlyFast(FastBrain):
    """测慢脑链路时用：快脑一律交慢脑，等价于 M1 的行为。快脑自己的行为见 test_fast.py。"""

    def __init__(self, catalog, judge=None):
        super().__init__(catalog, judge)

    def decide(self, text):
        return Decision("slow", text, "测试里关掉了快脑")


class CoreCase(unittest.IsolatedAsyncioTestCase):
    text_control = False

    async def asyncSetUp(self):
        tmp = tempfile.mkdtemp(dir="/tmp")  # Unix 套接字路径有长度上限
        self.addCleanup(shutil.rmtree, tmp, True)
        self.rt = FakeRuntime(Path(tmp) / "body.sock")
        await self.rt.start()
        self.model = ScriptedModel()
        pconf = load_config({"model": {"base_url": "http://unused", "model": "m", "context_window": 131072},
                             "robot": {"name": "小狗"}, "socket": f"{tmp}/planner.sock",
                             "state_dir": f"{tmp}/state"})
        self.planner = Planner(pconf, model=self.model)
        await self.planner.start()
        self.tmp = tmp
        self.voice_config = await self.make_voice(tmp)
        self.said: list[str] = []
        await self.start_core()

    async def start_core(self):
        """组装、启动核心；测重启的用例停了再调一次。"""
        tmp, voice = self.tmp, self.voice_config
        self.core = core_mod.build(
            core_mod.CoreConfig(text_socket=f"{tmp}/text.sock") if self.text_control else None,
            body=BodyConfig(socket=f"{tmp}/body.sock", cmd_timeout_s=0.5, reconnect_s=0.05),
            planner=PlannerLinkConfig(socket=f"{tmp}/planner.sock", reconnect_s=0.05),
            executor=ExecutorConfig(cancel_timeout_s=0.3, end_grace_s=0.5),
            arbiter=ArbiterConfig(tick_s=0.02, stall_after_s=0.3, stall_again_s=0.6, confirm_timeout_s=1.0,
                                  ask_timeout_s=self.ask_timeout_s,
                                  followup_s=self.followup_s),
            voice=voice, fast=SlowOnlyFast, memory=self.memory_config(tmp))
        self.core.senses.mouth.append(lambda text, meta: self.said.append(text))
        self.stop = asyncio.Event()
        self.runner = asyncio.create_task(run(self.core.components(), self.stop))
        await self.until(lambda: self.core.body.epoch is not None and self.core.planner.online
                         and (voice is None or self.core.senses.voice.up))

    async def stop_core(self):
        self.stop.set()
        await asyncio.wait_for(self.runner, 5)

    followup_s = 5.0
    ask_timeout_s = 15.0

    async def make_voice(self, tmp):
        """子类接语音前端时返回 VoiceConfig；默认只有文字。"""
        return None

    def memory_config(self, tmp):
        """子类要记忆落盘时返回 MemoryConfig；默认只在内存里。"""
        return None

    async def asyncTearDown(self):
        await self.stop_core()
        await self.planner.stop()
        await self.rt.close()

    async def until(self, pred, timeout=3.0):
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while not pred():
            if loop.time() > end:
                raise AssertionError("等不到条件成立")
            await asyncio.sleep(0.01)

    @property
    def task(self):
        return self.core.arbiter.task

    async def pending_events(self):
        """还没交给慢脑的事：下一次 plan 的 events 会带上的，按 plan 里的样子。"""
        events, _, _ = await self.core.memory.unsent(self.core.memory.sent_upto)
        return [_event(e) for e in events]

    async def finished(self):
        await self.until(lambda: self.task is not None and self.task.ended and self.planner.harness.round is None)
        return self.task


class FastActTest(CoreCase):
    """快脑有把握就直接执行：不经过慢脑，先说"好的"，再提交动作。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        # 这个用例组用真的快脑：CoreCase 的组装把 fast 换成了一律交慢脑的版本，这里装回默认的
        self.core.arbiter.fast = FastBrain(self.core.catalog)

    def fast_task(self):
        task = self.core.arbiter.task
        assert task is not None and task.source == "fast", task
        return task

    async def test_command_is_executed_without_the_planner(self):
        self.core.senses.hear("往前走一米")
        await self.until(lambda: self.core.arbiter.task is not None and self.core.arbiter.task.source == "fast"
                         and self.core.arbiter.task.ended)
        task = self.fast_task()
        self.assertEqual(self.said, ["好的。"])
        self.assertEqual([(c, a) for _, c, a in self.rt.submitted],
                         [("move_relative", {"direction": "forward", "distance_m": 1.0})])
        self.assertEqual((task.state, len(task.steps)), ("completed", 1))
        self.assertEqual(self.model.by("planning"), [])  # 慢脑一次都没被叫

    async def test_two_step_comes_from_one_sentence(self):
        self.core.senses.hear("往左走两米")
        await self.until(lambda: self.core.arbiter.task is not None and self.core.arbiter.task.source == "fast"
                         and self.core.arbiter.task.ended)
        self.assertEqual([(c, a.get("direction")) for _, c, a in self.rt.submitted],
                         [("rotate_relative", "counterclockwise"), ("move_relative", "forward")])

    async def test_chat_and_questions_still_go_to_the_planner(self):
        self.model.steps += [say("我叫小进")]
        self.core.senses.hear("你叫什么名字")
        await self.finished()
        self.assertEqual(self.task.source, "planner")
        self.assertEqual(self.said, ["我叫小进"])

    async def test_fast_act_preempts_the_planner_task(self):
        self.rt.delay = 5
        self.model.steps += [calls(("propose", {"steps": [{"capability_id": "body:move_relative",
                                                          "args": {"direction": "backward"}}]}))]
        self.core.senses.hear("你先往后走")
        await self.until(lambda: self.rt.motion_active())
        self.core.senses.hear("坐下")
        await self.until(lambda: self.core.arbiter.task is not None and self.core.arbiter.task.source == "fast")
        await self.until(lambda: any(s.state == "canceled" for s in self.rt.actions.values()))
        self.assertEqual(self.core.arbiter.task.source, "fast")

    async def test_cannot_move_says_why_and_does_not_plan(self):
        self.core.body.state["latch"] = {"latched": True, "reason": "someone pressed it"}
        with self.assertLogs("robot_brain.arbiter", "INFO") as logs:
            self.core.senses.hear("往前走")
            await self.until(lambda: self.said)
        self.assertNotIn("往前走", "\n".join(logs.output))
        self.assertEqual(self.said, ["现在不能动：急停还锁着，要操作员解锁。"])  # runtime 给的原因不念给用户
        self.assertEqual(self.rt.submitted, [])
        self.assertIsNone(self.task)

    async def test_cannot_move_does_not_read_out_runtime_codes(self):
        """真机实测：遥控没交出控制权时念成了"控制权不在大脑（not_handed_over）"。代码留给日志和慢脑。"""
        self.core.body.state.update(owned=False, ownership_reason="not_handed_over")
        self.core.senses.hear("坐下")
        await self.until(lambda: self.said)
        self.assertEqual(self.said, ["现在不能动：控制权还没交给我。"])
        self.assertIn("not_handed_over", self.core.executor.blockers()[0])
        self.assertEqual(self.rt.submitted, [])

    async def test_unhealthy_body_is_said_before_ownership(self):
        """真机实测：go2 节点没起，runtime 先报 go2_status_missing、最后才是 not_handed_over；
        核心原来先看控制权，念成"控制权还没交给我"，人会去拨遥控。"""
        self.core.body.state.update(ready=False, issues=["go2_status_missing"], owned=False,
                                    ownership_reason="not_handed_over", motion_ready=False,
                                    blockers=["go2_status_missing", "not_handed_over"])
        self.core.senses.hear("坐下")
        await self.until(lambda: self.said)
        self.assertEqual(self.said, ["现在不能动：身体还没准备好。"])
        self.assertEqual(self.core.executor.blockers()[0], "go2_status_missing")
        self.assertEqual(self.rt.submitted, [])

    async def test_judge_link_is_not_an_unknown_message(self):
        with self.assertLogs("robot_brain.arbiter", "WARNING") as logs:
            self.core.arbiter.inbox.put("judge.link", {"up": True})
            self.core.arbiter.inbox.put("judge.link", {"up": False})
            await self.until(lambda: bool(logs.output))
        self.assertEqual(logs.output, ["WARNING:robot_brain.arbiter:和判断服务断开，快脑先只用规则和语法"])

    async def test_failed_fast_action_says_the_failed_line(self):
        self.rt.outcomes["sit"] = {"state": "failed", "code": "blocked", "message": "地上有水"}
        self.core.senses.hear("坐下")
        await self.until(lambda: self.core.arbiter.task is not None and self.core.arbiter.task.source == "fast"
                         and self.core.arbiter.task.ended)
        task = self.fast_task()
        self.assertEqual((task.state, self.said), ("failed", ["好的。", "抱歉，这件事没办成。"]))

    async def test_fast_result_goes_to_the_next_plan(self):
        """审查复现：快脑任务的最后一步结束时提前返回，慢脑下次只知道"发起过"，不知道失败了。"""
        self.rt.outcomes["sit"] = {"state": "failed", "code": "blocked", "message": "地上有水"}
        with self.assertLogs("robot_brain.arbiter", "INFO") as logs:
            self.core.senses.hear("坐下")
            await self.until(lambda: self.core.arbiter.task is not None and self.core.arbiter.task.source == "fast"
                             and self.core.arbiter.task.ended)
        self.assertNotIn("坐下", "\n".join(logs.output))
        events = await self.pending_events()
        # 契约里快脑做的事是 kind=action、source=fast（schema/planner.json）；第一件带上用户的原话
        self.assertEqual([(e["kind"], e.get("source"), e.get("state")) for e in events],
                         [("action", "fast", None), ("action", "fast", "failed")])
        self.assertEqual(events[0]["utterance"]["text"], "坐下")
        self.assertEqual((events[1]["capability_id"], events[1]["state"], events[1]["message"]),
                         ("body:sit", "failed", "地上有水"))

    async def test_wake_interrupts_a_fast_task_without_calling_it_a_failure(self):
        self.rt.delay = 5
        self.core.senses.hear("往前走")
        await self.until(lambda: self.rt.motion_active())
        self.core.senses.wake("kws")
        await self.until(lambda: not self.rt.motion_active())
        # 任务留在"被打断"：唤醒不是失败，不等慢脑再说
        task = self.fast_task()
        self.assertEqual(task.state, "interrupted")
        self.assertNotIn("抱歉，这件事没办成。", self.said)

    async def test_ack_can_be_turned_off(self):
        self.core.arbiter.config.ack_fast = False
        self.core.senses.hear("坐下")
        await self.until(lambda: self.core.arbiter.task is not None and self.core.arbiter.task.source == "fast"
                         and self.core.arbiter.task.ended)
        self.assertEqual(self.said, [])

    async def test_spoken_stop_cancels_the_motion(self):
        self.rt.delay = 5
        self.core.senses.hear("往前走")
        await self.until(lambda: self.rt.motion_active())
        self.core.senses.hear("停下")
        await self.until(lambda: not self.rt.motion_active())
        # "停下了。"等 runtime 确认动作结束才说，比 runtime 那边停下晚一拍；慢的板子上要等
        await self.until(lambda: "停下了。" in self.said)
        task = self.fast_task()
        self.assertEqual((task.source, task.state), ("fast", "interrupted"))
        self.assertNotIn("抱歉，这件事没办成。", self.said)

    async def test_spoken_stop_to_an_action_that_cannot_be_interrupted_says_so(self):
        """本体说这个动作停不下来（not_interruptible）：不说"停下了"，不急停，说停不下来、要马上停用遥控。"""
        self.rt.delay = 0.8
        self.rt.uninterruptible["move_relative"] = 2.0
        self.core.senses.hear("往前走")
        await self.until(lambda: self.rt.motion_active())
        self.core.senses.hear("停下")
        await self.until(lambda: "这个动作停不下来，要马上停请用遥控。" in self.said)
        self.assertTrue(self.rt.motion_active())
        await self.until(lambda: not self.core.executor.sequences)
        await asyncio.sleep(0.2)
        self.assertNotIn("停下了。", self.said)
        self.assertEqual((self.rt.stops, self.rt.latch["latched"]), ([], False))
        self.assertEqual(next(iter(self.fast_task().steps.values())).state, "succeeded")

    async def test_stop_when_nothing_moves_says_so(self):
        self.core.senses.hear("别动")
        await self.until(lambda: self.said)
        self.assertEqual(self.said, ["停下了。"])
        self.assertEqual(self.rt.submitted, [])


class GateJudge:
    """答得慢的判断服务：测试放行才回答。"""

    def __init__(self, choice):
        from robot_brain.fast.judge import JudgeConfig
        self.choice, self.ready, self.config, self.max_options = choice, True, JudgeConfig(), 64
        self.asked, self.release = asyncio.Event(), asyncio.Event()

    async def choose(self, text, criteria):
        from robot_brain.fast.judge import Verdict
        self.asked.set()
        await self.release.wait()
        return Verdict(self.choice, 0.99)


class TextControlTest(CoreCase):
    text_control = True

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.core.arbiter.fast = FastBrain(self.core.catalog)
        self.port = self.core.senses.text
        self.rt.delay = 5

    async def connect(self):
        reader, writer = await asyncio.open_unix_connection(str(self.port.path))
        self.addCleanup(writer.close)
        self.assertIn("/stop", await self.line(reader))
        return reader, writer

    async def line(self, reader):
        return (await asyncio.wait_for(reader.readline(), 2)).decode().strip()

    async def move(self, reader, writer):
        writer.write("往前走两米\n".encode())
        self.assertEqual(await self.line(reader), "好的。")
        await self.until(self.rt.motion_active)
        return self.rt.actions[self.rt.submitted[-1][0]]

    async def test_only_one_local_controller_and_stop_confirms_halt(self):
        self.assertTrue(self.core.executor.blockers())
        self.assertEqual(self.port.path.stat().st_mode & 0o777, 0o600)
        reader, writer = await self.connect()
        self.assertFalse(self.core.executor.blockers())
        other, extra = await asyncio.open_unix_connection(str(self.port.path))
        self.assertIn("BUSY", await self.line(other))
        extra.close()
        action = await self.move(reader, writer)
        writer.write(b"/stop\n")
        self.assertEqual(await self.line(reader), "停下了。")
        self.assertIs(action.halted, True)
        self.assertEqual(self.rt.stops, [])

    async def test_disconnect_cancels_and_does_not_resume(self):
        reader, writer = await self.connect()
        action = await self.move(reader, writer)
        writer.close()
        await self.until(lambda: action.halted and not self.port.stopping)
        self.assertTrue(self.core.executor.blockers())
        self.assertIsNone(self.core.arbiter.suspended)
        self.assertTrue(self.task.ended)
        reader, writer = await self.connect()
        writer.write("停下\n".encode())
        self.assertEqual(await self.line(reader), "停下了。")
        self.assertEqual(len(self.rt.submitted), 1)

    async def test_stop_invalidates_already_queued_commands(self):
        reader, writer = await self.connect()
        writer.write("往前走两米\n/stop\n".encode())
        self.assertEqual(await self.line(reader), "停下了。")
        self.assertEqual(self.rt.submitted, [])
        self.assertIsNone(self.task)

    async def test_stop_drops_late_judgment(self):
        reader, writer = await self.connect()
        walk = next(c.title for c in self.core.catalog.items.values() if c.standard_id == "motion.move_relative")
        judge = GateJudge(walk)
        arbiter = self.core.arbiter
        arbiter.fast = FastBrain(self.core.catalog, judge)
        writer.write("往前走一米\n".encode())
        await asyncio.wait_for(judge.asked.wait(), 2)
        writer.write(b"/stop\n")
        self.assertEqual(await self.line(reader), "停下了。")
        with patch.object(arbiter, "_fast_consulted", wraps=arbiter._fast_consulted) as receive:
            judge.release.set()
            await self.until(lambda: receive.called)
        self.assertIsNone(arbiter.task)
        self.assertEqual(self.rt.submitted, [])

    async def test_stop_clears_pending_question_before_it_can_be_answered(self):
        reader, writer = await self.connect()
        self.model.steps.append(calls(("ask", {"question": "去哪儿？"})))
        writer.write("请帮我看看那里有什么\n".encode())
        self.assertEqual(await self.line(reader), "去哪儿？")
        writer.write(b"/stop\n")
        self.assertEqual(await self.line(reader), "停下了。")
        self.assertIsNone(self.core.arbiter.ask)
        self.assertTrue(self.task.ended)
        self.assertFalse(self.core.arbiter.round_active)

    async def test_disconnect_invalidates_pending_confirmation(self):
        reader, writer = await self.connect()
        self.model.steps.append(calls(("propose", {"steps": [{"capability_id": "body:jump", "args": {}}]})))
        writer.write("帮我跳一下\n".encode())
        await self.until(lambda: self.core.arbiter.confirm is not None)
        writer.close()
        await self.until(lambda: self.task.ended and not self.port.stopping)
        self.assertIsNone(self.core.arbiter.confirm)
        reader, writer = await self.connect()
        self.model.steps.append(say("新对话"))
        writer.write("好的\n".encode())
        self.assertEqual(await self.line(reader), "新对话")
        self.assertEqual(self.rt.submitted, [])

    async def test_bad_input_breaks_the_session_and_stops_active_motion(self):
        reader, writer = await self.connect()
        action = await self.move(reader, writer)
        writer.write(b"\xff\n")
        await self.until(lambda: action.halted and not self.port.stopping)
        self.assertTrue(self.core.executor.blockers())

    async def test_waits_for_fresh_status_after_action_end(self):
        reader, writer = await self.connect()
        state = self.rt.state()
        with patch.object(self.rt, "state", side_effect=[dict(state, stopped=False), state]) as status:
            writer.write(b"/stop\n")
            self.assertEqual(await self.line(reader), "停下了。")
            self.assertEqual(status.call_count, 2)

    async def test_still_moving_after_cancel_escalates_to_latched_stop(self):
        reader, writer = await self.connect()
        state = self.rt.state
        with patch.object(self.rt, "state", side_effect=lambda: dict(state(), stopped=False)):
            writer.write(b"/stop\n")
            self.assertIn("急停", await self.line(reader))
        self.assertTrue(self.rt.latch["latched"])

    async def test_stop_without_body_never_claims_success(self):
        reader, writer = await self.connect()
        await self.rt.close()
        await self.until(lambda: self.core.body.link != "up")
        writer.write(b"/stop\n")
        self.assertIn("无法确认", await self.line(reader))

    async def test_cancel_timeout_latches_and_rejects_new_motion(self):
        reader, writer = await self.connect()
        self.rt.hang_cancel = True
        await self.move(reader, writer)
        writer.write(b"/stop\n")
        await self.until(lambda: self.port.stopping)
        writer.write("往前走一米\n".encode())
        self.assertIn("已丢弃", await self.line(reader))
        self.assertIn("急停", await self.line(reader))
        self.assertTrue(self.rt.latch["latched"])
        self.assertEqual(len(self.rt.submitted), 1)


class JudgeWakeTest(CoreCase):
    async def test_dismiss_invalidates_an_outstanding_judgment(self):
        walk = next(c.title for c in self.core.catalog.items.values() if c.standard_id == "motion.move_relative")
        judge = GateJudge(walk)
        self.core.arbiter.fast = FastBrain(self.core.catalog, judge)
        self.core.senses.hear("往前走一米")
        await asyncio.wait_for(judge.asked.wait(), 2)
        self.core.senses.hear("退下")
        await self.until(lambda: self.core.arbiter.dismissed)
        arbiter = self.core.arbiter
        with patch.object(arbiter, "_fast_consulted", wraps=arbiter._fast_consulted) as receive:
            judge.release.set()
            await self.until(lambda: receive.called)
        self.assertIsNone(arbiter.task)
        self.assertEqual(self.rt.submitted, [])
        self.assertEqual(self.model.by("planning"), [])

    async def test_wake_drops_a_judge_answer_still_on_its_way(self):
        """审查复现：说"往前走一米"，判断服务还没答就按键唤醒，答案回来照样前进一米。"""
        walk = next(c.title for c in self.core.catalog.items.values() if c.standard_id == "motion.move_relative")
        judge = GateJudge(walk)
        self.core.arbiter.fast = FastBrain(self.core.catalog, judge)
        self.core.senses.hear("往前走一米")
        await asyncio.wait_for(judge.asked.wait(), 3)
        self.core.senses.wake("hid")
        await asyncio.sleep(0.05)
        judge.release.set()
        await asyncio.sleep(0.3)
        self.assertEqual(self.rt.submitted, [])

    async def test_answer_without_a_wake_still_acts(self):
        walk = next(c.title for c in self.core.catalog.items.values() if c.standard_id == "motion.move_relative")
        judge = GateJudge(walk)
        self.core.arbiter.fast = FastBrain(self.core.catalog, judge)
        self.core.senses.hear("往前走一米")
        await asyncio.wait_for(judge.asked.wait(), 3)
        judge.release.set()
        await self.until(lambda: self.rt.submitted)
        self.assertEqual(self.rt.submitted[0][1], "move_relative")


class RoundTripTest(CoreCase):
    async def test_single_step(self):
        self.model.steps += [
            calls(("propose", {"steps": [{"capability_id": "body:move_relative",
                                          "args": {"direction": "forward"}, "announce": "好，往前走"}]})),
            done_with_keys("走好了")]
        self.core.senses.hear("往前走一米")
        task = await self.finished()
        self.assertEqual(self.said, ["好，往前走", "走好了"])
        self.assertEqual((task.state, task.unverified), ("completed", False))
        self.assertEqual([(c, a) for _, c, a in self.rt.submitted], [("move_relative", {"direction": "forward",
                                                                                       "distance_m": 1.0})])
        step = next(iter(task.steps.values()))
        self.assertEqual((step.state, step.verdict), ("succeeded", "verified"))

    async def test_sequence_aborts_after_failure(self):
        self.rt.outcomes["move_relative"] = {"state": "failed", "code": "blocked", "message": "前面有障碍"}
        self.model.steps += [
            calls(("propose", {"steps": [
                {"capability_id": "body:rotate_relative", "args": {"direction": "clockwise"}, "announce": "先右转"},
                {"capability_id": "body:move_relative", "args": {"direction": "forward", "distance_m": 2}},
                {"capability_id": "body:sit", "args": {}, "announce": "再坐下"}]})),
            calls(("done", {"outcome": "failed", "steps": [], "reply": "被挡住了"}))]
        self.core.senses.hear("右转，往前两米，再坐下")
        task = await self.finished()
        self.assertEqual([c for _, c, _ in self.rt.submitted], ["rotate_relative", "move_relative"])
        states = [(s.state, s.code) for s in task.steps.values()]
        self.assertEqual(states, [("succeeded", "completed"), ("failed", "blocked"), ("canceled", "sequence_aborted")])
        self.assertEqual(len(self.model.by("planning")), 2)  # 整段结束只唤醒一次
        self.assertEqual(self.said, ["先右转", "被挡住了"])
        self.assertEqual(task.state, "failed")

    async def test_done_with_pending_steps_is_rejected(self):
        self.rt.delay = 0.5
        self.model.steps += [calls(("propose", {"steps": [{"capability_id": "body:sit", "args": {}}]})),
                             done_with_keys("坐好了")]
        self.core.senses.hear("坐下")
        await self.until(lambda: self.rt.submitted)
        t = self.task
        reply = await self.core.arbiter.inbox.request("planner.done", {"task_id": t.task_id, "plan_id": t.plan_id,
                                                               "call_id": "x", "outcome": "failed", "steps": []})
        self.assertEqual(reply.code, "done_rejected")
        task = await self.finished()
        self.assertEqual(task.state, "completed")

    async def test_stale_and_busy(self):
        self.rt.delay = 0.5
        self.model.steps += [calls(("propose", {"steps": [{"capability_id": "body:sit", "args": {}}]})),
                             done_with_keys("坐好了")]
        self.core.senses.hear("坐下")
        await self.until(lambda: self.rt.submitted)
        t = self.task
        ids = {"task_id": t.task_id, "plan_id": t.plan_id, "call_id": "x"}
        steps = [{"capability_id": "body:stand", "args": {}}]
        busy = await self.core.arbiter.inbox.request("planner.propose", {**ids, "steps": steps})
        self.assertEqual(busy.code, "busy")  # 慢脑自己的运动还在执行
        stale = await self.core.arbiter.inbox.request("planner.propose", {**ids, "plan_id": "p9", "steps": steps})
        self.assertEqual(stale.code, "stale_plan")
        unknown = await self.core.arbiter.inbox.request(
            "planner.propose", {**ids, "steps": [{"capability_id": "body:fly", "args": {}}]}
        )
        self.assertEqual(unknown.code, "unknown_capability")
        bad = await self.core.arbiter.inbox.request("planner.propose", {**ids, "steps": [
            {"capability_id": "body:move_relative", "args": {"direction": "forward", "distance_m": 9}}]})
        self.assertEqual(bad.code, "invalid_args")
        self.assertIn("0.1–3.0", bad.message)
        await self.finished()


class LocalCommandTest(CoreCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.arb = self.core.arbiter
        self.arb.config.confirm_commands = {"开始动作": "body:jump"}
        self.arb.config.cancel_commands = {"结束动作": "body:jump"}
        self.rt.delay = 5

    async def test_uses_confirmation_and_cancel_without_planner(self):
        self.core.senses.hear("开始动作。")
        await self.until(lambda: self.arb.confirm is not None)
        self.assertEqual(self.rt.submitted, [])
        self.assertIn("周围一米", self.said[0])
        self.core.senses.hear("好的")
        await self.until(lambda: self.rt.motion_active())
        self.assertEqual([cid for _, cid, _ in self.rt.submitted], ["jump"])
        self.core.senses.hear("结束动作")
        await self.until(lambda: self.arb.config.lines.canceled in self.said)
        self.assertFalse(self.rt.motion_active())
        self.assertEqual(self.model.by("planning"), [])

    async def test_reject_stale_confirmation(self):
        self.core.senses.hear("开始动作")
        await self.until(lambda: self.arb.confirm is not None)
        self.rt.set_owned(False)
        await self.until(lambda: not self.core.body.state.get("owned"))
        self.rt.set_owned(True)
        await self.until(lambda: self.core.body.epoch is not None and self.core.body.state.get("owned"))
        self.core.senses.hear("好")
        await self.until(lambda: self.arb.confirm is None)
        self.assertFalse(self.rt.submitted)

    async def test_voice_wake_cancels_and_never_resumes_local_motion(self):
        senses = self.core.senses
        senses.wake("kws", wake_id=41)
        senses.hear("开始动作", via="voice", wake_id=41)
        await self.until(lambda: self.arb.confirm is not None)
        self.assertFalse(self.rt.submitted)
        senses.hear("好", via="voice")
        await self.until(lambda: self.rt.motion_active())
        senses.wake("kws", wake_id=42)
        await self.until(lambda: not self.rt.motion_active())
        senses.hear("结束动作", via="voice", wake_id=42)
        await self.until(lambda: "我没有在执行这项动作。" in self.said or self.arb.config.lines.canceled in self.said)
        self.assertIsNone(self.arb.suspended)
        self.assertEqual(len(self.rt.submitted), 1)
        self.assertFalse(self.rt.stops)

    async def test_decline_cancel_and_timeout_never_run(self):
        self.arb.config.confirm_timeout_s = 0.15
        for answer in ("不要", "结束动作", None):
            self.core.senses.hear("开始动作")
            await self.until(lambda: self.arb.confirm is not None)
            if answer:
                self.core.senses.hear(answer)
            await self.until(lambda: self.arb.confirm is None)
        self.assertFalse(self.rt.submitted)

    async def test_cancel_does_not_interrupt_unrelated_motion(self):
        self.arb.fast = FastBrain(self.core.catalog)
        self.core.senses.hear("往前走一米")
        await self.until(lambda: self.rt.motion_active())
        self.core.senses.hear("结束动作")
        await self.until(lambda: "我没有在执行这项动作。" in self.said)
        self.assertTrue(self.rt.motion_active())

    async def test_scoped_cancel_requires_admitted_voice(self):
        senses = self.core.senses
        senses.wake("kws", wake_id=41, stamp_ns=1_000_000_000)
        senses.hear("开始动作", via="voice", wake_id=41)
        await self.until(lambda: self.arb.confirm is not None)
        senses.hear("好", via="voice")
        await self.until(lambda: self.rt.motion_active())
        with patch.object(self.arb.executor, "cancel_motion", wraps=self.arb.executor.cancel_motion) as cancel:
            for wid, start in ((0, None), (40, None), (41, 100_000_000_000)):
                senses.hear("结束动作", via="voice", wake_id=wid, speech_start_ns=start)
            await self.until(lambda: not len(self.arb.inbox))
            cancel.assert_not_called()
            self.assertTrue(self.rt.motion_active())
            senses.hear("结束动作", via="voice", wake_id=41, speech_start_ns=2_000_000_000)
            await self.until(lambda: self.arb.config.lines.canceled in self.said)
            cancel.assert_called_once()
        self.assertFalse(self.rt.motion_active())

    async def test_unmatched_cancel_only_filters_matching_judge_results(self):
        walk = next(c for c in self.core.catalog.items.values() if c.standard_id == "motion.move_relative")
        for target in (walk.id, "body:jump"):
            with self.subTest(target=target):
                judge = GateJudge(walk.title)
                self.arb.fast = FastBrain(self.core.catalog, judge)
                self.arb.config.cancel_commands = {"结束动作": target}
                self.core.senses.hear("往前走一米")
                await asyncio.wait_for(judge.asked.wait(), 2)
                self.core.senses.hear("结束动作")
                await self.until(lambda: not len(self.arb.inbox))
                judge.release.set()
                await self.until(lambda: not self.arb.consulting)
                if target == walk.id:
                    self.assertIsNone(self.task)
                else:
                    await self.until(lambda: self.rt.motion_active())
        self.assertEqual([cid for _, cid, _ in self.rt.submitted], ["move_relative"])

    async def test_scoped_cancel_escalates_if_halt_is_not_confirmed(self):
        self.rt.cancel_halted = False
        self.rt.state_file = Path(self.tmp) / "latch.json"
        self.core.senses.hear("开始动作")
        await self.until(lambda: self.arb.confirm is not None)
        self.core.senses.hear("好的")
        await self.until(lambda: self.rt.motion_active())
        self.core.senses.hear("结束动作")
        await self.until(lambda: self.arb.config.lines.cancel_failed in self.said)
        self.assertEqual(self.rt.stops, ["cancel_timeout"])
        self.assertNotIn(self.arb.config.lines.canceled, self.said)
        self.assertNotIn(self.arb.config.lines.stopped, self.said)

    async def test_scoped_cancel_leaves_other_planning_round_running(self):
        self.core.senses.hear("开始动作")
        await self.until(lambda: self.arb.confirm is not None)
        self.core.senses.hear("好的")
        await self.until(lambda: self.rt.motion_active())
        motion = self.task
        self.model.steps.append(calls(("ask", {"question": "你叫什么名字？"})))
        self.core.senses.hear("认识一下")
        await self.until(lambda: self.arb.ask is not None)
        other, ask = self.task, self.arb.ask
        with patch.object(self.arb.executor, "cancel_motion", wraps=self.arb.executor.cancel_motion) as cancel:
            self.core.senses.hear("结束动作", via="voice")
            await self.until(lambda: not len(self.arb.inbox))
            cancel.assert_not_called()
            self.assertIs(self.arb.ask, ask)
        self.core.senses.hear("结束动作")
        await self.until(lambda: not self.rt.motion_active() and not motion.pending())
        self.assertIs(self.task, other)
        self.assertIs(self.arb.ask, ask)
        self.assertTrue(self.arb.round_active)
        self.assertFalse(other.ended)

    async def test_excluded_and_high_risk_actions_are_not_confirmable(self):
        self.arb.authority.config.exclude["fast"] = ["body:jump"]
        self.core.senses.hear("开始动作")
        await self.until(lambda: self.said)
        self.assertIsNone(self.arb.confirm)
        self.assertFalse(self.rt.submitted)
        self.arb.authority.config.exclude.clear()
        from dataclasses import replace
        cap = self.core.catalog.get("body:jump")
        self.assertFalse(self.arb.authority.can_confirm_locally(replace(cap, risk="high")))

    async def test_no_false_stopped_when_not_in_control(self):
        self.rt.set_owned(False)
        await self.until(lambda: not self.core.body.state.get("owned"))
        self.arb.fast = FastBrain(self.core.catalog)
        self.core.senses.hear("停下")
        await self.until(lambda: self.said)
        self.assertNotIn("停下了。", self.said)

    def test_validate_exact_phrases(self):
        for table in ("confirm_commands", "cancel_commands"):
            for text in ("赶快停下", "快停止。", "停止巡检", "取消", "不要", "好的", "取消吧", "不要了",
                         "往左走一米", "往右走１米"):
                with self.subTest(table=table, text=text), self.assertRaises(ValueError):
                    core_mod.load_config({"fast": {table: {text: "body:jump"}}})
        for fast in ({"confirm_commands": {"停下": "body:jump"}},
                     {"confirm_commands": {"跳一下": "jump"}},
                     {"cancel_commands": {"停下": "body:jump"}},
                     {"confirm_commands": {"开始动作": "body:jump"}, "cancel_commands": {"开始动作。": "body:jump"}}):
            with self.subTest(fast=fast), self.assertRaises(ValueError):
                core_mod.load_config({"fast": fast})

    async def test_named_cancel_requires_a_matching_confirmation(self):
        commands = {"取消巡检": "body:inspect", "别跳了": "body:jump"}
        config = core_mod.load_config({"fast": {"cancel_commands": commands}})
        self.arb.config.cancel_commands = config.fast.cancel_commands
        self.core.senses.hear("开始动作")
        await self.until(lambda: self.arb.confirm is not None)
        pending = self.arb.confirm
        self.core.senses.hear("取消巡检。")
        await self.until(lambda: not len(self.arb.inbox))
        self.assertIs(self.arb.confirm, pending)
        self.core.senses.hear("别跳了")
        await self.until(lambda: self.arb.confirm is None)
        self.assertEqual(self.said[-1], self.arb.config.lines.canceled)
        self.assertFalse(self.rt.submitted)


class ScopedCancellationTest(CoreCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.arb = self.core.arbiter
        self.arb.fast = FastBrain(self.core.catalog)
        self.hear = self.core.senses.hear
        commands = {"结束平移": "body:move_relative", "结束转向": "body:rotate_relative"}
        config = core_mod.load_config({"fast": {"cancel_commands": commands}})
        self.arb.config.cancel_commands = config.fast.cancel_commands

    def hold_action(self, cid):
        """用事件控制假本体的完成时刻，不靠板端调度速度复现竞争。"""
        release = asyncio.Event()
        execute = self.rt._execute

        async def held(action):
            if action.cap_id == cid:
                await release.wait()
            await execute(action)

        self.rt._execute = held
        return release

    async def test_cancel_future_step_keeps_current_motion(self):
        release = self.hold_action("rotate_relative")
        self.hear("往左走两米")
        await self.until(lambda: self.rt.motion_active())
        try:
            self.hear("结束平移")
            await self.until(lambda: not len(self.arb.inbox))
        finally:
            release.set()
        await self.until(lambda: self.task.ended)
        self.assertEqual([cid for _, cid, _ in self.rt.submitted], ["rotate_relative"])
        turn, move = self.task.steps.values()
        self.assertEqual(turn.state, "succeeded")
        self.assertEqual((move.started, move.state, move.code), (False, "canceled", "user_cancel"))
        self.assertFalse(self.rt.stops)

    async def test_cancel_waiting_sequence_before_first_step(self):
        release = self.hold_action("sit")
        self.rt.uninterruptible["sit"] = 2.0
        self.hear("坐下")
        await self.until(lambda: self.rt.motion_active())
        try:
            self.hear("往左走两米")
            await self.until(lambda: self.arb.config.lines.queued in self.said)
            queued = self.task
            self.hear("结束转向")
            await self.until(lambda: not len(self.arb.inbox))
        finally:
            release.set()
        await self.until(lambda: queued.ended)
        self.assertEqual([cid for _, cid, _ in self.rt.submitted], ["sit"])
        self.assertEqual([(s.started, s.state, s.code) for s in queued.steps.values()],
                         [(False, "canceled", "user_cancel")] * 2)
        self.assertFalse(self.rt.stops)

    async def test_completed_step_is_not_a_cancel_target(self):
        release = self.hold_action("move_relative")
        self.hear("往左走两米")
        await self.until(lambda: len(self.rt.submitted) == 2)
        try:
            self.hear("结束转向")
            await self.until(lambda: not len(self.arb.inbox))
            self.assertIn("我没有在执行这项动作。", self.said)
        finally:
            release.set()
        await self.until(lambda: self.task.ended)
        self.assertEqual([s.state for s in self.task.steps.values()], ["succeeded", "succeeded"])

    async def cancel_during_judgment(self, text, choice):
        self.rt.delays["move_relative"] = 5
        self.hear("往前走一米")
        await self.until(lambda: self.rt.motion_active())
        judge = GateJudge(choice)
        self.arb.fast = FastBrain(self.core.catalog, judge)
        self.hear(text)
        await asyncio.wait_for(judge.asked.wait(), 2)
        try:
            self.hear("结束平移")
            await self.until(lambda: self.arb.config.lines.canceled in self.said)
        finally:
            judge.release.set()
        await self.until(lambda: not self.arb.consulting)

    async def test_active_cancel_preserves_late_stop(self):
        await self.cancel_during_judgment("赶快停下", "停下")
        await self.until(lambda: self.arb.config.lines.stopped in self.said)
        self.assertFalse(self.rt.motion_active())

    async def test_active_cancel_preserves_unrelated_judgment(self):
        await self.cancel_during_judgment("向右转", self.core.catalog.get("body:rotate_relative").title)
        await self.until(lambda: len(self.rt.submitted) == 2)
        self.assertEqual(self.rt.submitted[-1][1], "rotate_relative")

    async def test_active_cancel_filters_same_judgment_once(self):
        await self.cancel_during_judgment("往前走两米", self.core.catalog.get("body:move_relative").title)
        self.assertEqual(self.said.count(self.arb.config.lines.canceled), 1)
        self.assertEqual(len(self.rt.submitted), 1)
        self.assertFalse(self.rt.motion_active())
        self.assertFalse(self.model.by("planning"))

    async def test_matching_judgment_cannot_acknowledge_a_pending_cancel(self):
        release = self.hold_action("move_relative")
        self.hear("往前走一米")
        await self.until(lambda: self.rt.motion_active())
        judge = GateJudge(self.core.catalog.get("body:move_relative").title)
        self.arb.fast = FastBrain(self.core.catalog, judge)
        try:
            self.hear("往前走两米")
            await asyncio.wait_for(judge.asked.wait(), 2)
            self.hear("结束平移")
            await self.until(lambda: any(a.canceled.is_set() for a in self.rt.motion_active()))
            judge.release.set()
            await self.until(lambda: not self.arb.consulting)
            self.assertNotIn(self.arb.config.lines.canceled, self.said)
        finally:
            release.set()
        await self.until(lambda: self.arb.config.lines.canceled in self.said)
        self.assertEqual(len(self.rt.submitted), 1)

    async def test_completed_during_cancel_is_not_reported_as_canceled(self):
        release = self.hold_action("move_relative")
        self.rt.hang_cancel = True
        self.hear("往前走一米")
        await self.until(lambda: self.rt.motion_active())
        try:
            self.hear("结束平移")
            await self.until(lambda: not len(self.arb.inbox))
        finally:
            release.set()
        await self.until(lambda: self.task.ended and not self.arb.executor._bg and not len(self.arb.inbox))
        self.assertEqual(self.task.state, "completed")
        self.assertNotIn(self.arb.config.lines.canceled, self.said)


class ConfirmTest(CoreCase):
    def script(self, outcome_reply):
        self.model.steps += [calls(("propose", {"steps": [{"capability_id": "body:jump", "args": {},
                                                           "announce": "跳啦"}]})),
                             outcome_reply]

    async def test_approved(self):
        self.script(done_with_keys("跳完了"))
        self.core.senses.hear("跳一下")
        await self.until(lambda: self.core.arbiter.confirm is not None)
        self.assertEqual(self.said, ["要我原地跳一下吗？请先确认周围一米内没有人。"])
        self.assertEqual(self.rt.submitted, [])
        self.core.senses.hear("好的")
        task = await self.finished()
        self.assertEqual([c for _, c, _ in self.rt.submitted], ["jump"])
        self.assertEqual(self.said[1:], ["跳啦", "跳完了"])
        self.assertEqual((task.state, task.unverified), ("completed", True))  # 只有开环证据：未核实

    async def test_rejected_and_timeout(self):
        self.script(calls(("done", {"outcome": "abandoned", "steps": [], "reply": "好，不跳了"})))
        self.core.senses.hear("跳一下")
        await self.until(lambda: self.core.arbiter.confirm is not None)
        self.core.senses.hear("不要")
        task = await self.finished()
        self.assertEqual(self.rt.submitted, [])
        self.assertEqual(task.state, "abandoned")
        self.assertEqual(self.said[-1], "好，不跳了")
        notes = [e.data for e in self.planner.log.entries if e.type == "user" and e.data.get("kind") == "confirmation"]
        self.assertEqual(len(notes), 1)

    async def test_generic_denial_and_named_cancel_are_distinct(self):
        arb = self.core.arbiter
        for denial in ("取消", "取消吧", "不要了", "我不要", "嗯，不要", "先取消吧", "还是算了吧"):
            with self.subTest(denial=denial):
                self.said.clear()
                # 即使绕过配置校验直接注入口令，通用否定也必须交给正在等待的确认。
                arb.config.cancel_commands = {"取消巡检": "body:sit", "结束巡检": "body:sit", bare(denial): "body:sit"}
                self.script(calls(("done", {"outcome": "abandoned", "steps": [], "reply": "不跳了"})))
                self.core.senses.hear("跳一下")
                await self.until(lambda: arb.confirm is not None)
                pending = arb.confirm
                for phrase in ("取消巡检", "结束巡检"):
                    self.core.senses.hear(phrase)
                    await self.until(lambda: not len(arb.inbox))
                    self.assertIs(arb.confirm, pending)
                self.core.senses.hear(denial)
                await self.until(lambda: not len(arb.inbox))
                self.assertIsNone(arb.confirm)
                await self.finished()
                self.assertFalse(self.rt.submitted)

    async def test_local_request_resolves_outstanding_planner_confirmation(self):
        arb = self.core.arbiter
        arb.config.confirm_commands = {"开始巡检": "body:sit"}
        self.script(calls(("done", {"outcome": "abandoned", "steps": [], "reply": "不跳了"})))
        self.core.senses.hear("跳一下")
        await self.until(lambda: arb.confirm is not None and self.planner.harness.round.pending_confirms)
        call_id = arb.confirm.call_id
        self.core.senses.hear("开始巡检")
        await self.finished()
        notes = [e.data for e in self.planner.log.entries if e.type == "user" and e.data.get("kind") == "confirmation"]
        self.assertEqual(len(notes), 1)
        answer = notes[0]["content"][0]["text"]
        self.assertIn(f'"call_id":"{call_id}"', answer)
        self.assertIn('"approved":false', answer)
        self.assertIsNone(arb.confirm)
        self.assertFalse(self.rt.submitted)

    async def test_other_words_cancel_confirm_and_replan(self):
        self.model.steps += [calls(("propose", {"steps": [{"capability_id": "body:jump", "args": {}}]})),
                             say("那我坐下吧"), ]
        self.core.senses.hear("跳一下")
        await self.until(lambda: self.core.arbiter.confirm is not None)
        first = self.task
        self.core.senses.hear("算了你坐下吧，别跳")
        await self.until(lambda: self.said and self.said[-1] == "那我坐下吧")
        self.assertIs(self.task, first)  # 还没做事：同一个任务重新规划
        self.assertEqual(first.plan_id, "p2")
        self.assertIsNone(self.core.arbiter.confirm)


class AskTest(CoreCase):
    async def test_local_command_cannot_answer_planner_question(self):
        arb = self.core.arbiter
        arb.config.confirm_commands = {"开始巡检": "body:jump"}
        self.model.steps += [calls(("ask", {"question": "去哪儿？"})), say("去厨房。")]
        self.core.senses.hear("去那边看看")
        await self.until(lambda: arb.ask is not None)
        ask = arb.ask
        self.core.senses.hear("开始巡检")
        await self.until(lambda: not len(arb.inbox))
        self.assertIs(arb.ask, ask)
        self.assertFalse(ask.timer.cancelled())
        self.assertIn("请先结束当前任务。", self.said)
        self.assertIsNone(arb.confirm)
        self.core.senses.hear("厨房")
        await self.finished()
        self.assertEqual(self.said[-1], "去厨房。")
        self.assertFalse(self.rt.submitted)

    async def test_answer_goes_back_to_same_round(self):
        self.model.steps += [
            calls(("ask", {"question": "去哪儿？"})),
            calls(("propose", {"steps": [{"capability_id": "body:navigate_place", "args": {"place": "厨房"}}]})),
            done_with_keys("到厨房了")]
        self.core.senses.hear("去那边看看")
        await self.until(lambda: self.core.arbiter.ask is not None)
        plan_id = self.task.plan_id
        self.core.senses.hear("厨房")
        task = await self.finished()
        self.assertEqual(task.plan_id, plan_id)
        self.assertEqual(self.said, ["去哪儿？", "到厨房了"])
        self.assertEqual(self.rt.submitted[0][2], {"place": "厨房"})
        self.assertIsNone(self.core.arbiter.ask)


class AskTimeoutTest(CoreCase):
    """慢脑提问后无人回答，超时结束等待，不再后台补问。"""

    ask_timeout_s = 0.4

    async def test_unanswered_question_is_dropped_and_the_task_ends_without_moving(self):
        self.model.steps += [calls(("ask", {"question": "去哪儿？"}))]
        self.core.senses.hear("去那边看看")
        await self.until(lambda: self.core.arbiter.ask is not None)
        task = self.task
        await self.until(lambda: self.core.arbiter.ask is None)
        await self.until(lambda: self.said[-1] == "没听到回答，这件事先不做了。")
        self.assertEqual(self.said, ["去哪儿？", "没听到回答，这件事先不做了。"])
        self.assertEqual(task.state, "interrupted")
        self.assertFalse(self.core.arbiter.round_active)
        self.assertTrue(self.core.arbiter.dismissed)  # 追问窗口到下一次唤醒之前不开
        self.assertEqual(self.rt.submitted, [])

    async def test_words_after_the_timeout_are_a_new_instruction_not_the_answer(self):
        self.model.steps += [calls(("ask", {"question": "去哪儿？"})), say("你想让我做什么？")]
        self.core.senses.hear("去那边看看")
        await self.until(lambda: self.core.arbiter.ask is not None)
        first = self.task
        await self.until(lambda: self.core.arbiter.ask is None)
        self.core.senses.hear("那个")  # 文字不过听的门：只看它不再被当成那个问题的回答
        await self.until(lambda: self.said[-1] == "你想让我做什么？")
        self.assertIsNot(self.task, first)
        self.assertEqual(self.rt.submitted, [])
        answers = [e.data for e in self.planner.log.entries if e.type == "user" and e.data.get("kind") == "answer"]
        self.assertEqual(answers, [])

    async def test_an_answer_in_time_cancels_the_timer(self):
        self.model.steps += [
            calls(("ask", {"question": "去哪儿？"})),
            calls(("propose", {"steps": [{"capability_id": "body:navigate_place", "args": {"place": "厨房"}}]})),
            done_with_keys("到厨房了")]
        self.core.senses.hear("去那边看看")
        await self.until(lambda: self.core.arbiter.ask is not None)
        self.core.senses.hear("厨房")
        task = await self.finished()
        await asyncio.sleep(0.6)  # 过了超时的点：不该再冒出那句话
        self.assertEqual(self.said, ["去哪儿？", "到厨房了"])
        self.assertEqual(task.state, "completed")


class WakeTest(CoreCase):
    async def test_wake_cancels_motion_and_round(self):
        self.rt.delay = 5
        self.model.steps += [calls(("propose", {"steps": [{"capability_id": "body:move_relative",
                                                           "args": {"direction": "forward"}}]}))]
        self.core.senses.hear("往前走")
        await self.until(lambda: self.rt.motion_active())
        task = self.task
        self.core.senses.wake("hid")
        await self.until(lambda: not self.rt.motion_active() and self.planner.harness.round is None)
        action = next(iter(self.rt.actions.values()))
        self.assertEqual((action.state, action.code), ("canceled", "brain_cancel"))
        self.assertFalse(self.rt.latch["latched"])  # 唤醒即停不锁存
        self.assertEqual(task.state, "interrupted")
        await self.until(lambda: next(iter(task.steps.values())).ended)
        self.assertEqual(self.rt.stops, [])

    async def test_wake_source_outside_the_contract_does_not_stop(self):
        self.rt.delay = 5
        self.model.steps += [calls(("propose", {"steps": [{"capability_id": "body:move_relative",
                                                           "args": {"direction": "forward"}}]}))]
        self.core.senses.hear("往前走")
        await self.until(lambda: self.rt.motion_active())
        self.core.senses.wake("bus")  # 大脑自己发的：不停，也不报错
        with self.assertLogs("robot_brain.arbiter", "ERROR") as logs:
            self.core.senses.wake("not_in_contract")  # 假想的契约外取值
            await self.until(lambda: bool(logs.output))
        self.assertIn("not_in_contract", logs.output[0])
        await asyncio.sleep(0.2)
        self.assertTrue(self.rt.motion_active())
        self.assertEqual(self.task.state, "active")

    async def test_unconfirmed_cancel_escalates_to_stop(self):
        self.rt.delay = 5
        self.rt.hang_cancel = True
        self.model.steps += [calls(("propose", {"steps": [{"capability_id": "body:move_relative",
                                                           "args": {"direction": "forward"}}]}))]
        self.core.senses.hear("往前走")
        await self.until(lambda: self.rt.motion_active())
        with self.assertLogs("robot_brain.executor", "ERROR"):
            self.core.senses.wake("hid")
            await self.until(lambda: self.rt.stops)
        self.assertEqual(self.rt.stops, ["cancel_timeout"])
        await self.until(lambda: self.said and "急停" in self.said[-1])
        self.assertTrue(self.rt.latch["latched"])

    async def test_latched_body_refuses_motion(self):
        self.rt._stop("remote_estop")
        await self.until(lambda: self.core.body.epoch is None)
        self.model.steps += [calls(("propose", {"steps": [{"capability_id": "body:sit", "args": {}}]})),
                             calls(("done", {"outcome": "failed", "steps": [], "reply": "我被急停了"}))]
        self.core.senses.hear("坐下")
        await self.finished()
        self.assertEqual(self.rt.submitted, [])
        results = [e.data["content"] for e in self.planner.log.entries if e.type == "tool.result"]
        self.assertIn("锁存", results[0])


class SupersedeTest(CoreCase):
    async def test_new_words_while_moving(self):
        self.rt.delay = 0.6
        self.model.steps += [
            calls(("propose", {"steps": [{"capability_id": "body:move_relative", "args": {"direction": "forward"}}]})),
            say("我在往前走呢"),
            say("刚才那段走完了")]
        self.core.senses.hear("往前走")
        await self.until(lambda: self.rt.motion_active())
        first = self.task
        self.core.senses.hear("你在干嘛")
        await self.until(lambda: self.said == ["我在往前走呢"] and self.task.ended)
        self.assertEqual(first.state, "superseded")
        self.assertIsNot(self.task, first)
        self.assertTrue(self.rt.motion_active())  # 边走边说：旧任务的动作没被取消
        await self.until(lambda: not self.rt.motion_active())
        await self.until(lambda: not first.pending())  # 结果记进了记忆，下一次 plan 带上
        self.core.senses.hear("走完了吗")
        await self.until(lambda: self.said[-1] == "刚才那段走完了")
        plan = [e for e in self.planner.log.entries if e.type == "user" and e.data.get("origin") == "plan"][-1]
        text = plan.data["content"][0]["text"]
        self.assertIn("之前发生的事", text)
        self.assertIn('"state":"succeeded"', text)

    async def test_new_motion_preempts_old_task(self):
        self.rt.delay = 5
        self.model.steps += [
            calls(("propose", {"steps": [{"capability_id": "body:move_relative", "args": {"direction": "forward"}}]})),
            calls(("propose", {"steps": [{"capability_id": "body:sit", "args": {}}]}))]
        self.core.senses.hear("往前走")
        await self.until(lambda: self.rt.motion_active())
        self.core.senses.hear("算了坐下")
        await self.until(lambda: len(self.rt.submitted) == 2)
        first = self.rt.actions[self.rt.submitted[0][0]]
        self.assertEqual((first.state, first.code), ("canceled", "brain_cancel"))


class FallbackTest(CoreCase):
    async def test_stall_lines(self):
        release = asyncio.Event()
        self.model.steps.append(blocking(release, say("想好了")))
        self.core.senses.hear("讲个故事")
        await self.until(lambda: len(self.said) == 2, timeout=3)
        self.assertEqual(self.said, ["我想一下。", "还在想，网络可能有点慢，再等我一下。"])
        release.set()
        await self.until(lambda: self.said[-1] == "想好了")

    async def test_planner_down(self):
        await self.planner.stop()
        await self.until(lambda: not self.core.planner.online)
        self.core.senses.hear("你好")
        await self.until(lambda: self.said)
        self.assertEqual(self.said, ["我现在想不了复杂的事，等一下再试试吧。"])

    async def test_model_failure_says_failed_line(self):
        from robot_brain.planner.model import ModelError
        self.model.steps.append(ModelError("fatal", "401"))
        with self.assertLogs("robot_brain.planner.harness", "ERROR"):
            self.core.senses.hear("你好")
            task = await self.finished()
        self.assertEqual(task.state, "abandoned")
        self.assertEqual(self.said, ["抱歉，这件事没办成。"])


class UnknownOutcomeTest(CoreCase):
    async def test_submit_without_reply_is_resolved_by_key(self):
        self.rt.drop_submit_reply = 1
        self.model.steps += [calls(("propose", {"steps": [{"capability_id": "body:sit", "args": {}}]})),
                             done_with_keys("坐好了")]
        with self.assertLogs("robot_brain.executor", "WARNING"):
            self.core.senses.hear("坐下")
            task = await self.finished()
        self.assertEqual(task.state, "completed")
        self.assertEqual(len(self.rt.submitted), 1)  # 没换 key 重提交


MOVE = {"capability_id": "body:move_relative", "args": {"direction": "forward"}}


class FaultTest(CoreCase):
    """结果未知、runtime 重启、停止连接断了、取消没回复、抢占没确认。"""

    async def test_preemption_cannot_cross_an_unconfirmed_stop(self):
        requested, release = asyncio.Event(), asyncio.Event()
        send = self.core.body.emergency_stop

        async def delayed(reason):
            requested.set()
            await release.wait()
            return await send(reason)

        self.core.body.emergency_stop = delayed
        self.rt.delays["move_relative"] = 0.45
        self.rt.uninterruptible["move_relative"] = 2.0
        self.rt.outcomes["move_relative"] = {"state": "failed", "code": "timeout", "halted": False}
        self.model.steps += [calls(("propose", {"steps": [MOVE]})),
                             calls(("propose", {"steps": [{"capability_id": "body:sit", "args": {}}]})),
                             done_with_keys("动作没做成", "failed")]
        self.core.senses.hear("往前走")
        await self.until(lambda: self.rt.motion_active())
        self.core.senses.hear("算了坐下")
        try:
            await self.until(lambda: "等这个动作做完就做。" in self.said)
            await asyncio.wait_for(requested.wait(), 2)
            await self.until(lambda: not self.core.executor.sequences)
            self.assertEqual([x[1] for x in self.rt.submitted], ["move_relative"])
            self.assertTrue(self.core.executor.blockers())
        finally:
            release.set()
        await self.until(lambda: self.rt.stops)
        self.assertEqual(self.rt.stops, ["not_halted"])
        self.assertEqual(len(self.rt.submitted), 1)

    async def test_stop_receipt_distinguishes_latch_motion_and_storage(self):
        from robot_brain.executor import STOPPED, STOP_FAILED, STOP_UNPERSISTED
        executor = self.core.executor
        for latched, stopped, persisted in [(True, False, True), (False, True, True), (True, True, False),
                                            (True, True, True)]:
            async def send(reason):
                return dict(latched=latched, stopped=stopped, persisted=persisted, failures=[])

            self.core.body.emergency_stop = send
            result = await executor._escalate()
            if not latched or not stopped:
                self.assertEqual(result, STOP_FAILED)
            elif persisted:
                self.assertEqual(result, STOPPED)
            else:
                self.assertEqual(result, STOP_UNPERSISTED)

    async def test_lost_submit_is_not_resent_after_wake(self):
        self.rt.lose_submit = 1  # 提交没到 runtime，也没有回复
        self.model.steps.append(calls(("propose", {"steps": [MOVE]})))
        self.core.senses.hear("往前走")
        await self.until(lambda: self.core.executor.sequences and self.core.executor.sequences[0].current)
        step = self.task.steps[self.core.executor.sequences[0].current]
        with self.assertLogs("robot_brain.executor", "WARNING"):
            self.core.senses.wake("hid")
            # 执行器移除序列时，仲裁器可能还没处理收件箱里的 step.end。
            await self.until(lambda: not self.core.executor.sequences and step.ended)
        self.assertEqual(self.rt.submitted, [])  # 唤醒之后没有重提交
        self.assertEqual((step.state, step.code), ("canceled", "wake"))

    async def test_unknown_outcome_blocks_motion_and_wake_cancels_it(self):
        self.rt.delay = 5
        self.rt.drop_submit_reply = 1
        self.rt.hang_get = True
        self.model.steps += [calls(("propose", {"steps": [MOVE]})),
                             calls(("done", {"outcome": "failed", "steps": [], "reply": "不确定走没走"}))]
        with self.assertLogs("robot_brain.executor", "WARNING"):
            self.core.senses.hear("往前走")
            await self.finished()
        key = self.rt.submitted[0][0]
        self.assertEqual(self.core.executor.unresolved, {key})
        self.assertTrue(any("结果还不清楚" in b for b in self.core.executor.blockers()))
        self.core.senses.wake("hid")
        await self.until(lambda: not self.rt.motion_active())
        self.assertEqual(self.rt.actions[key].code, "brain_cancel")
        await self.until(lambda: not self.core.executor.unresolved)

    async def unresolved_move(self):
        """提交没回复、也查不到：动作在 runtime 上执行，大脑只记成结果未知，不在任何序列里。"""
        self.rt.drop_submit_reply = 1
        self.rt.hang_get = True
        self.model.steps += [calls(("propose", {"steps": [MOVE]})),
                             calls(("done", {"outcome": "failed", "steps": [], "reply": "不确定走没走"}))]
        with self.assertLogs("robot_brain.executor", "WARNING"):
            self.core.senses.hear("往前走")
            await self.finished()
        key = self.rt.submitted[0][0]
        self.assertEqual((self.core.executor.unresolved, self.core.executor.sequences), ({key}, []))
        return key

    async def test_canceling_an_unresolved_action_that_does_not_halt_stops(self):
        """取消回 halted=false：取消没确认，升级 stop（审查复现过：原来算 confirmed，stop 一次没发）。"""
        self.rt.delay = 5
        self.rt.cancel_halted = False
        await self.unresolved_move()
        with self.assertLogs("robot_brain.executor", "ERROR"):
            self.core.senses.wake("hid")
            await self.until(lambda: self.rt.stops)
        await self.until(lambda: self.said and "急停" in self.said[-1])
        await asyncio.sleep(0.2)
        self.assertEqual(self.rt.stops, ["cancel_timeout"])
        self.assertTrue(self.rt.latch["latched"])

    async def test_an_unresolved_action_ending_without_halting_stops(self):
        """没人取消、自己结束的也一样：结果未知的动作 halted=false，升级 stop。"""
        self.rt.delay = 2
        self.rt.outcomes["move_relative"] = {"state": "failed", "code": "timeout", "halted": False}
        key = await self.unresolved_move()
        with self.assertLogs("robot_brain.executor", "ERROR"):
            await self.until(lambda: self.rt.stops)
        await asyncio.sleep(0.2)
        self.assertEqual(self.rt.stops, ["not_halted"])
        self.assertNotIn(key, self.core.executor.unresolved)

    async def test_wake_cancel_that_does_not_halt_stops_once(self):
        """序列里的一步：取消那边升级 stop，核验时不再叠一次。"""
        self.rt.delay = 5
        self.rt.cancel_halted = False
        self.model.steps.append(calls(("propose", {"steps": [MOVE]})))
        self.core.senses.hear("往前走")
        await self.until(lambda: self.rt.motion_active())
        with self.assertLogs("robot_brain.executor", "ERROR"):
            self.core.senses.wake("hid")
            await self.until(lambda: self.said and "急停" in self.said[-1])
        await asyncio.sleep(0.2)
        self.assertEqual(self.rt.stops, ["cancel_timeout"])

    # ---- 停不下来的动作（本体对取消回 not_interruptible）----

    async def test_wake_during_an_action_that_cannot_be_interrupted_does_not_stop(self):
        """唤醒时遇到不可中断的动作，拒绝取消，动作继续到自然结束。"""
        self.rt.delay = 0.8
        self.rt.uninterruptible["move_relative"] = 2.0
        self.model.steps.append(calls(("propose", {"steps": [MOVE, {"capability_id": "body:sit", "args": {}}]})))
        self.core.senses.hear("往前走再坐下")
        await self.until(lambda: self.rt.motion_active())
        with self.assertLogs("robot_brain.executor", "WARNING") as logs:
            self.core.senses.wake("hid")
            await self.until(lambda: "这个动作停不下来，等我做完。" in self.said)
        self.assertIn("停不下来", logs.output[0])
        self.assertTrue(self.rt.motion_active())                    # 还在做
        self.assertEqual(self.task.state, "interrupted")
        await self.until(lambda: not self.core.executor.sequences)
        await asyncio.sleep(0.2)
        self.assertEqual((self.rt.stops, self.rt.latch["latched"]), ([], False))
        self.assertEqual([c for _, c, _ in self.rt.submitted], ["move_relative"])   # 坐下没提交
        move, sit = self.task.steps.values()
        self.assertEqual((move.state, move.code, move.verdict), ("succeeded", "completed", "verified"))
        self.assertEqual((sit.state, sit.code), ("canceled", "wake"))
        self.assertEqual(self.core.executor.running_on, set())
        self.assertFalse([t for t in self.said if "急停" in t])

    async def test_waking_twice_during_it_says_so_twice_and_still_does_not_stop(self):
        self.rt.delay = 0.8
        self.rt.uninterruptible["move_relative"] = 2.0
        self.model.steps.append(calls(("propose", {"steps": [MOVE]})))
        self.core.senses.hear("往前走")
        await self.until(lambda: self.rt.motion_active())
        for n in (1, 2):
            self.core.senses.wake("hid")
            await self.until(lambda: self.said.count("这个动作停不下来，等我做完。") == n)
        await self.until(lambda: not self.core.executor.sequences)
        await asyncio.sleep(0.8)                                    # 过了它说的时间加宽限：没有迟到的急停
        self.assertEqual((self.rt.stops, self.rt.latch["latched"]), ([], False))

    async def test_an_action_that_outlasts_what_the_body_said_is_stopped(self):
        """本体说最长还要 0.2 s，过了 0.2 s 加宽限还没结束：它说的不算数，照没确认停下办，急停。"""
        self.rt.delay = 5
        self.rt.uninterruptible["move_relative"] = 0.2
        self.model.steps.append(calls(("propose", {"steps": [MOVE]})))
        self.core.senses.hear("往前走")
        await self.until(lambda: self.rt.motion_active())
        with self.assertLogs("robot_brain.executor", "ERROR"):
            self.core.senses.wake("hid")
            await self.until(lambda: self.rt.stops)
        self.assertEqual(self.rt.stops, ["cancel_timeout"])
        await self.until(lambda: self.said and "急停" in self.said[-1])
        self.assertTrue(self.rt.latch["latched"])

    async def test_not_interruptible_without_a_time_is_an_unconfirmed_cancel(self):
        for left in (None, 0, -1, 10_000, "很久", True):
            with self.subTest(left=left):
                self.rt.unlatch()
                await self.until(lambda: self.core.body.epoch is not None)
                self.rt.stops.clear()
                self.rt.delay = 5
                self.rt.uninterruptible["move_relative"] = left
                self.model.steps.append(calls(("propose", {"steps": [MOVE]})))
                self.core.senses.hear("往前走")
                await self.until(lambda: self.rt.motion_active())
                with self.assertLogs("robot_brain.executor", "ERROR"):
                    self.core.senses.wake("hid")
                    await self.until(lambda: self.rt.stops)
                self.assertEqual(self.rt.stops, ["cancel_timeout"])
                await self.until(lambda: not self.core.executor.sequences)

    async def test_an_action_left_to_finish_that_does_not_halt_stops(self):
        """取消被拒、自己做完的一步结束时 halted 为假：没有别人替它升级，核验时急停。"""
        self.rt.delay = 0.6
        self.rt.uninterruptible["move_relative"] = 2.0
        self.rt.outcomes["move_relative"] = {"state": "failed", "code": "timeout", "halted": False}
        self.model.steps.append(calls(("propose", {"steps": [MOVE]})))
        self.core.senses.hear("往前走")
        await self.until(lambda: self.rt.motion_active())
        self.core.senses.wake("hid")
        await self.until(lambda: "这个动作停不下来，等我做完。" in self.said)
        self.assertEqual(self.rt.stops, [])
        with self.assertLogs("robot_brain.executor", "ERROR"):
            await self.until(lambda: self.rt.stops)
        await asyncio.sleep(0.2)
        self.assertEqual(self.rt.stops, ["not_halted"])

    async def test_a_new_motion_waits_for_an_action_that_cannot_be_interrupted(self):
        """抢占的旧动作停不下来：新的等它自己做完再提交（照样是结束了才提交），先说一句要等；不急停。"""
        self.rt.delay = 1.0
        self.rt.uninterruptible["move_relative"] = 2.0
        self.model.steps += [calls(("propose", {"steps": [MOVE]})),
                             calls(("propose", {"steps": [{"capability_id": "body:sit", "args": {}}]})),
                             done_with_keys("坐好了")]
        self.core.senses.hear("往前走")
        await self.until(lambda: self.rt.motion_active())
        self.core.senses.hear("算了坐下")
        await self.until(lambda: "等这个动作做完就做。" in self.said)
        self.assertEqual([c for _, c, _ in self.rt.submitted], ["move_relative"])   # 还没提交坐下
        self.assertTrue(self.rt.motion_active())
        await self.finished()
        sit = next(s for s in self.task.steps.values())
        self.assertEqual((sit.state, sit.code), ("succeeded", "completed"))
        self.assertEqual([c for _, c, _ in self.rt.submitted], ["move_relative", "sit"])
        move_end = self.rt.actions[self.rt.submitted[0][0]]
        self.assertEqual(move_end.state, "succeeded")               # 走完了才提交的坐下
        self.assertEqual(self.said[-1], "坐好了")
        await asyncio.sleep(0.2)
        self.assertEqual((self.rt.stops, self.rt.latch["latched"]), ([], False))

    async def test_a_wake_drops_the_motion_waiting_behind_it(self):
        """等着的那一段还没提交：唤醒照常把它取消，一步都不做；停不下来的那个照样自己做完。"""
        self.rt.delay = 1.0
        self.rt.uninterruptible["move_relative"] = 2.0
        self.model.steps += [calls(("propose", {"steps": [MOVE]})),
                             calls(("propose", {"steps": [{"capability_id": "body:sit", "args": {}}]}))]
        self.core.senses.hear("往前走")
        await self.until(lambda: self.rt.motion_active())
        self.core.senses.hear("算了坐下")
        await self.until(lambda: "等这个动作做完就做。" in self.said)
        self.core.senses.wake("hid")
        await self.until(lambda: "这个动作停不下来，等我做完。" in self.said)
        await self.until(lambda: not self.core.executor.sequences)
        await asyncio.sleep(0.2)
        self.assertEqual([c for _, c, _ in self.rt.submitted], ["move_relative"])
        sit = next(s for s in self.task.steps.values())
        self.assertEqual((sit.state, sit.code), ("canceled", "wake"))
        self.assertEqual((self.rt.stops, self.rt.latch["latched"]), ([], False))

    async def test_preempt_that_does_not_halt_stops_and_submits_nothing(self):
        self.rt.delay = 5
        self.rt.cancel_halted = False
        self.model.steps += [calls(("propose", {"steps": [MOVE]})),
                             calls(("propose", {"steps": [{"capability_id": "body:sit", "args": {}}]})),
                             calls(("done", {"outcome": "failed", "steps": [], "reply": "没坐成"}))]
        self.core.senses.hear("往前走")
        await self.until(lambda: self.rt.motion_active())
        with self.assertLogs("robot_brain.executor", "ERROR"):
            self.core.senses.hear("算了坐下")
            await self.until(lambda: self.rt.stops)
        await self.finished()
        self.assertEqual(self.rt.stops, ["cancel_timeout"])
        self.assertEqual([c for _, c, _ in self.rt.submitted], ["move_relative"])
        sit = next(s for s in self.task.steps.values())
        self.assertEqual((sit.state, sit.code), ("canceled", "preempt_failed"))

    async def test_runtime_restart_mid_action(self):
        self.rt.delay = 5
        self.model.steps += [calls(("propose", {"steps": [MOVE]})),
                             calls(("done", {"outcome": "failed", "steps": [], "reply": "刚才断了一下"}))]
        self.core.senses.hear("往前走")
        await self.until(lambda: self.rt.motion_active())
        path = self.rt.path
        await self.rt.close()
        self.rt = FakeRuntime(path)
        await self.rt.start()
        task = await self.finished()
        step = next(iter(task.steps.values()))
        self.assertEqual((step.state, step.code), ("failed", "outcome_unknown"))
        self.assertEqual(self.core.executor.sequences, [])
        await self.until(lambda: self.core.body.epoch is not None)

    async def test_stop_falls_back_to_main_connection(self):
        self.rt.delay = 5
        self.rt.hang_cancel = True
        self.model.steps.append(calls(("propose", {"steps": [MOVE]})))
        self.core.senses.hear("往前走")
        await self.until(lambda: self.rt.motion_active())
        self.core.body.stopper.writer.close()
        with self.assertLogs("robot_brain.executor", "ERROR"):
            self.core.senses.wake("hid")
            await self.until(lambda: self.rt.stops)
        await self.until(lambda: self.said and "急停" in self.said[-1])
        self.assertTrue(self.rt.latch["latched"])

    async def test_cancel_deadline_counts_from_sending(self):
        self.rt.delay = 5
        self.rt.hang_cancel_reply = True  # cancel 连回复都没有
        self.model.steps.append(calls(("propose", {"steps": [MOVE]})))
        self.core.senses.hear("往前走")
        await self.until(lambda: self.rt.motion_active())
        loop = asyncio.get_running_loop()
        with self.assertLogs("robot_brain.executor", "ERROR"):
            t = loop.time()
            self.core.senses.wake("hid")
            await self.until(lambda: self.rt.stops)
        self.assertLess(loop.time() - t, 0.45)  # cancel_timeout 0.3，不再加上等 cancel 回复的 0.5

    async def test_unconfirmed_preempt_stops_and_tells_user(self):
        self.rt.delay = 5
        self.rt.hang_cancel = True
        self.model.steps += [calls(("propose", {"steps": [MOVE]})),
                             calls(("propose", {"steps": [{"capability_id": "body:sit", "args": {}}]})),
                             calls(("done", {"outcome": "failed", "steps": [], "reply": "没坐成"}))]
        self.core.senses.hear("往前走")
        await self.until(lambda: self.rt.motion_active())
        with self.assertLogs("robot_brain.executor", "ERROR"):
            self.core.senses.hear("算了坐下")
            await self.until(lambda: self.rt.stops)
        await self.until(lambda: any("急停" in t for t in self.said))
        await self.finished()
        self.assertEqual([c for _, c, _ in self.rt.submitted], ["move_relative"])
        sit = next(s for s in self.task.steps.values())
        self.assertEqual((sit.state, sit.code), ("canceled", "preempt_failed"))


class RoundRulesTest(CoreCase):
    async def test_budget_question_keeps_risk_checks(self):
        self.core.authority.config.motion_budget = 1
        self.model.steps += [calls(("propose", {"steps": [{"capability_id": "body:sit", "args": {}}]})),
                             calls(("propose", {"steps": [{"capability_id": "body:jump", "args": {}}]})),
                             done_with_keys("跳完了")]
        self.core.senses.hear("坐下再跳")
        await self.until(lambda: self.core.arbiter.confirm is not None)
        q = self.said[-1]
        self.assertIn("已经连着做了 1 个动作", q)
        self.assertIn("原地跳一下", q)
        self.assertIn("周围一米内没有人", q)
        self.core.senses.hear("好")
        task = await self.finished()
        self.assertEqual([c for _, c, _ in self.rt.submitted], ["sit", "jump"])
        self.assertEqual(task.budget_base, 1)

    async def test_failed_line_is_per_round(self):
        from robot_brain.planner.model import ModelError
        self.model.steps += [calls(("propose", {"steps": [{"capability_id": "body:jump", "args": {}}]})),
                             ModelError("fatal", "401")]
        self.core.senses.hear("跳一下")
        await self.until(lambda: self.core.arbiter.confirm is not None)
        with self.assertLogs("robot_brain.planner.harness", "ERROR"):
            self.core.senses.hear("还是坐下吧")
            task = await self.finished()
        self.assertEqual(task.plan_id, "p2")
        self.assertEqual(self.said[-1], "抱歉，这件事没办成。")  # 第二轮用户什么都没听到

    async def test_new_words_do_not_interrupt_sequence(self):
        self.rt.delay = 0.4
        self.model.steps += [
            calls(("propose", {"steps": [MOVE, {"capability_id": "body:sit", "args": {}, "announce": "再坐下"}]})),
            say("我在往前走")]
        self.core.senses.hear("往前走再坐下")
        await self.until(lambda: self.rt.motion_active())
        first = self.task
        self.core.senses.hear("你在干嘛")
        await self.until(lambda: all(st.ended for st in first.steps.values()) and "我在往前走" in self.said)
        self.assertEqual(first.state, "superseded")
        self.assertEqual([c for _, c, _ in self.rt.submitted], ["move_relative", "sit"])  # 整段照常做完
        self.assertEqual([s.state for s in first.steps.values()], ["succeeded", "succeeded"])
        self.assertIn("再坐下", self.said)

    async def test_review_after_s(self):
        self.rt.delay = 0.5
        self.model.steps += [calls(("propose", {"steps": [MOVE], "review_after_s": 0.2})),
                             say(),  # 复查时继续等
                             done_with_keys("走完了")]
        self.core.senses.hear("往前走")
        await self.finished()
        kinds = [e.data.get("kind") for e in self.planner.log.entries if e.type == "user"]
        self.assertIn("step.review", kinds)

    async def test_wake_clears_pending_confirm(self):
        self.model.steps.append(calls(("propose", {"steps": [{"capability_id": "body:jump", "args": {}}]})))
        self.core.senses.hear("跳一下")
        await self.until(lambda: self.core.arbiter.confirm is not None)
        self.core.senses.wake("kws")
        await self.until(lambda: self.core.arbiter.confirm is None and self.planner.harness.round is None)
        self.model.steps.append(say("好的"))
        self.core.senses.hear("好的")  # 不再当作确认
        await self.until(lambda: self.said[-1] == "好的")
        self.assertEqual(self.rt.submitted, [])

    async def test_planner_lost_mid_round(self):
        self.model.steps.append(blocking(asyncio.Event(), say("不会说出来")))
        self.core.senses.hear("讲个故事")
        await self.until(lambda: self.core.arbiter.planner_phase == "thinking")
        task = self.task
        await self.planner.stop()
        await self.until(lambda: task.ended)
        self.assertEqual(task.state, "abandoned")
        # 慢脑停止时先推了"空闲、没有进行中的一轮"，核心按这一轮没有正常结束处理；之后才断开
        self.assertIn(self.said[-1], ["抱歉，这件事没办成。", "我现在想不了复杂的事，等一下再试试吧。"])


def nav(place: str) -> dict:
    return {"capability_id": "body:navigate_place", "args": {"place": place}}


class ResumeTest(CoreCase):
    """被唤醒打断的巡航挂起，插进来的事做完问要不要接着做；说要就由慢脑从没做完的地方接着编排。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.core.arbiter.config.wake_window_s = 0.3
        self.resume_line = self.core.arbiter.config.lines.resume

    async def cruise_then_wake(self):
        self.rt.delay = 5
        self.model.steps.append(calls(("propose", {"steps": [nav("客厅"), nav("厨房"), nav("门口")]})))
        self.core.senses.hear("巡航一圈")
        await self.until(lambda: self.rt.motion_active())
        cruise = self.task
        self.core.senses.wake("kws")
        await self.until(lambda: not self.rt.motion_active() and not cruise.pending())
        self.assertEqual(cruise.state, "interrupted")
        self.assertIs(self.core.arbiter.suspended, cruise)
        self.rt.delay = 0.05
        return cruise

    def plans(self) -> list[str]:
        return [e.data["content"][0]["text"] for e in self.planner.log.entries
                if e.type == "user" and e.data.get("origin") == "plan"]

    async def test_named_cancel_leaves_resume_question_intact(self):
        arb = self.core.arbiter
        arb.config.cancel_commands = {"取消巡检": "body:jump"}
        cruise = await self.cruise_then_wake()
        await self.until(lambda: arb.confirm is not None and arb.confirm.resume)
        question = arb.confirm
        self.core.senses.hear("取消巡检")
        await self.until(lambda: not len(arb.inbox))
        self.assertIs(arb.confirm, question)
        self.assertIs(arb.suspended, cruise)
        self.core.senses.hear("不要")
        await self.until(lambda: arb.suspended is None)

    async def test_scoped_cancel_preserves_suspended_cruise(self):
        arb = self.core.arbiter
        arb.config.confirm_commands = {"开始动作": "body:jump"}
        arb.config.cancel_commands = {"结束动作": "body:jump"}
        cruise = await self.cruise_then_wake()
        self.rt.delay = 5
        self.core.senses.hear("开始动作")
        await self.until(lambda: arb.confirm is not None)
        self.core.senses.hear("好的")
        await self.until(lambda: self.rt.motion_active())
        inserted = self.task
        self.core.senses.hear("结束动作")
        await self.until(lambda: not self.rt.motion_active() and not inserted.pending())
        self.assertIs(arb.suspended, cruise)
        self.assertEqual((cruise.state, inserted.state), ("interrupted", "abandoned"))
        await self.until(lambda: arb.confirm is not None and arb.confirm.resume)
        self.assertFalse(self.rt.stops)

    async def test_inserted_question_then_yes_resumes_the_same_task(self):
        cruise = await self.cruise_then_wake()
        self.model.steps.append(say("那是一把椅子"))
        self.core.senses.hear("前面那是什么")
        await self.until(lambda: self.said[-1:] == [self.resume_line])
        self.assertEqual(self.said[-2], "那是一把椅子")
        inserted = [e.data["snapshot"] for e in self.planner.log.entries if e.type == "snapshot"][-1]
        self.assertEqual((inserted["task"]["task_id"], inserted["task"]["state"]), (cruise.task_id, "suspended"))
        self.assertEqual([u["args"]["place"] for u in inserted["task"]["unfinished"]], ["客厅", "厨房", "门口"])
        self.model.steps += [calls(("propose", {"steps": [nav("客厅"), nav("厨房"), nav("门口")]})),
                             done_with_keys("巡航完了")]
        self.core.senses.hear("好")
        await self.until(lambda: cruise.ended and self.planner.harness.round is None, timeout=5)
        self.assertEqual((cruise.state, self.task), ("completed", cruise))
        text = self.plans()[-1]
        self.assertIn(f"【恢复任务 {cruise.task_id}】", text)
        self.assertIn("没做完", text)
        self.assertIn("门口", text)
        self.assertEqual(self.said[-1], "巡航完了")
        self.assertIsNone(self.core.arbiter.suspended)

    async def test_saying_continue_resumes_without_asking(self):
        cruise = await self.cruise_then_wake()
        self.model.steps += [calls(("propose", {"steps": [nav("厨房")]})), done_with_keys("接着走完了")]
        self.core.senses.hear("继续巡航")
        await self.until(lambda: cruise.ended and self.planner.harness.round is None, timeout=5)
        self.assertEqual(cruise.state, "completed")
        self.assertNotIn(self.resume_line, self.said)
        self.assertIn(f"【恢复任务 {cruise.task_id}】", self.plans()[-1])

    async def test_done_with_resume_goes_on_without_asking(self):
        """插进来的话只是给挂起的任务加要求：慢脑在 done 里写 resume，说完就接着做，不问。"""
        cruise = await self.cruise_then_wake()
        self.model.steps += [
            calls(("done", {"outcome": "succeeded", "steps": [], "reply": "好，走完告诉你", "resume": True})),
            calls(("propose", {"steps": [nav("客厅"), nav("厨房"), nav("门口")]})),
            done_with_keys("巡航完了"),
        ]
        self.core.senses.hear("走完了告诉我一声")
        await self.until(lambda: cruise.ended and self.planner.harness.round is None, timeout=5)
        self.assertEqual((cruise.state, self.task), ("completed", cruise))
        self.assertNotIn(self.resume_line, self.said)
        self.assertEqual([s for s in self.said if s in ("好，走完告诉你", "巡航完了")], ["好，走完告诉你", "巡航完了"])
        text = self.plans()[-1]
        self.assertIn(f"【恢复任务 {cruise.task_id}】", text)
        self.assertIn("走完了告诉我一声", text)
        self.assertIn("没有再问用户", text)
        self.assertIsNone(self.core.arbiter.suspended)
        await asyncio.sleep(0.6)                                              # 过了唤醒窗口：不补问
        self.assertNotIn(self.resume_line, self.said)

    async def test_done_with_resume_and_nothing_suspended_is_a_plain_done(self):
        self.model.steps.append(calls(("done", {"outcome": "succeeded", "steps": [], "reply": "好的", "resume": True})))
        self.core.senses.hear("你好")
        task = await self.finished()
        self.assertEqual((task.state, self.said[-1]), ("completed", "好的"))
        self.assertIsNone(self.core.arbiter.suspended)

    async def test_done_failed_with_resume_asks_instead(self):
        """done 写了 failed 又带 resume：不直接接着走，照常问一次。"""
        cruise = await self.cruise_then_wake()
        for outcome in ("failed", "abandoned"):
            self.model.steps.append(
                calls(("done", {"outcome": outcome, "steps": [], "reply": "这个办不了", "resume": True}))
            )
        self.core.senses.hear("顺便把灯关了")
        await self.until(lambda: self.said[-1:] == [self.resume_line])
        self.assertEqual(cruise.state, "interrupted")
        self.assertEqual(len(self.plans()), 2)                                # 巡航、插进来的这句；没有"恢复任务"
        self.assertIs(self.core.arbiter.suspended, cruise)

    async def test_done_with_resume_after_own_actions_asks_instead(self):
        """插进来的这句话自己让身体动过（不是只答应一句）：带了 resume 也不直接接着走，照常问一次。"""
        cruise = await self.cruise_then_wake()

        async def done_resume(messages, on_text):
            return calls(
                ("done", {"outcome": "succeeded", "steps": keys_said(messages), "reply": "到门口了", "resume": True})
            )

        self.model.steps += [calls(("propose", {"steps": [nav("门口")]})), done_resume]
        self.core.senses.hear("先去一下门口")
        await self.until(lambda: self.said[-1:] == [self.resume_line], timeout=5)
        self.assertEqual(cruise.state, "interrupted")
        self.assertFalse(any("【恢复任务" in t for t in self.plans()))

    async def test_a_hedged_no_after_the_question_is_not_a_yes(self):
        """问过"要接着做吗"，用户又喊唤醒词答"好像不行"：以前按"好"打头算成了是，接着走了。"""
        cruise = await self.cruise_then_wake()
        await self.until(lambda: self.said[-1:] == [self.resume_line])
        self.core.senses.wake("kws")
        await asyncio.sleep(0.1)
        self.core.senses.hear("好像不行")
        await self.until(lambda: cruise.ended)
        self.assertEqual((cruise.state, cruise.note), ("abandoned", "用户说不接着做了"))
        self.assertEqual(len(self.plans()), 1)
        self.assertFalse(self.rt.motion_active())

    async def test_done_without_resume_still_asks(self):
        cruise = await self.cruise_then_wake()
        self.model.steps.append(calls(("done", {"outcome": "succeeded", "steps": [], "reply": "好，走完告诉你"})))
        self.core.senses.hear("走完了告诉我一声")
        await self.until(lambda: self.said[-1:] == [self.resume_line])
        self.assertEqual(cruise.state, "interrupted")

    async def test_no_answer_or_no_drops_it(self):
        cruise = await self.cruise_then_wake()
        await self.until(lambda: self.said[-1:] == [self.resume_line])  # 唤醒后一直没开口也问
        self.core.senses.hear("不用了")
        await self.until(lambda: cruise.ended)
        self.assertEqual(cruise.state, "abandoned")
        self.assertEqual(len(self.plans()), 1)
        cruise = await self.cruise_then_wake()
        await self.until(lambda: self.said[-1:] == [self.resume_line])
        await self.until(lambda: cruise.ended, timeout=3)                    # 确认超时按否
        self.assertEqual((cruise.state, cruise.note), ("abandoned", "用户没回答，不接着做了"))
        self.assertIsNone(self.core.arbiter.confirm)

    async def test_other_words_during_the_question_are_a_new_instruction_and_it_is_not_asked_again(self):
        """恢复询问期间收到新指令，按新指令处理，原问题只问一次。"""
        cruise = await self.cruise_then_wake()
        await self.until(lambda: self.said[-1:] == [self.resume_line])
        self.model.steps += [say("是一把椅子"), say("没有没做完的了")]
        self.core.senses.hear("前面那是什么")                                   # 不是是 / 否：当新指令，挂起的作废
        await self.until(lambda: self.said[-1:] == ["是一把椅子"])
        self.assertEqual((cruise.state, cruise.note), ("abandoned", "问过要不要接着做，用户说了别的事，不接着做了"))
        self.assertIsNone(self.core.arbiter.suspended)
        self.assertIsNone(self.core.arbiter.confirm)
        self.core.senses.hear("什么事情没做完")
        await self.until(lambda: self.said[-1:] == ["没有没做完的了"])
        await asyncio.sleep(0.8)                                              # 过了唤醒窗口和几拍
        self.assertEqual(self.said.count(self.resume_line), 1)
        snapshot = [e.data["snapshot"] for e in self.planner.log.entries if e.type == "snapshot"][-1]
        self.assertNotIn("task", snapshot)                                    # 慢脑看不到挂起的任务了

    async def test_wake_during_the_question_does_not_ask_again(self):
        cruise = await self.cruise_then_wake()
        self.model.steps.append(say("是一把椅子"))
        self.core.senses.hear("前面那是什么")                                   # 插进来的事做完，问（只这一次）
        await self.until(lambda: self.said[-1:] == [self.resume_line])
        self.core.senses.wake("kws")                                          # 用户又喊唤醒词
        await asyncio.sleep(0.15)
        self.assertIsNone(self.core.arbiter.confirm)
        self.assertEqual(cruise.state, "interrupted")                         # 唤醒窗口内等他开口
        await self.until(lambda: cruise.ended, timeout=3)                     # 一直没开口：按没回答作废，不再问
        self.assertEqual((cruise.state, cruise.note), ("abandoned", "用户没回答，不接着做了"))
        self.assertEqual(self.said.count(self.resume_line), 1)

    async def test_yes_after_a_wake_cleared_the_question_still_resumes(self):
        cruise = await self.cruise_then_wake()
        await self.until(lambda: self.said[-1:] == [self.resume_line])
        self.core.senses.wake("kws")                                          # 喊了唤醒词再回答
        await asyncio.sleep(0.05)
        self.model.steps += [calls(("propose", {"steps": [nav("厨房")]})), done_with_keys("接着走完了")]
        self.core.senses.hear("好的")
        await self.until(lambda: cruise.ended and self.planner.harness.round is None, timeout=5)
        self.assertEqual(cruise.state, "completed")
        self.assertIn(f"【恢复任务 {cruise.task_id}】", self.plans()[-1])
        self.assertEqual(self.said.count(self.resume_line), 1)

    async def test_no_after_a_wake_cleared_the_question_drops_it(self):
        cruise = await self.cruise_then_wake()
        await self.until(lambda: self.said[-1:] == [self.resume_line])
        self.core.senses.wake("kws")
        await asyncio.sleep(0.05)
        self.core.senses.hear("不要")
        await self.until(lambda: cruise.ended)
        self.assertEqual((cruise.state, cruise.note), ("abandoned", "用户说不接着做了"))
        self.assertEqual(len(self.plans()), 1)                                # "不要"不当新指令送给慢脑

    async def test_a_new_motion_task_after_the_question_is_not_followed_by_the_question(self):
        """新运动任务结束后，不重复询问是否恢复旧任务。"""
        cruise = await self.cruise_then_wake()
        await self.until(lambda: self.said[-1:] == [self.resume_line])
        self.model.steps += [calls(("propose", {"steps": [nav("客厅"), nav("厨房"), nav("门口")]})),
                             done_with_keys("巡检走完了")]
        self.core.senses.hear("再去一次回一次")
        await self.until(lambda: self.said[-1:] == ["巡检走完了"], timeout=5)
        self.assertEqual(cruise.state, "abandoned")
        self.assertIsNot(self.task, cruise)
        await asyncio.sleep(0.8)
        self.assertEqual(self.said.count(self.resume_line), 1)

    async def test_the_question_waits_while_the_judge_is_still_answering(self):
        """等待判断结果期间，暂缓询问是否继续。"""
        cruise = await self.cruise_then_wake()
        walk = next(c.title for c in self.core.catalog.items.values() if c.standard_id == "motion.move_relative")
        judge = GateJudge(walk)
        self.core.arbiter.fast = FastBrain(self.core.catalog, judge)
        self.core.senses.hear("往前走一米")                                     # 动作由判断服务选，要等它答
        await asyncio.wait_for(judge.asked.wait(), 3)
        await asyncio.sleep(0.9)                                              # 过了唤醒窗口和一拍：以前这时候问
        self.assertNotIn(self.resume_line, self.said)
        judge.release.set()
        await self.until(lambda: self.said[-1:] == [self.resume_line])        # 走完再问
        self.assertEqual([c for _, c, _ in self.rt.submitted][-1], "move_relative")
        self.assertEqual(cruise.state, "interrupted")

    async def test_inserted_action_runs_and_the_question_comes_after(self):
        cruise = await self.cruise_then_wake()
        self.core.arbiter.fast = FastBrain(self.core.catalog)
        self.core.senses.hear("坐下")                                          # 快脑直接做，不作废挂起的巡航
        await self.until(lambda: self.said[-1:] == [self.resume_line])
        self.assertEqual([c for _, c, _ in self.rt.submitted][-1], "sit")
        self.assertEqual(cruise.state, "interrupted")

    async def test_stop_word_drops_it(self):
        cruise = await self.cruise_then_wake()
        self.core.arbiter.fast = FastBrain(self.core.catalog)
        self.core.senses.hear("停下")
        await self.until(lambda: cruise.ended)
        self.assertEqual((cruise.state, cruise.note), ("abandoned", "用户叫停，不接着做了"))
        await asyncio.sleep(0.5)
        self.assertNotIn(self.resume_line, self.said)

    async def thinking_after(self, steps: list[dict], say_first: str) -> None:
        """慢脑提了 steps、动作都有了结果、它还在想下一步（这一轮没结束）时停住。"""
        entered = asyncio.Event()

        async def think(messages, on_text):
            entered.set()
            await asyncio.Event().wait()

        self.rt.delay = 0.05
        self.model.steps += [calls(("propose", {"steps": steps})), think]
        self.core.senses.hear(say_first)
        await asyncio.wait_for(entered.wait(), 3)
        await self.until(lambda: not self.rt.motion_active() and not self.task.pending())

    async def test_task_whose_steps_all_succeeded_is_not_suspended(self):
        """全部步骤成功后，即使慢脑尚未收尾，唤醒也不挂起任务。"""
        await self.thinking_after([nav("客厅")], "去客厅")
        task = self.task
        self.assertEqual([s.state for s in task.steps.values()], ["succeeded"])
        self.core.senses.wake("kws")
        await self.until(lambda: task.state == "interrupted")
        self.assertIsNone(self.core.arbiter.suspended)
        self.assertIn("提过的步骤都做成了", task.note)
        self.core.arbiter.fast = FastBrain(self.core.catalog)
        self.core.senses.hear("坐下")                                          # 插进来的事照常做
        await self.until(lambda: [c for _, c, _ in self.rt.submitted][-1] == "sit")
        await asyncio.sleep(0.8)                                              # 过了唤醒窗口、动作也做完了
        self.assertNotIn(self.resume_line, self.said)

    async def test_task_with_a_failed_step_is_still_suspended(self):
        self.rt.outcomes["navigate_place"] = {"state": "failed", "code": "no_progress", "message": "30 秒没有进展"}
        await self.thinking_after([nav("客厅")], "去客厅")
        task = self.task
        self.assertEqual([s.state for s in task.steps.values()], ["failed"])
        self.core.senses.wake("kws")
        await self.until(lambda: task.state == "interrupted")
        self.assertIs(self.core.arbiter.suspended, task)                      # 还有没做成的：照旧挂起、事后问
        await self.until(lambda: self.said[-1:] == [self.resume_line])

    async def test_relative_moves_are_not_suspended(self):
        self.rt.delay = 5
        self.model.steps.append(calls(("propose", {"steps": [{"capability_id": "body:move_relative",
                                                              "args": {"direction": "forward"}}]})))
        self.core.senses.hear("往前走")
        await self.until(lambda: self.rt.motion_active())
        task = self.task
        self.core.senses.wake("kws")
        await self.until(lambda: not self.rt.motion_active() and not task.pending())
        self.assertIsNone(self.core.arbiter.suspended)                        # 换了位置再走相对距离就错了
        self.model.steps.append(say("好的"))
        self.core.senses.hear("你好")
        await self.until(lambda: self.said[-1:] == ["好的"])
        self.assertEqual(task.state, "superseded")
        await asyncio.sleep(0.5)
        self.assertNotIn(self.resume_line, self.said)


class MemoryTest(CoreCase):
    """记忆接进核心：慢脑查得到快脑做过的事；没交给慢脑的事、听到和说过的话，核心重启后还在。"""

    def memory_config(self, tmp):
        return MemoryConfig(path=f"{tmp}/core/memory.db")

    async def sit_by_fast_brain(self):
        self.core.arbiter.fast = FastBrain(self.core.catalog)
        self.core.senses.hear("坐下")
        await self.until(lambda: self.task is not None and self.task.source == "fast" and self.task.ended)
        self.core.arbiter.fast = SlowOnlyFast(self.core.catalog)

    async def answered(self):
        """快脑的任务之后，下一句交给慢脑、这一轮结束。"""
        await self.until(lambda: self.task is not None and self.task.source != "fast")
        return await self.finished()

    def last_plan(self) -> str:
        plan = [e for e in self.planner.log.entries if e.type == "user" and e.data.get("origin") == "plan"][-1]
        return plan.data["content"][0]["text"]

    async def test_planner_queries_what_the_fast_brain_did(self):
        await self.sit_by_fast_brain()
        self.model.steps += [calls(("query", {"kind": "memory", "args": {"kinds": ["action"], "minutes": 5}})),
                             calls(("query", {"kind": "memory", "args": {"kinds": ["smell"]}})),
                             say("刚才坐下了")]
        self.core.senses.hear("你刚才做了什么")
        await self.answered()
        results = [e.data["content"] for e in self.planner.log.entries if e.type == "tool.result"]
        self.assertIn("body:sit", results[0])
        self.assertIn('"state": "succeeded"', results[0])
        self.assertIn("kinds", results[1])                                       # 条件不对回 invalid_args
        items, _ = await self.core.memory.query(kinds=["heard", "said"])
        self.assertEqual([(i["kind"], i.get("utterance", {}).get("text") or i.get("text")) for i in items],
                         [("heard", "坐下"), ("said", "好的。"), ("heard", "你刚才做了什么"), ("said", "刚才坐下了")])

    async def test_undelivered_events_survive_a_core_restart(self):
        await self.sit_by_fast_brain()
        await self.stop_core()
        await self.start_core()
        self.model.steps.append(say("刚才坐下了"))
        self.core.senses.hear("刚才怎么了")
        await self.finished()
        text = self.last_plan()
        self.assertIn("之前发生的事", text)
        self.assertIn("body:sit", text)
        self.assertIn("坐下", text)
        self.assertEqual(await self.pending_events(), [])
        # 交过的不再带
        await self.stop_core()
        await self.start_core()
        self.model.steps.append(say("没有了"))
        self.core.senses.hear("还有吗")
        await self.finished()
        self.assertNotIn("之前发生的事", self.last_plan())

    def plans(self) -> list[str]:
        return [e.data["content"][0]["text"] for e in self.planner.log.entries
                if e.type == "user" and e.data.get("origin") == "plan"]

    async def test_events_of_a_lost_plan_are_not_skipped_by_the_next_one(self):
        """两个 plan 同时在路上：前一个没送到、后一个送到，前一个带的事不能被游标越过去。"""
        await self.sit_by_fast_brain()
        real, release, sent, lost = self.core.planner.plan, asyncio.Event(), [], []

        async def first_lost(args):
            sent.append(args["plan_id"])
            if len(sent) == 1:
                try:
                    await release.wait()
                    raise Unknown("断开了")
                finally:
                    lost.append(args["plan_id"])
            return await real(args)

        self.core.planner.plan = first_lost
        self.model.steps.append(say("刚才坐下了"))
        with self.assertLogs("robot_brain.arbiter", "WARNING"):
            self.core.senses.hear("刚才怎么了")
            await self.until(lambda: sent)
            self.core.senses.hear("你刚才在干嘛")        # 慢脑还在想：同一个任务带上两句重新规划
            await asyncio.sleep(0.2)
            release.set()
            await self.until(lambda: lost and self.said[-1:] == ["刚才坐下了"])
            await asyncio.sleep(0.1)                     # 让没送到的那个 plan 处理完
        self.assertEqual(sent, ["p1", "p2"])
        self.assertIn("body:sit", self.plans()[-1])
        self.assertEqual(await self.pending_events(), [])

    async def test_a_plan_that_went_stale_before_sending_is_not_sent(self):
        """取事件要等记忆的线程；这期间被唤醒了，过时的一轮不发，它要带的事随下一个 plan。"""
        await self.sit_by_fast_brain()
        real, gate = self.core.memory.unsent, asyncio.Event()

        async def slow(after):
            await gate.wait()
            return await real(after)

        self.core.memory.unsent = slow
        self.core.senses.hear("讲个故事")
        await self.until(lambda: self.core.arbiter.round_active)
        self.core.senses.wake("kws")
        await self.until(lambda: not self.core.arbiter.round_active)
        gate.set()
        await asyncio.sleep(0.3)
        self.assertEqual(self.plans(), [])                  # 慢脑一轮都没收到
        self.assertNotIn(self.core.arbiter.config.lines.planner_offline, self.said)
        self.assertEqual(self.task.state, "interrupted")
        self.model.steps.append(say("刚才坐下了"))
        self.core.senses.hear("刚才怎么了")
        await self.until(lambda: self.said[-1:] == ["刚才坐下了"])
        text = self.plans()[-1]
        self.assertIn("body:sit", text)
        self.assertIn("被唤醒打断", text)

    async def test_events_stay_when_the_plan_is_not_delivered(self):
        await self.sit_by_fast_brain()

        async def lost(args):
            raise Unknown("断开了")

        self.core.planner.plan = lost
        with self.assertLogs("robot_brain.arbiter", "WARNING"):
            self.core.senses.hear("刚才怎么了")
            await self.until(lambda: self.said[-1] == self.core.arbiter.config.lines.planner_offline)
        del self.core.planner.plan
        self.assertEqual(len(await self.pending_events()), 2)
        self.model.steps.append(say("刚才坐下了"))
        self.core.senses.hear("刚才怎么了")
        await self.until(lambda: self.said[-1] == "刚才坐下了")
        self.assertIn("body:sit", self.last_plan())


class PostureSnapshotTest(CoreCase):
    """规划快照使用本体当前姿势。"""

    def snapshot(self) -> dict:
        return [e.data["snapshot"] for e in self.planner.log.entries if e.type == "snapshot"][-1]

    async def ask(self, reply: str) -> dict:
        self.model.steps.append(say(reply))
        self.core.senses.hear("你现在是什么姿势")
        await self.until(lambda: self.said[-1:] == [reply])
        return self.snapshot()["state"]

    async def test_snapshot_carries_the_posture_the_body_reports(self):
        self.assertNotIn("posture", await self.ask("不知道"))               # 本体不报：不写
        for posture, word in (("lying", "趴着"), ("standing", "站着"), ("sitting", "坐着")):
            self.rt.posture = posture
            self.rt._state_changed()
            await self.until(lambda: self.core.executor.posture() == posture)
            # 契约的词原样给：趴着还是躺着随身体，大脑里不写
            self.assertEqual((await self.ask("我" + word))["posture"], posture)
        self.rt.posture = "upside_down"                                     # 不认识的词不往慢脑那边传
        self.rt._state_changed()
        await self.until(lambda: self.core.executor.posture() is None)
        self.assertNotIn("posture", await self.ask("不知道了"))


class LocationTest(CoreCase):
    """每轮规划使用最新位置，避免引用先前动作的距离。"""

    def snapshots(self) -> list[dict]:
        return [e.data["snapshot"] for e in self.planner.log.entries if e.type == "snapshot"]

    def plans(self) -> list[str]:
        return [e.data["content"][0]["text"] for e in self.planner.log.entries
                if e.type == "user" and e.data.get("origin") == "plan"]

    async def ask(self, reply: str) -> str:
        """问一句，回这一轮慢脑收到的输入。"""
        self.model.steps.append(say(reply))
        self.core.senses.hear("你到哪里了")
        await self.until(lambda: self.said[-1:] == [reply])
        return self.plans()[-1]

    async def test_each_round_is_told_where_the_body_is_now(self):
        self.rt.location = {"known": True, "places": [{"place": "门口", "distance_m": 12.8},
                                                      {"place": "座位", "distance_m": 4.9}]}
        self.assertIn("现在的位置：离座位 4.9 米、离门口 12.8 米（直线距离，近的在前）", await self.ask("离座位近"))
        self.rt.location = {"known": True, "places": [{"place": "门口", "distance_m": 6.5, "x": 4.8, "y": 8.0},
                                                      {"place": "座位", "distance_m": 11.2}]}
        told = await self.ask("离门口六米半")
        self.assertIn("现在的位置：离门口 6.5 米、离座位 11.2 米", told, "每一轮现问：是现在的距离")
        self.assertNotIn("4.8", told, "别的字段（坐标）不往慢脑那边传")

    async def test_the_place_is_not_part_of_the_snapshot(self):
        """时间随每轮请求传递。每次都变的不记进快照，不然走着每问一句都多记一份（go2 约
        1.9k token）。"""
        self.rt.location = {"known": True, "places": [{"place": "门口", "distance_m": 12.8}]}
        await self.ask("十二米多")
        before = len(self.snapshots())
        self.rt.location = {"known": True, "places": [{"place": "门口", "distance_m": 3.0}]}
        await self.ask("三米")
        self.assertEqual(len(self.snapshots()), before, "只有位置变了：不多记一份快照")
        for snap in self.snapshots():
            self.assertNotIn("location", snap)
            self.assertNotIn("location", snap["state"])

    async def test_an_unknown_place_comes_with_the_reason(self):
        self.rt.location = {"known": False, "reason": "导航栈没在跑：收不到机身位姿", "places": []}
        self.assertIn("现在的位置：不知道（导航栈没在跑：收不到机身位姿）", await self.ask("不知道在哪"))

    async def test_a_body_that_does_not_report_its_place_is_asked_once(self):
        self.assertNotIn("现在的位置", await self.ask("这个我不知道"))
        self.assertNotIn("现在的位置", await self.ask("还是不知道"))
        self.assertEqual(self.rt.location_asked, 1, "回过 unsupported 就不再问")

    async def test_a_location_that_never_answers_does_not_hold_the_plan(self):
        self.rt.location = {"known": True, "places": []}
        self.rt.hang_location = True
        self.core.body.config.location_timeout_s = 0.2
        t0 = time.monotonic()
        self.assertNotIn("现在的位置", await self.ask("不知道"))
        self.assertLess(time.monotonic() - t0, 1.5)


class EyesTest(CoreCase):
    """慢脑看一眼：核心经本体的 camera.* 取一帧，留进记忆，画面附在结果里给慢脑。"""

    def memory_config(self, tmp):
        return MemoryConfig(path=f"{tmp}/core/memory.db")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.rt.camera = Path(self.tmp) / "go2-frames"
        self.rt.camera.mkdir()

    def results(self) -> list[dict]:
        return [e.data for e in self.planner.log.entries if e.type == "tool.result"]

    async def look(self, args=None):
        self.model.steps += [calls(("query", {"kind": "eyes", "args": args or {"question": "前面有没有人"}})),
                             say("前面没有人")]
        n = len(self.results())
        self.core.senses.hear("看看前面")
        await self.until(lambda: len(self.results()) > n and self.planner.harness.round is None)
        return self.results()[-1]

    async def test_frame_is_kept_in_memory_and_shown_to_the_planner(self):
        result = await self.look()
        self.assertFalse(result["is_error"])
        self.assertIn("画面附在后面", result["content"])
        kept = Path(result["images"][0]["path"])
        self.assertEqual(kept.parent, Path(self.tmp) / "core" / "frames")   # 拷进了状态目录，runtime 的帧删了也还在
        self.assertTrue(kept.is_file())
        for f in self.rt.camera.iterdir():
            f.unlink()
        items, _ = await self.core.memory.query(kinds=["seen"])
        self.assertEqual((items[0]["view_id"], items[0]["question"], items[0]["image"]["path"]),
                         ("front", "前面有没有人", str(kept)))
        self.assertEqual(items[0]["task_id"], self.task.task_id)
        self.assertEqual(await self.pending_events(), [])                    # 慢脑自己看过，不再随 plan 带

    async def test_planner_recalls_what_it_saw(self):
        await self.look()
        self.model.steps += [calls(("query", {"kind": "memory", "args": {"kinds": ["seen"]}})), say("刚才看过前面")]
        self.core.senses.hear("你刚才看到什么了")
        await self.until(lambda: self.said[-1:] == ["刚才看过前面"])
        recalled = self.results()[-1]
        self.assertIn("看到的画面附在后面", recalled["content"])
        self.assertEqual(len(recalled["images"]), 1)
        self.assertTrue(Path(recalled["images"][0]["path"]).is_file())

    def snapshot(self) -> dict:
        return [e.data["snapshot"] for e in self.planner.log.entries if e.type == "snapshot"][-1]

    async def test_snapshot_tells_the_planner_whether_it_can_see(self):
        """相机能力随本体连接写入快照。"""
        await self.stop_core()                   # 相机是 runtime 的配置：换了要重启，大脑重连时再问一次
        await self.start_core()
        await self.until(lambda: self.core.body.views)
        await self.look()
        self.assertEqual(self.snapshot()["eyes"], {"can_see": True, "views": [{"view": "front", "label": "前方"}],
                                                   "default_view": "front", "look_near_m": 1.0})
        self.rt.camera = None
        await self.stop_core()
        await self.start_core()
        self.model.steps.append(say("我看不了"))
        self.core.senses.hear("看看前面")
        await self.until(lambda: self.said[-1:] == ["我看不了"])
        self.assertEqual(self.snapshot()["eyes"], {"can_see": False})

    async def test_default_explicit_and_missing_views(self):
        self.rt.camera_views["wrist"] = "手腕"
        await self.eyes_on()
        vision = self.core.arbiter.config.vision
        vision.default_view = "wrist"
        self.assertFalse((await self.look())["is_error"])
        self.assertEqual(self.snapshot()["eyes"]["default_view"], "wrist")
        self.assertFalse((await self.look({"view": "front"}))["is_error"])
        vision.default_view = "absent"
        self.assertIn("没有这个视角 absent", (await self.look())["content"])
        self.assertEqual(self.rt.captured_views, ["wrist", "front"])

    async def test_capture_rejects_a_frame_from_another_camera(self):
        def wrong_view(args):
            return original({"view_ids": ["front"]})

        original = self.rt._capture
        with patch.object(self.rt, "_capture", wrong_view):
            with self.assertRaisesRegex(Unknown, "wrist"):
                await self.core.executor.capture("wrist")

    async def test_slow_capture_is_waited_for(self):
        """相机冷启动耗时较长，应该等到取图超时再放弃。"""
        self.rt.camera_delay = 0.8               # 用例里别的指令的时限是 0.5 s
        result = await self.look()
        self.assertFalse(result["is_error"])
        self.assertIn("画面附在后面", result["content"])

    async def test_latched_body_can_still_look(self):
        self.rt._stop("remote_estop")
        await self.until(lambda: self.core.body.epoch is None)
        result = await self.look()
        self.assertFalse(result["is_error"])                                 # 取图和运动无关，不要租约

    async def test_no_camera_or_busy_camera_is_unavailable(self):
        self.rt.camera = None
        result = await self.look()
        self.assertTrue(result["is_error"])
        self.assertIn("没有相机", result["content"])
        self.rt.camera = Path(self.tmp) / "go2-frames"
        self.rt.camera_error = "busy"
        result = await self.look({"view": "front"})
        self.assertIn("相机正忙", result["content"])
        self.rt.camera_error = None
        result = await self.look({"view": "back"})
        self.assertIn("没有这个视角 back", result["content"])

    # ---- 运动动作没成功：核心替慢脑看一眼，画面附在"动作结束"通知里----

    def step_notes(self) -> list[dict]:
        return [e.data for e in self.planner.log.entries
                if e.type == "user" and e.data.get("origin") == "notify" and e.data.get("kind") == "step.end"]

    @staticmethod
    def shown(note: dict) -> list[dict]:
        return [b["ref"] for b in note["content"] if b.get("type") == "image"]

    async def eyes_on(self):
        """相机是 runtime 的配置，大脑连上时问一次：用例里相机是后配的，重连一次让它知道有眼睛。"""
        await self.stop_core()
        await self.start_core()
        await self.until(lambda: self.core.body.views)

    async def go(self, steps: list[dict], reply: str = "没走成", outcome: str = "failed"):
        self.model.steps += [calls(("propose", {"steps": steps})), done_with_keys(reply, outcome)]
        n, old = len(self.model.by("planning")), self.task
        self.core.senses.hear("去客厅")
        await self.until(lambda: self.task is not None and self.task is not old and self.task.ended
                         and self.planner.harness.round is None)
        self.assertEqual(len(self.model.by("planning")) - n, 2)            # 整段结束只唤醒一次：画面随通知到，没多一轮
        return self.task

    async def test_a_motion_that_failed_comes_with_a_look(self):
        """运动执行失败时附上当前画面，供慢脑判断原因。"""
        await self.eyes_on()
        self.rt.outcomes["navigate_place"] = {"state": "failed", "code": "no_progress", "message": "30 秒没有走近"}
        task = await self.go([nav("客厅")], "前面有把椅子挡着，过不去")
        (note,) = self.step_notes()
        text = note["content"][0]["text"]
        self.assertIn("no_progress", text)
        self.assertIn(LOOKED, text)
        (ref,) = self.shown(note)
        kept = Path(ref["path"])
        self.assertEqual(kept.parent, Path(self.tmp) / "core" / "frames")   # 和慢脑自己看的一样留进记忆
        self.assertTrue(kept.is_file())
        items, _ = await self.core.memory.query(kinds=["seen"])
        self.assertEqual([(i["task_id"], i["image"]["path"]) for i in items], [(task.task_id, str(kept))])
        self.assertIn("没成功，系统自动看的", items[0]["question"])
        self.assertEqual(self.said[-1], "前面有把椅子挡着，过不去")

    async def test_a_reading_that_contradicts_success_also_gets_a_look(self):
        await self.eyes_on()
        self.rt.outcomes["move_relative"] = {"measured": 0.2}                 # 报做完了，量出来只走了 0.2 m
        await self.go([{"capability_id": "body:move_relative", "args": {"direction": "forward", "distance_m": 2}}])
        (note,) = self.step_notes()
        self.assertIn("contradicted", note["content"][0]["text"])
        self.assertEqual(len(self.shown(note)), 1)

    async def test_notices_stay_in_order_while_the_look_is_taken(self):
        """失败的那一步在等画面时，同一段里后面被取消的步骤排在它后面发：慢脑看到的顺序和发生的顺序一样。"""
        await self.eyes_on()
        self.rt.camera_delay = 0.3
        self.rt.outcomes["navigate_place"] = {"state": "failed", "code": "no_progress"}
        await self.go([nav("客厅"), nav("厨房"), {"capability_id": "body:sit", "args": {}}])
        notes = self.step_notes()
        self.assertEqual([("no_progress" in n["content"][0]["text"], len(self.shown(n))) for n in notes],
                         [(True, 1), (False, 0), (False, 0)])               # 被取消的两步不看

    async def test_no_look_when_it_would_not_tell_anything(self):
        await self.eyes_on()
        await self.go([nav("客厅")], "到了", "succeeded")                     # 做成了
        self.rt.outcomes["sit"] = {"state": "failed", "code": "blocked"}      # 不是运动（原地的姿势）
        sit = next(c for c in self.core.catalog.items.values() if c.local_id == "sit")
        if not sit.motion:
            await self.go([{"capability_id": "body:sit", "args": {}}])
        # 本体提交时就拒了：机器人没为它动过，原因在回复里
        next(c for c in self.rt.capabilities if c["capability_id"] == "navigate_place").update(
            available=False, unavailable_reason="导航还没准备好")           # 没推 capabilities.changed：大脑以为还能用
        await self.go([nav("客厅")])
        self.assertIn("导航还没准备好", self.step_notes()[-1]["content"][0]["text"])
        self.assertEqual([len(self.shown(n)) for n in self.step_notes()], [0] * len(self.step_notes()))
        items, _ = await self.core.memory.query(kinds=["seen"])
        self.assertEqual(items, [])

    async def test_a_slow_or_broken_camera_does_not_hold_the_notice(self):
        await self.eyes_on()
        self.rt.outcomes["navigate_place"] = {"state": "failed", "code": "no_progress"}
        self.core.arbiter.config.look_on_failure_s = 0.2
        self.rt.camera_delay = 1.5
        t0 = time.monotonic()
        await self.go([nav("客厅")])
        self.assertLess(time.monotonic() - t0, 1.4)                          # 没等相机
        self.rt.camera_delay, self.rt.camera_error = 0.0, "not_ready"
        await self.go([nav("客厅")])
        self.assertEqual([(LOOKED in n["content"][0]["text"], len(self.shown(n))) for n in self.step_notes()],
                         [(False, 0), (False, 0)])
        await asyncio.sleep(1.4)                                             # 让那张晚到的画面回来：不报错、不补发
        self.assertEqual(len(self.step_notes()), 2)

    async def test_no_eyes_or_switched_off_means_no_look(self):
        await self.eyes_on()
        self.rt.outcomes["navigate_place"] = {"state": "failed", "code": "no_progress"}
        self.core.arbiter.config.look_on_failure_s = 0
        await self.go([nav("客厅")])
        self.core.arbiter.config.look_on_failure_s = 3.0
        self.rt.camera = None
        await self.stop_core()
        await self.start_core()
        await self.go([nav("客厅")])
        self.assertEqual([len(self.shown(n)) for n in self.step_notes()], [0, 0])
        self.assertEqual(self.rt.captures, 0)

    # ---- 慢脑在某一步上写了 look：做成以后替它看一眼，画面随这一步的通知到----

    async def test_a_step_that_asks_for_a_look_gets_one_when_it_succeeds(self):
        """带 look 的步骤成功时附上到达时的画面。"""
        await self.eyes_on()
        task = await self.go([{**nav("客厅"), "look": True}, nav("厨房")], "到了", "succeeded")
        first, second = self.step_notes()
        self.assertIn(LOOKED_ASKED, first["content"][0]["text"])
        self.assertEqual((len(self.shown(first)), len(self.shown(second))), (1, 0))   # 没要的那一步不看
        self.assertEqual(self.rt.captures, 1)
        items, _ = await self.core.memory.query(kinds=["seen"])
        self.assertEqual([i["task_id"] for i in items], [task.task_id])
        self.assertIn("做成后按计划看的", items[0]["question"])

    async def test_an_asked_look_does_not_depend_on_the_failure_look(self):
        await self.eyes_on()
        self.core.arbiter.config.look_on_failure_s = 0                       # 没成功时自动看的那一眼关了
        await self.go([{**nav("客厅"), "look": True}], "到了", "succeeded")
        (note,) = self.step_notes()
        self.assertEqual(len(self.shown(note)), 1)

    async def test_a_step_that_asked_but_failed_gets_the_failure_look(self):
        await self.eyes_on()
        self.rt.outcomes["navigate_place"] = {"state": "failed", "code": "no_progress"}
        await self.go([{**nav("客厅"), "look": True}])
        (note,) = self.step_notes()
        text = note["content"][0]["text"]
        self.assertIn(LOOKED, text)
        self.assertNotIn(LOOKED_ASKED, text)
        self.assertEqual(len(self.shown(note)), 1)

    async def test_an_asked_look_that_got_no_picture_says_so(self):
        """慢脑在等这张画面：没取到要告诉它，它才知道用 query eyes 补看，而不是对着没有画面的通知猜。"""
        await self.eyes_on()
        self.rt.camera_error = "not_ready"
        await self.go([{**nav("客厅"), "look": True}], "到了", "succeeded")
        (note,) = self.step_notes()
        self.assertIn(LOOK_MISSED, note["content"][0]["text"])
        self.assertEqual(self.shown(note), [])

    async def test_look_must_be_a_boolean(self):
        await self.eyes_on()
        self.model.steps += [calls(("propose", {"steps": [{**nav("客厅"), "look": "yes"}]})),
                             done_with_keys("不行", "failed")]
        self.core.senses.hear("去客厅")
        await self.until(lambda: self.task is not None and self.task.ended and self.planner.harness.round is None)
        self.assertEqual(self.step_notes(), [])
        results = [e.data["content"] for e in self.planner.log.entries if e.type == "tool.result"]
        self.assertTrue(any("第 1 步的 look 应该是 true 或 false" in r for r in results), results)

    # ---- 路过一个地名时替慢脑看一眼，不停（propose 的 look_near）----

    async def passing(self, place: str, far: float, near: float | None, after: float = 0.25):
        """去客厅要走 0.8 s；出发时离 place 有 far 米，after 秒后到 near 米（None = 一直不靠近）。"""
        self.core.arbiter.config.vision.look_near_poll_s = 0.05
        self.rt.delays["navigate_place"] = 0.8
        self.rt.location = {"known": True, "places": [{"place": place, "distance_m": far}]}
        if near is not None:
            asyncio.get_running_loop().call_later(
                after,
                lambda: setattr(self.rt, "location", {"known": True, "places": [{"place": place, "distance_m": near}]}),
            )

    async def test_a_look_while_passing_a_place_without_stopping(self):
        """路过指定地点时用 look_near 取图，导航继续执行。"""
        await self.eyes_on()
        await self.passing("转角", 6.0, 0.7)
        task = await self.go([{**nav("客厅"), "look_near": "转角"}], "到了", "succeeded")
        (note,) = self.step_notes()
        text = note["content"][0]["text"]
        self.assertIn("路过「转角」时（离它 0.7 m）", text)
        self.assertEqual(len(self.shown(note)), 1)
        self.assertEqual(self.rt.captures, 1, "只在第一次进到 1 m 以内时取一帧")
        items, _ = await self.core.memory.query(kinds=["seen"])
        self.assertEqual([i["task_id"] for i in items], [task.task_id])
        self.assertIn("路过转角时按计划看的", items[0]["question"])

    async def test_configured_radius_and_camera_for_both_automatic_looks(self):
        self.rt.camera_views["side"] = "侧面"
        await self.eyes_on()
        self.core.arbiter.config.vision.default_view = "side"
        self.core.arbiter.config.vision.look_near_m = 2.5
        await self.passing("转角", 6.0, 2.4)
        await self.go([{**nav("客厅"), "look_near": "转角", "look": True}], "到了", "succeeded")
        self.assertEqual(self.snapshot()["eyes"]["look_near_m"], 2.5)
        self.assertEqual(self.rt.captured_views, ["side", "side"])
        self.assertIn("离它 2.4 m", self.step_notes()[0]["content"][0]["text"])

    async def test_a_place_that_was_never_passed_is_said_so(self):
        await self.eyes_on()
        await self.passing("转角", 6.0, 2.4)
        await self.go([{**nav("客厅"), "look_near": "转角"}], "到了", "succeeded")
        (note,) = self.step_notes()
        text = note["content"][0]["text"]
        self.assertIn("你要在路过「转角」时看一眼，但没取到画面", text)
        self.assertIn("最近只到离它 2.4 m", text)
        self.assertEqual((self.shown(note), self.rt.captures), ([], 0))

    async def test_passing_look_and_arrival_look_come_together_in_order(self):
        await self.eyes_on()
        await self.passing("转角", 6.0, 0.5)
        await self.go([{**nav("客厅"), "look_near": "转角", "look": True}], "到了", "succeeded")
        (note,) = self.step_notes()
        text = note["content"][0]["text"]
        self.assertLess(text.index("路过「转角」"), text.index(LOOKED_ASKED))
        self.assertEqual(len(self.shown(note)), 2)

    async def test_a_passing_look_with_no_known_position_or_place(self):
        await self.eyes_on()
        await self.passing("转角", 6.0, None)
        self.rt.location = {"known": True, "places": [{"place": "门口", "distance_m": 0.2}]}
        await self.go([{**nav("客厅"), "look_near": "转角"}], "到了", "succeeded")
        self.assertIn("位置里没有「转角」这个地名", self.step_notes()[-1]["content"][0]["text"])
        self.rt.location = {"known": False, "reason": "导航栈没在跑", "places": []}
        await self.go([{**nav("客厅"), "look_near": "转角"}], "到了", "succeeded")
        self.assertIn("路上不知道自己在哪（导航栈没在跑）", self.step_notes()[-1]["content"][0]["text"])
        self.assertEqual(self.rt.captures, 0)

    async def test_look_near_must_name_a_place(self):
        await self.eyes_on()
        self.model.steps += [calls(("propose", {"steps": [{**nav("客厅"), "look_near": ""}]})),
                             done_with_keys("不行", "failed")]
        self.core.senses.hear("去客厅")
        await self.until(lambda: self.task is not None and self.task.ended and self.planner.harness.round is None)
        results = [e.data["content"] for e in self.planner.log.entries if e.type == "tool.result"]
        self.assertTrue(any("第 1 步的 look_near 应该是一个地名" in r for r in results), results)


class PartsTest(unittest.TestCase):
    def test_yes_no(self):
        for text, want in [
            ("好的", True),
            ("可以。", True),
            ("嗯", True),
            ("不要", False),
            ("别", False),
            ("不好", False),
            ("去厨房吧", None),
            ("", None),
            # 肯定词打头的短句不都是"是"
            ("好的好的", True),
            ("行吧", True),
            ("好啊去吧", True),
            ("是的，继续", True),
            ("可以可以", True),
            ("对的", True),
            ("没问题", True),
            ("好像不行", False),
            ("嗯，不要", False),
            ("好，不要了", False),
            ("可以不去", False),
            ("确认取消", False),
            ("行了别去", False),
            ("还是算了吧", False),
            ("我不要", False),
            ("先取消吧", False),
            ("不要，不要", False),
            ("不行不行", False),
            ("可以吗？", None),
            ("是吗", None),
            ("好吗", None),
            ("行不行", None),
            ("要不要", None),
            ("你要不要", None),
            ("好不好", None),
            ("好了", None),
            ("行了", None),
            ("好了没", None),
            ("好像不太行", None),
        ]:
            self.assertEqual(parse_yes_no(text), want, text)
            if want is not None:
                for table in ("confirm_commands", "cancel_commands"):
                    with self.subTest(text=text, table=table), self.assertRaises(ValueError):
                        core_mod.load_config({"fast": {table: {text: "body:inspect"}}})

    def test_check_args(self):
        schema = default_capabilities()[0]["input_schema"]
        self.assertEqual(check_args(schema, {"direction": "forward"}),
                         ({"direction": "forward", "distance_m": 1.0}, None))
        self.assertIn("缺少参数", check_args(schema, {})[1])
        self.assertIn("只能是", check_args(schema, {"direction": "up"})[1])
        self.assertIn("应该是 number", check_args(schema, {"direction": "forward", "distance_m": "1"})[1])

    def test_effect_check(self):
        base = {"effect": "relative_distance_reached", "verdict": "verified", "target": {"distance_m": 1.0},
                "tolerance": {"distance_m": 0.1},
                "evidence": [{"source": "odom", "closed_loop": True, "measured": {"distance_m": 0.95}}]}
        self.assertEqual(check_effect(base)["verdict"], "verified")
        open_loop = {**base, "evidence": [{"source": "cmd", "closed_loop": False, "measured": {"distance_m": 1.0}}]}
        self.assertEqual(check_effect(open_loop)["verdict"], "unverified")
        far = {**base, "evidence": [{"source": "odom", "closed_loop": True, "measured": {"distance_m": 0.6}}]}
        self.assertEqual(check_effect(far)["verdict"], "unverified")
        no_tol = {k: v for k, v in base.items() if k != "tolerance"}
        self.assertEqual(check_effect(no_tol)["verdict"], "unverified")

    def test_authority_table(self):
        caps = {c["capability_id"]: from_body(c) for c in default_capabilities()}
        a = Authority(catalog=None)  # type: ignore[arg-type]
        self.assertEqual(a.check("planner", caps["sit"]).verdict, EXECUTE)
        self.assertEqual(a.check("planner", caps["jump"]).verdict, CONFIRM)
        self.assertEqual(a.check("fast", caps["jump"]).verdict, DENY)
        self.assertEqual(a.check("proactive", caps["move_relative"]).verdict, DENY)  # 主动行为不走动

    def test_done_judgement(self):
        tasks = Tasks(memory=None, inbox=None, tag="xyzab")  # type: ignore[arg-type]
        t = tasks.new("planner")
        tasks.add_step(t, Step("a1", "body:sit", {}, True))
        self.assertIn("没结束", tasks.judge_done(t, "succeeded", ["a1"])[1])
        tasks.step_state("a1", "succeeded", verdict="unverified")
        self.assertEqual(tasks.judge_done(t, "succeeded", ["a1"]), ("completed_unverified", ""))
        self.assertIn("列出", tasks.judge_done(t, "succeeded", [])[1])
        other = tasks.new("planner")
        self.assertIn("不属于", tasks.judge_done(other, "succeeded", ["a1"])[1])



class ConfigTest(unittest.TestCase):
    def test_text_and_voice_cannot_share_control(self):
        with self.assertRaisesRegex(ValueError, "文字控制"):
            core_mod.load_config({"voice_socket": "/v", "text_socket": "/t"})

    def test_vision_settings_are_local_to_each_robot(self):
        config = core_mod.load_config({"vision": {"default_view": "side", "look_near_m": 2, "look_near_poll_s": 0.2}})
        vision = core_mod.build(config).arbiter.config.vision
        self.assertEqual((vision.default_view, vision.look_near_m, vision.look_near_poll_s), ("side", 2, 0.2))
        self.assertEqual(core_mod.load_config({}).vision.look_near_m, 1.0)
        for name, bad in [("look_near_m", 0), ("look_near_m", float("nan")), ("look_near_poll_s", -1),
                          ("look_near_poll_s", float("inf")), ("look_near_poll_s", True), ("default_view", " ")]:
            with self.subTest(name=name, value=bad), self.assertRaisesRegex(ValueError, name):
                core_mod.load_config({"vision": {name: bad}})

    def test_defaults_and_errors(self):
        c = core_mod.load_config({"limits": {"stall_after_s": 2}, "lines": {"thinking": "Let me think."},
                                  "exclude": {"planner": ["body:jump"]}, "fast": {"ack": False}})
        self.assertEqual((c.limits.stall_after_s, c.lines.thinking, c.fast.ack), (2, "Let me think.", False))
        labels = core_mod.load_config({"fast": {"judge_labels": {"stop": "停"}}}).fast.judge_labels
        self.assertEqual(labels, {"stop": "停"})
        misheard = core_mod.load_config({"fast": {"misheard": {"好下": "趴下"}}}).fast.misheard
        self.assertEqual(misheard, {"好下": "趴下"})
        self.assertEqual(core_mod.load_config({"fast": {"beyond": ["空翻", "倒立"]}}).fast.beyond, ["空翻", "倒立"])
        self.assertEqual(core_mod.load_config({}).fast.beyond, [], "不配就没有词表外动作这条规则")
        for raw, words in [
            ({"limits": {"stall_after_s": 20}}, "stall_again_s"),
            ({"exclude": {"robot": []}}, "来源"),
            ({"limits": {"tick_s": 1}}, "不认识"),
            ({"limits": {"motion_budget": "3"}}, "int"),
            ({"exclude": {"planner": "body:jump"}}, "列表"),
            ({"lines": {"budget": "做了 {m} 个"}}, "占位符"),
            ({"lines": {"thinking": "想{一下}"}}, "占位符"),
            ({"limits": {"wake_window_s": 0}}, "wake_window_s"),
            ({"fast": {"ack": "no"}}, "bool"),
            ({"fast": {"judge_labels": {"body:sit": " "}}}, "非空"),
            ({"fast": {"misheard": {"坐下": "趴下"}}}, "本来就是"),
            ({"fast": {"misheard": {"好下": "比个心"}}}, "不是快脑认得"),
            ({"fast": {"beyond": ["坐下"]}}, "本来就是"),
            ({"fast": {"beyond": [""]}}, "非空"),
            ({"fast": {"judge_threshold": 0.6}}, "不认识"),
            ({"fast": {"judge_intent_threshold": 2}}, "0～1"),
            ({"memory": {"keep_days": 0}}, "keep_days"),
        ]:
            with self.assertRaises(ValueError) as cm:
                core_mod.load_config(raw)
            self.assertIn(words, str(cm.exception))


if __name__ == "__main__":
    unittest.main()
