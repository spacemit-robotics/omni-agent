"""语音：真的核心 + 假语音前端（耳朵和嘴的契约）+ 假 runtime + 剧本慢脑。听的门、嘴的排队、唤醒即停、断开禁动。"""

import asyncio
import time
import unittest
from pathlib import Path

from robot_brain import core
from robot_brain.senses.voice import VoiceConfig

from fakes.planner import blocking, calls, say
from fakes.voice import FakeVoice
from test_core import CoreCase, done_with_keys

WALK = {"capability_id": "body:move_relative", "args": {"direction": "forward"}}
JUMP = {"capability_id": "body:jump", "args": {}}
LATER = 60 * 10**9  # 开口时刻往后挪这么多：早过了唤醒窗口和追问窗口


class VoiceCase(CoreCase):
    async def make_voice(self, tmp):
        self.voice = FakeVoice(Path(tmp) / "voice.sock", say_s=0.1)
        await self.voice.start()
        self.addAsyncCleanup(self.voice.close)
        return VoiceConfig(socket=f"{tmp}/voice.sock", cmd_timeout_s=0.5, reconnect_s=0.05, retry_s=0.05)

    async def command(self, text):
        """唤醒后说一句指令。"""
        wake_id = await self.voice.wake("kws")
        await self.voice.asr(text, wake_id=wake_id)

    async def settle(self, seconds=0.2):
        await asyncio.sleep(seconds)


class MouthTest(VoiceCase):
    async def test_lines_are_spoken_one_at_a_time_in_order(self):
        self.voice.say_s = 0.15
        for text in ("第一句", "第二句", "第三句"):
            self.core.expression.say(text)
        await self.until(lambda: len(self.voice.said) == 3)
        self.assertEqual(self.voice.said, ["第一句", "第二句", "第三句"])

    async def test_busy_is_retried(self):
        self.voice.busy_next = 3  # 启动问候还在播
        self.core.expression.say("你好")
        await self.until(lambda: self.voice.said == ["你好"])

    async def test_wake_drops_queued_lines(self):
        self.voice.say_s = 1.0
        for text in ("第一句", "第二句", "第三句"):
            self.core.expression.say(text)
        await self.until(lambda: self.voice.said == ["第一句"])
        await self.voice.wake("kws")
        await self.settle(0.3)
        self.assertEqual(self.voice.said, ["第一句"])
        self.assertEqual(len(self.core.senses.voice.queue), 0)

    async def test_voice_wake_while_speaking_sends_no_cancel(self):
        # 前端唤醒时已经自己打断了（耳朵契约 SE-4），大脑不再发 cancel
        self.voice.say_s = 1.0
        self.voice.end_on_wake_s = 0.05  # turn.end 晚于 wake 到（契约不规定先后）
        self.core.expression.say("一句长话")
        await self.until(lambda: self.voice.current is not None)
        await self.voice.wake("kws")
        await self.until(lambda: self.voice.current is None)
        await self.settle(0.2)
        self.assertEqual(self.voice.cancels, 0)

    async def test_line_sent_just_before_a_wake_is_cancelled(self):
        # say 发出去了、前端还没开播就唤醒（interrupted=false）：回复到了才知道这一轮开始了，大脑自己停掉
        self.voice.say_s = 5.0
        self.voice.say_delay_s = 0.2
        self.core.expression.say("过时的话")
        await asyncio.sleep(0.05)
        await self.voice.wake("kws")
        await self.until(lambda: self.voice.cancels == 1)
        self.assertIsNone(self.voice.current)

    async def test_interrupted_turn_ending_before_the_wake_drops_the_queue(self):
        # turn.end 先到、wake 后到：中间不能把排着的下一句发出去
        self.voice.say_s = 1.0
        self.voice.end_before_wake_s = 0.1
        for text in ("第一句", "第二句"):
            self.core.expression.say(text)
        await self.until(lambda: self.voice.said == ["第一句"])
        await self.voice.wake("kws")
        await self.settle(0.3)
        self.assertEqual(self.voice.said, ["第一句"])

    async def test_queue_keeps_identical_lines(self):
        # 等回复期间停嘴又排进同一句：按这一项出队，不按文字
        self.voice.say_delay_s = 0.15
        self.core.expression.say("好")
        await asyncio.sleep(0.05)
        self.core.senses.voice.silence()
        self.core.expression.say("好")
        await self.until(lambda: self.voice.said == ["好", "好"])

    async def test_wake_from_elsewhere_cancels_speech(self):
        # 按键、命令行的唤醒不经语音前端，前端不知道要停：大脑发 cancel
        self.voice.say_s = 1.0
        self.core.expression.say("一句长话")
        await self.until(lambda: self.voice.current is not None)
        self.core.senses.wake("hid")
        await self.until(lambda: self.voice.cancels == 1)


