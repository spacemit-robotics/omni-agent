"""学习型策略委派：VLN / VLA / WAM 在 runtime 侧，大脑交子任务（instruction）并按长动作监督。见
ADR-0004「学习型策略委派」。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from robot_brain.component import Component

if TYPE_CHECKING:
    from robot_brain.executor import Executor


class PolicyDelegate(Component):
    """学习型策略委派：经执行器按长动作监督。只留接口。"""

    name = "policy"

    def __init__(self, executor: Executor) -> None:
        self.executor = executor
