"""从会话日志推出模型看到的消息。见 ADR-0007 第 6、7、8 条。

布局：[系统提示词][历史……]，工具定义另由 tools.py 给，两者都固定不变。
历史里：
- summary 事件之前（含）的内容由一条摘要消息代替；最新的一份快照始终保留（能力目录在里面）；
- retire 事件把某条旧内容换成占位（工具结果、图片、推理、被取代的快照）；
- 工具结果里带的画面，放在这一组工具结果之后的一条用户消息里（Chat Completions 的 tool 消息只能是文字）；
- 非正常结束的一轮（取消、被取代、中断）留一句说明；
- 相邻的用户消息合并成一条（有的厂商不接受连续的同角色消息）。
"""

from __future__ import annotations

import base64
import json
import logging
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from robot_brain.planner.log import OUTCOME_UNKNOWN, Entry

log = logging.getLogger(__name__)

SNAPSHOT_HEAD = "【当前状态快照】取代之前所有快照，以这份为准。"
INTERRUPTED = "……（被打断，没有说出口）"

# 一轮非正常结束时给模型的说明；正常结束（done、对话结束）不说明
ROUND_END_NOTES = {
    "canceled": "被取消",
    "superseded": "被新的输入取代",
    "stale": "在核心那边已经结束",
    "interrupted": "因慢脑重启中断",
    "shutdown": "因慢脑停止中断",
    "core_lost": "因和核心断开中断",
}

# 不进模型上下文的控制事件
_CONTROL = {"round.start", "tool.start", "retire", "summary"}


def round_end_text(data: dict[str, Any]) -> str | None:
    reason = data.get("reason", "")
    if reason in ROUND_END_NOTES:
        return f"【上一轮规划{ROUND_END_NOTES[reason]}】没做完的事以最新状态快照为准。"
    if reason.startswith("auto:") and reason != "auto:succeeded":
        return f"【上一轮规划已由系统结束：{data.get('note') or reason}】"
    return None


def snapshot_text(snapshot: dict[str, Any]) -> str:
    return SNAPSHOT_HEAD + "\n" + json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))


def summary_text(data: dict[str, Any]) -> str:
    """摘要消息。开头写明摘要截到哪一轮（摘要事件的 as_of / round_open），免得模型把当时的状态当成现在的。"""
    task = data.get("as_of")
    if task is None:
        when = "以下是早先对话的整理"
    elif data.get("round_open"):
        when = f"以下是早先对话的整理，截到任务 {task} 进行到一半，这一轮后面的经过在下面的原文里"
    else:
        when = f"以下是到任务 {task} 结束为止的早先对话的整理"
    return (f"【对话摘要】{when}。之后的事以下面的原文和最新状态快照为准；当作已知背景，不要复述，也不要提到摘要。"
            f"\n<summary>\n{data['text']}\n</summary>")


# ---- token 估算 ----

def _is_cjk(ch: str) -> bool:
    o = ord(ch)
    return 0x2E80 <= o <= 0x9FFF or 0xF900 <= o <= 0xFAFF or 0xFF00 <= o <= 0xFFEF


def estimate_text(text: str) -> float:
    """粗估：中日韩字符一个算 1，其他字符 4 个算 1。实际用量由 calibrate 校准。"""
    cjk = sum(1 for ch in text if _is_cjk(ch))
    return cjk + (len(text) - cjk) / 4


def estimate_messages(messages: Iterable[dict[str, Any]], image_tokens: int) -> float:
    total = 0.0
    for m in messages:
        total += 4
        content = m.get("content")
        if isinstance(content, str):
            total += estimate_text(content)
        elif isinstance(content, list):
            for part in content:
                if part.get("type") == "text":
                    total += estimate_text(part["text"])
                else:
                    total += image_tokens
        if m.get("reasoning_content"):
            total += estimate_text(m["reasoning_content"])
        for call in m.get("tool_calls") or []:
            total += estimate_text(call["function"]["name"]) + estimate_text(call["function"]["arguments"]) + 4
    return total


# ---- 图片 ----

ImageLoader = Callable[[dict[str, Any]], "str | None"]


def file_image_loader(max_side: int = 1024, quality: int = 80, max_bytes: int = 4 << 20,
                      cache_size: int = 16) -> ImageLoader:
    """读本机文件引用，缩小后转成 base64 data URL。没有 Pillow 时只接受本来就够小的 JPEG / PNG。

    每步都要重组上下文：按 (路径, 修改时间, 大小) 缓存编码结果，同一帧不重复缩图编码。
    """
    try:
        from PIL import Image  # 带编译扩展，按 ADR-0006 第 7 条随发布物带
    except ImportError:
        Image = None
    cache: OrderedDict[tuple[str, int, int], str] = OrderedDict()

    def load(ref: dict[str, Any]) -> str | None:
        if ref.get("kind") != "file":
            return None
        path = Path(ref.get("path", ""))
        try:
            st = path.stat()
        except OSError as e:
            log.warning("读不了画面 %s：%s", path, e)
            return None
        key = (str(path), st.st_mtime_ns, st.st_size)
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
        try:
            if Image is not None:
                import io
                with Image.open(path) as im:
                    im = im.convert("RGB")
                    im.thumbnail((max_side, max_side))
                    buf = io.BytesIO()
                    im.save(buf, "JPEG", quality=quality)
                data, mime = buf.getvalue(), "image/jpeg"
            else:
                data = path.read_bytes()
                mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
        except OSError as e:
            log.warning("读不了画面 %s：%s", path, e)
            return None
        if len(data) > max_bytes:
            return None
        url = f"data:{mime};base64,{base64.b64encode(data).decode()}"
        cache[key] = url
        if len(cache) > cache_size:
            cache.popitem(last=False)
        return url

    return load


