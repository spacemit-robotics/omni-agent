"""限权：按来源和风险等级决定执行、确认或拒绝。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from robot_brain.component import Component

if TYPE_CHECKING:
    from robot_brain.catalog import Capability, Catalog

EXECUTE, CONFIRM, DENY = "execute", "confirm", "deny"

# 来源 → 风险等级 → 决定。主动行为另有"不走动"的限制，见 check。
_TABLE: dict[str, dict[str, str]] = {
    "fast": {"normal": EXECUTE, "elevated": DENY, "high": DENY},
    "planner": {"normal": EXECUTE, "elevated": CONFIRM, "high": CONFIRM},
    "trigger": {"normal": EXECUTE, "elevated": EXECUTE, "high": DENY},
    "proactive": {"normal": EXECUTE, "elevated": DENY, "high": DENY},
    "operator": {"normal": EXECUTE, "elevated": EXECUTE, "high": EXECUTE},
}


@dataclass
class AuthorityConfig:
    exclude: dict[str, list[str]] = field(default_factory=dict)  # 来源 → 不许它用的能力 id（deploy 配）
    motion_budget: int = 12  # 慢脑针对一个任务连续发的运动步数上限，超了要重新确认（数值待实测）


@dataclass(frozen=True)
class Decision:
    verdict: str   # execute / confirm / deny
    reason: str = ""


class Authority(Component):
    """按来源和风险等级查表：执行、先确认或拒绝。不是安全层，本体安全在 runtime。"""

    name = "authority"

    def __init__(self, catalog: Catalog, config: AuthorityConfig | None = None) -> None:
        self.catalog = catalog
        self.config = config or AuthorityConfig()

    def check(self, source: str, cap: Capability) -> Decision:
        if cap.id in self.config.exclude.get(source, []):
            return Decision(DENY, f"{cap.title}不允许由{_SOURCE_NAMES.get(source, source)}发起")
        verdict = _TABLE.get(source, {}).get(cap.risk, DENY)
        if source == "proactive" and cap.motion and cap.standard_id not in _IN_PLACE:
            verdict = DENY  # 主动行为只做不动的和原地动作，不走动
        if verdict == DENY:
            return Decision(DENY, f"{cap.title}风险等级 {cap.risk}，{_SOURCE_NAMES.get(source, source)}不能发起")
        return Decision(verdict)

    def over_budget(self, done_motion_steps: int, new_motion_steps: int) -> bool:
        return done_motion_steps + new_motion_steps > self.config.motion_budget

    def can_confirm_locally(self, cap: Capability) -> bool:
        """Only an explicitly configured, exact phrase may request local confirmation."""
        return (cap.motion and cap.risk in ("normal", "elevated")
                and cap.id not in self.config.exclude.get("fast", []))


_SOURCE_NAMES = {
    "fast": "快脑",
    "planner": "慢脑",
    "trigger": "条件任务",
    "proactive": "主动行为",
    "operator": "操作员",
}
_IN_PLACE = {"gesture.wave", "perception.look_around", "posture.stand", "posture.sit", "posture.lie_down"}
