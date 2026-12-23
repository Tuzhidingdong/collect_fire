from __future__ import annotations

import importlib.util
import io
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

CLI_PATH = ROOT / ".agents" / "skills" / "collect-fire" / "scripts" / "collectfire_cli.py"
SPEC = importlib.util.spec_from_file_location("collectfire_cli_encoding_test", CLI_PATH)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError(f"cannot load CLI module from {CLI_PATH}")
cli = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cli)


class CliConsoleEncodingTests(unittest.TestCase):
    def test_main_reconfigures_gbk_console_before_json_with_nonbreaking_space(self):
        stdout = io.TextIOWrapper(io.BytesIO(), encoding="cp936")
        stderr = io.TextIOWrapper(io.BytesIO(), encoding="cp936")

        class FakeParser:
            def parse_args(self, argv):
                return SimpleNamespace(
                    func=lambda _args: (cli._print({"title": "A\u00a0B"}) or 0)
                )

        try:
            with (
                patch.object(sys, "stdout", stdout),
                patch.object(sys, "stderr", stderr),
                patch.object(cli, "build_parser", return_value=FakeParser()),
            ):
                self.assertEqual(cli.main([]), 0)
                stdout.flush()
                stderr.flush()

            self.assertEqual(stdout.encoding.lower(), "utf-8")
            self.assertEqual(stdout.errors, "replace")
            self.assertEqual(stderr.encoding.lower(), "utf-8")
            self.assertEqual(stderr.errors, "replace")
            output = stdout.buffer.getvalue().decode("utf-8")
            self.assertIn("A\u00a0B", output)
            self.assertIn('"title"', output)
        finally:
            stdout.close()
            stderr.close()


if __name__ == "__main__":
    unittest.main()
