"""brain-planner 进程：慢脑，只提议，不碰机器人。见 ADR-0004「慢脑接口」、ADR-0007。

进程入口在 __main__.py；核心一侧连慢脑的客户端在 link.py。
组成：会话日志（log）→ 上下文（context）→ 压缩（compaction）→ 工具循环（harness）→ 服务端（server）；
deploy 给的配置见 config.py，这里把它换成各模块的内部配置。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from robot_brain.component import Component
from robot_brain.planner.compaction import CompactionConfig, Compactor
from robot_brain.planner.config import PlannerConfig, load_config, validate
from robot_brain.planner.context import ContextBuilder, ContextConfig, estimate_text, file_image_loader
from robot_brain.planner.harness import Harness, HarnessConfig
from robot_brain.planner.log import SessionLog
from robot_brain.planner.model import Model, OpenAIChatModel
from robot_brain.planner.prompt import system_prompt
from robot_brain.planner.server import CoreSide, LinkConfig, PlannerServer
from robot_brain.planner.tools import openai_tools

__all__ = ["Planner", "PlannerConfig", "load_config"]

log = logging.getLogger(__name__)


class Planner(Component):
    """调云端 LLM / VLM，一步一步提议；每步都经核心的仲裁器和限权。"""

    name = "planner"

    def __init__(self, config: PlannerConfig, *, model: Model | None = None) -> None:
        self.config = config
        self.model = model or OpenAIChatModel(config.model)
        self.log: SessionLog | None = None
        self.harness: Harness | None = None
        self.server: PlannerServer | None = None

    async def start(self) -> None:
        c = self.config
        m, lim, tune = c.model, c.limits, c.context
        b = validate(c)
        log.info("上下文预算：软 %d、硬 %d、保留 %d（窗口 %d、输出上限 %d）",
                 b.soft, b.hard, b.retain, m.context_window, m.max_output_tokens)
        self.log = SessionLog(Path(c.state_dir) / "session.jsonl")
        self.log.open()
        tools = openai_tools()
        ctx = ContextBuilder(system_prompt(c.robot, c.skills, text_only=c.text_only),
                             ContextConfig(reasoning_passback=tune.reasoning_passback, vision=m.vision,
                                           image_detail=tune.image_detail),
                             file_image_loader(max_side=tune.image_max_side, quality=tune.image_quality),
                             fixed_tokens=estimate_text(json.dumps(tools, ensure_ascii=False)))
        compactor = Compactor(self.log, ctx, self.model, tools,
                              CompactionConfig(soft_tokens=b.soft, hard_tokens=b.hard, retain_tokens=b.retain,
                                               keep_tool_results=tune.keep_tool_results, keep_frames=tune.keep_frames,
                                               retire_reasoning=tune.retire_reasoning))
        link = CoreSide(LinkConfig(query_timeout_s=lim.query_timeout_s))
        self.harness = Harness(self.log, ctx, compactor, self.model, link,
                               HarnessConfig(max_steps=lim.max_steps, max_round_s=lim.max_round_s,
                                             max_wakes=lim.max_wakes),
                               model_name=m.model)
        self.server = PlannerServer(self.harness, link, Path(c.socket))
        await self.server.start()
        warm = getattr(self.model, "start", None)   # 先把到厂商的连接建好、留住：第一句话不用等查域名
        if warm is not None:
            await warm()

    async def stop(self) -> None:
        if self.harness is not None:
            await self.harness.close()
        if self.server is not None:
            await self.server.stop()
        close = getattr(self.model, "close", None)
        if close is not None:
            await close()
        if self.log is not None:
            self.log.close()
