"""Discover the runtime shipped inside the plugin before development checkouts."""

from __future__ import annotations

import json
import os
import platform
from pathlib import Path
from typing import Any, Dict, Optional


PLUGIN_ROOT = Path(__file__).resolve().parents[2]


def platform_key() -> str:
    system = platform.system().lower()
    machine = platform.machine().lower()
    arch = "arm64" if machine in ("arm64", "aarch64") else "x86_64"
    return "{0}-{1}".format("macos" if system == "darwin" else system, arch)


def bundled_helper(root: Optional[Path] = None) -> Optional[str]:
    plugin_root = Path(root) if root is not None else PLUGIN_ROOT
    name = "omniscient-helper.exe" if os.name == "nt" else "omniscient-helper"
    path = plugin_root / "runtime" / platform_key() / "bin" / name
    return str(path) if path.is_file() else None


def bundled_signaling(root: Optional[Path] = None) -> Optional[str]:
    plugin_root = Path(root) if root is not None else PLUGIN_ROOT
    path = plugin_root / "runtime" / "signaling_server.py"
    return str(path) if path.is_file() else None


def package_manifest(root: Optional[Path] = None) -> Dict[str, Any]:
    plugin_root = Path(root) if root is not None else PLUGIN_ROOT
    try:
        value = json.loads((plugin_root / "runtime" / "manifest.json").read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}
