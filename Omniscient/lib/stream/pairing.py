"""Pairing metadata and QR generation helpers."""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import socket
import subprocess
import tempfile
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from typing import Optional, Tuple

from . import qr_qrcodegen

logger = logging.getLogger(__name__)


@dataclass
class PairingInfo:
    session_id: str
    signaling_url: str
    pairing_url: str
    qr_svg_path: Optional[str] = None


def _base36(value: int) -> str:
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    number = max(0, int(value))
    if number == 0:
        return "0"
    chars = []
    while number > 0:
        number, rem = divmod(number, 36)
        chars.append(alphabet[rem])
    chars.reverse()
    return "".join(chars)


def make_session_id(prefix: str = "c4d") -> str:
    # Keep session ids short to preserve QR payload headroom.
    stamp = _base36(int(time.time() * 1000.0))
    suffix = uuid.uuid4().hex[:2]
    return "{0}-{1}{2}".format(prefix, stamp, suffix)


# Advertised-address rule ported from the Blender add-on
# (OmniscientImporter/stream/process_utils.py best_lan_ip): never advertise a
# VPN tunnel, AWDL or low-latency WLAN address; prefer the private LAN address
# the system routes through, else the first LAN interface by name.
_NON_FATAL = (AttributeError, OSError, RuntimeError, TypeError, ValueError, KeyError, IndexError, OverflowError)
_VPN_INTERFACE_PREFIXES = ("utun", "tun", "tap", "ppp", "ipsec", "wg", "nordlynx")
_VPN_INTERFACE_KEYWORDS = ("vpn", "wireguard", "tailscale", "zerotier", "openvpn", "proton", "mullvad",
                           "surfshark", "expressvpn")
_LAN_INTERFACE_PREFIXES = ("en", "eth", "wlan", "wl", "lan")
_LOW_PRIORITY_INTERFACE_PREFIXES = ("bridge", "br-", "docker", "vbox", "veth", "vmnet")
_SKIP_INTERFACE_PREFIXES = ("lo", "awdl", "llw")
_ROUTE_PROBE_TARGETS = ("8.8.8.8", "1.1.1.1", "192.168.0.1", "10.0.0.1")


