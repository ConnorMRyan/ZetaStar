from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_SC2_PATH = r"Z:\Blizzard\StarCraft II"
ENTRYPOINT_IMPORTS = {
    "bot package": "import bot",
    "run module": "import run",
    "ladder tester": "import runpy; runpy.run_path('bot/ladder_tester.py', run_name='_ladder_tester_test')",
}


class TestSc2PathConfiguration(unittest.TestCase):
    def run_entrypoint(self, import_statement: str, configured_path: str | None) -> str:
        env = os.environ.copy()
        env.pop("SC2PATH", None)
        if configured_path is not None:
            env["SC2PATH"] = configured_path

        result = subprocess.run(
            [sys.executable, "-c", f"{import_statement}; import os; print(os.environ['SC2PATH'])"],
            cwd=PROJECT_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip().splitlines()[-1]

    def test_entrypoints_restore_default_sc2_installation_path(self):
        for name, import_statement in ENTRYPOINT_IMPORTS.items():
            with self.subTest(entrypoint=name):
                self.assertEqual(self.run_entrypoint(import_statement, None), DEFAULT_SC2_PATH)

    def test_entrypoints_preserve_explicit_sc2_installation_path(self):
        configured_path = r"C:\Custom\StarCraft II"
        for name, import_statement in ENTRYPOINT_IMPORTS.items():
            with self.subTest(entrypoint=name):
                self.assertEqual(self.run_entrypoint(import_statement, configured_path), configured_path)


if __name__ == "__main__":
    unittest.main()