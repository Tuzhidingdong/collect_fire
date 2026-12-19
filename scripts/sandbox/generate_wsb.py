#!/usr/bin/env python3
"""Generate a machine-local Windows Sandbox configuration for collect_fire.

The generated .wsb contains an absolute host path and is intentionally written
under data/, which is ignored by Git. Never commit the generated configuration.
"""
from __future__ import annotations

import argparse
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

DEFAULT_MEMORY_MB = 4096
SANDBOX_REPO = r"C:\collect_fire"
SANDBOX_DATA = r"C:\collect_fire_data"
BOOTSTRAP_SCRIPT = r"C:\collect_fire\scripts\sandbox\bootstrap_sandbox.ps1"


def _host_path(path: Path) -> str:
    """Return an absolute path in the host's Windows path notation."""
    return str(path.resolve()).replace("/", "\\")


def build_wsb_config(repository_root: Path, memory_mb: int = DEFAULT_MEMORY_MB) -> ET.Element:
    """Build the Windows Sandbox XML configuration without writing a file."""
    if memory_mb < 1024:
        raise ValueError("memory_mb must be at least 1024")

    root = Path(repository_root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"repository root is not a directory: {root}")
    data_dir = root / "data"
    if not data_dir.is_dir():
        raise ValueError(f"repository data directory does not exist: {data_dir}")

    configuration = ET.Element("Configuration")
    ET.SubElement(configuration, "MemoryInMB").text = str(memory_mb)
    ET.SubElement(configuration, "Networking").text = "Enable"
    ET.SubElement(configuration, "AudioInput").text = "Disable"
    ET.SubElement(configuration, "VideoInput").text = "Disable"
    ET.SubElement(configuration, "PrinterRedirection").text = "Disable"

    mapped_folders = ET.SubElement(configuration, "MappedFolders")
    for host_folder, sandbox_folder, read_only in (
        (root, SANDBOX_REPO, "true"),
        (data_dir, SANDBOX_DATA, "false"),
    ):
        mapped_folder = ET.SubElement(mapped_folders, "MappedFolder")
        ET.SubElement(mapped_folder, "HostFolder").text = _host_path(host_folder)
        ET.SubElement(mapped_folder, "SandboxFolder").text = sandbox_folder
        ET.SubElement(mapped_folder, "ReadOnly").text = read_only

    logon_command = ET.SubElement(configuration, "LogonCommand")
    ET.SubElement(logon_command, "Command").text = (
        "powershell.exe -NoProfile -ExecutionPolicy Bypass "
        f'-File "{BOOTSTRAP_SCRIPT}"'
    )
    return configuration


def write_wsb(repository_root: Path, memory_mb: int = DEFAULT_MEMORY_MB) -> Path:
    """Write the generated configuration to data/sandbox/collect_fire.wsb."""
    root = Path(repository_root).resolve(strict=True)
    output_dir = root / "data" / "sandbox"
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / "collect_fire.wsb"

    configuration = build_wsb_config(root, memory_mb=memory_mb)
    ET.indent(configuration, space="  ")
    tree = ET.ElementTree(configuration)
    tree.write(output_path, encoding="utf-8", xml_declaration=True)
    return output_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[2],
        help="repository root (defaults to the root containing this script)",
    )
    parser.add_argument(
        "--memory-mb", type=int, default=DEFAULT_MEMORY_MB,
        help=f"sandbox memory in MiB (default: {DEFAULT_MEMORY_MB})",
    )
    args = parser.parse_args(argv)
    try:
        output = write_wsb(args.repo_root, memory_mb=args.memory_mb)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"Generated machine-local Windows Sandbox config: {output}")
    print("Do not commit this .wsb file; it contains an absolute host path.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
