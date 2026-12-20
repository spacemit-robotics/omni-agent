"""双缓冲上下文压缩。见 ADR-0007 第 8 条。

主循环从不等摘要：
- 本地清理（同步，毫秒级，不调模型）：旧工具结果换回执、旧图换占位，硬上限时连推理一起清；
- 后台摘要（异步）：摘要最旧的一段，好了先预热缓存，再在步边界换入；
- 到硬上限摘要还没好：更激进地清理，仍超就丢最旧的原文。

摘要请求是"当前上下文的前缀 + 末尾追加摘要指令"，命中前缀缓存（做法参考 DeepSeek Harness，MIT）。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from robot_brain.planner.context import ContextBuilder, estimate_messages
from robot_brain.planner.log import Entry, SessionLog
from robot_brain.planner.model import Model, ModelError

log = logging.getLogger(__name__)

# 摘要的分节：(标题, 写什么, 只在切在一轮中间时才要)。切在一轮结束处时没有进行中的事，也没有下一步，
# 写了反而会在之后过时。
_SECTIONS = [
    ("用户和目标", "谁说的、要做什么；原话要紧时照抄", False),
    ("环境和物体", "看到了什么、在哪里、什么时候、信息来源（用户说的 / 看到的 / 系统报的）", False),
    ("做过的动作和结果", "动作 key、能力、结果、核验结论（已核实 / 未核实 / 被否定）、失败原因", False),
    ("进行中的事", "截到这里还没结束的动作（动作 key）、还在等的回答", True),
    ("用户的纠正和约束", "用户纠正过什么，提过什么要求和偏好", False),
    ("下一步", "截到这里接下来要做的一件事；没有写\"（无）\"", True),
    ("关键事实", "后面会用到的 id、地名、数字、时间", False),
]


def summary_instruction(max_chars: int, round_open: bool) -> str:
    sections = "\n".join(f"## {title}\n- {what}" for title, what, open_only in _SECTIONS if round_open or not open_only)
    return f"""\
请把上面的对话整理成一份摘要，让接手的模型不丢关键信息地继续。
严格按下面的结构输出，每节用简短的要点；没有内容写"（无）"，不要省略任何一节：
{sections}