# ---- 投影 ----

@dataclass
class ContextConfig:
    reasoning_passback: bool = True   # 推理内容回传（旧系统实测回传更快）
    vision: bool = False              # 慢脑模型能不能看图
    image_detail: str = "low"
    image_tokens: int = 1000          # 估算用；实际以模型报回的用量校准


class ContextBuilder:
    def __init__(self, system: str, config: ContextConfig, load_image: ImageLoader | None = None, *,
                 fixed_tokens: float = 0.0) -> None:
        self.system = system
        self.config = config
        self.load_image = load_image or file_image_loader()
        self.fixed_tokens = fixed_tokens  # 消息以外每次都带的部分（工具定义）的估算
        self.calibration = 1.0  # 实际用量 / 估算，每次模型调用后更新

    # 摘要和清理状态
    @staticmethod
    def summary_state(entries: list[Entry]) -> tuple[int, str | None]:
        """最近一次摘要：(覆盖到的 seq, 摘要正文)。没有摘要为 (0, None)。"""
        e = ContextBuilder.summary_entry(entries)
        return (e.data["upto"], e.data["text"]) if e is not None else (0, None)

    @staticmethod
    def summary_entry(entries: list[Entry]) -> Entry | None:
        return next((e for e in reversed(entries) if e.type == "summary"), None)

    @staticmethod
    def retired(entries: list[Entry]) -> dict[tuple[int, str], str]:
        """(seq, 内容类型) → 占位文字。"""
        out: dict[tuple[int, str], str] = {}
        for e in entries:
            if e.type == "retire":
                out[(e.data["seq"], e.data["what"])] = e.data["placeholder"]
        return out

    def visible(self, entries: list[Entry]) -> list[Entry]:
        """摘要之后、模型看得到的事件（不含控制事件）。"""
        upto, _ = self.summary_state(entries)
        return [e for e in entries if e.seq > upto and e.type not in _CONTROL]

    @staticmethod
    def latest_snapshot(entries: list[Entry]) -> Entry | None:
        return next((e for e in reversed(entries) if e.type == "snapshot"), None)

    def _image_part(self, ref: dict[str, Any], desc: str, render: bool) -> dict[str, Any]:
        if self.config.vision and not render:  # 只估算：不读文件，按 image_tokens 计
            return {"type": "image_url", "image_url": {"url": "", "detail": self.config.image_detail}}
        url = self.load_image(ref) if self.config.vision else None
        if url is None:
            return {"type": "text", "text": f"[画面 {ref.get('path') or ref.get('url')}：{desc or '未加载'}]"}
        return {"type": "image_url", "image_url": {"url": url, "detail": self.config.image_detail}}

    def _user_content(self, e: Entry, retired: dict[tuple[int, str], str], render: bool) -> str | list[dict[str, Any]]:
        parts: list[dict[str, Any]] = []
        for i, block in enumerate(e.data["content"]):
            if block["type"] == "text":
                parts.append({"type": "text", "text": block["text"]})
            else:
                placeholder = retired.get((e.seq, f"image:{i}"))
                if placeholder is not None:
                    parts.append({"type": "text", "text": placeholder})
                else:
                    parts.append(self._image_part(block["ref"], block.get("desc", ""), render))
        if all(p["type"] == "text" for p in parts):
            return "\n".join(p["text"] for p in parts)
        return parts

    def build(self, entries: list[Entry], *, extra: list[dict[str, Any]] | None = None,
              render: bool = True) -> list[dict[str, Any]]:
        """完整请求消息：系统提示词 + 摘要 + 可见历史（+ extra，例如摘要指令）。render=False 时不读图片，只用于估算。"""
        retired = self.retired(entries)
        summary = self.summary_entry(entries)
        upto = summary.data["upto"] if summary is not None else 0
        latest = self.latest_snapshot(entries)
        messages: list[dict[str, Any]] = [{"role": "system", "content": self.system}]
        if summary is not None:
            messages.append({"role": "user", "content": summary_text(summary.data)})
        if latest is not None and latest.seq <= upto:  # 最新快照被摘要覆盖了：仍然要给
            _append_user(messages, snapshot_text(latest.data["snapshot"]))
        pending_images: list[dict[str, Any]] = []
        awaiting: list[str] = []   # 上一条带工具调用的模型输出里还没出结果的调用
        deferred: list[str | list[dict[str, Any]]] = []

        def flush() -> None:
            if pending_images:
                _append_user(messages, [{"type": "text", "text": "上面工具结果里的画面："}, *pending_images])
                pending_images.clear()
            for content in deferred:
                _append_user(messages, content)
            deferred.clear()

        def user(content: str | list[dict[str, Any]]) -> None:
            # 日志是事实来源、会持久化：万一有用户消息落在调用和结果之间，推迟到结果之后，保证请求合法
            if awaiting:
                deferred.append(content)
            else:
                flush()
                _append_user(messages, content)

        for e in self.visible(entries):
            if e.type == "user":
                user(self._user_content(e, retired, render))
            elif e.type == "snapshot":
                if e is latest or (e.seq, "snapshot") not in retired:
                    user(snapshot_text(e.data["snapshot"]))
            elif e.type == "round.end":
                note = round_end_text(e.data)
                if note:
                    user(note)
            elif e.type == "assistant":
                for call_id in awaiting:  # 正常不会发生：恢复时已补齐结果
                    messages.append({"role": "tool", "tool_call_id": call_id, "content": OUTCOME_UNKNOWN})
                awaiting.clear()
                flush()
                msg = self._assistant_msg(e, retired)
                awaiting.extend(c["id"] for c in e.data.get("tool_calls") or [])
                if msg["content"] or msg.get("tool_calls"):
                    messages.append(msg)
            elif e.type == "tool.result":
                call_id = e.data["call_id"]
                if call_id not in awaiting:  # 孤立或重复的结果：不发
                    continue
                awaiting.remove(call_id)
                messages.append(self._tool_msg(e, retired))
                for ref in self._tool_images(e, retired):
                    pending_images.append(self._image_part(ref, "", render))
                if not awaiting:
                    flush()
        flush()
        for m in extra or []:
            if m["role"] == "user":
                _append_user(messages, m["content"])
            else:
                messages.append(m)
        return messages

    def _assistant_msg(self, e: Entry, retired: dict[tuple[int, str], str]) -> dict[str, Any]:
        text = e.data.get("text") or ""
        if text and e.data.get("interrupted"):
            text += INTERRUPTED
        msg: dict[str, Any] = {"role": "assistant", "content": text}
        calls = e.data.get("tool_calls") or []
        if calls:
            msg["tool_calls"] = [{"id": c["id"], "type": "function",
                                  "function": {"name": c["name"], "arguments": c["arguments"]}} for c in calls]
        reasoning = e.data.get("reasoning")
        if reasoning and self.config.reasoning_passback and (e.seq, "reasoning") not in retired:
            msg["reasoning_content"] = reasoning
        return msg

    @staticmethod
    def _tool_msg(e: Entry, retired: dict[tuple[int, str], str]) -> dict[str, Any]:
        content = retired.get((e.seq, "tool_result"), e.data["content"])
        return {"role": "tool", "tool_call_id": e.data["call_id"], "content": content}

    @staticmethod
    def _tool_images(e: Entry, retired: dict[tuple[int, str], str]) -> list[dict[str, Any]]:
        if (e.seq, "tool_result") in retired or (e.seq, "tool_images") in retired:
            return []
        return list(e.data.get("images") or [])

    def entry_tokens(self, e: Entry, retired: dict[tuple[int, str], str]) -> float:
        """单条事件放进上下文大约占多少（未校准）。选摘要切点用。"""
        img = self.config.image_tokens
        if e.type == "user":
            msg = {"role": "user", "content": self._user_content(e, retired, render=False)}
        elif e.type == "snapshot":
            if (e.seq, "snapshot") in retired:
                return 0.0
            msg = {"role": "user", "content": snapshot_text(e.data["snapshot"])}
        elif e.type == "round.end":
            note = round_end_text(e.data)
            if not note:
                return 0.0
            msg = {"role": "user", "content": note}
        elif e.type == "assistant":
            msg = self._assistant_msg(e, retired)
        elif e.type == "tool.result":
            return estimate_messages([self._tool_msg(e, retired)], img) + img * len(self._tool_images(e, retired))
        else:
            return 0.0
        return estimate_messages([msg], img)

    def measure(self, entries: list[Entry]) -> int:
        """当前上下文的估计 token 数（已按实际用量校准）。"""
        est = estimate_messages(self.build(entries, render=False), self.config.image_tokens) + self.fixed_tokens
        return int(est * self.calibration)

    def calibrate(self, messages: list[dict[str, Any]], prompt_tokens: int) -> None:
        est = estimate_messages(messages, self.config.image_tokens) + self.fixed_tokens
        if est > 0 and prompt_tokens > 0:
            self.calibration = min(3.0, max(0.5, prompt_tokens / est))


def _parts(content: str | list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"type": "text", "text": content}] if isinstance(content, str) else list(content)


def _append_user(messages: list[dict[str, Any]], content: str | list[dict[str, Any]]) -> None:
    """追加用户消息；上一条也是用户消息就合并进去。"""
    last = messages[-1] if len(messages) > 1 else None
    if last is None or last["role"] != "user":
        messages.append({"role": "user", "content": content})
    elif isinstance(last["content"], str) and isinstance(content, str):
        last["content"] = last["content"] + "\n\n" + content
    else:
        last["content"] = _parts(last["content"]) + _parts(content)