class ConfirmClockTest(VoiceCase):
    """确认的超时从问句播完算起（ADR-0004 限权补充 2026-11-12）。测试里超时是 1.0 s。"""

    async def ask_to_jump(self, say_s):
        self.voice.say_s = say_s
        self.model.steps += [calls(("propose", {"steps": [JUMP]})), done_with_keys("跳完了")]
        self.core.senses.hear("跳一下")
        await self.until(lambda: self.core.arbiter.confirm is not None and self.voice.current is not None)

    async def test_question_longer_than_the_timeout_can_still_be_answered(self):
        # 长问句可能超过确认时限，播完再开始计时。
        await self.ask_to_jump(say_s=1.5)
        await self.settle(1.25)                                    # 从发问算的 1.0 s 过了，问句还在播
        self.assertIsNotNone(self.core.arbiter.confirm)
        self.assertEqual(self.rt.submitted, [])
        await self.until(lambda: self.voice.current is None)       # 问句播完
        await self.settle(0.6)                                     # 播完后 0.6 s 才答：发问后 2.1 s
        self.assertIsNotNone(self.core.arbiter.confirm)
        await self.voice.asr("是的")
        await self.finished()
        self.assertEqual([c for _, c, _ in self.rt.submitted], ["jump"])

    async def test_no_answer_times_out_one_timeout_after_the_question_ends(self):
        await self.ask_to_jump(say_s=0.8)
        await self.until(lambda: self.voice.current is None)
        ended = time.monotonic()
        await self.settle(0.6)                                     # 发问后 1.4 s：按老算法早超时了
        self.assertIsNotNone(self.core.arbiter.confirm)
        with self.assertLogs("robot_brain.arbiter", "INFO") as logs:
            await self.until(lambda: self.core.arbiter.confirm is None, timeout=3)
        self.assertTrue(any("确认超时" in line for line in logs.output))
        waited = time.monotonic() - ended
        self.assertGreaterEqual(waited, 0.95)
        self.assertLess(waited, 1.5)
        self.assertEqual(self.rt.submitted, [])

    async def test_a_mouth_that_never_stops_does_not_keep_the_confirm_open(self):
        self.core.arbiter.config.confirm_speech_max_s = 0.5        # 发问后最多 0.5 + 1.0 s
        await self.ask_to_jump(say_s=30)
        asked = time.monotonic()
        await self.until(lambda: self.core.arbiter.confirm is None, timeout=4)
        self.assertLess(time.monotonic() - asked, 2.2)
        self.assertEqual(self.rt.submitted, [])


