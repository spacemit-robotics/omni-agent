"""Verify the documented demo works without installed packages or submodules."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class DemoTest(unittest.TestCase):
    def test_standalone_demo(self):
        demo = Path(__file__).resolve().parents[2] / "examples" / "demo.py"
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run([sys.executable, "-I", "-S", "-B", str(demo)], cwd=tmp,
                                    capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("succeeded verified", result.stdout)
        self.assertIn("canceled halted=True", result.stdout)
