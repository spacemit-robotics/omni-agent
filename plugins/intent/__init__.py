"""判断服务的 Intent 适配器：把 `spacemit_intent` 包成 `judge/1`（contracts/judge），给快脑用。

独立进程，大脑不 import `spacemit_intent`：

    python3 -m omni_agent.plugins.intent --socket /run/omni-agent/judge.sock --model-dir "$MODEL_DIR"
    python3 -m omni_agent.plugins.intent --check --model-dir ...

只做转换，不做决策：

- `context` → Intent 的 `state`（字符串原样；对象转成 JSON 文本）；
- `yes_no` ↔ Intent 的 `noul`；`choice` 原样转；`score` 的概率 Intent 给的是按下标作键的对象，转成列表；
- 引擎的 `action.act_probability` 和 `usage` 放进回复的 `x`，大脑不依赖。
- 题目怎么出、门限多少不归这里（ADR-0004 快脑一节的补充）。

串行：同一实例的 Intent 调用由引擎自己加锁，这里再加一层，保证回 `busy` 而不是无限排队。
启动时先预热一次（实测首次调用 5.5～6.6 s），预热完才报 `ready`。
"""

from __future__ import annotations

import argparse
import asyncio
import errno
import json
import logging
import os
import signal
import socket
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger("omni_agent.plugins.intent")

CONTRACT = "judge/1"
MAX_LINE = 1 << 20
MAX_BACKLOG = 2 * MAX_LINE   # 对方没读走的积压超过这么多就断开（信封 E-5）


@dataclass
class JudgeConfig:
    """来自 deploy 的 `[plugins.judge]` 段；引擎自己的参数另给。"""

    socket: str = "/run/omni-agent/judge.sock"
    model_dir: str = ""
    engine: str = "laya"
    threads: int = 4
    pad_multiple: int = 16
    model_id: str = ""
    max_queued: int = 4             # 同时在办的 ask 上限（正在答的 + 排队的），超了回 busy


class Engine(Protocol):
    """引擎的样子：call(请求 dict) → 回复 dict。真引擎和测试用的假引擎都长这样。"""

    def call(self, request: dict[str, Any]) -> dict[str, Any]: ...


class IntentAdapter:
    provider = "intent"

    def __init__(self, config: JudgeConfig) -> None:
        # SDK 在没有指定路径时会下载默认权重，现场使用的可能是微调模型。
        if not config.model_dir or not Path(config.model_dir).is_dir():
            raise ValueError("请用 --model-dir 指定本机已准备的 Intent 模型目录")
        if config.model_id:
            from spacemit_intent.models import verify_model

            verify_model(config.model_id, config.model_dir)
        config_type, engine_type = self.bindings()
        cfg = config_type.preset(config.engine)
        cfg.model_dir = config.model_dir
        cfg.num_threads = config.threads
        cfg.pad_multiple = config.pad_multiple
        self.engine = engine_type(cfg)
        self.limits = {"max_questions": 8, "max_options": 64, "max_request_bytes": 65536,
                       "question_types": ["choice", "score", "yes_no"]}

    @staticmethod
    def bindings():
        from spacemit_intent import IntentConfig, IntentEngine

        return IntentConfig, IntentEngine

    def call(self, request: dict[str, Any]) -> dict[str, Any]:
        return self.engine.call(request)


# ---- 题目的转换 ----

# 两边的叫法：判断服务的 yes_no 在 Intent 那边是 noul
_TO_ENGINE = {"yes_no": "noul"}
_FROM_ENGINE = {"noul": "yes_no"}


def _state(context: Any) -> str:
    if isinstance(context, str):
        return context
    return json.dumps(context, ensure_ascii=False)


def _question(q: dict[str, Any]) -> dict[str, Any]:
    """判断服务的题 → Intent 的题。"""
    kind = q.get("type")
    out: dict[str, Any] = {"type": _TO_ENGINE.get(kind, kind), "instructions": q["instructions"]}
    if "criteria" in q:
        out["criteria"] = q["criteria"]
    return out