class FillerTest(VoiceCase):
    """兜底话（"我想一下"）只在嘴空着时说（ADR-0004 仲裁器补充 2026-10-20，补充 2026-11-11）。"""

    async def test_no_filler_while_the_mouth_is_still_speaking(self):
        # 长播报期间追加兜底提示会挤占后续结果的播报时间。
        self.voice.say_s = 0.9
        release = asyncio.Event()
        self.model.steps.append(blocking(release, say("想好了")))
        self.core.senses.hear("讲个故事")
        self.core.expression.say("一句要播很久的话")
        await self.settle(0.75)                                     # 想了 0.75 s（兜底 0.3 s），嘴一直在播
        self.assertEqual(self.voice.said, ["一句要播很久的话"])
        self.assertEqual(len(self.core.senses.voice.queue), 0)     # 没有排着的"我想一下"
        await self.until(lambda: self.voice.said[-1] == "我想一下。", timeout=3)   # 嘴停下来以后还在想，才说
        release.set()
        await self.until(lambda: self.voice.said[-1] == "想好了", timeout=3)
        self.assertEqual(self.voice.said, ["一句要播很久的话", "我想一下。", "想好了"])


class GateTest(VoiceCase):
    async def test_command_after_wake_is_planned(self):
        self.model.steps += [say("你好呀")]
        await self.command("你好")
        task = await self.finished()
        self.assertEqual(task.utterance["text"], "你好")
        await self.until(lambda: "你好呀" in self.voice.said, timeout=2)

    async def test_speech_without_wake_is_dropped(self):
        with self.assertLogs("robot_brain.arbiter", "INFO") as logs:
            await self.voice.asr("他们在聊天")
            await self.until(lambda: any("没唤醒的语音" in line for line in logs.output))
        self.assertNotIn("他们在聊天", "\n".join(logs.output))
        self.assertIsNone(self.task)

    async def test_command_with_an_old_wake_id_is_dropped(self):
        old = await self.voice.wake("kws")
        await self.voice.wake("kws")
        await self.voice.asr("往前走", wake_id=old)
        await self.settle()
        self.assertIsNone(self.task)

    async def test_followup_window_after_the_robot_spoke(self):
        self.core.expression.say("今天天气不错")
        await self.until(lambda: self.voice.turn_end_ns is not None)
        end = self.voice.turn_end_ns
        await self.voice.asr("太远了的话", speech_start_ns=end + 6 * 10**9)  # 窗口 5 s 之外
        await self.settle()
        self.assertIsNone(self.task)
        self.model.steps += [say("是啊")]
        await self.voice.asr("那出去走走吧", speech_start_ns=end + 2 * 10**9)
        task = await self.finished()
        self.assertEqual(task.utterance["text"], "那出去走走吧")

    # ---- 退下 / 闭嘴：回到等唤醒（补充 2026-11-16）----

    async def test_dismiss_closes_the_followup_window_until_the_next_wake(self):
        """退下后关闭追问窗口，等下一次唤醒。"""
        self.core.expression.say("今天天气不错")
        await self.until(lambda: self.voice.turn_end_ns is not None)
        await self.voice.asr("退下", speech_start_ns=self.voice.turn_end_ns + 10**9)   # 追问窗口里说的
        await self.until(lambda: "好的。" in self.voice.said)
        self.assertIsNone(self.task)                                # 没交给慢脑
        await self.until(lambda: not self.core.expression.busy())
        end = self.voice.turn_end_ns
        with self.assertLogs("robot_brain.arbiter", "INFO") as logs:
            await self.voice.asr("那出去走走吧", speech_start_ns=end + 10**9)          # 它刚说完"好的"，也不接
            await self.until(lambda: any("没唤醒的语音" in line for line in logs.output))
        self.assertNotIn("那出去走走吧", "\n".join(logs.output))
        self.assertIsNone(self.task)
        self.model.steps += [say("走吧")]                           # 再喊唤醒词，照常
        await self.command("出去走走")
        task = await self.finished()
        self.assertEqual(task.utterance["text"], "出去走走")
        await self.until(lambda: not self.core.expression.busy())
        self.model.steps += [say("是啊")]                           # 唤醒过了，追问窗口又有了
        await self.voice.asr("天气真好", speech_start_ns=self.voice.turn_end_ns + 10**9)
        await self.until(lambda: self.task is not task)
        await self.finished()

    async def test_dismiss_right_after_the_wake_word_closes_that_window_too(self):
        wake_id = await self.voice.wake("kws")
        await self.voice.asr("闭嘴", wake_id=wake_id)
        await self.until(lambda: "好的。" in self.voice.said)
        await self.voice.asr("往前走", wake_id=wake_id)             # 同一次唤醒、还在 5 s 里
        await self.settle()
        self.assertIsNone(self.task)
        self.assertEqual(self.rt.submitted, [])

    async def test_dismiss_drops_the_answer_still_being_thought_up(self):
        release = asyncio.Event()
        self.model.steps += [blocking(release, say("从前有座山"))]
        await self.command("讲个故事")
        await self.until(lambda: self.task is not None and self.core.arbiter.round_active)
        self.core.senses.hear("别说了")                             # 文字也一样
        await self.until(lambda: "好的。" in self.voice.said)
        self.assertEqual(self.task.state, "interrupted")
        release.set()
        await self.settle(0.4)
        self.assertNotIn("从前有座山", self.voice.said)

    async def test_dismiss_leaves_a_running_motion_alone(self):
        self.rt.delay = 0.6
        self.model.steps += [calls(("propose", {"steps": [WALK]})), done_with_keys("走到了")]
        await self.command("往前走")
        await self.until(lambda: self.rt.motion_active())
        task = self.task
        self.core.senses.hear("闭嘴")
        await self.until(lambda: "好的。" in self.voice.said)
        self.assertTrue(self.rt.motion_active())
        self.assertEqual(task.state, "active")
        await self.finished()                                       # 走完、照常说结果
        self.assertEqual(next(iter(task.steps.values())).state, "succeeded")
        await self.until(lambda: "走到了" in self.voice.said)
        await self.until(lambda: not self.core.expression.busy())
        await self.voice.asr("再走一遍", speech_start_ns=self.voice.turn_end_ns + 10**9)   # 说完也不接着听
        await self.settle()
        self.assertIs(self.task, task)
        self.assertEqual(self.rt.stops, [])

    async def test_dismiss_while_waiting_for_a_confirm_declines_it(self):
        self.model.steps += [calls(("propose", {"steps": [JUMP]}))]
        self.core.senses.hear("跳一下")
        await self.until(lambda: self.core.arbiter.confirm is not None and self.voice.turn_end_ns is not None)
        await self.voice.asr("退下", speech_start_ns=time.monotonic_ns() + LATER)   # 只因为在等确认才收进来的
        await self.until(lambda: self.core.arbiter.confirm is None)
        await self.settle()
        self.assertEqual(self.rt.submitted, [])
        self.assertEqual(self.task.state, "interrupted")

    async def test_command_long_after_the_wake_is_dropped(self):
        wake_id = await self.voice.wake("kws")
        await self.voice.asr("往前走", wake_id=wake_id, speech_start_ns=time.monotonic_ns() + LATER)
        await self.settle()
        self.assertIsNone(self.task)

    async def test_wake_word_and_command_in_one_breath(self):
        # 开口早于唤醒事件（先说的唤醒词）：算这次唤醒的指令
        self.model.steps += [say("好")]
        start = time.monotonic_ns()
        wake_id = await self.voice.wake("kws")
        await self.voice.asr("小进小进你好", wake_id=wake_id, speech_start_ns=start - 10**9)
        await self.finished()

    async def test_wake_window_without_speech_start_uses_arrival_time(self):
        self.core.arbiter.config.wake_window_s = 0.2
        wake_id = await self.voice.wake("kws")
        await asyncio.sleep(0.3)
        await self.voice.asr("往前走", wake_id=wake_id, with_start=False)
        await self.settle()
        self.assertIsNone(self.task)
        self.model.steps += [say("好")]
        wake_id = await self.voice.wake("kws")
        await self.voice.asr("你好", wake_id=wake_id, with_start=False)
        await self.finished()

    async def test_wake_without_id_ends_the_previous_wake(self):
        wake_id = await self.voice.wake("kws")
        await self.until(lambda: self.core.arbiter.wake_id == wake_id)
        self.core.senses.wake("hid")  # 命令行的唤醒，没有 wake_id
        await self.settle(0.05)
        await self.voice.asr("往前走", wake_id=wake_id)
        await self.settle()
        self.assertIsNone(self.task)

    async def test_answer_to_ask_needs_no_wake(self):
        self.model.steps += [
            calls(("ask", {"question": "去哪儿？"})),
            calls(("propose", {"steps": [{"capability_id": "body:navigate_place", "args": {"place": "厨房"}}]})),
            done_with_keys("到厨房了")]
        await self.command("去那边看看")
        await self.until(lambda: self.core.arbiter.ask is not None)
        await self.voice.asr("厨房", speech_start_ns=time.monotonic_ns() + 60 * 10**9)  # 早过了追问窗口
        await self.finished()
        self.assertEqual(self.rt.submitted[0][2], {"place": "厨房"})

    async def test_pending_confirm_takes_only_yes_or_no_without_wake(self):
        # 只因为在等确认才放进来的语音：别的话多半是周围的人在说，丢掉，确认接着等
        self.model.steps += [calls(("propose", {"steps": [JUMP]})), done_with_keys("跳完了")]
        self.core.senses.hear("跳一下")
        await self.until(lambda: self.core.arbiter.confirm is not None and self.voice.turn_end_ns is not None)
        later = time.monotonic_ns() + LATER  # 不在追问窗口里
        with self.assertLogs("robot_brain.arbiter", "INFO") as logs:
            await self.voice.asr("他们在聊天", speech_start_ns=later)
            await self.until(lambda: any("不是是 / 否" in line for line in logs.output))
        self.assertNotIn("他们在聊天", "\n".join(logs.output))
        self.assertIsNotNone(self.core.arbiter.confirm)
        await self.voice.asr("好的", speech_start_ns=later)
        await self.finished()
        self.assertEqual([c for _, c, _ in self.rt.submitted], ["jump"])

    async def test_talk_during_motion_is_dropped_and_motion_goes_on(self):
        self.rt.delay = 5
        self.model.steps += [calls(("propose", {"steps": [{**WALK, "announce": "好，往前走"}]}))]
        await self.command("往前走")
        await self.until(lambda: self.rt.motion_active() and self.voice.turn_end_ns is not None)
        task = self.task
        await self.voice.asr("你看那只猫")  # 刚说完"好，往前走"，但在动：只认唤醒和回答
        await self.settle()
        self.assertIs(self.task, task)
        self.assertTrue(self.rt.motion_active())

    async def test_dropped_results_are_ignored(self):
        wake_id = await self.voice.wake("kws")
        await self.voice.asr("小进小进", wake_id=wake_id, dropped="wake_only")
        await self.settle()
        self.assertIsNone(self.task)

    async def test_text_input_skips_the_gate(self):
        self.model.steps += [say("好")]
        self.core.senses.hear("你好")  # App / 命令行的文字
        await self.finished()