规则：
- 用中文；动作 key、能力 id、地名、数字原样保留。
- 上面如果已经有【对话摘要】，把仍然成立的内容合并进来，去掉过时的，不要照抄。
- 不写之后还会变的汇总和状态（累计的距离、次数，机器人现在在哪、什么姿态、电量）：\
做过的动作逐条写在「做过的动作和结果」里，当前状态以状态快照为准。
- 只输出摘要正文，不要调用工具，不要提到"摘要"或"整理"这件事。
- 控制在 {max_chars} 字以内。"""


DROPPED_NOTE = "（之后又有一段较早的对话因为太长被丢弃，没有整理进来；需要时用 query 查记忆。）"


@dataclass
class CompactionConfig:
    soft_tokens: int = 48_000      # 超过：本地清理，仍超就后台摘要
    hard_tokens: int = 64_000      # 超过：不等摘要，激进清理，仍超丢最旧原文
    retain_tokens: int = 16_000    # 摘要时末尾原样保留的量
    min_span_tokens: int = 2_000   # 要摘要的段太小就不摘
    keep_tool_results: int = 6     # 软清理保留最近几条工具结果原文
    keep_frames: int = 3           # 软清理保留最近几帧画面
    retire_reasoning: bool = False # 软清理时是否清掉已结束轮次的推理（待实测，默认不清）
    summary_max_chars: int = 3000  # 摘要的输出额度用模型的输出上限（含推理），不另设
    retry_base_s: float = 5.0
    retry_max_s: float = 60.0
    max_failures: int = 5          # 连续失败这么多次就不再摘要，直到硬上限丢弃旧段后重新计数


@dataclass
class _Ready:
    base_upto: int   # 开始时已有摘要覆盖到哪
    upto: int
    text: str
    mark: dict[str, Any]  # 截到哪一轮、那一轮结束没有（见 Compactor._mark）


def _receipt(text: str, seq: int) -> str:
    head = text if len(text) <= 120 else text[:120] + "…"
    return f"{head}（已省略，原文在会话日志 seq {seq}）"


class Compactor:
    def __init__(self, log_: SessionLog, ctx: ContextBuilder, model: Model, tools: list[dict[str, Any]],
                 config: CompactionConfig, *, pinned_from: Callable[[], int | None] = lambda: None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.log = log_
        self.ctx = ctx
        self.model = model
        self.tools = tools
        self.config = config
        self.pinned_from = pinned_from   # 最早一条必须原样保留的事件 seq（还在等结果的动作、问题）
        self.clock = clock
        self.on_change: Callable[[], Awaitable[None]] | None = None  # 后台摘要开始、结束时调用
        self.job: asyncio.Task[None] | None = None
        self.ready: _Ready | None = None
        self.failures = 0
        self.next_try = 0.0
        self.stats = {"summaries": 0, "failures": 0, "drops": 0, "retired": 0}

    # ---- 主循环每步调用：都不阻塞 ----

    def before_step(self) -> None:
        """每次请求模型前：换入已就绪的摘要；能看图时只留最近几帧；超软阈值就清理并按需启动后台摘要；
        超硬阈值就强制压下来。"""
        self.swap_if_ready()
        if self.ctx.config.vision:  # ADR-0007 第 7 条：更早的画面主动换成占位，不等到超阈值
            self._retire(self._old_frames(self.ctx.retired(self.log.entries), self.ctx.visible(self.log.entries),
                                          self.config.keep_frames))
        if self.ctx.measure(self.log.entries) <= self.config.soft_tokens:
            return
        self.cleanup(hard=False)
        tokens = self.ctx.measure(self.log.entries)
        if tokens > self.config.soft_tokens:
            self.maybe_start()
        if tokens > self.config.hard_tokens:
            self.force_under_hard()

    def on_overflow(self) -> None:
        """模型报上下文超长：说明估算偏小或模型窗口比配置的小。按当前估算压掉一截，保证重试的请求确实变短。"""
        current = self.ctx.measure(self.log.entries)
        self.force_under_hard(target=int(min(self.config.hard_tokens * 0.75, current * 0.6)))

    # ---- 本地清理 ----

    def cleanup(self, *, hard: bool) -> int:
        cfg = self.config
        retired = self.ctx.retired(self.log.entries)
        visible = self.ctx.visible(self.log.entries)
        pinned = self.pinned_from()
        todo: list[dict[str, Any]] = []

        results = [e for e in visible if e.type == "tool.result"]
        keep = 2 if hard else cfg.keep_tool_results
        for e in results[:-keep] if keep else results:
            if pinned is not None and e.seq >= pinned:
                continue
            if (e.seq, "tool_result") not in retired and len(e.data["content"]) > 160:
                todo.append({"seq": e.seq, "what": "tool_result", "placeholder": _receipt(e.data["content"], e.seq)})

        latest = self.ctx.latest_snapshot(self.log.entries)
        for e in visible:  # 被取代的快照：直接去掉
            if e.type == "snapshot" and e is not latest and (e.seq, "snapshot") not in retired:
                todo.append({"seq": e.seq, "what": "snapshot", "placeholder": ""})

        todo += self._old_frames(retired, visible, 1 if hard else cfg.keep_frames)

        if hard or cfg.retire_reasoning:
            current = self.log.active_round()
            start = next((e.seq for e in reversed(self.log.entries) if e.type == "round.start"), None)
            for e in visible:
                if e.type == "assistant" and e.data.get("reasoning") and (e.seq, "reasoning") not in retired:
                    if current is None or (start is not None and e.seq < start):
                        todo.append({"seq": e.seq, "what": "reasoning", "placeholder": ""})

        return self._retire(todo)

    @staticmethod
    def _old_frames(retired: dict[tuple[int, str], str], visible: list[Entry], keep: int) -> list[dict[str, Any]]:
        """除最近 keep 帧以外、还没换成占位的画面。"""
        frames: list[tuple[int, str, str]] = []  # (seq, what, desc)
        for e in visible:
            if e.type == "user":
                for i, block in enumerate(e.data["content"]):
                    if block["type"] == "image" and (e.seq, f"image:{i}") not in retired:
                        frames.append((e.seq, f"image:{i}", block.get("desc", "")))
            elif e.type == "tool.result" and e.data.get("images") and (e.seq, "tool_images") not in retired:
                frames.append((e.seq, "tool_images", ""))
        old = frames[:-keep] if keep else frames
        return [{"seq": seq, "what": what, "placeholder": f"[较早的画面已省略{('：' + desc) if desc else ''}]"}
                for seq, what, desc in old]

    def _retire(self, todo: list[dict[str, Any]]) -> int:
        for item in todo:
            self.log.append("retire", item, sync=False)
        if todo:
            self.log.sync()  # 一批只落盘一次
        self.stats["retired"] += len(todo)
        return len(todo)

    # ---- 选段 ----

    def choose_cut(self, keep_tokens: float) -> int | None:
        """返回要摘掉的最后一条事件的 seq；切点不拆开工具调用和结果，不切进还在等结果的部分。"""
        visible = self.ctx.visible(self.log.entries)
        if len(visible) < 2:
            return None
        retired = self.ctx.retired(self.log.entries)
        kept = 0.0
        cut = len(visible)
        scale = self.ctx.calibration  # 和阈值一样用校准后的量
        while cut > 0 and kept < keep_tokens:
            cut -= 1
            kept += self.ctx.entry_tokens(visible[cut], retired) * scale
        # 配平：保留段里的工具结果，它的调用也必须在保留段里
        call_at = {c["id"]: i for i, e in enumerate(visible) if e.type == "assistant"
                   for c in e.data.get("tool_calls") or []}
        changed = True
        while changed and cut > 0:
            changed = False
            for e in visible[cut:]:
                if e.type == "tool.result":
                    i = call_at.get(e.data["call_id"])
                    if i is not None and i < cut:
                        cut, changed = i, True
                        break
        pinned = self.pinned_from()
        if pinned is not None:
            while cut > 0 and visible[cut - 1].seq >= pinned:
                cut -= 1
        if cut <= 0:
            return None
        return visible[cut - 1].seq

    # ---- 后台摘要 ----

    def maybe_start(self) -> None:
        if self.job is not None or self.ready is not None or self.clock() < self.next_try:
            return
        if self.failures >= self.config.max_failures:
            return
        upto = self.choose_cut(self.config.retain_tokens)
        if upto is None:
            return
        base_upto, _ = self.ctx.summary_state(self.log.entries)
        # 优先切在一轮结束处（ADR-0007 第 8 条补充）：往前退到最近的 round.end。
        # 退完要摘的太少（单独一轮就很长）才切在这一轮中间。
        cuts = [upto]
        end = next((e.seq for e in reversed(self.ctx.visible(self.log.entries))
                    if e.type == "round.end" and e.seq <= upto), None)
        if end is not None and end < upto:
            cuts.insert(0, end)
        for cut in cuts:
            prefix = self._prefix(cut)
            span_tokens = estimate_messages(self.ctx.build(prefix, render=False)[1:], self.ctx.config.image_tokens)
            if span_tokens * self.ctx.calibration >= self.config.min_span_tokens:
                self.job = asyncio.create_task(self._summarize(prefix, base_upto, cut, self._mark(cut)))
                return

    def _prefix(self, upto: int) -> list[Entry]:
        """前缀：截到 upto 的内容，加上全部清理和摘要事件（它们的 seq 可能在 upto 之后，但作用于更早的内容）。
        最新快照放在末尾：前面被取代的旧快照才会和当前上下文一样被隐去，请求仍是当前上下文的前缀。"""
        latest = self.ctx.latest_snapshot(self.log.entries)
        prefix = [e for e in self.log.entries if e.seq <= upto or e.type in ("retire", "summary")]
        if latest is not None and latest.seq > upto:
            prefix.append(latest)
        return prefix

    def _mark(self, upto: int) -> dict[str, Any]:
        """摘要截到哪一轮、那一轮结束没有。写进摘要事件，摘要消息开头据此写明时间点。"""
        start = next((e for e in reversed(self.log.entries) if e.type == "round.start" and e.seq <= upto), None)
        if start is None:
            return {}
        ended = any(e.type == "round.end" and start.seq < e.seq <= upto for e in self.log.entries)
        return {"as_of": start.data.get("task_id"), "round_open": not ended}

    @property
    def summarizing(self) -> bool:
        return self.job is not None

    async def _changed(self) -> None:
        if self.on_change is not None:
            try:
                await self.on_change()
            except Exception as e:
                log.debug("推摘要状态失败：%s", e)

    async def _summarize(self, prefix: list[Entry], base_upto: int, upto: int, mark: dict[str, Any]) -> None:
        cfg = self.config
        started = self.clock()
        try:
            await self._changed()
            instruction = {"role": "user",
                           "content": summary_instruction(cfg.summary_max_chars, mark.get("round_open", True))}
            messages = self.ctx.build(prefix, extra=[instruction])
            replaced = estimate_messages(messages[1:-1], self.ctx.config.image_tokens)
            out = await self.model.complete(messages, tools=self.tools, purpose="summary")
            text = out.text.strip()
            if out.tool_calls or out.finish_reason == "length" or not text:
                raise ModelError(
                    "fatal", f"摘要不可用：finish={out.finish_reason} 工具调用={len(out.tool_calls)} 长度={len(text)}"
                )
            if len(text) > cfg.summary_max_chars * 1.5 or estimate_messages(
                    [{"role": "user", "content": text}], 0) >= replaced:
                raise ModelError("fatal", f"摘要太长：{len(text)} 字")
            await self._prewarm({"upto": upto, "text": text, **mark})
            self.ready = _Ready(base_upto, upto, text, mark)
            self.failures = 0
            log.info("后台摘要好了：覆盖到 seq %d，%d 字，用时 %.1f s", upto, len(text), self.clock() - started)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.failures += 1
            self.stats["failures"] += 1
            self.next_try = self.clock() + min(cfg.retry_max_s, cfg.retry_base_s * 2 ** (self.failures - 1))
            log.warning("后台摘要失败（第 %d 次），继续用完整历史：%s", self.failures, e)
        finally:
            self.job = None
            await self._changed()

    async def _prewarm(self, summary: dict[str, Any]) -> None:
        """用换入后的上下文发一个只要 1 个 token 的请求，把新前缀写进缓存。失败不影响换入。

        主循环可能正在转发工具调用：从第一个还没有结果的调用起不放进来，免得请求以没配上结果的调用结尾。
        """
        entries = self.log.entries
        open_ids = {call["id"] for call, _ in self.log.open_calls()}
        stop = next((e.seq for e in entries if e.type == "assistant"
                     and any(c["id"] in open_ids for c in e.data.get("tool_calls") or [])), None)
        if stop is not None:
            entries = [e for e in entries if e.seq < stop or e.type in ("retire", "summary")]
        virtual = [*entries, Entry(self.log.next_seq, "summary", summary)]
        try:
            await self.model.complete(self.ctx.build(virtual), tools=self.tools, purpose="prewarm", max_tokens=1)
        except Exception as e:
            log.info("预热没成功（不影响换入）：%s", e)

    def swap_if_ready(self) -> bool:
        ready, self.ready = self.ready, None
        if ready is None:
            return False
        current_upto, _ = self.ctx.summary_state(self.log.entries)
        if current_upto != ready.base_upto:  # 期间被硬上限丢弃过，这份摘要的基础已经变了
            return False
        self.log.append("summary", {"upto": ready.upto, "text": ready.text, **ready.mark})
        self.log.prune(ready.upto)
        self.stats["summaries"] += 1
        return True

    # ---- 硬上限 ----

    def force_under_hard(self, target: int | None = None) -> None:
        target = target or self.config.hard_tokens
        if self.ctx.measure(self.log.entries) <= target:
            return
        self.cleanup(hard=True)
        if self.ctx.measure(self.log.entries) <= target:
            return
        upto = self.choose_cut(min(self.config.retain_tokens, target // 2))
        if upto is None:
            log.error("上下文超过硬上限，但没有能丢的段（都在等结果）")
            return
        _, previous = self.ctx.summary_state(self.log.entries)
        text = (previous + "\n" if previous else "") + DROPPED_NOTE
        self.log.append("summary", {"upto": upto, "text": text, "lossy": True, **self._mark(upto)})
        self.log.prune(upto)
        self.stats["drops"] += 1
        self.failures = 0
        log.warning("上下文超过硬上限、摘要没好：丢弃到 seq %d", upto)

    async def close(self) -> None:
        if self.job is not None:
            self.job.cancel()
            try:
                await self.job
            except (asyncio.CancelledError, Exception):
                pass
