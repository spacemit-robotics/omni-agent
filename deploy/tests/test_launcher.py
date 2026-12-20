"""临时目录中验证启动器的配置、子进程校验与运行。"""

import asyncio
import contextlib
import grp
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "deploy"), str(REPO / "robot_brain/src")]

from omni_agent import cli, config  # noqa: E402
from omni_agent.config import Paths  # noqa: E402

MY_GROUP = grp.getgrgid(os.getgid()).gr_name  # 一个一定存在的组

HEAD = """
template = "demo"

[robot]
name = "旺财"
"""
VOICE = f"""
[plugins.voice]
provider = "direct"
socket = "/run/voicekit/voice.sock"
group = "{MY_GROUP}"
"""
PLANNER = """
[planner.model]
base_url = "https://llm.example"
model = "m1"
context_window = 131072
"""
SITE = HEAD + VOICE + PLANNER
TEXT = (REPO / "examples/external_body/text.toml").read_text(encoding="utf-8")

# 假的本体 runtime：入口点 demo 指到它，--check 只看配置里有没有 socket
FAKE_RUNTIME = """
import json, sys
args = sys.argv[1:]
cfg = json.load(open(args[args.index("--config") + 1]))
if "socket" not in cfg or cfg.get("bad"):
    sys.exit("demo 配置不通过：bad")
print("demo 配置通过")
"""


class FakeHost(cli.Host):
    def output(self, argv):
        return "active\n"


