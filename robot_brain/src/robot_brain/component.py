"""组件生命周期和进程运行：按组装顺序启动，收到 SIGINT / SIGTERM 后倒序停止。"""

from __future__ import annotations

import asyncio
import logging
import signal
from collections.abc import Sequence

log = logging.getLogger(__name__)


class Component:
    """大脑里的一个模块。start 按组装顺序调，stop 倒序调。"""

    name = "component"

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass


async def run(components: Sequence[Component], stop: asyncio.Event) -> None:
    """依次启动，等 stop 被置位，再把已启动的倒序停下。

    某个组件停止出错也继续停后面的：执行器取消动作、本体连接关闭不能因为别的组件出错被跳过。
    """
    started: list[Component] = []
    try:
        for c in components:
            log.info("启动 %s", c.name)
            await c.start()
            started.append(c)
        await stop.wait()
    finally:
        for c in reversed(started):
            log.info("停止 %s", c.name)
            try:
                await c.stop()
            except Exception:
                log.exception("停止 %s 出错，继续停后面的", c.name)


async def serve(components: Sequence[Component]) -> None:
    """进程入口用：装好信号处理再 run。"""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await run(components, stop)
