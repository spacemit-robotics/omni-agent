"""把大脑测试用的假 runtime（robot_brain/tests/fakes/runtime.py）当独立进程起，给一致性执行器测：
大脑的测试是对着它跑的，它自己也要守契约。没有测试口，要测试口的用例跳过。

    python3 brain_fake_runtime.py --socket S --state F
    python3 brain_fake_runtime.py --state F --reset      # 落盘的锁存清成没锁存
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "robot_brain/src"), str(REPO / "robot_brain/tests")]

from fakes.runtime import FakeRuntime  # noqa: E402


async def serve(socket: str, state: str) -> None:
    rt = FakeRuntime(socket, delay=0.3, ttl_s=1.0, state_file=state)
    rt.delays = {"move_relative": 3.0}  # 比租约长（SC-4）
    await rt.start()
    await asyncio.Event().wait()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket")
    ap.add_argument("--state", required=True)
    ap.add_argument("--reset", action="store_true")
    args = ap.parse_args()
    if args.reset:
        Path(args.state).write_text(json.dumps({"latched": False, "reason": None, "since": None}))
        return
    asyncio.run(serve(args.socket, args.state))


if __name__ == "__main__":
    main()
