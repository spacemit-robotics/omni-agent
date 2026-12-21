"""Exercise the examples via the public launcher, from outside the source tree."""

import asyncio
import json
import os
import runpy
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
INSTALLED = os.environ.get("OMNI_AGENT_TEST_INSTALLED") == "1"
EXAMPLES = Path(sys.prefix) / "share/omni-agent/examples" if INSTALLED else REPO / "examples/external_body"
SIMULATOR = EXAMPLES / "simulator.py"


def environment():
    env = dict(os.environ, PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
    env.pop("LLM_API_KEY", None)
    env.pop("PYTHONPATH", None)
    if not INSTALLED:
        env["PYTHONPATH"] = os.pathsep.join(map(str, [REPO / "deploy", REPO / "robot_brain/src"]))
    return env


class ExamplesTest(unittest.TestCase):
    def test_external_configs(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            def check(name, key=""):
                env = environment()
                if key:
                    env["LLM_API_KEY"] = key
                return subprocess.run([sys.executable, "-m", "omni_agent", "--root", root, "check",
                                       "--config", str(EXAMPLES / name), "--show"], cwd=root, env=env,
                                      text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=15)

            for name in ("text.toml", "robot.toml", "planner.toml"):
                with self.subTest(name=name):
                    result = check(name, "sample-key-for-test" if name == "planner.toml" else "")
                    self.assertEqual(result.returncode, 0, result.stdout)
                    cfg, _ = json.JSONDecoder().raw_decode(result.stdout.split("[core] ", 1)[1])
                    labels = set(cfg["fast"]["judge_labels"])
                    allowed = {"stop", "none", "body:move"}
                    self.assertEqual(labels, allowed | {"body:turn"} if name == "robot.toml" else allowed)
                    self.assertEqual(cfg["body_socket"], "/run/visitor-robot/body.sock")
                    self.assertEqual("text_socket" in cfg, name != "robot.toml")
                    self.assertEqual(cfg["voice_socket"], "/run/voicekit/voice.sock" if name == "robot.toml" else "")
                    self.assertEqual("[planner]" in result.stdout, name == "planner.toml")
                    self.assertNotIn("sample-key-for-test", result.stdout)
            missing = check("planner.toml")
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn("LLM_API_KEY", missing.stdout)

    def test_lease_and_action_guards(self):
        body = runpy.run_path(str(SIMULATOR))["SimBody"]()
        owner, observer = object(), object()
        _, lease = body.command(owner, "lease.acquire", {})
        move = {"epoch": lease["epoch"], "action_key": "a1", "capability_id": "move",
                "args": {"direction": "forward", "distance_m": 1}}

        def submit(**changes):
            return body.command(owner, "action.submit", {**move, **changes})[0]

        self.assertEqual(body.command(observer, "action.submit", move)[0], "not_lease_holder")
        self.assertEqual(submit(epoch="old"), "stale_epoch")
        self.assertEqual(submit(args={"direction": "forward", "distance_m": 3}), "invalid_args")
        self.assertEqual(submit(), "ok")
        self.assertEqual(submit(), "ok")
        self.assertEqual(submit(action_key="a2"), "busy")
        self.assertEqual(submit(args={"direction": "forward", "distance_m": 2}), "action_key_reused")
        body.deadline = 0
        _, status = body.command(observer, "status", {})
        self.assertFalse(status["lease"]["held"])
        self.assertTrue(status["stopped"] and status["latch"]["latched"])
        self.assertEqual(body.actions["a1"]["code"], "lease_expired")
        self.assertEqual(body.command(owner, "lease.acquire", {})[0], "stop_latched")

    def test_independent_stop_is_not_a_disk_backed_latch(self):
        body = runpy.run_path(str(SIMULATOR))["SimBody"]()
        owner = object()
        body.command(owner, "lease.acquire", {})
        _, receipt = body.command(object(), "stop", {"reason": "test"})
        self.assertTrue(receipt["latched"] and receipt["stopped"])
        self.assertFalse(receipt["persisted"])
        self.assertEqual(body.command(owner, "lease.acquire", {})[0], "stop_latched")


class SimulatorTest(unittest.IsolatedAsyncioTestCase):
    async def test_chat_and_stop(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as cwd:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-I", "-S", str(SIMULATOR), cwd=cwd, env=environment(),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            transcript = []

            async def expect(fragment):
                async with asyncio.timeout(12):
                    while line := await proc.stdout.readline():
                        text = line.decode().strip()
                        transcript.append(text)
                        if fragment in text:
                            return text
                    self.fail(f"未收到 {fragment!r}，实际输出 {transcript!r}")

            try:
                log = Path((await expect("核心日志 ")).split("核心日志 ")[1])
                self.assertTrue(log.is_file())
                await expect("已连接。")
                proc.stdin.write("往前走一米\n".encode())
                await expect("running")
                self.assertIn("1.00 m", await expect("succeeded"))
                proc.stdin.write("往前走两米\n".encode())
                await expect("running")
                proc.stdin.write(b"/stop\n")
                self.assertIn("halted=True", await expect("canceled"))
                await expect("停下了。")
                proc.stdin.write(b"/quit\n")
                self.assertEqual(await asyncio.wait_for(proc.wait(), 8), 0, transcript)
                self.assertFalse(log.parent.exists())
                self.assertEqual(list(Path(cwd).iterdir()), [])
            finally:
                if proc.returncode is None:
                    proc.send_signal(signal.SIGINT)
                    await asyncio.wait_for(proc.wait(), 8)
