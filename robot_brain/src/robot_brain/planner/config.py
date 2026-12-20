"""brain-planner 的配置：启动器从 deploy 的 TOML 生成的 JSON（ADR-0006 第 5 条、ADR-0007 第 11 条）。

只暴露 deploy 需要的：
- robot（来自 [robot]）：机器人档案，进系统提示词；
- model（[planner.model]）：模型和它的属性（窗口、输出上限、能否看图）、按用途的厂商字段、超时；
- limits（[planner.limits]）：每轮的时长、步数、唤醒次数，眼睛查询的超时；
- skills（[[planner.skills]]，可选）：技能，一件事在这个现场的固定做法，进系统提示词；
- context（[planner.context]，可选）：上下文预算和画面，回放实测后定，一般不改；
- socket / state_dir：启动器按 ADR-0006 的固定位置填。
其余参数（摘要退避、重复提醒次数等）是实现细节，留在各模块的 *Config 里，不暴露。

上下文预算按模型窗口推算：硬上限不超过 窗口 − 输出上限 − 余量；没写的按默认值并随窗口缩小。
配置不合法（字段不认识、类型不对、预算放不下）启动前就报错。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from robot_brain.planner.context import estimate_text
from robot_brain.planner.prompt import system_prompt
from robot_brain.planner.tools import openai_tools
from robot_brain.settings import build

DEFAULT_SOFT = 48_000    # ADR-0007 第 8 条的初值
DEFAULT_HARD = 64_000
DEFAULT_RETAIN = 16_000
FIXED_BUDGET = 8_000     # 系统提示词 + 工具定义
MIN_ROOM = 16_000        # 窗口扣掉输出上限和余量后，至少要留这么多给上下文


@dataclass(frozen=True)
class Profile:
    """[robot]：机器人档案，进系统提示词。大脑里不写机器人专用文案。

    [robot] 是几个进程共用的段，启动器只把这里的字段交给慢脑。"""

    name: str
    body: str = ""      # 形态、尺寸，例如"四足机器狗，长约 70 厘米"
    persona: str = ""   # 人设和说话风格
    language: str = "中文"
    wake_word: str = ""  # 语音前端的唤醒词：慢脑据此告诉用户怎么叫它；不写就不提
    max_reply_sentences: int = 2  # 普通语音回答的篇幅提示，不裁剪安全确认或动作回执
    max_reply_chars: int = 40


@dataclass(frozen=True)
class Skill:
    """[[planner.skills]]：技能，一件事在这个现场的固定做法，进系统提示词（ADR-0007 补充 2026-12-15）。

    用户说的事对得上 when，慢脑就照 steps 做，用户不用每次把流程说一遍。它只是提示词里的一段话：能用的还是
    能力目录里那些，每一步照常过仲裁和限权。现场的地名、顺序写在 deploy 的配置里，大脑里不写。"""

    name: str    # 叫什么，例如"找会议室"
    when: str    # 什么时候用：用户会怎么说
    steps: str   # 做法：一步一行，用现场的地名和能力目录里的能力来写


@dataclass
class ModelConfig:
    """deploy 的 [planner.model]。窗口、输出上限、能否看图是模型的属性，按厂商文档填。"""

    base_url: str
    model: str
    context_window: int               # 上下文窗口（输入 + 输出）
    max_output_tokens: int = 8192     # 每次请求的输出上限（含推理），不超过厂商允许的最大值
    vision: bool = False              # 能不能直接看图；不能时看图走核心的眼睛查询
    api_key_env: str = "LLM_API_KEY"  # key 本身放设备上，不进配置文件
    connect_timeout_s: float = 10.0
    first_byte_timeout_s: float = (
        8.0  # 请求发出去这么久还没有任何回音（连接、握手、等响应头都算）就算这次没成，换一条新连接重试。
    )
    # 正常不到 2 s；留着的连接断在半路时没有人会回，原来要等满 idle_timeout_s
    idle_timeout_s: float = 60.0      # 流式输出停顿超过这么久算超时
    call_timeout_s: float = 180.0     # 一次调用的总时长
    give_up_after_s: float = 30.0     # 一次提问从第一次尝试算起过了这么久还没成，就不再重试：人在等，宁可早点说没办成
    keep_warm_s: float = 15.0         # 每隔这么久在同一条连接上发一次小请求把它留住，提问时不用再查域名、握手；0 不做。
                                      # DeepSeek 那边空着的连接 30 s 还在、60 s 已经关了
    # 按用途追加到请求体的厂商字段（例如思考档位）：{"planning": {...}, "summary": {...}}
    extra: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class Limits:
    """[planner.limits]：每轮上限。会导航的机器人一轮要更长。"""

    max_round_s: float = 600.0     # 每轮总时长，含等动作结果
    max_steps: int = 40            # 每轮最多调几次模型
    max_wakes: int = 30            # 每轮被通知唤醒的次数
    query_timeout_s: float = 30.0  # 眼睛查询走本机还是远端，差别很大


@dataclass
class ContextTuning:
    """[planner.context]：可选。预算不写（None）就按模型窗口推算。"""

    soft_tokens: int | None = None
    hard_tokens: int | None = None
    retain_tokens: int | None = None
    keep_frames: int = 3
    keep_tool_results: int = 6
    reasoning_passback: bool = True
    retire_reasoning: bool = False
    image_max_side: int = 1024
    image_quality: int = 80
    image_detail: str = "low"


@dataclass
class PlannerConfig:
    robot: Profile
    model: ModelConfig
    limits: Limits = field(default_factory=Limits)
    context: ContextTuning = field(default_factory=ContextTuning)
    skills: list[Skill] = field(default_factory=list)
    socket: str = "/run/omni-agent/planner.sock"
    state_dir: str = "/var/lib/omni-agent/planner"
    text_only: bool = False


@dataclass(frozen=True)
class Budgets:
    soft: int
    hard: int
    retain: int
    ceiling: int  # 窗口 − 输出上限 − 余量


def budgets(model: ModelConfig, ctx: ContextTuning) -> Budgets:
    """推算上下文预算。余量取窗口的 5%（至少 1024），吸收 token 估算的误差。"""
    margin = max(1024, model.context_window // 20)
    ceiling = model.context_window - model.max_output_tokens - margin
    if ceiling < MIN_ROOM:
        raise ValueError(f"model.context_window {model.context_window} 扣掉 max_output_tokens "
                         f"{model.max_output_tokens} 和余量 {margin} 后只剩 {ceiling}，至少要 {MIN_ROOM}")
    hard = ctx.hard_tokens if ctx.hard_tokens is not None else min(DEFAULT_HARD, ceiling)
    if hard > ceiling:
        raise ValueError(f"context.hard_tokens {hard} 超过模型放得下的 {ceiling}（窗口 − 输出上限 − 余量）")
    soft = ctx.soft_tokens if ctx.soft_tokens is not None else min(DEFAULT_SOFT, hard * 3 // 4)
    retain = ctx.retain_tokens if ctx.retain_tokens is not None else min(DEFAULT_RETAIN, soft // 3)
    if not 0 < retain < soft < hard:
        raise ValueError(f"要求 0 < retain_tokens < soft_tokens < hard_tokens，现在是 {retain} / {soft} / {hard}")
    return Budgets(soft, hard, retain, ceiling)


# ---- 校验 ----

def _positive(where: str, value: float) -> None:
    if value <= 0:
        raise ValueError(f"{where} 必须大于 0，现在是 {value}")


def validate(config: PlannerConfig) -> Budgets:
    m, lim, ctx = config.model, config.limits, config.context
    for where, value in [("robot.name", config.robot.name), ("model.base_url", m.base_url), ("model.model", m.model)]:
        if not value.strip():
            raise ValueError(f"{where} 要填")
    for where, value in [("robot.max_reply_sentences", config.robot.max_reply_sentences),
                         ("robot.max_reply_chars", config.robot.max_reply_chars),
                         ("model.context_window", m.context_window), ("model.max_output_tokens", m.max_output_tokens),
                         ("model.connect_timeout_s", m.connect_timeout_s), ("model.idle_timeout_s", m.idle_timeout_s),
                         ("model.first_byte_timeout_s", m.first_byte_timeout_s),
                         ("model.give_up_after_s", m.give_up_after_s),
                         ("model.call_timeout_s", m.call_timeout_s), ("limits.max_round_s", lim.max_round_s),
                         ("limits.max_steps", lim.max_steps), ("limits.max_wakes", lim.max_wakes),
                         ("limits.query_timeout_s", lim.query_timeout_s), ("context.keep_frames", ctx.keep_frames),
                         ("context.image_max_side", ctx.image_max_side)]:
        _positive(where, value)
    if not 0 <= m.keep_warm_s <= 300:
        raise ValueError(f"model.keep_warm_s 应该在 0–300（0 是不保活），现在是 {m.keep_warm_s}")
    if not 1 <= ctx.image_quality <= 95:
        raise ValueError(f"context.image_quality 应该在 1–95，现在是 {ctx.image_quality}")
    if ctx.image_detail not in ("low", "high", "auto"):
        raise ValueError(f"context.image_detail 只能是 low / high / auto，现在是 {ctx.image_detail}")
    if ctx.keep_tool_results < 0:
        raise ValueError("context.keep_tool_results 不能小于 0")
    for i, skill in enumerate(config.skills):
        for name in ("name", "when", "steps"):
            if not getattr(skill, name).strip():
                raise ValueError(f"skills[{i}].{name} 要填")
    names = [s.name.strip() for s in config.skills]
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        raise ValueError(f"skills 里有重名的技能：{'、'.join(twice)}")
    fixed = (estimate_text(system_prompt(config.robot, config.skills, text_only=config.text_only))
             + estimate_text(json.dumps(openai_tools(), ensure_ascii=False)))
    if fixed > FIXED_BUDGET:
        what = "机器人档案和技能合起来太长" if config.skills else "机器人档案太长"
        raise ValueError(f"系统提示词加工具定义约 {int(fixed)} token，超过固定部分预算 {FIXED_BUDGET}：{what}")
    return budgets(m, ctx)


def load_config(raw: dict[str, Any]) -> PlannerConfig:
    config = build(PlannerConfig, raw, "planner")
    validate(config)
    return config
