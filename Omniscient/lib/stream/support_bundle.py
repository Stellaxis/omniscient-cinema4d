"""Redacted support diagnostics bundle export with bounded C4D crash logs."""

from __future__ import annotations

import glob
import json
import os
import platform
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .artifacts import package_manifest
from .network_diagnostics import redact_path


MAX_CRASH_FILES = 5
MAX_CRASH_BYTES_PER_FILE = 256 * 1024


def _redact_obj(value: Any) -> Any:
    if isinstance(value, str):
        return redact_path(value)
    if isinstance(value, dict):
        return {str(k): _redact_obj(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_obj(item) for item in value]
    if isinstance(value, tuple):
        return [_redact_obj(item) for item in value]
    return value


def discover_c4d_crash_logs(
    *,
    search_roots: Optional[Iterable[str]] = None,
    max_files: int = MAX_CRASH_FILES,
) -> List[Path]:
    """Locate recent Cinema 4D crash logs sorted newest-first."""
    patterns: List[str] = []
    if search_roots is not None:
        for root in search_roots:
            base = Path(root)
            if base.is_dir():
                patterns.extend([
                    str(base / "*Cinema*"),
                    str(base / "*cinema*"),
                    str(base / "*_bugreport*"),
                    str(base / "*.ips"),
                    str(base / "*.crash"),
                    str(base / "*.txt"),
                ])
    elif sys.platform == "darwin":
        home = Path.home()
        patterns.extend([
            str(home / "Library/Logs/DiagnosticReports/*Cinema*"),
            str(home / "Library/Logs/DiagnosticReports/*cinema*"),
            str(home / "Library/Preferences/Maxon/*/_bugreports/*"),
        ])
    elif sys.platform.startswith("win"):
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            patterns.extend([
                os.path.join(local_app, "CrashDumps", "*Cinema*"),
                os.path.join(local_app, "Maxon", "*", "_bugreports", "*"),
            ])

    seen = set()
    files: List[Path] = []
    for pattern in patterns:
        for match in glob.glob(pattern):
            p = Path(match)
            if not p.is_file():
                continue
            rp = str(p.resolve())
            if rp in seen:
                continue
            seen.add(rp)
            files.append(p)

    files.sort(key=lambda item: item.stat().st_mtime if item.exists() else 0.0, reverse=True)
    return files[: max(0, int(max_files))]


def _read_bounded_redacted_tail(path: Path, max_bytes: int = MAX_CRASH_BYTES_PER_FILE) -> str:
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
            raw = handle.read(max_bytes)
        text = raw.decode("utf-8", errors="replace")
        return redact_path(text)
    except OSError as exc:
        return "Unable to read crash log: {0}".format(redact_path(str(exc)))


def export_support_bundle(
    runtime: Any,
    *,
    output_path: Optional[str] = None,
    crash_search_roots: Optional[Iterable[str]] = None,
) -> str:
    """Create a redacted diagnostic ZIP bundle and return its absolute file path."""
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    if output_path:
        zip_path = Path(output_path)
        zip_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        zip_path = Path(tempfile.gettempdir()) / "omniscient_c4d_diagnostics_{0}.zip".format(stamp)

    diagnostics_snapshot = {}
    if hasattr(runtime, "get_diagnostics_snapshot"):
        try:
            diagnostics_snapshot = runtime.get_diagnostics_snapshot()
        except Exception as exc:
            diagnostics_snapshot = {"error": str(exc)}

    reachability = {}
    if hasattr(runtime, "get_reachability_diagnostics"):
        try:
            reachability = runtime.get_reachability_diagnostics()
        except Exception as exc:
            reachability = {"error": str(exc)}

    bonjour = {}
    if hasattr(runtime, "bonjour") and hasattr(runtime.bonjour, "snapshot"):
        try:
            bonjour = runtime.bonjour.snapshot()
        except Exception:
            bonjour = {}

    summary = _redact_obj({
        "generated_utc": stamp,
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python": sys.version.split()[0],
        },
        "package_manifest": package_manifest(),
        "diagnostics": diagnostics_snapshot,
        "reachability": reachability,
        "bonjour": bonjour,
    })

    crash_files = discover_c4d_crash_logs(search_roots=crash_search_roots)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("diagnostics.json", json.dumps(summary, indent=2) + "\n")
        for idx, crash_file in enumerate(crash_files, start=1):
            # Neutral archive member names avoid exposing host/user filenames (Blender 3.2.9).
            member_name = "crash_logs/c4d_crash_{0:02d}.log".format(idx)
            archive.writestr(member_name, _read_bounded_redacted_tail(crash_file))
    return str(zip_path)