def quiet():
    """吞掉启动器的输出；返回的 buffer 里能查打印了什么。"""
    out = io.StringIO()
    stack = contextlib.ExitStack()
    stack.enter_context(contextlib.redirect_stdout(out))
    stack.enter_context(contextlib.redirect_stderr(out))
    return stack, out


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.paths = Paths(self.root)
        mods = self.root / "mods"
        mods.mkdir()
        (mods / "fake_demo.py").write_text(FAKE_RUNTIME, encoding="utf-8")
        pythonpath = [str(mods), str(REPO / "deploy"), str(REPO / "robot_brain/src")]
        env = {"PYTHONPATH": os.pathsep.join(pythonpath)}
        templates = self.root / "templates"
        templates.mkdir()
        (templates / "demo.toml").write_text("""
stop_sources = ["remote"]
[robot]
name = "demo"
body = "四足机器人"
[runtime]
name = "demo"
[core.fast.judge_labels]
"stop" = "停下"
"none" = "以上都不是"
"body:stand" = "站起来"
"body:sit" = "坐下"
""")
        patches = [mock.patch.dict(os.environ, env), mock.patch.object(config, "TEMPLATES", templates),
                   mock.patch.object(config, "runtime_module", lambda name: "fake_demo" if name == "demo" else None)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop("LLM_API_KEY", None)
        self.addCleanup(self.tmp.cleanup)

    def write_site(self, text=SITE, key="sk-test"):
        self.paths.etc.mkdir(parents=True, exist_ok=True)
        self.paths.site.write_text(textwrap.dedent(text), encoding="utf-8")
        if key is not None:
            self.paths.secrets.write_text(f"LLM_API_KEY={key}\n", encoding="utf-8")

    def plan(self, text=SITE):
        self.write_site(text)
        cfg, _ = config.load(self.paths.site)
        return config.plan(cfg, self.paths)


class LoadTest(Base):
    def test_site_overrides_template(self):
        self.write_site(SITE + '\n[core.fast.judge_labels]\n"body:sit" = "坐好"\n')
        cfg, template = config.load(self.paths.site)
        self.assertEqual(template, "demo")
        self.assertEqual(cfg["robot"], {"name": "旺财", "body": "四足机器人"})  # 表逐层合并
        labels = cfg["core"]["fast"]["judge_labels"]
        self.assertEqual((labels["body:sit"], labels["body:stand"]), ("坐好", "站起来"))
        self.assertEqual(cfg["stop_sources"], ["remote"])

    def test_core_can_be_installed_without_a_runtime(self):
        import tomllib
        project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.assertTrue(set(config.templates()).isdisjoint(project["optional-dependencies"]))
        self.assertFalse(any("runtime" in dep for dep in project["dependencies"]))

    @mock.patch.object(config, "TEMPLATES", REPO / "deploy/omni_agent/templates")
    def test_packaged_template_labels_match_runtime_skills(self):
        for model in config.templates():
            with self.subTest(model=model):
                self.write_site(f'template = "{model}"\n' + VOICE)
                cfg, template = config.load(self.paths.site)
                self.assertEqual(template, model)
                with mock.patch.object(config, "runtime_module", return_value="example_body"):
                    plan = config.plan(cfg, self.paths)
                self.assertEqual(plan.problems, [])
                runtime = plan.procs["runtime"].config
                self.assertEqual(runtime["operator"], {"robot": model})
                labels = plan.procs["core"].config["fast"]["judge_labels"]
                ids = {"move_relative", "rotate_relative"} | {entry["id"] for entry in runtime["skills"]}
                self.assertEqual({k.split(":", 1)[1] for k in labels if k.startswith("body:")} - ids, set())

    def test_lists_are_replaced(self):
        self.assertEqual(config.merge({"a": [1, 2], "b": {"c": 1}}, {"a": [3]}), {"a": [3], "b": {"c": 1}})

    def test_bad_files(self):
        with self.assertRaisesRegex(config.ConfigError, "omni-agent enable"):
            config.load(self.paths.site)
        self.write_site('template = "g9"\n')
        with self.assertRaisesRegex(config.ConfigError, "没有这个模板，可选：demo"):
            config.load(self.paths.site)
        self.write_site("[robot\n")
        with self.assertRaisesRegex(config.ConfigError, "读不了"):
            config.load(self.paths.site)


class PluginTest(Base):
    def test_intent_uses_the_selected_model_without_a_setup_script(self):
        model = self.root / "models" / "site"
        model.mkdir(parents=True)
        site = SITE + '\n[plugins.judge]\nprovider = "intent"\n'
        with mock.patch.dict(sys.modules, {"spacemit_intent": None}):
            p = self.plan(site + f'model_dir = "{model}"\nthreads = 2\npad_multiple = 16\n')
        self.assertEqual(p.problems, [])
        judge = p.procs["judge"]
        self.assertEqual(judge.module, "omni_agent.plugins.intent")
        self.assertEqual(judge.setup, "")
        sock = str(self.paths.socket("judge"))
        self.assertEqual(judge.args, ["--socket", sock, "--model-dir", str(model),
                                      "--threads", "2", "--pad-multiple", "16"])
        self.assertEqual(p.procs["core"].config["fast"]["judge_socket"], sock)
        pinned = self.plan(site + f'model_dir = "{model}"\nmodel_id = "my-release"\n')
        self.assertEqual(pinned.procs["judge"].args[-2:], ["--model-id", "my-release"])
        for settings in ("", 'model_dir = ""\n', 'model_dir = "/no/such/intent-model"\n'):
            with self.subTest(settings=settings):
                self.assertIn("plugins.judge.model_dir", " ".join(self.plan(site + settings).problems))

    def test_voicekit_is_direct_and_only_core_gets_access(self):
        p = self.plan(HEAD + PLANNER + f'\n[plugins.voice]\nprovider = "voicekit"\ngroup = "{MY_GROUP}"\n')
        self.assertEqual(p.problems, [])
        self.assertEqual(p.providers, {"voice": "voicekit"})
        self.assertEqual(list(p.procs), ["runtime", "core", "planner"])
        core = p.procs["core"]
        self.assertEqual(core.config["voice_socket"], "/run/voicekit/voice.sock")
        self.assertNotIn("voice_require_controller", core.config)
        self.assertEqual(core.groups, [MY_GROUP])
        self.assertEqual(p.procs["planner"].groups, [])
        self.assertNotIn("plugins", core.config)
        self.assertNotIn("judge_socket", core.config["fast"])

    def test_direct_needs_no_plugin_files(self):
        with mock.patch.object(config.plugins, "_manifest", side_effect=AssertionError):
            p = self.plan(SITE + '\n[plugins.judge]\nprovider = "direct"\nsocket = "/j.sock"\n')
            self.assertEqual(p.problems, [])
            self.assertNotIn("judge", p.procs)
            self.assertNotIn("voice_require_controller", p.procs["core"].config)

    def test_missing_provider_and_old_setup_are_errors(self):
        site = SITE + '\n[plugins.judge]\n'
        self.assertIn("没有安装插件", " ".join(self.plan(site + 'provider = "retired"').problems))
        p = self.plan(site + f'provider = "intent"\nmodel_dir = "{self.root}"\nsetup = "/a"')
        self.assertIn("不支持 plugins.judge.setup", " ".join(p.problems))

    def test_intent_is_opt_in(self):
        p = self.plan(
            SITE + '\n[plugins.judge]\nprovider = "intent"\nmodel_dir = "/tmp"\nthreads = 4\npad_multiple = 16\n')
        self.assertEqual(p.problems, [])
        self.assertEqual(p.providers["judge"], "intent")
        self.assertFalse(p.procs["judge"].checkable)
        self.assertEqual(p.procs["judge"].module, "omni_agent.plugins.intent")

    def install(self, distribution, provider, module):
        info = self.root / f"{distribution}-1.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(f"Name: {distribution}\nVersion: 1\n")
        (info / "entry_points.txt").write_text(f"[omni_agent.plugins]\n{provider} = {module}\n")

    def test_external_plugin_reads_only_selected_metadata_without_import(self):
        directory = self.root / "acme_voice"
        directory.mkdir()
        (directory / "__init__.py").write_text("raise AssertionError('SDK imported')")
        manifest = directory / "plugin.toml"
        self.install("acme", "custom", "acme_voice")
        external = HEAD + '\n[plugins.voice]\nprovider = "custom"\n'
        with mock.patch.object(sys, "path", [str(self.root), *sys.path]):
            manifest.write_text('kind = "voice"\nsocket = "/custom.sock"\n')
            p = self.plan(external)
            self.assertEqual(p.problems, [])
            self.assertEqual(p.procs["core"].config["voice_socket"], "/custom.sock")
            manifest.write_text('kind = "voice"\nrequire_controller = "no"\n')
            self.assertIn("require_controller", " ".join(self.plan(external).problems))
            manifest.write_text("malformed")
            self.assertEqual(self.plan(SITE).problems, [])
            self.assertIn("读不了", " ".join(self.plan(external).problems))
            self.install("other", "custom", "other_voice")
            self.assertIn("重复注册", " ".join(self.plan(external).problems))

    def test_external_judge_module_is_set_by_its_entry_point(self):
        self.install("external", "custom", "acme_judge")
        self.install("collision", "intent", "vendor_intent")
        self.install("invalid", "bad", "acme_judge:factory")
        directory = self.root / "acme_judge"
        directory.mkdir()
        manifest = directory / "plugin.toml"
        site = SITE + '\n[plugins.judge]\nprovider = "custom"\n'
        with mock.patch.object(sys, "path", [str(self.root), *sys.path]):
            manifest.write_text('kind = "judge"\noptions = ["batch_size"]\n')
            p = self.plan(site + "batch_size = 4\n")
            self.assertEqual(p.problems, [])
            self.assertEqual(p.procs["judge"].module, "acme_judge")
            self.assertEqual(p.procs["judge"].args[-2:], ["--batch-size", "4"])
            self.assertIn("重复注册", " ".join(self.plan(site.replace("custom", "intent")).problems))
            self.assertIn("包名", " ".join(self.plan(site.replace("custom", "bad")).problems))
            manifest.write_text('kind = "judge"\noptions = ["socket"]\n')
            self.assertIn("保留参数", " ".join(self.plan(site).problems))

    def test_missing_or_malformed_voice_cannot_disable_wake_stop(self):
        for raw in ({}, {"plugins": True}, {"plugins": {"voice": 1}},
                    {"plugins": {"voice": {"provider": "voicekit", "require_controller": False}}}):
            with self.subTest(cfg=raw):
                p = config.plan({"stop_sources": ["app"], **raw}, self.paths)
                self.assertTrue(p.problems)

    def test_invalid_plugins_fail_closed(self):
        for extra, why in (
            ('[voice]\nsocket = "/v"', "迁移到 [plugins.voice]"),
            ('[judge]\nsocket = "/j"', "迁移到 [plugins.judge]"),
            ('[plugins.motion]\nprovider = "demo"', "不支持的插件接口"),
            ('[plugins.judge]', "要写 provider"),
            ('[plugins.judge]\nprovider = "../intent"', "无效的插件名"),
            ('[plugins.judge]\nprovider = "not-installed"', "没有安装插件"),
            ('[plugins.judge]\nprovider = "voicekit"', "不能提供 judge"),
            ('[plugins.judge]\nprovider = "direct"', "judge.socket 要写绝对路径"),
            ('[plugins.judge]\nprovider = "intent"\nmodel_dir = "/tmp"\nmodule = "foo"', "不认识的字段"),
            ('[plugins.judge]\nprovider = "intent"\nsocket = "/j.sock"', "socket 由启动器填"),
            ('[core]\nvoice_require_controller = false', "由启动器"),
        ):
            with self.subTest(extra=extra):
                self.assertIn(why, " ".join(self.plan(SITE + "\n" + extra + "\n").problems))


class RuntimeEntryPointTest(unittest.TestCase):
    def test_discovery_uses_only_the_current_group(self):
        ep = config.metadata.EntryPoint("example", "demo_body", "omni_agent.runtimes")
        with mock.patch.object(config.metadata, "entry_points", return_value=[ep]) as lookup:
            self.assertEqual(config.runtime_module("example"), "demo_body")
        lookup.assert_called_once_with(group="omni_agent.runtimes")

    def test_ambiguous_runtime_does_not_start(self):
        entries = [config.metadata.EntryPoint("demo", module, config.RUNTIME_ENTRY_POINTS)
                   for module in ("one", "two")]
        with mock.patch.object(config.metadata, "entry_points", return_value=entries):
            p = config.plan({"runtime": {"name": "demo"}, "plugins": {"voice": {"provider": "direct", "socket": "/v"}},
                             "stop_sources": ["remote"]}, Paths())
        self.assertEqual(len(p.problems), 1)
        self.assertIn("重复注册", p.problems[0])
        self.assertNotIn("runtime", p.procs)


class PlanTest(Base):
    def test_text_requires_an_explicit_mode_and_independent_stop(self):
        for source in ("estop", "remote"):
            p = self.plan(TEXT.replace("estop", source))
            self.assertEqual(p.problems, [])
            self.assertEqual(list(p.procs), ["core"])
            self.assertEqual(p.providers, {})
            self.assertEqual(p.procs["core"].config["text_socket"], str(self.paths.socket("text")))
            self.assertFalse(p.procs["core"].config["voice_socket"])
        for text, error in (
            ('stop_sources = ["estop"]', "[plugins.voice]"),
            ('interaction = "text"', "stop_sources"),
            ('interaction = "text"\nstop_sources = ["app"]', "estop"),
            ('interaction = "txt"\n' + SITE, "interaction"),
            (TEXT + VOICE, "[plugins.voice]"),
            (TEXT.replace('[robot]', '[robot]\nwake_word = "你好"'), "wake_word"),
            (TEXT + '\n[core]\nvoice_socket = "/v"', "由启动器"),
            (SITE + '\n[core]\ntext_socket = "/t"', "由启动器"),
            (TEXT + PLANNER + '\n[planner]\ntext_only = false', "由启动器"),
            (TEXT.replace("/run/visitor-robot/body.sock", str(self.paths.socket("text"))), "占用"),
        ):
            with self.subTest(text=text):
                self.assertIn(error, " ".join(self.plan(text).problems))

    def test_split(self):
        p = self.plan()
        self.assertEqual(p.problems, [])
        self.assertEqual(list(p.procs), ["runtime", "core", "planner"])
        run = str(self.paths.run)
        self.assertEqual(p.procs["runtime"].config, {"socket": f"{run}/body.sock"})
        core = p.procs["core"].config
        self.assertEqual((core["body_socket"], core["planner_socket"], core["voice_socket"]),
                         (f"{run}/body.sock", f"{run}/planner.sock", "/run/voicekit/voice.sock"))
        self.assertEqual(core["state_dir"], f"{self.paths.state}/core")      # 记忆库在这里（ADR-0008）
        self.assertNotIn("judge_socket", core["fast"])
        self.assertEqual(p.procs["core"].groups, [MY_GROUP])
        planner = p.procs["planner"].config
        self.assertEqual(planner["robot"]["name"], "旺财")
        self.assertEqual((planner["socket"], planner["state_dir"]),
                         (f"{run}/planner.sock", f"{self.paths.state}/planner"))
        self.assertTrue(p.procs["planner"].secrets)
        self.assertFalse(p.procs["core"].secrets)
        self.assertNotIn("skills", planner)

    def test_planner_skills(self):
        """[[planner.skills]]（现场的固定做法）原样交给慢脑，字段由慢脑自己的 --check 校验。"""
        skill = (
            '\n[[planner.skills]]\nname = "找会议室"\nwhen = "用户让你找会议室"\nsteps = """\n1. 去会议室A。'
            '\n2. 回起点。\n"""\n'
        )
        p = self.plan(SITE + skill)
        self.assertEqual(p.problems, [])
        self.assertEqual(p.procs["planner"].config["skills"],
                         [{"name": "找会议室", "when": "用户让你找会议室", "steps": "1. 去会议室A。\n2. 回起点。\n"}])

    def test_judge(self):
        model = self.root / "model"
        model.mkdir()
        p = self.plan(
            SITE + f'\n[plugins.judge]\nprovider = "intent"\nmodel_dir = "{model}"\nthreads = 4\npad_multiple = 16\n'
        )
        self.assertEqual(p.problems, [])
        self.assertEqual(list(p.procs), ["runtime", "judge", "core", "planner"])
        sock = str(self.paths.socket("judge"))
        self.assertEqual(p.procs["judge"].args,
                         ["--socket", sock, "--model-dir", str(model), "--threads", "4", "--pad-multiple", "16"])
        self.assertEqual(p.procs["core"].config["fast"]["judge_socket"], sock)
        self.assertEqual(p.procs["core"].config["fast"]["judge_labels"]["stop"], "停下")  # 模板的白名单还在

    def test_problems(self):
        cases = [
            ("stop_sources = []", "至少声明一个停止来源"),
            ('stop_sources = ["voice"]', "不认识 voice"),
            ('[plugins.voice]\nprovider = "direct"\nsocket = ""', r"\[plugins\.voice\] socket 要填"),
            ('[plugins.voice]\nprovider = "direct"\nsocket = "voice.sock"', "要写绝对路径"),
            (
                '[plugins.voice]\nprovider = "direct"\nsocket = "/v.sock"\ngroup = "no-such-group-x"',
                "没有组 no-such-group-x",
            ),
            ('[plugins.voice]\nprovider = "direct"\nsocket = "/v.sock"\nvia = "omni"', "只认 socket、group，多了 via"),
            ('[core]\nbody_socket = "/tmp/b.sock"', "core.body_socket 由启动器按固定位置填"),
            ('[core]\nstate_dir = "/tmp"', "core.state_dir 由启动器按固定位置填"),
            ('[planner]\nstate_dir = "/tmp"', "planner.state_dir 由启动器按固定位置填"),
            ('[runtime]\nsocket = "/tmp/b.sock"', "runtime.socket 由启动器按固定位置填"),
            ('[runtime]\nname = "g1"', "没装本体 runtime 'g1'"),
            ('camera_owner = "plugin"', "视觉还没接"),
            ("[mcp]", "MCP 工具还没接"),
            ("colour = 1", "不认识的配置项 colour"),
            (
                '[plugins.judge]\nprovider = "intent"\nmodel_dir = "/no/such/dir"',
                "judge.model_dir 指的 /no/such/dir 不存在",
            ),
            (
                '[plugins.judge]\nprovider = "intent"\nmodel_dir = "/tmp"\n[core.fast]\njudge_socket = "/j.sock"',
                "core.fast.judge_socket 不要写",
            ),
            ('[plugins.judge]\nprovider = "intent"\nmodel_dir = "/tmp"\nlayers = 3',
             r"\[plugins\.judge\] 不认识的字段：layers"),
        ]
        for extra, message in cases:
            with self.subTest(extra=extra):
                site = HEAD + PLANNER if extra.startswith("[plugins.voice]") else SITE
                # 顶层的键要写在所有表前面
                p = self.plan(site + "\n" + extra + "\n" if extra.startswith("[") else extra + "\n" + site)
                self.assertRegex("；".join(p.problems), message)

    def test_optional_parts(self):
        p = self.plan(HEAD + VOICE + '\n[runtime]\nname = ""\n')
        self.assertEqual(p.problems, [])
        self.assertEqual(list(p.procs), ["core"])
        self.assertTrue(any("没配慢脑" in w for w in p.warnings))
        self.assertTrue(any("不由启动器起" in w for w in p.warnings))

    def test_external_runtime(self):
        # 客户自己起的 runtime：别的用户、自己的目录，套接字按组授权
        p = self.plan(SITE + f'\n[runtime]\nname = ""\nsocket = "/run/acme/body.sock"\ngroup = "{MY_GROUP}"\n')
        self.assertEqual(p.problems, [])
        self.assertNotIn("runtime", p.procs)
        self.assertEqual(p.procs["core"].config["body_socket"], "/run/acme/body.sock")
        self.assertEqual(p.procs["core"].groups, [MY_GROUP])  # 和语音前端同一个组，只加一次
        self.assertTrue(any("/run/acme/body.sock 说本体契约" in w for w in p.warnings))
        cases = [
            ('name = ""\nsetup = "/opt/ros/setup.bash"', "只认 socket、group，多了 setup"),
            ('name = ""\nsocket = "body.sock"', "runtime.socket 要写绝对路径"),
            ('name = ""\ngroup = "no-such-group-x"', "没有组 no-such-group-x（runtime.group）"),
            (f'group = "{MY_GROUP}"', "runtime.group 只给不由启动器起的 runtime 用"),
        ]
        for extra, message in cases:
            with self.subTest(extra=extra):
                p = self.plan(SITE + "\n[runtime]\n" + extra + "\n")
                self.assertRegex("；".join(p.problems), message)

    def test_external_judge(self):
        # 客户自己起的判断服务：别的语言、别的用户，套接字按组授权；启动器不起 Intent 插件
        # 语音前端不按组授权：组只能来自 judge
        voice = '\n[plugins.voice]\nprovider = "direct"\nsocket = "/run/voicekit/voice.sock"\n'
        p = self.plan(
            HEAD
            + voice
            + PLANNER
            + f'\n[plugins.judge]\nprovider = "direct"\nsocket = "/run/acme/judge.sock"\ngroup = "{MY_GROUP}"\n'
        )
        self.assertEqual(p.problems, [])
        self.assertEqual(list(p.procs), ["runtime", "core", "planner"])
        self.assertEqual(p.procs["core"].config["fast"]["judge_socket"], "/run/acme/judge.sock")
        self.assertEqual(p.procs["core"].groups, [MY_GROUP])
        self.assertTrue(any("/run/acme/judge.sock 说判断服务契约" in w for w in p.warnings))
        cases = [
            ('socket = "/run/acme/judge.sock"\nmodel_dir = "/m"', "只认 socket、group，多了 model_dir"),
            ('socket = "judge.sock"', "judge.socket 要写绝对路径"),
            ('socket = "/j.sock"\ngroup = "no-such-group-x"', "没有组 no-such-group-x（plugins.judge.group）"),
            (f'group = "{MY_GROUP}"', "judge.group 只给自己起的判断服务用"),
        ]
        for extra, message in cases:
            with self.subTest(extra=extra):
                provider = "direct" if extra.startswith("socket") else "intent"
                p = self.plan(SITE + f'\n[plugins.judge]\nprovider = "{provider}"\n' + extra + "\n")
                self.assertRegex("；".join(p.problems), message)
        p = self.plan(SITE + '\n[core.fast]\njudge_socket = "/j.sock"\n')  # 没写 [plugins.judge] 也不能绕过去
        self.assertRegex("；".join(p.problems), "core.fast.judge_socket 不要写：判断服务写在 \\[plugins\\.judge\\]")

    def test_no_package_installation_from_site_config(self):
        plan = self.plan(SITE + '\n[runtime]\npackage = "my-runtime"\n')
        self.assertIn("不支持 runtime.package", " ".join(plan.problems))
        self.assertNotIn("package", plan.procs["runtime"].config)

    def test_setup_script_wraps_command(self):
        proc = config.Proc("runtime", "t", "fake_demo", {}, setup="/opt/ros/setup.bash")
        argv = proc.command("/py", Path("/run/x.json"))
        self.assertEqual(argv[:2], ["/bin/bash", "-c"])
        self.assertEqual(argv[2], "source /opt/ros/setup.bash && exec /py -m omni_agent.system_site fake_demo "
                                  "--config /run/x.json")

    def test_system_site_appends_system_packages_after_the_venv(self):
        """写了 setup 的进程经 system_site 起：系统的包目录接在 sys.path 最后，模块照 python -m 跑。"""
        with tempfile.TemporaryDirectory() as tmp:
            system, mods = Path(tmp, "dist-packages"), Path(tmp, "mods")
            system.mkdir()
            mods.mkdir()
            (mods / "probe.py").write_text("import json, sys\nprint(json.dumps({'name': __name__, 'argv': sys.argv[1:],"
                                           " 'path': sys.path}))\n", encoding="utf-8")
            hook = Path(tmp, "hook")
            hook.mkdir()
            # 假的系统包目录：顶替 site.getsitepackages 的结果（另加一个不存在的，要被去掉）
            (hook / "sitecustomize.py").write_text(
                f"import site\nsite.getsitepackages = lambda prefixes=None: [{str(system)!r}, '/nonexistent']\n",
                encoding="utf-8")
            env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(hook), str(mods), str(REPO / "deploy")])}
            r = subprocess.run([sys.executable, "-m", "omni_agent.system_site", "probe", "a", "--b"],
                               capture_output=True, text=True, env=env, check=True)
            out = json.loads(r.stdout)
            self.assertEqual((out["name"], out["argv"]), ("__main__", ["a", "--b"]))
            self.assertEqual(out["path"][-1], str(system))
            self.assertNotIn("/nonexistent", out["path"])


