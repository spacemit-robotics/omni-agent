"""表达：嘴和显示，先说再动。见 ADR-0004「表达」。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from robot_brain.component import Component

if TYPE_CHECKING:
    from robot_brain.senses import Senses


class Expression(Component):
    """经感官端口驱动嘴和显示。"""

    name = "expression"

    def __init__(self, senses: Senses) -> None:
        self.senses = senses

    def say(self, text: str, **meta: Any) -> None:
        text = text.strip()
        if not text:
            return
        self.senses.speak(text, **meta)

    def busy(self) -> bool:
        """嘴还在说、或者还有话排着。"""
        return self.senses.mouth_busy()

    def quiet_since(self) -> float | None:
        """嘴停下来的时刻；还在说、还排着，或者只有文字输出：None。"""
        return self.senses.mouth_quiet_since()

    def silence(self) -> None:
        self.senses.silence()
