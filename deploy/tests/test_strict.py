"""The CI exit status must reflect the exact coverage declared by a provider."""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from omni_agent import cli, conformance as conf  # noqa: E402


class StrictTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.profile = Path(tmp.name) / "test.toml"
        self.report = Path(tmp.name) / "results.json"

    def invoke(self, expect, outcomes, *, only="BC-1,SC-3", contract="body", strict=True):
        self.profile.write_text('socket = "stub.sock"\n' + expect, encoding="utf-8")
        args = ["conformance", contract, "--profile", str(self.profile), "--only", only, "--json", str(self.report)]
        if strict:
            args.append("--strict")
        results = [conf.Result(case, "test", outcome) for case, outcome in outcomes]
        with mock.patch.object(conf, "run_" + contract, return_value=results) as run:
            with contextlib.redirect_stderr(io.StringIO()):
                code = cli.main(args)
            if code == 2:
                run.assert_not_called()
            else:
                run.assert_awaited_once()
        return code

    def test_preflight_before_start(self):
        for section in ("", "[expect]", "[expect]\ntotal = true", "[expect]\ntotal = 0",
                        "[expect]\ntotal = 2\ntypo = []", "[expect]\ntotal = 33",
                        '[expect]\ntotal = 2\nskip = "BC-1"', '[expect]\ntotal = 2\nna = ["BC-2"]',
                        '[expect]\ntotal = 2\nskip = ["BC-1", "BC-1"]',
                        '[expect]\ntotal = 2\nskip = ["SC-3"]\nna = ["SC-3"]'):
            with self.subTest(section=section):
                self.assertEqual(self.invoke(section, []), 2)
        self.assertEqual(self.invoke("[expect]\ntotal = 1", [], only="missing-*"), 2)

    def test_exact_sets_and_json_on_failure(self):
        section = '[expect]\ntotal = 2\nskip = ["BC-1"]\nna = ["SC-3"]'
        self.assertEqual(self.invoke(section, [("BC-1", "skip"), ("SC-3", "na")]), 0)
        self.assertEqual(self.invoke(section, [("BC-1", "na"), ("SC-3", "skip")]), 1)
        self.assertEqual(self.invoke(section, [("BC-1", "pass"), ("SC-3", "na")]), 1)
        self.assertEqual(json.loads(self.report.read_text())[0]["outcome"], "pass")

    def test_results_must_cover_selected_ids_once(self):
        section = "[expect]\ntotal = 2"
        self.assertEqual(self.invoke(section, [("BC-1", "pass"), ("SC-3", "pass")]), 0)
        for outcome in ("fail", "error", "skip", "na", "unknown"):
            self.assertEqual(self.invoke(section, [("BC-1", "pass"), ("SC-3", outcome)]), 1)
        for ids in ([], ["BC-1"], ["BC-1", "BC-1"], ["SC-3", "BC-2"]):
            self.assertEqual(self.invoke(section, [(case, "pass") for case in ids]), 1)

    def test_judge(self):
        args = dict(only="JG-6", contract="judge")
        self.assertEqual(self.invoke("[expect]\ntotal = 1", [("JG-6", "skip")], **args), 1)
        self.assertEqual(self.invoke('[expect]\ntotal = 1\nskip = ["JG-6"]', [("JG-6", "skip")], **args), 0)
        self.assertEqual(self.invoke("[expect]\ntotal = 1", [], only="BC-*", contract="judge"), 2)

    def test_default_preserves_diagnostic_mode(self):
        self.assertEqual(self.invoke("", [], only="missing", strict=False), 0)
        self.assertEqual(self.invoke("", [("BC-1", "skip"), ("SC-3", "na")], strict=False), 0)
        self.assertEqual(self.invoke("", [("BC-1", "error")], strict=False), 1)