class CheckTest(Base):
    def test_text_check_with_and_without_planner(self):
        for extra in ("", PLANNER):
            self.write_site(TEXT + extra)
            p, out = self.check()
            self.assertIsNotNone(p, out)
            self.assertIn("核心配置通过", out)
            self.assertIn("omni-agent chat", out)
            if extra:
                self.assertIn("慢脑配置通过", out)
                self.assertIs(p.procs["planner"].config["text_only"], True)

    def check(self):
        stack, out = quiet()
        with stack:
            p = cli.check(self.paths, self.paths.site, sys.executable)
        return p, out.getvalue()

    def test_passes_through_each_process(self):
        self.write_site()
        p, out = self.check()
        self.assertIsNotNone(p, out)
        self.assertIn("demo 配置通过", out)
        self.assertIn("核心配置通过", out)
        self.assertIn("慢脑配置通过", out)

    def test_process_checks_fail(self):
        cases = [
            (SITE.replace("context_window = 131072", "context_window = 0"), "planner：慢脑配置不通过"),
            (SITE.replace('model = "m1"', 'model = ""'), "model.model 要填"),
            (SITE + '\n[[planner.skills]]\nname = "找会议室"\nwhen = "用户让你找会议室"\n', "缺少字段：steps"),
            (SITE + "\n[core.limits]\nwake_window_s = 0\n", "core：核心配置不通过"),
            (SITE + "\n[runtime]\nbad = true\n", "runtime：demo 配置不通过"),
        ]
        for text, message in cases:
            with self.subTest(message=message):
                self.write_site(text)
                p, out = self.check()
                self.assertIsNone(p)
                self.assertIn(message, out)

    def test_model_key(self):
        self.write_site(key="")
        p, out = self.check()
        self.assertIsNone(p)
        self.assertIn(f"在 {self.paths.secrets} 写 LLM_API_KEY", out)
        os.environ["LLM_API_KEY"] = "sk-env"  # 开发机：从环境变量（.env）来
        p, out = self.check()
        self.assertIsNotNone(p, out)

    def test_all_process_errors_are_reported(self):
        self.write_site()
        response = subprocess.CompletedProcess([], 2, "model missing\n", "bad input\n")
        with mock.patch.object(cli.subprocess, "run", return_value=response):
            plan, output = self.check()
        self.assertIsNone(plan)
        self.assertIn("model missing\nbad input", output)


