from __future__ import annotations

import importlib.util
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts" / "sandbox" / "generate_wsb.py"
SPEC = importlib.util.spec_from_file_location("generate_wsb", SCRIPT_PATH)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError(f"cannot load Windows Sandbox generator from {SCRIPT_PATH}")
generate_wsb = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(generate_wsb)


class SandboxConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.repo_root = Path(self.temp_dir.name) / "collect_fire"
        (self.repo_root / "data").mkdir(parents=True)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _parse_default_config(self) -> ET.Element:
        return generate_wsb.build_wsb_config(self.repo_root)

    def test_default_security_and_resource_settings(self):
        config = self._parse_default_config()
        self.assertEqual(config.findtext("MemoryInMB"), "4096")
        self.assertEqual(config.findtext("Networking"), "Enable")
        self.assertEqual(config.findtext("AudioInput"), "Disable")
        self.assertEqual(config.findtext("VideoInput"), "Disable")
        self.assertEqual(config.findtext("PrinterRedirection"), "Disable")

    def test_repository_and_data_mapping_permissions(self):
        config = self._parse_default_config()
        mapped = config.findall("./MappedFolders/MappedFolder")
        self.assertEqual(len(mapped), 2)

        mappings = {
            item.findtext("SandboxFolder"): {
                "host": item.findtext("HostFolder"),
                "read_only": item.findtext("ReadOnly"),
            }
            for item in mapped
        }
        self.assertEqual(
            mappings[r"C:\collect_fire"],
            {"host": str(self.repo_root.resolve()).replace("/", "\\"), "read_only": "true"},
        )
        self.assertEqual(
            mappings[r"C:\collect_fire_data"],
            {
                "host": str((self.repo_root / "data").resolve()).replace("/", "\\"),
                "read_only": "false",
            },
        )

    def test_logon_command_runs_bootstrap_from_read_only_mapping(self):
        config = self._parse_default_config()
        command = config.findtext("./LogonCommand/Command") or ""
        self.assertIn(r"C:\collect_fire\scripts\sandbox\bootstrap_sandbox.ps1", command)
        self.assertIn("powershell.exe", command)

    def test_write_uses_ignored_data_sandbox_location_and_valid_xml(self):
        output = generate_wsb.write_wsb(self.repo_root)
        self.assertEqual(output, self.repo_root / "data" / "sandbox" / "collect_fire.wsb")
        parsed = ET.parse(output).getroot()
        self.assertEqual(parsed.tag, "Configuration")
        self.assertEqual(parsed.findtext("MemoryInMB"), "4096")

    def test_rejects_unreasonably_small_memory(self):
        with self.assertRaises(ValueError):
            generate_wsb.build_wsb_config(self.repo_root, memory_mb=512)


if __name__ == "__main__":
    unittest.main()