class WakeStopTest(VoiceCase):
    async def test_voice_wake_stops_motion(self):
        self.rt.delay = 5
        self.model.steps += [calls(("propose", {"steps": [WALK]}))]
        await self.command("往前走")
        await self.until(lambda: self.rt.motion_active())
        await self.voice.wake("kws")
        await self.until(lambda: not self.rt.motion_active())
        action = next(iter(self.rt.actions.values()))
        self.assertEqual((action.state, action.code), ("canceled", "brain_cancel"))

    async def test_bus_wake_does_not_stop(self):
        self.rt.delay = 5
        self.model.steps += [calls(("propose", {"steps": [WALK]}))]
        await self.command("往前走")
        await self.until(lambda: self.rt.motion_active())
        await self.voice.wake("bus")
        await self.settle()
        self.assertTrue(self.rt.motion_active())


class ControllerTest(unittest.IsolatedAsyncioTestCase):
    async def test_voice_logs_omit_payloads(self):
        port = core.build(core.CoreConfig(voice_socket="/voice.sock")).senses.voice
        marker = "private-utterance-718"
        with self.assertLogs("robot_brain.senses.voice", "DEBUG") as logs:
            await port._on_hello({"state": {"role": "controller", "hearing": True, "text": marker}})
            await port._on_event("hearing", {"text": marker})
            await port._on_event("unknown", {"text": marker})
            for _ in range(port.config.max_queue + 1):
                port.say(marker)
        self.assertTrue(port.can_hear)
        self.assertEqual(len(port.queue), port.config.max_queue)
        self.assertIn("播报队列已满", "\n".join(logs.output))
        self.assertNotIn(marker, "\n".join(logs.output))

    async def test_shared_front_end_needs_control_and_explicit_hearing(self):
        c = core.build(core.load_config({"voice_socket": "/voice.sock"}))
        port = c.senses.voice
        for state in (None, {}, {"hearing": True}, {"role": "notification", "hearing": True},
                      {"role": "observer", "hearing": True}, {"role": "controller"},
                      {"role": "controller", "hearing": "false"}):
            with self.subTest(state=state), self.assertRaises(ConnectionError):
                await port._on_hello({"state": state})
            await port._on_event("hearing", {"ok": True})
            self.assertFalse(port.can_hear)
            self.assertTrue(c.senses.blockers())
        await port._on_hello({"state": {"role": "controller", "hearing": False}})
        self.assertTrue(c.senses.blockers())
        await port._on_event("hearing", {"ok": True})
        self.assertTrue(port.can_hear)
        self.assertFalse(c.senses.blockers())

    async def test_direct_front_end_cannot_omit_role(self):
        port = core.build(core.CoreConfig(voice_socket="/voice.sock")).senses.voice
        with self.assertRaises(ConnectionError):
            await port._on_hello({"state": {"ready": True, "hearing": True}})
        self.assertFalse(port.can_hear)