def _command_output(args: list) -> str:
    try:
        return subprocess.check_output(args, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True,
                                       timeout=0.75, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except _NON_FATAL + (subprocess.SubprocessError,):
        return ""


def _route_source(host: str) -> str:
    """Source address the OS would use toward host (UDP connect sends nothing)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as channel:
            channel.connect((host, 80))
            return channel.getsockname()[0]
    except _NON_FATAL:
        return ""


def _interface_priority(name: str):
    normalized = str(name or "").strip().lower()
    if not normalized:
        return 20
    if normalized.startswith(_SKIP_INTERFACE_PREFIXES) or normalized.startswith(_VPN_INTERFACE_PREFIXES) \
            or any(keyword in normalized for keyword in _VPN_INTERFACE_KEYWORDS):
        return None
    if normalized.startswith(_LOW_PRIORITY_INTERFACE_PREFIXES) or "virtual" in normalized or "vethernet" in normalized:
        return 40
    if normalized.startswith(_LAN_INTERFACE_PREFIXES) or "wi-fi" in normalized or "wifi" in normalized \
            or "ethernet" in normalized:
        return 0
    return 20


def _ifconfig_ipv4(command_output):
    current = ""
    for line in command_output(["ifconfig"]).splitlines():
        if line and not line[0].isspace():
            current = line.split(":", 1)[0].strip()
        match = re.search(r"\binet\s+(\d{1,3}(?:\.\d{1,3}){3})\b", line)
        if match:
            yield current, match.group(1)


def _ip_addr_ipv4(command_output):
    for line in command_output(["ip", "-o", "-4", "addr", "show", "scope", "global"]).splitlines():
        match = re.search(r"^\d+:\s+([^:\s]+)\s+inet\s+(\d{1,3}(?:\.\d{1,3}){3})/", line)
        if match:
            yield match.group(1).split("@", 1)[0], match.group(2)


def _ipconfig_ipv4(command_output):
    current = ""
    for line in command_output(["ipconfig"]).splitlines():
        stripped = line.strip()
        if stripped.endswith(":") and not line[:1].isspace():
            current = stripped[:-1]
            continue
        match = re.search(r"IPv4[^:]*:\s*(\d{1,3}(?:\.\d{1,3}){3})", line)
        if match:
            yield current, match.group(1)


def best_lan_ip(command_output=None, route_source=None) -> str:
    """Private IPv4 address the phone is given to reach this Mac/PC (Blender rule)."""
    command_output = command_output or _command_output
    route_source = route_source or _route_source
    fallback_global = []

    def consider(text) -> str:
        try:
            address = ipaddress.ip_address(str(text or "").strip())
        except _NON_FATAL:
            return ""
        if address.version != 4 or address.is_loopback or address.is_unspecified or address.is_multicast \
                or address.is_link_local:
            return ""
        if address.is_private:
            return str(address)
        if not fallback_global and address.is_global:
            fallback_global.append(str(address))
        return ""

    seen = set()
    for interfaces in (_ifconfig_ipv4, _ip_addr_ipv4, _ipconfig_ipv4):
        candidates = []
        try:
            for name, address in interfaces(command_output):
                key = (str(name or ""), str(address or ""))
                if key in seen:
                    continue
                seen.add(key)
                priority = _interface_priority(name)
                if priority is None:
                    continue
                candidate = consider(address)
                if candidate:
                    candidates.append((priority, name, candidate))
        except _NON_FATAL:
            continue
        if candidates:
            candidates.sort(key=lambda item: (item[0], item[1], item[2]))
            addresses = {candidate for _priority, _name, candidate in candidates}
            for host in _ROUTE_PROBE_TARGETS:
                routed = consider(route_source(host))
                if routed in addresses:
                    return routed
            return candidates[0][2]

    for host in _ROUTE_PROBE_TARGETS:
        routed = consider(route_source(host))
        if routed:
            return routed
    try:
        hostname = socket.gethostname()
        for family, _type, _proto, _name, sockaddr in socket.getaddrinfo(hostname, None, socket.AF_INET):
            candidate = consider(sockaddr[0]) if family == socket.AF_INET and sockaddr else ""
            if candidate:
                return candidate
    except _NON_FATAL:
        pass
    try:
        for address in socket.gethostbyname_ex(socket.gethostname())[2]:
            candidate = consider(address)
            if candidate:
                return candidate
    except _NON_FATAL:
        pass
    return fallback_global[0] if fallback_global else "127.0.0.1"


def all_lan_ipv4_addresses(command_output=None) -> list:
    """Return all non-VPN private IPv4 addresses sorted by LAN priority (for multi-NIC ICE)."""
    command_output = command_output or _command_output
    seen = set()
    candidates = []
    for interfaces in (_ifconfig_ipv4, _ip_addr_ipv4, _ipconfig_ipv4):
        try:
            for name, address in interfaces(command_output):
                key = (str(name or ""), str(address or ""))
                if key in seen:
                    continue
                seen.add(key)
                priority = _interface_priority(name)
                if priority is None:
                    continue
                try:
                    ip = ipaddress.ip_address(str(address or "").strip())
                except _NON_FATAL:
                    continue
                if ip.version == 4 and ip.is_private and not ip.is_loopback and not ip.is_link_local:
                    candidates.append((priority, name, str(ip)))
        except _NON_FATAL:
            continue
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    ordered = []
    for _prio, _name, addr in candidates:
        if addr not in ordered:
            ordered.append(addr)
    return ordered


def has_usable_lan_ip(ip_text: str) -> bool:
    try:
        ip = ipaddress.ip_address(str(ip_text or "").strip())
        return ip.version == 4 and not ip.is_loopback and not ip.is_unspecified and not ip.is_link_local
    except _NON_FATAL:
        return False


def loopback_signaling_url(signaling_url: str) -> str:
    """Rewrite a local/private signaling URL to 127.0.0.1 for host-to-helper HTTP traffic."""
    base = str(signaling_url or "").strip().rstrip("/")
    try:
        parsed = urllib.parse.urlparse(base)
        host = (parsed.hostname or "").strip()
        if not parsed.scheme or not host:
            return base
        is_local = host.lower() == "localhost"
        if not is_local:
            ip = ipaddress.ip_address(host.split("%", 1)[0])
            is_local = bool(ip.is_private or ip.is_loopback or ip.is_link_local)
        if not is_local:
            return base
        port_suffix = ":{0}".format(parsed.port) if parsed.port else ""
        return urllib.parse.urlunparse((parsed.scheme, "127.0.0.1" + port_suffix, parsed.path, "", "", "")).rstrip("/")
    except _NON_FATAL:
        return base


def _parse_signaling_host_port(signaling_url: str) -> Optional[Tuple[str, int]]:
    try:
        parsed = urllib.parse.urlparse(str(signaling_url or "").strip())
        host = parsed.hostname
        port = parsed.port
        if not host:
            return None
        if port is None:
            scheme = str(parsed.scheme or "").lower()
            if scheme in ("https", "wss"):
                port = 443
            elif scheme in ("http", "ws"):
                port = 80
            else:
                return None
        return host, int(port)
    except Exception:
        return None


def make_pairing_url(session_id: str, signaling_url: str, *, bonjour: bool = False) -> str:
    normalized_signaling = str(signaling_url or "").strip() or "https://omniscient-app.com"
    mode = urllib.parse.quote("viewport", safe="")
    bj_suffix = "&bj=1" if bonjour else ""
    compact = _parse_signaling_host_port(normalized_signaling)
    if compact:
        host, port = compact
        return "omniscient://c4d?mode={0}&session={1}&signalingHost={2}&signalingPort={3}{4}".format(
            mode,
            urllib.parse.quote(session_id, safe=""),
            urllib.parse.quote(host, safe=""),
            port,
            bj_suffix,
        )
    return "omniscient://c4d?mode={0}&session={1}&signaling={2}{3}".format(
        mode,
        urllib.parse.quote(session_id, safe=""),
        urllib.parse.quote(normalized_signaling, safe=""),
        bj_suffix,
    )


def create_pairing_info(session_id: str, signaling_url: str, *, bonjour: bool = False) -> PairingInfo:
    pairing_url = make_pairing_url(session_id, signaling_url, bonjour=bonjour)
    qr_path = write_pairing_qr_svg(pairing_url, "omniscient_c4d_pairing_{0}.svg".format(session_id))
    return PairingInfo(
        session_id=session_id,
        signaling_url=signaling_url,
        pairing_url=pairing_url,
        qr_svg_path=qr_path,
    )


def write_pairing_qr_svg(pairing_url: str, file_name: str) -> Optional[str]:
    try:
        matrix = qr_qrcodegen.make_qr_matrix(pairing_url)
    except Exception as exc:
        payload_bytes = len(str(pairing_url or "").encode("utf-8", errors="ignore"))
        logger.warning(
            "Failed to generate pairing QR SVG (payload_bytes=%d): %s",
            payload_bytes,
            exc,
        )
        return None

    border = 4
    module_px = 12
    size = (matrix.size + border * 2) * module_px

    rects = []
    for y in range(matrix.size):
        for x in range(matrix.size):
            if matrix.get(x, y):
                px = (x + border) * module_px
                py = (y + border) * module_px
                rects.append('<rect x="{0}" y="{1}" width="{2}" height="{2}" />'.format(px, py, module_px))

    svg = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<svg xmlns="http://www.w3.org/2000/svg" '
        'width="{0}" height="{0}" viewBox="0 0 {0} {0}" shape-rendering="crispEdges">\n'
        '  <rect width="100%" height="100%" fill="#ffffff"/>\n'
        '  <g fill="#000000">\n    {1}\n  </g>\n'
        '</svg>\n'
    ).format(size, "\n    ".join(rects))

    path = os.path.join(tempfile.gettempdir(), file_name)
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(svg)
    except OSError as exc:
        logger.warning("Failed to write pairing QR SVG to '%s': %s", path, exc)
        return None
    return path
