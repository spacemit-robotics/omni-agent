"""判断服务的客户端（`contracts/judge`）：核心连判断服务，问几道题，拿回带概率的答案。

可选。没配、没连上、超时、`busy`、`not_ready`、断开，一律按"没有答案"处理（ADR-0004 快脑补充）：
快脑退回只用规则和关键字/语法，不因为等不到答案就执行、也不因为等不到就停下。

接上之后它是快脑的主路径（ADR-0004 补充 2026-10-23）：问"要做什么"，它选中哪个能力就执行哪个，
语法只负责从句子里抽数值。它答"以上都不是"就交慢脑；答"停下"就停。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from robot_brain.component import Component
from robot_brain.envelope import MAX_LINE, Connection, RemoteError, Unknown

if TYPE_CHECKING:
    from robot_brain.arbiter.inbox import Inbox

log = logging.getLogger(__name__)

CONTRACT = "judge/1"


@dataclass(frozen=True)
class Verdict:
    """一道题的回答：选中哪个、选中的那个自己有多大把握。"""

    choice: str         # 选中的标签（快脑给的选项之一，含"停下"和"以上都不是"）
    picked: float       # 选中的标签自己的概率


@dataclass
class JudgeConfig:
    socket: str = ""                       # 空 = 不接判断服务，快脑只用规则和语法
    timeout_s: float = 1.0                 # 一句话最多等多久；超了按没有答案（初值，接 Intent 实测后调）
    reconnect_s: float = 1.0
    intent_threshold: float = 0.5          # 选中的能力自己的概率至少这么高才采信


class JudgeLink(Component):
    """和判断服务的连接。判断服务挂了，核心照常跑：快脑退回语法。"""

    name = "judge_link"

    def __init__(self, inbox: Inbox | None = None, config: JudgeConfig | None = None) -> None:
        self.inbox = inbox
        self.config = config or JudgeConfig()
        self.conn: Connection | None = None
        self.online = False
        self.state: dict[str, Any] = {}
        self._task: asyncio.Task[None] | None = None

    @property
    def configured(self) -> bool:
        return bool(self.config.socket)

    @property
    def max_options(self) -> int:
        """判断服务声明的一道题最多几个选项（`limits.max_options`），不知道就按契约的默认上限。"""
        limits = self.state.get("limits")
        value = limits.get("max_options") if isinstance(limits, dict) else None
        return value if isinstance(value, int) and value > 1 else 64

    async def start(self) -> None:
        if not self.configured:
            return
        self._task = asyncio.create_task(self._maintain())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        if self.conn is not None:
            self.conn.writer.close()

    async def _maintain(self) -> None:
        reported = False
        while True:
            try:
                reader, writer = await asyncio.open_unix_connection(self.config.socket, limit=MAX_LINE + 1)
            except OSError as e:
                if not reported:
                    log.warning("连不上判断服务 %s，快脑暂时只使用规则和语法：%s", self.config.socket, e)
                    reported = True
                await asyncio.sleep(self.config.reconnect_s)
                continue
            conn = Connection(reader, writer, on_event=self._on_event, on_hello=self._on_hello, id_prefix="judge")
            self.conn = conn
            try:
                if self.inbox is not None:
                    self.inbox.put("judge.link", {"up": True})
                await conn.run()
            finally:
                if self.online or not reported:
                    log.warning("判断服务断开，快脑暂时只使用规则和语法")
                    reported = True
                self.conn, self.online, self.state = None, False, {}
                if self.inbox is not None:
                    self.inbox.put("judge.link", {"up": False})
            await asyncio.sleep(self.config.reconnect_s)

    async def _on_hello(self, data: dict[str, Any]) -> None:
        state = data.get("state") if isinstance(data, dict) else None
        if not isinstance(state, dict):
            state = {}
        if state.get("contract") != CONTRACT:
            log.error("判断服务的契约是 %r，不是 %s：断开", state.get("contract"), CONTRACT)
            if self.conn is not None:
                self.conn.writer.close()
            return
        self.online = True
        self.state = state
        log.info("连上判断服务：%s（model_id=%s, ready=%s）",
                 state.get("engine"), state.get("model_id"), state.get("ready"))

    async def _on_event(self, name: str, data: dict[str, Any]) -> None:
        """J-1：`ready` 变了判断服务推 `state.changed`（完整状态）。先报没就绪、加载完再推就绪的实现靠这个，
        不用等重连。"""
        if name != "state.changed" or not self.online:
            return
        was = self.ready
        self.state = {**self.state, **data}
        if self.ready != was:
            log.info("判断服务%s", "就绪了" if self.ready else "暂时没就绪，快脑先只用规则和语法")

    @property
    def ready(self) -> bool:
        return self.online and bool(self.state.get("ready"))

    async def ask(self, context: Any, questions: dict[str, Any]) -> dict[str, Any] | None:
        """问几道题。拿不到答案（没连、没就绪、超时、忙、断开、出错）返回 None，不抛异常。"""
        conn = self.conn
        if conn is None or not self.ready:
            return None
        try:
            data = await conn.cmd("ask", {"context": context, "questions": questions}, self.config.timeout_s)
        except RemoteError as e:
            log.info("判断服务拒绝了：%s", e.reply.code)
            return None
        except Unknown as e:
            log.info("判断服务没有答案：%s", type(e).__name__)
            return None
        answers = data.get("answers")
        return answers if isinstance(answers, dict) else None

    async def choose(self, text: str, criteria: dict[str, str], *, now: str = "") -> Verdict | None:
        """问"用户要机器人做什么"。criteria 是选项（标签 → 说明，有序），标签由快脑按 `deploy` 给。

        只问一道题。原来还有一道"是不是要现在做动作"（`act_now`）当门，去掉了：90 句实测
        它当不了门。题目带说明时闲聊也打高分（非动作句中位 0.94，门限 0.8 误动作只从 15 句降到
        13 句）；不带说明时有区分度，但门限 0.5 挡掉 9 句本来对的动作句，只少了 8 句误动作。
        两道题还要 175 ms，一道 92 ms。归不归快脑管，由规则、语法认出的白名单外说法、选项里的
        "以上都不是"三样说。

        `now` 是机器人此刻的状态（例如"机器人正坐着。"），由调用方从本体状态拼；不知道就不说。
        判断服务没有状态，只知道这里告诉它的：原来写死的"机器人正在原地站着"在狗坐着、走着时
        是错的上下文，说错不如不说。

        返回 `Verdict`；拿不到答案返回 None（和"答案是 none"不同：前者退回语法，后者交慢脑）。
        """
        questions = {
            "intent": {"type": "choice", "instructions": "用户让机器人做什么？", "criteria": criteria},
        }
        context = f"用户说：{text}" + (f"。{now}" if now else "")
        answers = await self.ask(context, questions)
        if answers is None:
            return None
        intent = answers.get("intent") or {}
        choice = intent.get("choice")
        if not isinstance(choice, str) or choice not in criteria:
            return None
        probabilities = intent.get("probabilities")
        picked = probabilities.get(choice) if isinstance(probabilities, dict) else None
        return Verdict(choice, float(picked) if isinstance(picked, (int, float)) else 0.0)
