"""运维记录：本地 JSONL。见 ADR-0004「运维」。"""

from __future__ import annotations

from robot_brain.component import Component


class Ops(Component):
    """运维记录、启动前校验、只读状态。"""

    name = "ops"

    def preflight(self) -> list[str]:
        """启动前校验：停止源、唤醒、相机归属、MCP 白名单。返回不通过的原因；还没实现。"""
        return []
