"""Offline tests of deb units, configuration import and opt-in service selection."""

import contextlib
import grp
import io
import os
import shutil
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "deploy"), str(REPO / "robot_brain/src")]

from omni_agent import cli, config, units  # noqa: E402

EXAMPLES = REPO / "examples/external_body"
TEXT = (EXAMPLES / "text.toml").read_text(encoding="utf-8")
PLANNER = (EXAMPLES / "planner.toml").read_text(encoding="utf-8")


class DebianTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.paths = config.Paths(self.root)
        self.paths.etc.mkdir(parents=True)
        shutil.copytree(REPO / "debian/systemd", self.paths.vendor_units)
        self.host = mock.create_autospec(cli.Host, instance=True)
        self.host.services_stopped.return_value = True
        self.ctl = ["systemctl", "--root", str(self.root)]
        self.dropin = self.paths.units / "omni-agent-core.service.d/50-omni-agent-groups.conf"
        env = mock.patch.dict(os.environ, PYTHONPATH=f"{REPO}/deploy:{REPO}/robot_brain/src")
        env.start()
        self.addCleanup(env.stop)

    def enable(self, text=None):
        source = None
        if text is not None:
            source = self.root / "app.toml"
            source.write_text(text, encoding="utf-8")
        output = io.StringIO()
        with contextlib.redirect_stderr(output), contextlib.redirect_stdout(output):
            result = cli.enable(self.paths, self.host, sys.executable, source)
        self.output = output.getvalue()
        return result

    def test_units(self):
        version = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]
        self.assertTrue((REPO / "debian/changelog").read_text().startswith(f"{config.PACKAGE} ({version}) "))
        for proc in config.ORDER:
            data = (self.paths.vendor_units / units.unit_name(proc)).read_text()
            self.assertIn(f"ExecStart=/usr/bin/omni-agent run {proc}\n", data)
            self.assertIn("User=omni-agent\n", data)
            self.assertIn("WantedBy=omni-agent.target\n", data)
            self.assertEqual("EnvironmentFile=" in data, proc == "planner")
            self.assertNotIn("SupplementaryGroups=", data)
        target = (self.paths.vendor_units / units.TARGET).read_text()
        self.assertNotIn("Wants=", target)
        self.assertNotIn("Requires=", target)

    def test_installed_runtime_is_opt_in_without_pip(self):
        package = self.root / "test_runtime.py"
        package.write_text("import sys\nassert '--check' in sys.argv\n")
        site = 'interaction = "text"\nstop_sources = ["remote"]\n[runtime]\nname = "acme"\n'
        with mock.patch.dict(os.environ, PYTHONPATH=f"{self.root}:{os.environ['PYTHONPATH']}"):
            with mock.patch.object(config, "runtime_module", return_value="test_runtime"):
                self.assertEqual(self.enable(site + 'package = "acme"\n'), 1)
                self.assertIn("runtime.package", self.output)
                self.assertFalse(self.paths.site.exists())
                self.host.run.assert_not_called()
                self.assertEqual(self.enable(site), 0, self.output)
        self.host.run.assert_called_once_with([*self.ctl, "enable", "omni-agent-runtime.service",
                                               "omni-agent-core.service", units.TARGET])

    def test_text_only_and_no_autostart(self):
        self.assertEqual(self.enable(TEXT), 0, self.output)
        self.assertEqual(self.paths.site.read_text(encoding="utf-8"), TEXT)
        self.assertEqual(self.paths.site.stat().st_mode & 0o777, 0o640)
        self.host.run.assert_called_once_with([*self.ctl, "enable", "omni-agent-core.service", units.TARGET])
        self.assertFalse(self.paths.secrets.exists())
        self.assertFalse(self.dropin.exists())
        self.assertFalse((self.root / "opt/omni-agent").exists())
        self.host.reset_mock()
        self.assertEqual(self.enable(TEXT + "\n# changed"), 1)
        self.assertEqual(self.paths.site.read_text(encoding="utf-8"), TEXT)
        self.host.run.assert_not_called()

    def test_no_changes_on_validation_failure_or_missing_runtime(self):
        for text in (TEXT.replace("estop", "app"), TEXT + "group = 12\n",
                     TEXT + 'group = "bad group"\n', TEXT.replace("[runtime]", '[runtime]\nname = "missing"')):
            self.assertEqual(self.enable(text), 1)
            self.assertFalse(self.paths.site.exists())
        self.host.run.assert_not_called()

    def test_voice_and_external_groups_then_switch_back_to_text(self):
        group = grp.getgrgid(os.getgid()).gr_name
        site = (EXAMPLES / "robot.toml").read_text()
        site = site.replace("[plugins.voice]", f'group = "{group}"\n[plugins.voice]\ngroup = "{group}"')
        self.assertEqual(
            self.enable(site + f'\n[plugins.judge]\nprovider = "intent"\nmodel_dir = "{self.root}"\n'), 0, self.output)
        self.assertEqual(self.dropin.read_text(), f"[Service]\nSupplementaryGroups={group}\n")
        self.host.run.assert_called_once_with([*self.ctl, "enable", "omni-agent-judge.service",
                                               "omni-agent-core.service", units.TARGET])
        self.host.reset_mock()
        wants = self.paths.units / "omni-agent.target.wants"
        wants.mkdir()
        judge = "omni-agent-judge.service"
        (wants / judge).symlink_to(self.paths.vendor_units / judge)
        self.paths.site.write_text(TEXT)
        self.assertEqual(self.enable(), 0, self.output)
        self.assertFalse(self.dropin.exists())
        self.assertEqual(self.host.run.call_args_list, [
            mock.call([*self.ctl, "disable", judge]),
            mock.call([*self.ctl, "enable", "omni-agent-core.service", units.TARGET])])

    def test_planner_requires_service_file_not_cli_environment(self):
        with mock.patch.dict(os.environ, LLM_API_KEY="ignored"):
            self.assertEqual(self.enable(PLANNER), 1)
        self.paths.secrets.write_text("LLM_API_KEY=test-only\n")
        self.paths.secrets.chmod(0o644)
        self.assertEqual(self.enable(PLANNER), 1)
        self.host.run.assert_not_called()
        self.paths.secrets.chmod(0o600)
        self.assertEqual(self.enable(PLANNER), 0, self.output)
        self.host.run.assert_called_once_with([*self.ctl, "enable", "omni-agent-core.service",
                                               "omni-agent-planner.service", units.TARGET])
        self.assertNotIn("test-only", self.output)

    def test_legacy_conflict(self):
        self.paths.units.mkdir(parents=True)
        (self.paths.units / units.TARGET).write_text("# local override")
        self.assertEqual(self.enable(TEXT), 1)
        self.assertFalse(self.paths.site.exists())
        self.host.run.assert_not_called()
        with contextlib.redirect_stderr(io.StringIO()):
            for args in (["install"], ["upgrade", "1"], ["rollback"]):
                with self.assertRaises(SystemExit) as exit_code:
                    cli.main(["--root", str(self.root), *args])
                self.assertEqual(exit_code.exception.code, 2)

    def test_live_or_unknown_state_blocks_changes(self):
        self.host.services_stopped.return_value = False
        self.assertEqual(self.enable(TEXT), 1)
        self.assertFalse(self.paths.site.exists())
        self.host.run.assert_not_called()
        host = cli.Host()
        names = [units.TARGET, "omni-agent-core.service"]
        with mock.patch.object(Path, "is_dir", return_value=True), mock.patch.object(host, "output") as output:
            for response in ("inactive\nactive\n", "inactive\n", "", "activating\nfailed\n"):
                output.return_value = response
                self.assertFalse(host.services_stopped(config.Paths(), names))
            output.return_value = "failed\ninactive\n"
            self.assertTrue(host.services_stopped(config.Paths(), names))