def _answer(kind: str, a: dict[str, Any]) -> dict[str, Any]:
    """Intent 的答案 → 判断服务的答案。题号和顺序由调用方按请求排。"""
    got = _FROM_ENGINE.get(a.get("type"), a.get("type"))
    confidence = float(a.get("confidence", 0.0))
    if got == "yes_no":
        return {"type": "yes_no", "probability": float(a.get("noul", a.get("probability", 0.0))),
                "confidence": confidence}
    if got == "choice":
        probabilities = {str(k): float(v) for k, v in (a.get("probabilities") or {}).items()}
        return {"type": "choice", "choice": str(a.get("choice", "")), "probabilities": probabilities,
                "confidence": confidence}
    if got == "score":
        # Intent 的 score 概率是按下标作键的对象 {"0": p0, "1": p1, …}，顺序同 criteria；契约要列表
        raw = a.get("probabilities") or {}
        probabilities = [float(v) for v in (raw.values() if isinstance(raw, dict) else raw)]
        return {"type": "score", "score": float(a.get("score", 0.0)), "probabilities": probabilities,
                "confidence": confidence}
    raise ValueError(f"不认识的题型 {kind}")


def _x(reply: dict[str, Any]) -> dict[str, Any]:
    """引擎专用字段：act_probability 逐题、usage 整体。大脑不依赖。"""
    acts = {k: v.get("action") for k, v in (reply.get("answers") or {}).items() if v.get("action")}
    out: dict[str, Any] = {}
    if acts:
        out["act_probability"] = acts
    if reply.get("usage"):
        out["usage"] = reply["usage"]
    if reply.get("model"):
        out["model"] = reply["model"]
    return out


class JudgeService:
    """服务的业务：一条连接上的 hello / ask / status。不碰套接字。"""

    def __init__(self, engine: Engine, limits: dict[str, Any], config: JudgeConfig | None = None,
                 model: str = "") -> None:
        self.engine = engine
        self.limits = limits
        self.config = config or JudgeConfig()
        self.ready = True
        self.busy = 0                 # 在办的 ask 数（正在答的和排着队的）
        self._lock = asyncio.Lock()
        self.engine_name = getattr(engine, "provider", "intent")
        # 按实际加载的报：引擎回复里的模型名（预热时拿到）> 模型目录名 > 预设名
        self.model_name = model or Path(self.config.model_dir).name or self.config.engine

    def state(self) -> dict[str, Any]:
        state = {"contract": CONTRACT, "ready": self.ready, "engine": self.engine_name, "model": self.model_name,
                 "limits": self.limits}
        if self.engine_name == "intent" and self.config.model_id:
            state["model_id"] = self.config.model_id
        return state

    def ask(self, args: dict[str, Any]) -> dict[str, Any]:
        """同步：调用方已在事件循环外或串行执行。出错抛 ValueError（格式 / 越界）或别的异常（internal）。"""
        if not self.ready:
            raise NotReady()
        questions = args.get("questions")
        if not isinstance(questions, dict) or not questions:
            raise ValueError("questions 要是非空对象")
        if len(questions) > int(self.limits["max_questions"]):
            raise ValueError(f"题数超过 {self.limits['max_questions']}")
        for qid, q in questions.items():
            if not isinstance(q, dict) or not isinstance(q.get("instructions"), str):
                raise ValueError(f"题目 {qid} 缺少 instructions")
            if q.get("type") not in self.limits["question_types"]:
                raise Unsupported(q.get("type"))
            criteria = q.get("criteria")
            if q.get("type") in ("choice", "score"):
                if not criteria or len(criteria) < 2:
                    raise ValueError(f"题目 {qid} 的选项不足 2 个")
                if len(criteria) > int(self.limits["max_options"]):
                    raise ValueError(f"题目 {qid} 的选项超过 {self.limits['max_options']}")
        request = {"state": _state(args.get("context", "")),
                   "questions": {qid: _question(q) for qid, q in questions.items()}}
        raw = json.dumps(request, ensure_ascii=False).encode("utf-8")
        if len(raw) > int(self.limits["max_request_bytes"]):
            raise ValueError(f"请求超过 {self.limits['max_request_bytes']} 字节")
        started = time.monotonic()
        reply = self.engine.call(request)
        answers = reply.get("answers") or {}
        missing = [qid for qid in questions if qid not in answers]
        if missing:
            raise RuntimeError(f"引擎没答这几道题：{', '.join(missing)}")
        out = {qid: _answer(questions[qid]["type"], answers[qid]) for qid in questions}
        data: dict[str, Any] = {"answers": out, "latency_ms": round((time.monotonic() - started) * 1000, 1)}
        if x := _x(reply):
            data["x"] = x
        return data


