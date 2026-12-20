"""慢脑的会话日志：只追加的 JSONL，每行一条事件，写入后落盘。见 ADR-0007 第 2 条。

模型看到的上下文都从这里推出来（context.py）；原文永远留着，摘要和清理只追加新事件、不改旧行。
任务状态不在这里，以核心为准。

事件类型：
- round.start / round.end：一轮规划的开始和结束
- user：给模型的输入（原话、通知、提醒），content 是文字或图片块
- snapshot：运行时快照
- assistant：模型输出（文字、推理、工具调用）
- tool.start：工具调用已转发给核心（先记再发）
- tool.result：工具调用的结果
- retire：把某条旧内容换成占位（本地清理）
- summary：从会话开头到 upto 的内容由这段摘要代替（双缓冲换入）

内存里只留推上下文还要用的事件：摘要换入后，被它覆盖的旧事件从内存里去掉（文件里还在）。
文件超过上限时，启动时把旧文件改名存档，新文件只写还要用的事件，seq 接着原来的编号。
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# 补结果的措辞参考 DeepSeek Harness（MIT）的 session repair。
NOT_STARTED = "这次工具调用没有发给核心，没有执行。如果还需要，可以重新调用。"
OUTCOME_UNKNOWN = ("这次工具调用已经发给核心，但没有收到结果，结果未知。只读的查询可以直接重试；"
                   "会让机器人动或改变状态的，先用 query 核实当前状态，或者问用户，不要盲目重试。")
ABORTED = "这一轮规划被取消，这次工具调用没有执行。"


@dataclass
class Entry:
    seq: int
    type: str
    data: dict[str, Any]
    time: float = field(default_factory=time.time)

    def line(self) -> str:
        return json.dumps({"seq": self.seq, "type": self.type, "time": self.time, "data": self.data},
                          ensure_ascii=False, separators=(",", ":"))


# 摘要覆盖之后仍要留在内存里的事件：每种只留最新一条
_KEEP_LATEST = ("snapshot", "round.start", "round.end")


class SessionLog:
    """一个会话一个文件。append 返回新事件；entries 是内存里还要用的事件。"""

    def __init__(self, path: Path, *, max_file_bytes: int = 64 << 20) -> None:
        self.path = path
        self.max_file_bytes = max_file_bytes
        self.entries: list[Entry] = []
        self._last_seq = 0
        self._file = None

    def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            self._load()
            if self.path.stat().st_size > self.max_file_bytes:
                self._roll()
        self._file = open(self.path, "a", encoding="utf-8")
        self.recover()

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None

    def _load(self) -> None:
        good = 0
        with open(self.path, "rb") as f:
            for raw in f:
                try:
                    if not raw.endswith(b"\n"):
                        raise ValueError("没有换行")
                    obj = json.loads(raw)
                except ValueError:
                    break  # 写到一半的最后一行
                entry = Entry(obj["seq"], obj["type"], obj["data"], obj.get("time", 0.0))
                self.entries.append(entry)
                self._last_seq = entry.seq
                good += len(raw)
                if entry.type == "summary":
                    self.prune(entry.data["upto"])
        if good < self.path.stat().st_size:  # 截掉坏的尾巴，否则之后追加的行会接在它后面
            log.warning("会话日志 %s 末尾有不完整的内容，从字节 %d 截断", self.path, good)
            with open(self.path, "r+b") as f:
                f.truncate(good)

    def _roll(self) -> None:
        archive = self.path.with_name(f"{self.path.stem}.{time.strftime('%Y%m%d-%H%M%S')}{self.path.suffix}")
        self.path.rename(archive)
        with open(self.path, "w", encoding="utf-8") as f:
            for e in self.entries:
                f.write(e.line() + "\n")
            f.flush()
            os.fsync(f.fileno())

    def prune(self, upto: int) -> None:
        """摘要覆盖到 upto 之后：内存里去掉被覆盖的事件，只留每种控制事件的最新一条。"""
        latest = {}
        for e in self.entries:
            if e.seq <= upto and e.type in _KEEP_LATEST:
                latest[e.type] = e.seq
        keep = set(latest.values())
        self.entries = [e for e in self.entries if e.seq > upto or e.seq in keep]

    @property
    def next_seq(self) -> int:
        return self._last_seq + 1

    def append(self, type_: str, data: dict[str, Any], *, sync: bool = True) -> Entry:
        """写一条事件。sync=False 时只写不落盘，调用方写完一批后调 sync()。"""
        entry = Entry(self.next_seq, type_, data)
        self.entries.append(entry)
        self._last_seq = entry.seq
        if self._file is not None:
            self._file.write(entry.line() + "\n")
            if sync:
                self.sync()
        return entry

    def sync(self) -> None:
        if self._file is not None:
            self._file.flush()
            os.fsync(self._file.fileno())

    # ---- 查询 ----

    def open_calls(self) -> list[tuple[dict[str, Any], bool]]:
        """模型发起了、还没有结果的工具调用：(调用, 是否已转发)。"""
        results = {e.data["call_id"] for e in self.entries if e.type == "tool.result"}
        started = {e.data["call_id"] for e in self.entries if e.type == "tool.start"}
        out = []
        for e in self.entries:
            if e.type == "assistant":
                for call in e.data.get("tool_calls", []):
                    if call["id"] not in results:
                        out.append((call, call["id"] in started))
        return out

    def active_round(self) -> dict[str, Any] | None:
        for e in reversed(self.entries):
            if e.type == "round.end":
                return None
            if e.type == "round.start":
                return e.data
        return None

    # ---- 恢复 ----

    def close_open_calls(self, *, aborted: bool) -> None:
        """给没有结果的调用补结果：保证下一次请求前每个调用都有且只有一个结果。"""
        for call, started in self.open_calls():
            text = ABORTED if aborted and not started else (OUTCOME_UNKNOWN if started else NOT_STARTED)
            self.append("tool.result", {"call_id": call["id"], "content": text, "is_error": True,
                                        "synthetic": True})

    def recover(self) -> None:
        """进程上次没正常收尾：补齐调用结果，关掉没结束的一轮（核心重连后会重新给 plan）。"""
        self.close_open_calls(aborted=False)
        current = self.active_round()
        if current is not None:
            self.append("round.end", {"task_id": current["task_id"], "plan_id": current["plan_id"],
                                      "reason": "interrupted"})
