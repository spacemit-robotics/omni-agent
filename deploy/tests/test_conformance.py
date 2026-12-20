"""一致性执行器：对假 runtime（conformance_target.py）全部通过；注入的常见错误都能查出来；
不起停 runtime、没配测试口时该跳过的跳过，跳过不算通过；大脑测试用的假 runtime 也守契约。

要 jsonschema（spacemit-omni-agent[conformance]），没装就跳过。一次全跑约 1 分钟。
"""

import asyncio
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "deploy"), str(REPO / "robot_brain/src")]

try:
    import jsonschema  # noqa: F401
except ImportError:
    jsonschema = None

from omni_agent.conformance import run_body  # noqa: E402
from omni_agent.conformance.body import location_problem  # noqa: E402
from omni_agent.conformance.client import Closed, Conn  # noqa: E402
from omni_agent.conformance.harness import load_profile  # noqa: E402

TARGET = Path(__file__).with_name("conformance_target.py")


class ClientTest(unittest.IsolatedAsyncioTestCase):
    async def test_connection_reset_during_renew_is_a_closed_connection(self):
        writer = mock.Mock(spec=asyncio.StreamWriter)
        writer.drain.side_effect = ConnectionResetError("Connection lost")
        conn = Conn(asyncio.StreamReader(), writer, {})
        self.addAsyncCleanup(conn.close)
        with self.assertRaises(Closed):
            await conn.cmd("lease.renew", {"epoch": "e"})
        self.assertFalse(conn._waiting)

    async def test_eof_while_waiting_fails_current_and_future_commands(self):
        reader = asyncio.StreamReader()
        writer = mock.Mock(spec=asyncio.StreamWriter)
        writer.drain.side_effect = reader.feed_eof
        conn = Conn(reader, writer, {})
        self.addAsyncCleanup(conn.close)
        for _ in range(2):
            with self.assertRaises(Closed):
                await conn.cmd("status")
        self.assertFalse(conn._waiting)
        writer.write.assert_called_once()


def profile(tmp: Path, *, bug: str = "", managed: bool = True, test_port: bool = True, nodes: str = "some") -> Path:
    start = [
        sys.executable,
        str(TARGET),
        "--socket",
        "body.sock",
        "--test-socket",
        "test.sock",
        "--state",
        "latch.json",
        "--ttl",
        "1",
        "--operator-socket",
        "op.sock",
        "--nodes",
        nodes,
    ] + (["--bug", bug] if bug else [])
    process = f"""
        [process]
        start = {start!r}
        reset = {[sys.executable, str(TARGET), "--state", "latch.json", "--reset"]!r}
        ready_timeout_s = 10
        """ if managed else f"""
        [process]
        unlock = {[sys.executable, str(TARGET), "--operator-socket", "op.sock", "--unlock"]!r}
        """
    text = textwrap.dedent(f"""
        socket = "body.sock"
        {'test_socket = "test.sock"' if test_port else ''}
        """) + textwrap.dedent(process).replace("'", '"') + textwrap.dedent("""
        [limits]
        stop_receipt_s = 1.5
        settle_s = 0.3
        lease_margin_s = 0.6
        backlog_mb = 1

        [actions]
        short = { capability_id = "sit" }
        long = { capability_id = "move", args = { direction = "forward", distance_m = 2.0 } }
        """)
    path = tmp / "profile.toml"
    path.write_text(text, encoding="utf-8")
    return path


def run(path: Path, only: str = "") -> dict[str, tuple[str, str]]:
    results = asyncio.run(run_body(path, only, path.parent / "logs", say=lambda *_: None))
    return {r.id: (r.outcome, r.message) for r in results}