class NotReady(Exception):
    pass


class Unsupported(Exception):
    def __init__(self, kind: Any) -> None:
        super().__init__(str(kind))
        self.kind = kind


# ---- 套接字上的信封（和 contracts/envelope 一样，这里自己实现，不依赖大脑的代码） ----


def _encode(msg: dict[str, Any]) -> bytes:
    return (json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


class Session:
    """一条连接。请求按到达顺序串行处理：引擎本身也是串行的。"""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, service: JudgeService) -> None:
        self.reader, self.writer, self.service = reader, writer, service
        self.seq = 0
        self._handling: set[asyncio.Task[None]] = set()

    async def run(self) -> None:
        try:
            await self.hello()
            while line := await self.reader.readline():
                if len(line) > MAX_LINE:
                    log.warning("消息超长，断开")
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    log.warning("不是 JSON：%r", line[:200])
                    continue
                if isinstance(msg, dict):
                    task = asyncio.create_task(self.dispatch(msg))  # 并发读，串行答；排队满了回 busy
                    self._handling.add(task)
                    task.add_done_callback(self._handling.discard)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self.writer.close()
            pending = list(self._handling)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    async def _write(self, msg: dict[str, Any]) -> None:
        """不等对方读走（E-5）：积压超过上限就断开，不在中途丢回复。"""
        if self.writer.is_closing():
            raise ConnectionError("连接已断开")
        self.writer.write(_encode(msg))
        backlog = self.writer.transport.get_write_buffer_size()
        if backlog > MAX_BACKLOG:
            log.warning("对方有 %d 字节没读走，超过上限，断开", backlog)
            self.writer.transport.abort()
            raise ConnectionError("积压超过上限，已断开")
        if backlog:  # 有没发出去的：让一下事件循环，好把它冲给对方；一口气写很多时不至于全堆在这边
            await asyncio.sleep(0)

    async def hello(self) -> None:
        await self._write({"v": 1, "type": "hello", "seq": self.seq, "stamp_ns": time.monotonic_ns(),
                           "clock_domain": "monotonic", "data": {"protocol": 1, "state": self.service.state()}})

    async def dispatch(self, msg: dict[str, Any]) -> None:
        if msg.get("type") != "cmd":
            return
        name, cid = str(msg.get("name", "")), msg.get("id", "")
        reply = await self.answer(name, msg.get("args") or {})
        try:
            await self._write({"v": 1, "type": "reply", "id": cid, "ok": reply[0], "code": reply[1],
                               "message": reply[2], "data": reply[3]})
        except ConnectionError:
            pass

    async def answer(self, name: str, args: dict[str, Any]) -> tuple[bool, str, str, dict[str, Any]]:
        service = self.service
        if name == "status":
            return True, "ok", "", service.state()
        if name != "ask":
            return False, "unsupported", f"不认识的指令 {name}", {}
        if service.busy >= service.config.max_queued:  # 在办的（含正在答的）到上限就回 busy，不无限排队
            return False, "busy", "排队满了", {}
        service.busy += 1
        try:
            async with service._lock:  # 串行；排队满了的在上一步就回 busy
                data = await asyncio.get_running_loop().run_in_executor(None, service.ask, args)
            return True, "ok", "", data
        except NotReady:
            return False, "not_ready", "模型还没加载好", {}
        except Unsupported as e:
            return False, "unsupported", f"题型 {e.kind} 不支持", {}
        except ValueError as e:
            return False, "bad_request", str(e), {}
        except Exception as e:  # 引擎内部错误：结果未知
            log.exception("ask 出错")
            return False, "internal", repr(e), {}
        finally:
            service.busy -= 1