class ChatTest(unittest.IsolatedAsyncioTestCase):
    async def test_chat_connects_to_launched_core_without_voice_or_body(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            paths = Paths(Path(root))
            paths.etc.mkdir(parents=True)
            paths.site.write_text(TEXT.replace("/run/visitor-robot/body.sock", str(paths.socket("body"))))
            cmd = [sys.executable, "-m", "omni_agent", "--root", root]
            env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, [REPO / "deploy", REPO / "robot_brain/src"])))
            core = await asyncio.create_subprocess_exec(*cmd, "run", "core", env=env, stderr=asyncio.subprocess.PIPE)
            client = None
            try:
                async with asyncio.timeout(5):
                    while not paths.socket("text").is_socket():
                        if core.returncode is not None:
                            self.fail((await core.stderr.read()).decode())
                        await asyncio.sleep(0.01)
                    client = await asyncio.create_subprocess_exec(
                        *cmd, "chat", env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
                    self.assertIn("/stop", (await client.stdout.readline()).decode())
                    client.stdin.write(b"/stop\n")
                    self.assertIn("无法确认", (await client.stdout.readline()).decode())
                    client.stdin.write(b"/quit\n")
                    self.assertEqual(await client.wait(), 0)
            finally:
                for proc in (client, core):
                    if proc is not None and proc.returncode is None:
                        proc.terminate()
                        await asyncio.wait_for(proc.wait(), 4)
            self.assertFalse(paths.socket("text").exists())


class RunTest(Base):
    def test_text_run_and_status(self):
        self.write_site(TEXT)
        code, out, execv = self.run_proc("core")
        self.assertEqual(code, 0, out)
        execv.assert_called_once()
        raw = json.loads((self.paths.run / "core.json").read_text())
        self.assertEqual(raw["text_socket"], str(self.paths.socket("text")))
        self.assertFalse(raw["voice_socket"])
        stack, out = quiet()
        with stack:
            self.assertEqual(cli.status(self.paths, FakeHost(), self.paths.site), 0)
        self.assertIn("text.sock", out.getvalue())
        self.assertNotIn("语音前端", out.getvalue())

    def run_proc(self, name):
        stack, out = quiet()
        with stack, mock.patch.object(cli.os, "execv") as execv:
            code = cli.run(self.paths, self.paths.site, name, "/venv/bin/python")
        return code, out.getvalue(), execv

    def test_writes_json_then_execs(self):
        self.write_site()
        code, _, execv = self.run_proc("core")
        path = self.paths.run / "core.json"
        execv.assert_called_once_with("/venv/bin/python",
                                      ["/venv/bin/python", "-m", "robot_brain.core", "--config", str(path)])
        self.assertEqual(json.loads(path.read_text())["voice_socket"], "/run/voicekit/voice.sock")

    def test_refuses(self):
        self.write_site("stop_sources = []\n" + SITE)
        code, out, execv = self.run_proc("core")
        self.assertEqual(code, 1)
        self.assertIn("至少声明一个停止来源", out)
        execv.assert_not_called()
        self.write_site()
        code, out, execv = self.run_proc("judge")
        self.assertEqual(code, 1)
        self.assertIn("judge 在这台机器上没开；开着的：runtime、core、planner", out)


class StatusTest(Base):
    def test_status(self):
        self.write_site()
        stack, out = quiet()
        with stack:
            code = cli.status(self.paths, FakeHost(), self.paths.site)
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn(f"omni-agent {cli.version()}", text)
        self.assertIn("omni-agent-core.service        active", text)
        self.assertIn(f"{self.paths.run}/planner.sock 不在", text)
        self.assertIn("语音前端", text)
        self.assertNotIn("判断服务", text)

    def test_status_external_judge(self):
        self.write_site(SITE + '\n[plugins.judge]\nprovider = "direct"\nsocket = "/run/acme/judge.sock"\n')
        stack, out = quiet()
        with stack:
            cli.status(self.paths, FakeHost(), self.paths.site)
        self.assertIn("判断服务（不归启动器起）       /run/acme/judge.sock 不在", out.getvalue())


if __name__ == "__main__":
    unittest.main()
