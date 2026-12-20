"""任务 id、动作 key 用的启动标记。"""

from __future__ import annotations

import secrets
import string


def boot_tag() -> str:
    """每次启动随机的短标记，放进任务 id 和动作 key：核心重启后不和 runtime、慢脑记着的旧 id 撞上。"""
    return "".join(secrets.choice(string.ascii_lowercase) for _ in range(5))