@unittest.skipIf(jsonschema is None, "没装 jsonschema")
class ConformanceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_fake_target_passes_everything(self):
        example = REPO / "examples/external_body/conformance.toml"
        shutil.copyfile(TARGET, self.dir / TARGET.name)
        results = run(Path(shutil.copyfile(example, self.dir / example.name)))
        self.assertEqual(len(results), 33)
        failed = {k: v for k, v in results.items() if v[0] != "pass"}
        self.assertEqual(failed, {})

    def test_each_injected_bug_is_caught(self):
        cases = {
            "latch_not_persisted": "SC-3",   # 重启后锁存没了
            "status_renews": "SC-7",         # 查状态也续租
            "receipt_lies": "SC-12",         # 回执写死
            "no_halt_on_cancel": "BC-8",     # 取消后还在发运动命令
            "unlock_on_bus": "SC-8",         # 本体契约上能解锁
            "node_bypass": "SC-11",          # 节点的命令不过闸门
            "unbounded_backlog": "EN-3",     # 不读的连接不断开
            "skip_seq": "EN-2",              # seq 跳号
            "location_no_reason": "BC-15",   # 不知道自己在哪却不说原因
        }
        for bug, case in cases.items():
            with self.subTest(bug=bug):
                d = self.dir / bug
                d.mkdir()
                outcome, message = run(profile(d, bug=bug), case)[case]
                self.assertEqual(outcome, "fail", message)

    def test_attached_runtime_without_test_port(self):
        """不起停 runtime：用例之间靠操作员解锁；要重启的、要测试口的都跳过。"""
        p = profile(self.dir, managed=False, test_port=False)
        subprocess.run([sys.executable, str(TARGET), "--state", str(self.dir / "latch.json"), "--reset"], check=True)
        proc = subprocess.Popen([sys.executable, str(TARGET), "--socket", "body.sock", "--test-socket", "test.sock",
                                 "--state", "latch.json", "--ttl", "1", "--operator-socket", "op.sock"], cwd=self.dir)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.terminate)
        deadline = time.monotonic() + 10
        while not (self.dir / "op.sock").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        results = run(p, "SC-1,SC-2,SC-3,SC-8,SC-10,BC-9")
        self.assertEqual(results["SC-2"][0], "pass", results["SC-2"])    # 锁存了
        self.assertEqual(results["SC-8"][0], "pass", results["SC-8"])    # 解锁后接着跑，又锁存
        self.assertEqual(results["SC-10"][0], "pass", results["SC-10"])
        self.assertEqual(results["BC-9"][0], "pass", results["BC-9"])
        self.assertEqual(results["SC-1"], ("skip", "没配测试口（test_socket）"))
        self.assertEqual(results["SC-3"][0], "skip")
        self.assertIn("[process] start", results["SC-3"][1])

    def test_runtime_without_function_nodes(self):
        """没有接功能节点的 runtime：声明了（测试口 hello 的 nodes 是空表），SC-11 记不适用；没声明，照旧是跳过。
        不适用不让退出码非零，汇总里单列出来。"""
        from omni_agent import conformance
        lines: list[str] = []
        results = asyncio.run(run_body(profile(self.dir, nodes="none"), "SC-10,SC-11,SC-13", self.dir / "logs",
                                       say=lines.append))
        got = {r.id: r.outcome for r in results}
        self.assertEqual(got, {"SC-10": "pass", "SC-11": "na", "SC-13": "pass"})
        self.assertIn("nodes 是空表", next(r.message for r in results if r.id == "SC-11"))
        self.assertTrue(any(line.startswith("不适用  SC-11") for line in lines), lines)
        self.assertIn("跳过 0，不适用 1（共 3 条", lines[-1])
        self.assertFalse(any(r.outcome in ("fail", "error") for r in results))
        report = self.dir / "report.json"
        conformance.write_json(results, report)
        self.assertIn('"outcome": "na"', report.read_text(encoding="utf-8"))

        d = self.dir / "unstated"
        d.mkdir()
        self.assertEqual(run(profile(d, nodes="unstated"), "SC-11")["SC-11"], ("skip", "测试口没实现 node.publish"))

    def test_brain_fake_runtime_conforms(self):
        """大脑的测试对着假 runtime 跑，它自己也要守契约；它没有测试口，要测试口的用例跳过。"""
        fake = Path(__file__).with_name("brain_fake_runtime.py")
        (self.dir / "profile.toml").write_text(textwrap.dedent(f"""
            socket = "body.sock"
            [process]
            start = ["{sys.executable}", "{fake}", "--socket", "body.sock", "--state", "latch.json"]
            reset = ["{sys.executable}", "{fake}", "--state", "latch.json", "--reset"]
            ready_timeout_s = 10
            [limits]
            stop_receipt_s = 1.5
            settle_s = 0.3
            lease_margin_s = 0.6
            backlog_mb = 2
            [actions]
            short = {{ capability_id = "sit" }}
            long = {{ capability_id = "move_relative", args = {{ direction = "forward", distance_m = 3.0 }} }}
            """), encoding="utf-8")
        results = run(self.dir / "profile.toml")
        bad = {k: v for k, v in results.items() if v[0] in ("fail", "error")}
        self.assertEqual(bad, {})
        self.assertEqual(results["SC-3"][0], "pass")   # 给了 state_file 就落盘锁存
        self.assertEqual(results["EN-3"][0], "pass")   # 信封连接不读就断开（E-5）

    def test_location_reply_rules(self):
        """location.get 的回复里 schema 管不到的几条（假 runtime 没有地名，known 为真的那几条在这里查）。"""
        declared = {"门口", "厨房"}
        near, far = {"place": "门口", "distance_m": 1.5}, {"place": "厨房", "distance_m": 6.0}
        self.assertEqual(location_problem({"known": True, "places": [near, far]}, declared), "")
        self.assertEqual(location_problem({"known": True, "places": []}, declared), "")
        self.assertEqual(location_problem({"known": False, "reason": "还没定位上", "places": []}, declared), "")
        for reply, word in (
            ({"known": False, "places": []}, "要带 reason"),
            ({"known": False, "reason": "还没定位上", "places": [near]}, "places 要为空"),
            ({"known": True, "reason": "还没定位上", "places": [near]}, "不带 reason"),
            ({"known": True, "places": [far, near]}, "近的在前"),
            ({"known": True, "places": [near, near]}, "重复"),
            ({"known": True, "places": [{"place": "阳台", "distance_m": 2.0}]}, "声明的"),
            ({"known": True, "places": [{**near, "x": 1.0, "y": 2.0}]}, "不给坐标"),
        ):
            with self.subTest(reply=reply):
                self.assertIn(word, location_problem(reply, declared))

    def test_profile_is_checked(self):
        bad = self.dir / "bad.toml"
        bad.write_text('socket = "b.sock"\n[limits]\nstop_s = 1\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, r"\[limits\] 不认识：stop_s"):
            load_profile(bad)
        bad.write_text('[process]\nstart = ["x"]\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "要写 socket"):
            load_profile(bad)


if __name__ == "__main__":
    unittest.main()