class LinkTest(VoiceCase):
    async def test_lost_control_cancels_motion_even_if_hearing_is_true(self):
        self.rt.delay = 5
        self.model.steps += [calls(("propose", {"steps": [WALK]})), done_with_keys("停下了", "failed")]
        await self.command("往前走")
        await self.until(lambda: self.rt.motion_active())
        self.voice._server.close()
        await self.voice.conns[0].hello({"role": "notification", "hearing": True})
        await self.until(lambda: not self.rt.motion_active())
        self.assertTrue(self.core.executor.blockers())

    async def test_voice_lost_cancels_motion_and_blocks_new_motion(self):
        self.rt.delay = 5
        self.model.steps += [calls(("propose", {"steps": [WALK]})), done_with_keys("停下了", "failed")]
        await self.command("往前走")
        await self.until(lambda: self.rt.motion_active())
        self.voice._server.close()  # 不再接受重连
        with self.assertLogs("robot_brain.arbiter", "ERROR"):
            await self.voice.drop()
            await self.until(lambda: not self.rt.motion_active())
        self.assertIn("和语音前端断开了，听不到唤醒", self.core.executor.blockers())

    async def test_reconnect_lifts_the_block(self):
        await self.voice.drop()
        await self.until(lambda: self.core.senses.voice.up)  # 服务端还在：重连
        self.assertEqual(self.core.executor.blockers(), [])

    async def test_hearing_lost_cancels_motion_and_blocks_new_motion(self):
        self.rt.delay = 5
        self.model.steps += [calls(("propose", {"steps": [WALK]})), done_with_keys("停下了", "failed")]
        await self.command("往前走")
        await self.until(lambda: self.rt.motion_active())
        with self.assertLogs("robot_brain.arbiter", "ERROR"):
            await self.voice.set_hearing(False)  # 连接还在，采集流停了（USB 声卡复位）
            await self.until(lambda: not self.rt.motion_active())
        self.assertTrue(self.core.senses.voice.up)
        self.assertIn("语音前端收不到声音，听不到唤醒", self.core.executor.blockers())

    async def test_hearing_back_lifts_the_block(self):
        await self.voice.set_hearing(False)
        await self.until(lambda: self.core.executor.blockers() != [])
        await self.voice.set_hearing(True)
        await self.until(lambda: self.core.executor.blockers() == [])

    async def test_deaf_front_end_blocks_from_hello(self):
        self.voice.hearing_ok = False
        await self.voice.drop()  # 重连，hello 里就是收不到声音
        await self.until(lambda: self.core.executor.blockers() == ["语音前端收不到声音，听不到唤醒"])

    async def test_restart_mid_speech_resets_the_mouth(self):
        # 播到一半前端重启：那一轮永远等不到 turn.end，不能一直算"刚说完"；排着的话也作废
        self.voice.say_s = 5.0
        for text in ("一句长话", "第二句"):
            self.core.expression.say(text)
        await self.until(lambda: self.voice.current is not None)
        self.voice.current = None  # 前端重启，什么都没在播
        self.voice._ender.cancel()
        await self.voice.drop()
        await self.until(lambda: self.core.senses.voice.up)
        await self.voice.asr("他们在聊天")
        await self.settle()
        self.assertIsNone(self.task)
        self.assertEqual(self.voice.said, ["一句长话"])

    async def test_malformed_events_do_not_kill_the_port(self):
        self.rt.delay = 5
        self.model.steps += [calls(("propose", {"steps": [WALK]}))]
        await self.command("往前走")
        await self.until(lambda: self.rt.motion_active())
        for conn in self.voice.conns:
            conn.writer.write(b'[1, 2]\n')
        await self.voice._emit("asr.final", ["不是对象"])
        await self.voice._emit("wake", {"wake_id": "七", "source": "kws", "interrupted": False})
        await self.until(lambda: not self.rt.motion_active())  # wake_id 不对也照样停
        self.assertTrue(self.core.senses.voice.up)
        self.model.steps += [say("好")]
        await self.command("你好")
        await self.finished()

    async def test_hearing_event_without_ok_is_not_a_recovery(self):
        await self.voice.set_hearing(False)
        await self.until(lambda: self.core.executor.blockers() != [])
        await self.voice._emit("hearing", {})
        await self.settle()
        self.assertEqual(self.core.executor.blockers(), ["语音前端收不到声音，听不到唤醒"])

    async def test_sequence_stops_submitting_once_wake_cannot_be_heard(self):
        # 第一步做着的时候听不到唤醒了（这里不经事件，直接改状态）：第二步不提交
        self.rt.delay = 0.3
        self.model.steps += [calls(("propose", {"steps": [WALK, WALK]})),
                             calls(("done", {"outcome": "failed", "steps": [], "reply": "停下了"}))]
        await self.command("往前走两次")
        await self.until(lambda: self.rt.motion_active())
        self.core.senses.voice.hearing = False
        with self.assertLogs("robot_brain.executor", "ERROR"):
            task = await self.finished()
        self.assertEqual(len(self.rt.submitted), 1)
        self.assertEqual([(s.state, s.code) for s in task.steps.values()][1], ("canceled", "voice_lost"))

    async def test_line_said_while_disconnected_is_dropped(self):
        self.voice._server.close()
        await self.voice.drop()
        await self.until(lambda: not self.core.senses.voice.up)
        self.core.expression.say("没人听得到")
        self.assertEqual(len(self.core.senses.voice.queue), 0)


if __name__ == "__main__":
    unittest.main()
