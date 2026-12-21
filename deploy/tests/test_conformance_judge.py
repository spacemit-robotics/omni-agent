"""判断服务的一致性执行器：对假判断服务全部通过；注入的常见错误都查得出来；不起停服务时 JG-6 跳过；
我们自己的 Intent 插件（假引擎）也守契约。

要 jsonschema（spacemit-omni-agent[conformance]），没装就跳过。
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

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "deploy"), str(REPO / "robot_brain/src")]

try:
    import jsonschema  # noqa: F401
except ImportError:
    jsonschema = None

from omni_agent.conformance import run_judge  # noqa: E402
from omni_agent.conformance.judge import load_profile  # noqa: E402

TARGET = Path(__file__).with_name("judge_target.py")


def profile(d: Path, *args: str, managed: bool = True, ready_timeout_s: float = 5) -> Path:
    start = [sys.executable, str(TARGET), "--socket", "judge.sock", *args]
    process = f"""
        [process]
        start = {start!r}
        ready_timeout_s = {ready_timeout_s}
        """ if managed else ""
    path = d / "judge.toml"
    path.write_text(textwrap.dedent('socket = "judge.sock"\n') + textwrap.dedent(process).replace("'", '"'),
                    encoding="utf-8")
    return path


def run(path: Path, only: str = "") -> dict[str, tuple[str, str]]:
    results = asyncio.run(run_judge(path, only, path.parent / "logs", say=lambda *_: None))
    return {r.id: (r.outcome, r.message) for r in results}


@unittest.skipIf(jsonschema is None, "没装 jsonschema")
class JudgeConformanceTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir="/tmp"))  # Unix 套接字路径有长度上限
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_fake_judge_passes_everything(self):
        results = run(profile(self.dir, "--load-s", "0.5"))
        self.assertEqual(sorted(results), [f"JG-{i}" for i in range(1, 7)])
        self.assertEqual({k: v for k, v in results.items() if v[0] != "pass"}, {})

    def test_each_injected_bug_is_caught(self):
        cases = {
            "contract": "JG-1",          # hello 报的契约版本不对
            "sum": "JG-2",               # choice 的概率和不是 1
            "order": "JG-2",             # 选项顺序和请求不一致
            "missing": "JG-2",           # 少答一道
            "max_options": "JG-3",       # 选项超了不拒
            "unknown_type": "JG-4",      # 不认识的题型也答
            "stateful": "JG-5",          # 同一请求两次答得不一样
            "no_state_changed": "JG-6",  # 加载完不推 state.changed
            "loading_answers": "JG-6",   # 加载中也答
        }
        for bug, case in cases.items():
            with self.subTest(bug=bug):
                d = self.dir / bug
                d.mkdir()
                outcome, message = run(profile(d, "--bug", bug, "--load-s", "0.5", ready_timeout_s=2), case)[case]
                self.assertEqual(outcome, "fail", message)

    def test_attached_service_skips_jg6(self):
        """不起停服务：连已经在跑的；JG-6 要看加载中的窗口，跳过（跳过不算通过）。"""
        proc = subprocess.Popen([sys.executable, str(TARGET), "--socket", str(self.dir / "judge.sock")])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.terminate)
        deadline = time.monotonic() + 5
        while not (self.dir / "judge.sock").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        results = run(profile(self.dir, managed=False))
        self.assertEqual(results["JG-6"][0], "skip")
        self.assertIn("[process] start", results["JG-6"][1])
        self.assertEqual({k: v for k, v in results.items() if v[0] != "pass" and k != "JG-6"}, {})

    def test_intent_conforms(self):
        """我们的 Intent 插件先加载、预热完才开套接字：JG-1～5 通过，JG-6 没有加载中的窗口，跳过。"""
        results = run(profile(self.dir, "--intent"))
        self.assertEqual({k: v for k, v in results.items() if v[0] != "pass" and k != "JG-6"}, {})
        self.assertEqual(results["JG-6"][0], "skip")
        self.assertIn("先加载完模型再开套接字", results["JG-6"][1])

    def test_profile_is_checked(self):
        (self.dir / "bad.toml").write_text('socket = "j.sock"\nmodel = "x"\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "不认识：model"):
            load_profile(self.dir / "bad.toml")
        (self.dir / "empty.toml").write_text("[process]\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "要写 socket"):
            load_profile(self.dir / "empty.toml")


if __name__ == "__main__":
    unittest.main()
