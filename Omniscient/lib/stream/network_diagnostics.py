"""Cross-platform network, firewall, and Smart App Control diagnostics for C4D pairing."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from typing import Any, Callable, Dict, List, Optional


_SOCKETFILTERFW = "/usr/libexec/ApplicationFirewall/socketfilterfw"
WINERROR_SMART_APP_CONTROL = 4551
_THIRD_PARTY_WIN_FIREWALL_TOKENS = (
    "norton",
    "mcafee",
    "kaspersky",
    "bitdefender",
    "eset",
    "avast",
    "avg",
    "malwarebytes",
    "sophos",
    "crowdstrike",
    "sentinelone",
    "comodo",
    "glasswire",
    "zonealarm",
)


def redact_path(text: str) -> str:
    """Redact user home directories, including Windows paths with spaces."""
    if not text:
        return ""
    value = str(text)
    value = re.sub(r"(?i)([A-Za-z]:\\Users\\)([^\\/\r\n]+)", r"\1<user>", value)
    value = re.sub(r"(?i)([A-Za-z]:/Users/)([^\\/\r\n]+)", r"\1<user>", value)
    value = re.sub(r"(/Users/)([^/\r\n]+)", r"\1<user>", value)
    value = re.sub(r"(/home/)([^/\r\n]+)", r"\1<user>", value)
    return value


def _run_cmd(args: List[str], timeout_s: float = 1.5) -> str:
    try:
        return subprocess.check_output(
            args,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout_s,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return ""


def diagnose_macos_firewall(
    app_path: str = "",
    *,
    command_runner: Callable[[List[str]], str] = _run_cmd,
) -> Dict[str, Any]:
    """Inspect macOS Application Firewall state without mutating system settings."""
    state_out = command_runner([_SOCKETFILTERFW, "--getglobalstate"])
    block_all_out = command_runner([_SOCKETFILTERFW, "--getblockall"])
    enabled = "enabled" in state_out.lower()
    block_all = "enabled" in block_all_out.lower()
    app_blocked = False
    if enabled and app_path:
        app_out = command_runner([_SOCKETFILTERFW, "--getappblocked", app_path])
        app_blocked = "blocked" in app_out.lower() and "not blocked" not in app_out.lower()

    guidance: List[str] = []
    if block_all:
        guidance.append(
            "macOS Firewall is set to 'Block all incoming connections'. Open System Settings > Network > Firewall and disable block-all."
        )
    elif app_blocked:
        guidance.append(
            "macOS Firewall is blocking Cinema 4D incoming connections. Open System Settings > Network > Firewall and allow Cinema 4D."
        )
    elif enabled:
        guidance.append(
            "If the phone cannot pair, verify Cinema 4D and omniscient-helper are allowed in System Settings > Network > Firewall, and check iPhone Settings > Privacy & Security > Local Network."
        )
    else:
        guidance.append(
            "If the phone cannot pair, verify both devices are on the same Wi-Fi/LAN (no VPN or guest Wi-Fi isolation) and iPhone Local Network access is enabled."
        )

    return {
        "platform": "darwin",
        "firewall_enabled": enabled,
        "block_all": block_all,
        "app_blocked": app_blocked,
        "guidance": guidance,
    }


def diagnose_windows_helper_error(
    error_text: str = "",
    winerror: Optional[int] = None,
) -> Dict[str, Any]:
    """Classify Windows helper spawn errors such as Smart App Control (WinError 4551)."""
    text = str(error_text or "")
    is_sac = (winerror == WINERROR_SMART_APP_CONTROL) or ("4551" in text) or ("application control policy" in text.lower())
    guidance: List[str] = []
    if is_sac:
        guidance.append(
            "Windows Smart App Control blocked omniscient-helper.exe (WinError 4551). "
            "Use a signed Omniscient release build or review Windows Security > App & browser control > Smart App Control."
        )
    elif text:
        guidance.append("Failed to start omniscient-helper.exe: {0}".format(redact_path(text)))
    return {
        "platform": "win32",
        "smart_app_control_blocked": is_sac,
        "winerror": winerror,
        "guidance": guidance,
    }


def diagnose_windows_firewall(
    *,
    command_runner: Callable[[List[str]], str] = _run_cmd,
) -> Dict[str, Any]:
    """Inspect Windows Firewall profiles and detect third-party firewall products."""
    fw_out = command_runner(["netsh", "advfirewall", "show", "allprofiles", "state"])
    profiles_on = [line.strip() for line in fw_out.splitlines() if "ON" in line.upper()]
    sec_out = command_runner([
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        "Get-CimInstance -Namespace root/SecurityCenter2 -ClassName FirewallProduct | Select-Object -ExpandProperty displayName",
    ])
    third_party: List[str] = []
    for line in sec_out.splitlines():
        name = line.strip()
        if name and any(tok in name.lower() for tok in _THIRD_PARTY_WIN_FIREWALL_TOKENS):
            third_party.append(name)

    guidance: List[str] = []
    if third_party:
        guidance.append(
            "Third-party firewall detected ({0}). Allow Cinema 4D and omniscient-helper.exe on private LAN/UDP ports.".format(
                ", ".join(sorted(set(third_party)))
            )
        )
    elif profiles_on:
        guidance.append(
            "Allow Cinema 4D and omniscient-helper.exe through Windows Defender Firewall for Private/LAN networks."
        )
    return {
        "platform": "win32",
        "firewall_profiles_enabled": len(profiles_on),
        "third_party_firewalls": sorted(set(third_party)),
        "guidance": guidance,
    }


def collect_pairing_reachability_diagnostics(
    *,
    app_path: str = "",
    helper_error: str = "",
    helper_winerror: Optional[int] = None,
    platform_name: Optional[str] = None,
    command_runner: Callable[[List[str]], str] = _run_cmd,
) -> Dict[str, Any]:
    plat = (sys.platform if platform_name is None else str(platform_name)).strip().lower()
    if plat == "darwin":
        return diagnose_macos_firewall(app_path=app_path, command_runner=command_runner)
    if plat.startswith("win"):
        result = diagnose_windows_firewall(command_runner=command_runner)
        helper_diag = diagnose_windows_helper_error(helper_error, helper_winerror)
        result["smart_app_control_blocked"] = helper_diag["smart_app_control_blocked"]
        result["guidance"] = helper_diag["guidance"] + result["guidance"]
        return result
    return {"platform": plat, "guidance": []}
