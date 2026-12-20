"""任务记录（用户任务和条件任务）、条件评估与主动行为。见 ADR-0004「任务记录」「条件任务与主动行为」、ADR-0008。

谁做了什么只记在这里（ADR-0008 第 2 条）：每次变化都给记忆写一条（records）并存一份快照（tasks 表），
重启后还在。慢脑会话里没有的事（快脑做的、被核心取代或打断的）由调用方标 tell，随下一次 plan 带给慢脑。
条件任务排在 v0.8。
"""

from __future__ import annotations

import dataclasses
import itertools
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from robot_brain.component import Component
from robot_brain.ids import boot_tag

if TYPE_CHECKING:
    from robot_brain.arbiter.inbox import Inbox
    from robot_brain.memory import Memory

ACTIVE, INTERRUPTED = "active", "interrupted"
COMPLETED, FAILED, ABANDONED, SUPERSEDED, UNKNOWN = "completed", "failed", "abandoned", "superseded", "unknown"
FINAL = {COMPLETED, FAILED, ABANDONED, SUPERSEDED, UNKNOWN}
STEP_FINAL = {"succeeded", "failed", "canceled"}


@dataclass
class Step:
    action_key: str
    capability_id: str
    args: dict[str, Any]
    motion: bool
    call_id: str | None = None   # 慢脑那次 propose 的 call_id
    plan_id: str | None = None
    state: str = "pending"       # pending / running / succeeded / failed / canceled
    code: str | None = None
    verdict: str | None = None   # verified / unverified / contradicted / failed
    effects: list[dict[str, Any]] = field(default_factory=list)
    message: str = ""
    started: bool = False        # 提交给了执行器那一步（没开始就被取消的不算）
    title: str = ""              # 能力名（描述符的 title），给记忆按关键词查
    look: bool = False           # 慢脑要的：这一步做成以后替它朝前看一眼（propose 的 look）
    look_near: str | None = None  # 慢脑要的：这一步的路上路过这个地名时替它看一眼，不停（propose 的 look_near）

    @property
    def ended(self) -> bool:
        return self.state in STEP_FINAL


@dataclass
class Task:
    task_id: str
    source: str                  # planner / fast / trigger / operator
    utterance: dict[str, Any] | None
    state: str = ACTIVE
    unverified: bool = False     # 完成但有未核实的效果
    plan_id: str | None = None   # 当前一轮规划
    plans: int = 0
    steps: dict[str, Step] = field(default_factory=dict)
    said: bool = False           # 这个任务里有没有对用户说过话
    said_round: str | None = None  # 最近一次说话是在哪一轮（plan_id）
    budget_base: int = 0         # 运动步数预算从第几步起算：超预算后用户同意继续，就从当时的步数重新算
    note: str = ""
    started: float = field(default_factory=time.time)
    ended_at: float | None = None

    @property
    def ended(self) -> bool:
        return self.state in FINAL

    def pending(self) -> list[Step]:
        return [s for s in self.steps.values() if not s.ended]

    def motion_steps(self) -> int:
        """算预算的运动步数：开始了的和还在排队的；没开始就被取消的不算。"""
        return sum(1 for s in self.steps.values() if s.motion and (s.started or s.state == "pending"))


class TaskError(Exception):
    """不合法的状态转换。"""


