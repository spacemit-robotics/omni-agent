"""感官端口：耳朵、嘴、眼睛、显示。见 contracts/sense。

- 文字：hear() 当耳朵（命令行、测试、App 文字），wake() 当按键或命令行唤醒（hid），嘴把要说的话交给 mouth 回调。
- 语音：deploy 配了语音前端就建语音端口（voice.py），耳朵和嘴走它；文字输入照常可用。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from robot_brain.blockers import HEARING, READY, Blocker
from robot_brain.component import Component

if TYPE_CHECKING:
    from robot_brain.arbiter.inbox import Inbox
    from robot_brain.senses.text import TextPort
    from robot_brain.senses.voice import VoicePort

log = logging.getLogger(__name__)


class Senses(Component):
    """按 deploy 实际接上的感官建端口；收到的事件投进仲裁器的收件箱。"""

    name = "senses"

    def __init__(self, inbox: Inbox) -> None:
        self.inbox = inbox
        self.mouth: list[Callable[[str, dict[str, Any]], None]] = []  # 说话的另一些去处（命令行打印、测试记录）
        self.voice: VoicePort | None = None                           # 语音前端；没配就是 None
        self.text: TextPort | None = None

    async def start(self) -> None:
        if self.text is not None:
            await self.text.start()
        if self.voice is not None:
            await self.voice.start()

    async def stop(self) -> None:
        if self.text is not None:
            await self.text.stop()
        if self.voice is not None:
            await self.voice.stop()

    # ---- 输入 ----

    def hear(self, text: str, *, speaker: str = "", dropped: bool = False, via: str = "text",
             wake_id: int = 0, speech_start_ns: int | None = None) -> None:
        """via：text 是用户明确发的文字（照收）；voice 是识别结果（先过听的门）。"""
        utt: dict[str, Any] = {"text": text}
        if speaker:
            utt["speaker"] = speaker
        data: dict[str, Any] = {"utterance": utt, "dropped": dropped, "via": via}
        if via == "voice":
            data["wake_id"] = wake_id
            data["speech_start_ns"] = speech_start_ns
        elif self.text is not None:
            data["generation"] = self.text.generation
        self.inbox.put("utterance", data)

    def wake(self, source: str = "hid", *, wake_id: int = 0, stamp_ns: int | None = None) -> None:
        """唤醒即停：插到收件箱最前面。只有 kws / hid 会停（仲裁器第 1 条）。

        stamp_ns：语音前端发出唤醒的时刻（它的单调时钟），听的门用它算唤醒窗口；没有就用本机收到的时刻。
        """
        self.inbox.put("wake", {"source": source, "wake_id": wake_id, "stamp_ns": stamp_ns}, urgent=True)

    # ---- 输出 ----

    def speak(self, text: str, **meta: Any) -> None:
        if self.voice is not None:
            self.voice.say(text)
        elif self.text is not None:
            self.text.say(text)
        elif not self.mouth:
            log.info("没有播报通道，跳过输出")
        for fn in list(self.mouth):
            fn(text, meta)

    def mouth_busy(self) -> bool:
        """嘴正在播、或者还有话排着没播（只有语音前端有这回事）：用户正听着，或者马上要听到。"""
        return self.voice is not None and (self.voice.speaking or bool(self.voice.queue))

    def mouth_quiet_since(self) -> float | None:
        """嘴停下来的时刻（time.monotonic()）；还在播、还排着，或者没有语音前端：None。"""
        return self.voice.quiet_since() if self.voice is not None else None

    def silence(self) -> None:
        """停止说话。文字输出没有可停的。"""
        if self.voice is not None:
            self.voice.silence()

    # ---- 交互端口的状况 ----

    def blockers(self) -> list[str]:
        """只有配置的控制通道可用时才允许运动。"""
        if self.text is not None and not self.text.ready:
            return [Blocker(READY, "文字控制端未连接或正在叫停")]
        if self.voice is None:
            return []
        if not self.voice.up:
            return [Blocker(HEARING, "和语音前端断开了，听不到唤醒")]
        if not self.voice.hearing:
            return [Blocker(HEARING, "语音前端收不到声音，听不到唤醒")]
        return []

    def voice_changed(self) -> None:
        """能不能靠唤醒停下变了：告诉仲裁器（up = 连着且收音活着）。听不到了插队：要尽快停下正在做的动作。"""
        up = self.voice is not None and self.voice.can_hear
        self.inbox.put("voice.link", {"up": up, "reason": next(iter(self.blockers()), "")}, urgent=not up)

    def spoke_within(self, speech_start_ns: int | None, window_s: float) -> bool:
        return self.voice is not None and self.voice.spoke_within(speech_start_ns, window_s)
