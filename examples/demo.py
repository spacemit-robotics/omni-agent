"""Run the real fast path against an in-memory robot over a private body/1 socket."""

import asyncio
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "robot_brain/src"), str(ROOT / "examples")]

from external_body.simulator import simulate  # noqa: E402
from robot_brain import core  # noqa: E402
from robot_brain.body import BodyConfig  # noqa: E402
from robot_brain.component import run  # noqa: E402
from robot_brain.planner.link import PlannerLinkConfig  # noqa: E402


async def demo(root: Path) -> None:
    async with simulate(root / "body.sock") as robot:
        await exercise(root, robot)


async def exercise(root, robot):
    brain = core.build(body=BodyConfig(socket=str(root / "body.sock")),
                       planner=PlannerLinkConfig(socket=str(root / "unused.sock")))
    brain.senses.mouth.append(lambda text, meta: print("Robot →", text))
    done = asyncio.Event()
    runner = asyncio.create_task(run(brain.components(), done))

    async def until(ready):
        async with asyncio.timeout(5):
            while not ready():
                if runner.done():
                    await runner
                    raise RuntimeError("brain-core exited early")
                await asyncio.sleep(0.01)

    def say(text):
        print("User  →", text)
        brain.senses.hear(text)

    try:
        await until(lambda: brain.body.epoch and brain.catalog.items and not brain.executor.blockers())
        print("Simulated robot · body:move · no planner")
        say("往前走一米")
        await until(lambda: brain.arbiter.task and brain.arbiter.task.ended)
        task = brain.arbiter.task
        step, = task.steps.values()
        print(task.source, step.capability_id, step.args, step.state, step.verdict)
        if (step.capability_id, step.args, step.state, step.verdict) != (
                "body:move", {"direction": "forward", "distance_m": 1.0}, "succeeded", "verified"):
            raise RuntimeError("Unexpected motion result")

        say("往前走两米")
        await until(lambda: robot.active and robot.actions[robot.active]["state"] == "running")
        action = robot.actions[robot.active]
        say("停下")
        await until(lambda: action["halted"] is True and not brain.executor.sequences)
        if action["state"] != "canceled" or robot.active:
            raise RuntimeError("The simulated action did not stop")
    finally:
        done.set()
        await runner


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="robot-demo-", dir="/tmp") as folder:
        asyncio.run(demo(Path(folder)))
