"""慢脑配置：deploy 暴露的字段、按模型窗口推算预算、启动前校验。"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from robot_brain.planner import Planner
from robot_brain.planner.config import ContextTuning, ModelConfig, budgets, load_config
from robot_brain.planner.prompt import system_prompt

from fakes.planner import ScriptedModel

MODEL = {"base_url": "https://llm.example", "model": "m1", "context_window": 131072}
SKILL = {"name": "找会议室", "when": "用户让你找一间没人的会议室",
         "steps": "1. 去会议室A，到了向左转 90 度，看一眼里面有没有人。\n2. 回起点，汇报哪间没人。"}


def config(**over):
    raw = {"robot": {"name": "小狗"}, "model": dict(MODEL)}
    for key, value in over.items():
        raw[key] = value
    return raw


class BudgetTest(unittest.TestCase):
    def test_defaults_for_large_window(self):
        b = budgets(ModelConfig(**MODEL), ContextTuning())
        self.assertEqual((b.soft, b.hard, b.retain), (48_000, 64_000, 16_000))

    def test_small_window_scales_down(self):
        b = budgets(ModelConfig("u", "m", context_window=32768, max_output_tokens=4096), ContextTuning())
        self.assertEqual(b.ceiling, 32768 - 4096 - 1638)
        self.assertEqual(b.hard, b.ceiling)
        self.assertEqual((b.soft, b.retain), (b.hard * 3 // 4, b.hard * 3 // 4 // 3))

    def test_output_cap_counts_against_window(self):
        b = budgets(ModelConfig("u", "m", context_window=131072, max_output_tokens=65536), ContextTuning())
        self.assertEqual(b.hard, 131072 - 65536 - 6553)  # 推理模型输出额度大，硬上限跟着降

    def test_explicit_values_must_fit(self):
        model = ModelConfig("u", "m", context_window=65536, max_output_tokens=8192)
        with self.assertRaisesRegex(ValueError, "超过模型放得下"):
            budgets(model, ContextTuning(hard_tokens=64_000))
        with self.assertRaisesRegex(ValueError, "retain_tokens < soft_tokens < hard_tokens"):
            budgets(model, ContextTuning(soft_tokens=50_000, hard_tokens=40_000))
        with self.assertRaisesRegex(ValueError, "至少要"):
            budgets(ModelConfig("u", "m", context_window=16384, max_output_tokens=8192), ContextTuning())


class LoadTest(unittest.TestCase):
    def test_minimal(self):
        c = load_config(config())
        self.assertEqual((c.model.max_output_tokens, c.model.vision, c.limits.max_round_s), (8192, False, 600.0))
        self.assertEqual(c.socket, "/run/omni-agent/planner.sock")

    def test_rejects_bad_input(self):
        cases = [
            (config(extra=1), "不认识的字段：extra"),
            (config(context={"summary_max_chars": 10}), "不认识的字段：summary_max_chars"),  # 内部参数不暴露
            (config(model={"base_url": "u", "model": "m"}), "缺少字段：context_window"),
            (config(model={**MODEL, "base_url": " "}), "model.base_url 要填"),  # 装机给的配置里留空的
            (config(model={**MODEL, "model": ""}), "model.model 要填"),
            (config(robot={"name": ""}), "robot.name 要填"),
            (config(model={**MODEL, "context_window": "128k"}), "context_window 应该是 int"),
            (config(model={**MODEL, "vision": "yes"}), "vision 应该是 bool"),
            (config(limits={"max_steps": True}), "max_steps 应该是 int"),
            (config(limits={"max_round_s": 0}), "max_round_s 必须大于 0"),
            (config(context={"image_detail": "medium"}), "image_detail"),
            (config(robot={"name": "小狗", "persona": "很长的人设。" * 3000}), "机器人档案太长"),
            (config(robot="小狗"), "planner.robot 应该是对象"),
            (config(skills={"name": "找会议室"}), "planner.skills 应该是列表"),
            (config(skills=["找会议室"]), r"planner.skills\[0\] 应该是对象"),
            (config(skills=[{"name": "找会议室", "when": "用户要找会议室"}]), r"planner.skills\[0\] 缺少字段：steps"),
            (config(skills=[{**SKILL, "trigger": "x"}]), r"planner.skills\[0\] 有不认识的字段：trigger"),
            (config(skills=[{**SKILL, "steps": 3}]), r"planner.skills\[0\].steps 应该是 str"),
            (config(skills=[SKILL, {**SKILL, "when": " "}]), r"skills\[1\].when 要填"),
            (config(skills=[SKILL, dict(SKILL)]), "skills 里有重名的技能：找会议室"),
            (config(skills=[{**SKILL, "steps": "一步很长的做法。" * 3000}]), "机器人档案和技能合起来太长"),
        ]
        for raw, message in cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    load_config(raw)

    def test_float_fields_accept_int(self):
        c = load_config(config(limits={"max_round_s": 900, "query_timeout_s": 5}))
        self.assertEqual(c.limits.max_round_s, 900)

    def test_prompt_says_the_user_speaks_and_how_to_wake(self):
        """真机上慢脑让用户"打字"、"喊我小狗"（名字不是唤醒词）：提示词要说清用户只能说话、怎么叫醒。"""
        prompt = system_prompt(load_config(config(robot={"name": "小进", "wake_word": "小进小进"})).robot)
        self.assertIn("语音识别的结果", prompt)
        self.assertIn("用户没法打字", prompt)
        self.assertIn('用户要先说"小进小进"叫醒你', prompt)
        self.assertNotIn("叫醒你", system_prompt(load_config(config()).robot))   # 不写唤醒词就不提

    def test_text_prompt_keeps_rules_and_skills_without_asr(self):
        c = load_config(config(text_only=True, skills=[SKILL]))
        prompt = system_prompt(c.robot, c.skills, text_only=c.text_only)
        for phrase in ("直接输入文字", "/stop", "只能通过工具让机器人做事", "找会议室", "条件任务"):
            self.assertIn(phrase, prompt)
        for phrase in ("用户没法打字", "语音识别", "叫醒你"):
            self.assertNotIn(phrase, prompt)

    def test_application_voice_style_keeps_common_action_rules(self):
        robot = load_config(config(robot={"name": "讲解员", "max_reply_sentences": 5, "max_reply_chars": 120})).robot
        prompt = system_prompt(robot)
        self.assertIn("最多 5 句，合起来不超过 120 个字", prompt)
        self.assertIn("只能通过工具让机器人做事", prompt)
        self.assertIn("eyes.look_near_m", prompt)
        self.assertNotIn("离它 1 米", prompt)
        self.assertIn("最多 2 句，合起来不超过 40 个字", system_prompt(load_config(config()).robot))
        for field in ("max_reply_chars", "max_reply_sentences"):
            with self.assertRaisesRegex(ValueError, field):
                load_config(config(robot={"name": "讲解员", field: 0}))

    def test_skills_go_into_the_prompt(self):
        """现场的固定做法（[[planner.skills]]）：用户只说一句"帮我找会议室"，流程由提示词里的技能给。"""
        plain = system_prompt(load_config(config()).robot)
        self.assertNotIn("技能", plain)                    # 没配技能，提示词和以前一字不差
        other = {"name": "送客", "when": "用户让你送客人出去", "steps": "1. 去门口。\n2. 说再见。"}
        c = load_config(config(skills=[SKILL, other]))
        self.assertEqual([s.name for s in c.skills], ["找会议室", "送客"])
        prompt = system_prompt(c.robot, c.skills)
        self.assertTrue(prompt.startswith(plain + "\n\n技能（"), "技能接在固定规则后面，前面的不动")
        self.assertIn(
            "【找会议室】什么时候用：用户让你找一间没人的会议室\n步骤：\n1. 去会议室A，到了向左转 90 度", prompt
        )
        self.assertLess(prompt.index("【找会议室】"), prompt.index("【送客】"), "按配置里的先后")
        self.assertIn("以步骤为准", prompt)
        self.assertIn("恢复任务", prompt.split("技能（")[1])


class CheckCommandTest(unittest.TestCase):
    """启动器的 check 调的就是这个命令。"""

    def run_check(self, raw):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "planner.json"
        path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        src = str(Path(__file__).resolve().parents[1] / "src")
        env = {**os.environ, "PYTHONPATH": src}
        env.pop("LLM_API_KEY", None)  # 只校验配置，不需要 key
        return subprocess.run([sys.executable, "-m", "robot_brain.planner", "--check", "--config", str(path)],
                              capture_output=True, text=True, env=env, timeout=30)

    def test_ok(self):
        out = self.run_check(config())
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("慢脑配置通过：上下文预算 软 48000、硬 64000、保留 16000", out.stdout)

    def test_fails(self):
        out = self.run_check(config(model={**MODEL, "context_window": 16384}))
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("慢脑配置不通过", out.stderr)
        self.assertIn("至少要", out.stderr)


class WiringTest(unittest.IsolatedAsyncioTestCase):
    async def test_deploy_values_reach_modules(self):
        tmp = tempfile.mkdtemp(dir="/tmp")  # Unix 套接字路径有长度上限
        self.addCleanup(shutil.rmtree, tmp, True)
        raw = config(model={**MODEL, "context_window": 65536, "vision": True},
                     limits={"max_wakes": 7, "query_timeout_s": 3},
                     context={"keep_frames": 2, "image_detail": "high"}, skills=[SKILL],
                     socket=f"{tmp}/p.sock", state_dir=f"{tmp}/state")
        planner = Planner(load_config(raw), model=ScriptedModel())
        await planner.start()
        try:
            h = planner.harness
            self.assertEqual(h.compactor.config.hard_tokens, budgets(planner.config.model, ContextTuning()).hard)
            self.assertEqual((h.compactor.config.keep_frames, h.config.max_wakes), (2, 7))
            self.assertEqual((h.ctx.config.vision, h.ctx.config.image_detail), (True, "high"))
            self.assertEqual(h.core.config.query_timeout_s, 3)
            self.assertIn("【找会议室】", h.ctx.system)
            self.assertTrue(Path(f"{tmp}/state/session.jsonl").exists())
        finally:
            await planner.stop()


if __name__ == "__main__":
    unittest.main()