async def serve(service: JudgeService, path: str, *, shutdown: asyncio.Event | None = None) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(target):
        previous = target.lstat()
        if not stat.S_ISSOCK(previous.st_mode) or previous.st_uid != os.geteuid():
            raise FileExistsError(path)
        with socket.socket(socket.AF_UNIX) as probe:
            probe.setblocking(False)
            if probe.connect_ex(path) != errno.ECONNREFUSED or not os.path.samestat(previous, target.lstat()):
                raise FileExistsError(path)
        target.unlink()
    # Since Python 3.12 Server.wait_closed() also waits for connected clients.
    # The core keeps a connection open until we close our end.
    clients: dict[asyncio.Task, asyncio.StreamWriter] = {}
    closing = False

    async def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if closing:
            writer.close()
            return
        task = asyncio.current_task()
        assert task is not None
        clients[task] = writer
        try:
            await Session(reader, writer, service).run()
        finally:
            clients.pop(task, None)

    # Bind explicitly. Passing a path to asyncio can unlink an existing listener.
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(path)
        bound = target.lstat()
        try:
            os.chmod(target, 0o600)
            server = await asyncio.start_unix_server(connected, sock=listener, limit=MAX_LINE + 1)
            log.info("判断服务在 %s", target)
            try:
                await (shutdown if shutdown is not None else asyncio.Event()).wait()
            finally:
                closing = True
                server.close()
                for task, writer in clients.items():
                    # Unread responses must not keep a stopped service alive.
                    writer.transport.abort()
                    task.cancel()
                if clients:
                    await asyncio.gather(*clients, return_exceptions=True)
                await server.wait_closed()
        finally:
            try:
                if os.path.samestat(bound, target.lstat()):
                    target.unlink()
            except FileNotFoundError:
                pass


async def _run(service: JudgeService) -> None:
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, shutdown.set)
    try:
        await serve(service, service.config.socket, shutdown=shutdown)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


def warm(engine: Engine) -> dict[str, Any]:
    """用一道本地判断题预热。引擎没有给出有效回答时不能报告就绪。"""
    reply = engine.call({"state": "用户说：往前走。",
                         "questions": {"warm": {"type": "noul", "instructions": "用户是不是要求现在做一个动作？"}}})
    answer = reply["answers"]["warm"]
    if answer.get("type") != "noul" or not 0 <= float(answer["noul"]) <= 1:
        raise ValueError("判断服务预热响应无效")
    return reply


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="omni_agent.plugins.intent", description="判断服务契约 judge/1")
    parser.add_argument("--socket", default=JudgeConfig.socket, help="监听地址（Unix 套接字）")
    parser.add_argument("--model-dir", required=True, help="本机模型目录")
    parser.add_argument("--model-id", default="", help="加载前按 SDK 清单逐文件校验本地模型")
    parser.add_argument("--engine", default=JudgeConfig.engine)
    parser.add_argument("--threads", type=int, default=JudgeConfig.threads)
    parser.add_argument("--pad-multiple", type=int, default=JudgeConfig.pad_multiple,
                        help="token 轴取整到该倍数；0 关闭（实测 16 时首包约 175 ms）")
    parser.add_argument("--check", action="store_true", help="只加载引擎、预热，然后退出")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s omni_agent.plugins.intent %(message)s")
    config = JudgeConfig(socket=args.socket, model_dir=args.model_dir, engine=args.engine,
                          threads=args.threads, pad_multiple=args.pad_multiple,
                          model_id=args.model_id)
    try:
        engine = IntentAdapter(config)
        warmed = warm(engine)
    except Exception:
        log.exception("%s 引擎加载或预热失败", IntentAdapter.provider)
        return 2
    if args.check:
        log.info("引擎加载和预热通过")
        return 0
    service = JudgeService(engine, engine.limits, config, model=str(warmed.get("model") or ""))
    asyncio.run(_run(service))
    return 0
