"""判断服务一致性执行器自测用的被测方。

默认是一个最小的 judge/1 实现（假答案），可以注入常见错误（--bug）、模拟加载模型（--load-s）；
--intent 换成仓库里真的 Intent 插件加一个假引擎，看我们自己的插件守不守契约。

    python3 judge_target.py --socket judge.sock [--load-s 0.5] [--bug sum]
    python3 judge_target.py --socket judge.sock --intent
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

LIMITS = {"max_questions": 8, "max_options": 6, "max_request_bytes": 65536,
          "question_types": ["choice", "score", "yes_no"]}
BUGS = ("contract", "sum", "order", "missing", "max_options", "unknown_type", "stateful",
        "no_state_changed", "loading_answers")


class FakeJudge:
    def __init__(self, bug: str, load_s: float) -> None:
        self.bug = bug
        self.ready = load_s <= 0
        self.calls = 0
        self.sessions: set[Session] = set()

    def state(self) -> dict:
        return {"contract": "judge/2" if self.bug == "contract" else "judge/1", "ready": self.ready,
                "engine": "fake", "model": "fake-1", "limits": LIMITS}

    def answer(self, q: dict) -> dict:
        if q["type"] == "choice":
            labels = list(q["criteria"])
            weights = [i + 1 for i in range(len(labels))]
            if self.bug == "stateful" and self.calls % 2:
                weights.reverse()
            probs = {k: w / sum(weights) for k, w in zip(labels, weights)}
            if self.bug == "sum":
                probs = {k: p * 0.9 for k, p in probs.items()}
            if self.bug == "order":
                probs = dict(reversed(list(probs.items())))
            choice = max(probs, key=probs.get)
            return {"type": "choice", "choice": choice, "probabilities": probs, "confidence": probs[choice]}
        if q["type"] == "score":
            k = len(q["criteria"])
            probs = [1 / k] * k
            return {"type": "score", "score": sum(i * p for i, p in enumerate(probs)), "probabilities": probs,
                    "confidence": 0.5}
        return {"type": "yes_no", "probability": 0.7, "confidence": 0.7}

    def ask(self, args: dict) -> tuple[bool, str, str, dict]:
        if not self.ready and self.bug != "loading_answers":
            return False, "not_ready", "模型还没加载好", {}
        questions = args.get("questions")
        if not isinstance(questions, dict) or not questions or len(questions) > LIMITS["max_questions"]:
            return False, "bad_request", "questions 不对", {}
        asked = {}
        for qid, q in questions.items():
            kind = q.get("type")
            if kind not in LIMITS["question_types"]:
                if self.bug != "unknown_type":
                    return False, "unsupported", f"题型 {kind} 不支持", {}
                q = {**q, "type": "yes_no"}
            if kind in ("choice", "score") and len(q.get("criteria") or ()) > LIMITS["max_options"] \
                    and self.bug != "max_options":
                return False, "bad_request", "选项太多", {}
            asked[qid] = q
        self.calls += 1
        answers = {qid: self.answer(q) for qid, q in asked.items()}
        if self.bug == "missing":
            answers.popitem()
        return True, "ok", "", {"answers": answers, "latency_ms": 1.0}

    async def load(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
        self.ready = True
        if self.bug != "no_state_changed":
            for s in list(self.sessions):
                await s.event("state.changed", self.state())


class Session:
    def __init__(self, judge: FakeJudge, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.judge, self.reader, self.writer = judge, reader, writer
        self.seq = 0

    async def send(self, msg: dict) -> None:
        self.writer.write((json.dumps(msg, ensure_ascii=False) + "\n").encode())
        await self.writer.drain()

    def head(self, kind: str) -> dict:
        return {"v": 1, "type": kind, "seq": self.seq, "stamp_ns": time.monotonic_ns(), "clock_domain": "monotonic"}

    async def event(self, name: str, data: dict) -> None:
        self.seq += 1
        await self.send({**self.head("event"), "name": name, "data": data})

    async def run(self) -> None:
        self.judge.sessions.add(self)
        try:
            await self.send({**self.head("hello"), "data": {"protocol": 1, "state": self.judge.state()}})
            while line := await self.reader.readline():
                msg = json.loads(line)
                if msg.get("type") != "cmd":
                    continue
                if msg.get("name") == "status":
                    reply = (True, "ok", "", self.judge.state())
                elif msg.get("name") == "ask":
                    reply = self.judge.ask(msg.get("args") or {})
                else:
                    reply = (False, "unsupported", "不认识的指令", {})
                await self.send({"v": 1, "type": "reply", "id": msg.get("id"), "ok": reply[0], "code": reply[1],
                                 "message": reply[2], "data": reply[3]})
        except (ConnectionError, ValueError):
            pass
        finally:
            self.judge.sessions.discard(self)
            self.writer.close()


async def serve_fake(socket: str, bug: str, load_s: float) -> None:
    judge = FakeJudge(bug, load_s)
    Path(socket).unlink(missing_ok=True)
    server = await asyncio.start_unix_server(lambda r, w: Session(judge, r, w).run(), path=socket)
    if load_s > 0:
        asyncio.create_task(judge.load(load_s))
    async with server:
        await server.serve_forever()


class FakeIntentEngine:
    """照 Intent 的返回结构答，和 robot_brain/tests/test_intent_plugin.py 的假引擎一样。"""

    def call(self, request: dict) -> dict:
        answers = {}
        for qid, q in request["questions"].items():
            if q["type"] == "noul":
                answers[qid] = {"type": "noul", "noul": 0.9, "confidence": 0.9}
            elif q["type"] == "choice":
                labels = list(q["criteria"])
                answers[qid] = {"type": "choice", "choice": labels[0],
                                "probabilities": {k: 1 / len(labels) for k in labels}, "confidence": 0.5}
            else:
                k = len(q["criteria"])
                answers[qid] = {"type": "score", "score": (k - 1) / 2,
                                "legend": {str(i): c for i, c in enumerate(q["criteria"])},
                                "probabilities": {str(i): 1 / k for i in range(k)}, "confidence": 0.5}
        return {"model": "laya-fake", "answers": answers}


def serve_intent(socket: str) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from omni_agent.plugins import intent

    engine = FakeIntentEngine()
    limits = {"max_questions": 8, "max_options": 64, "max_request_bytes": 65536,
              "question_types": ["choice", "score", "yes_no"]}
    warmed = intent.warm(engine)
    service = intent.JudgeService(engine, limits, intent.JudgeConfig(socket=socket), model=warmed.get("model", ""))
    asyncio.run(intent.serve(service, socket))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", required=True)
    parser.add_argument("--bug", choices=BUGS, default="")
    parser.add_argument("--load-s", type=float, default=0.0, help="模拟加载模型：这么久之内回 not_ready")
    parser.add_argument("--intent", action="store_true", help="用真的 Intent 插件加假引擎")
    args = parser.parse_args()
    if args.intent:
        serve_intent(args.socket)
    else:
        asyncio.run(serve_fake(args.socket, args.bug, args.load_s))


if __name__ == "__main__":
    main()