class Tasks(Component):
    """记录所有任务的状态和步骤，供仲裁器恢复、慢脑取上下文、执行器重启对账；条件到了投进收件箱。不做决策。

    memory 为 None 时只记在内存里（单元测试）。
    """

    name = "tasks"

    def __init__(self, memory: Memory | None, inbox: Inbox, *, tag: str | None = None) -> None:
        self.memory = memory
        self.inbox = inbox
        self.tag = tag or boot_tag()
        self._ids = itertools.count(1)
        self.tasks: dict[str, Task] = {}
        self.by_key: dict[str, Task] = {}

    def new(self, source: str, utterance: dict[str, Any] | None = None) -> Task:
        task = Task(f"t{next(self._ids)}-{self.tag}", source, utterance)
        self.tasks[task.task_id] = task
        self._record(task, "task", tell=False, state=ACTIVE, **({"utterance": utterance} if utterance else {}))
        return task

    def get(self, task_id: str) -> Task | None:
        return self.tasks.get(task_id)

    def next_plan(self, task: Task) -> str:
        self._live(task)
        task.plans += 1
        task.plan_id = f"p{task.plans}"
        self._save(task)
        return task.plan_id

    def add_step(self, task: Task, step: Step, *, tell: bool = False) -> None:
        """tell：慢脑不知道这一步（快脑做的）。任务里第一件要告诉慢脑的事带上引发它的原话。"""
        self._live(task)
        if step.action_key in self.by_key:
            raise TaskError(f"动作 key {step.action_key} 已经记在任务 {self.by_key[step.action_key].task_id} 里")
        first = tell and not task.steps
        task.steps[step.action_key] = step
        self.by_key[step.action_key] = task
        extra = {"utterance": task.utterance} if first and task.utterance else {}
        self._record(task, "action", tell=tell, action_key=step.action_key, capability_id=step.capability_id,
                     title=step.title, args=step.args, **extra)

    def step_state(self, key: str, state: str, *, tell: bool = False, **result: Any) -> Step:
        """tell：慢脑不会经通知收到这个结果（那一轮已经不在了，或者是快脑的任务）。只有结束时记一条。"""
        task = self.by_key.get(key)
        if task is None:
            raise TaskError(f"动作 {key} 不属于任何任务")
        step = task.steps[key]
        if step.ended:
            raise TaskError(f"动作 {key} 已经结束（{step.state}）")
        step.state = state
        for name, value in result.items():
            setattr(step, name, value)
        if step.ended:
            outcome = {k: getattr(step, k) for k in ("code", "verdict", "message") if getattr(step, k)}
            if step.effects:
                outcome["effects"] = step.effects
            self._record(task, "action", tell=tell, action_key=key, capability_id=step.capability_id,
                         title=step.title, state=state, **outcome)
        else:
            self._save(task)
        return step

    def judge_done(self, task: Task, outcome: str, keys: list[str]) -> tuple[str | None, str]:
        """慢脑的 done 只是申请，按任务记录第 5 条定终态。返回 (status, 拒绝原因)，status 为 None 表示拒绝。"""
        if task.ended:
            return None, f"任务 {task.task_id} 已经结束（{task.state}）"
        pending = task.pending()
        if pending:
            return None, f"还有动作没结束：{', '.join(s.action_key for s in pending)}"
        if outcome == "succeeded":
            if task.steps and not keys:
                return None, "做过动作的任务要列出所依据的动作 key"
            unverified = False
            for key in keys:
                step = task.steps.get(key)
                if step is None:
                    return None, f"动作 {key} 不属于这个任务"
                if step.state != "succeeded":
                    return None, f"动作 {key} 没有成功（{step.state}）"
                if step.verdict == "contradicted" or any(e.get("verdict") == "contradicted" for e in step.effects):
                    return None, f"动作 {key} 的效果被测量否定"
                if step.verdict != "verified":
                    unverified = True
            return ("completed_unverified" if unverified else "completed"), ""
        if outcome in ("failed", "abandoned"):
            return outcome, ""
        return None, f"不认识的结论 {outcome}"

    def finish(self, task: Task, state: str, *, unverified: bool = False, note: str = "", tell: bool = False) -> None:
        """tell：慢脑不知道（被核心取代、打断）。告诉它的话是「任务 <id> <note>」。"""
        if task.ended:
            raise TaskError(f"任务 {task.task_id} 已经结束（{task.state}），不能再标 {state}")
        if state not in FINAL:
            raise TaskError(f"{state} 不是终态")
        task.state, task.unverified, task.note, task.ended_at = state, unverified, note, time.time()
        self._changed(task, tell, note)

    def interrupt(self, task: Task, *, note: str = "", tell: bool = False) -> None:
        self._live(task)
        task.state = INTERRUPTED
        if note:
            task.note = note
        self._changed(task, tell, note)

    def resume(self, task: Task, message: str) -> None:
        """被打断、挂起的任务接着做（ADR-0004 补充 2026-11-05）：回到进行中，告诉慢脑哪些没做完。"""
        self._live(task)
        if task.state != INTERRUPTED:
            raise TaskError(f"任务 {task.task_id} 没被打断（{task.state}），不能接着做")
        task.state = ACTIVE
        self._record(task, "task", tell=True, state=ACTIVE, message=message)

    def remark(self, task: Task, message: str, *, utterance: dict[str, Any] | None = None) -> None:
        """状态没变、但慢脑要知道的事（例如这句话的规划被下一句取代）。"""
        self._record(task, "task", tell=True, message=message, **({"utterance": utterance} if utterance else {}))

    # ---- 记忆 ----

    def _changed(self, task: Task, tell: bool, note: str) -> None:
        data: dict[str, Any] = {"state": task.state}
        if task.unverified:
            data["unverified"] = True
        if note:
            data["message"] = f"任务 {task.task_id} {note}" if tell else note
        if task.utterance:
            data["utterance"] = task.utterance
        self._record(task, "task", tell=tell, **data)

    def _record(self, task: Task, kind: str, *, tell: bool, **data: Any) -> None:
        if self.memory is None:
            return
        self.memory.record(kind, {"kind": kind, "task_id": task.task_id, "source": task.source, **data},
                           source=task.source, task=task.task_id, planner=tell)
        self._save(task)

    def _save(self, task: Task) -> None:
        if self.memory is not None:
            self.memory.save_task(task.task_id, task.state, dataclasses.asdict(task))

    @staticmethod
    def _live(task: Task) -> None:
        if task.ended:
            raise TaskError(f"任务 {task.task_id} 已经结束（{task.state}）")
