"""不能动的原因：文本给日志和慢脑看，可以带 runtime 的代码；类别给核心自己开口时挑用户听得懂的话（Lines.blocked_*）。"""

from __future__ import annotations

LINK = "link"              # 和本体没连上、连接状况未知
LATCH = "latch"            # 急停锁存，要操作员解锁
OWNER = "owner"            # 控制权没交给大脑（例如遥控在手）
READY = "ready"            # 还没拿到租约、本体自己说不能动
HEARING = "hearing"        # 听不到唤醒，没法随时叫停
UNRESOLVED = "unresolved"  # 有动作的结果还不清楚


class Blocker(str):
    """一条不能动的原因。就是字符串（拼接、比较、进 JSON 都照旧），多带一个类别。"""

    kind: str

    def __new__(cls, kind: str, text: str) -> Blocker:
        self = super().__new__(cls, text)
        self.kind = kind
        return self
