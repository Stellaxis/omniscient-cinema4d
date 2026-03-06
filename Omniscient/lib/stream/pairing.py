"""Pairing metadata and QR generation helpers."""

from __future__ import annotations

import os
import socket
import tempfile
import time
import urllib.parse
from dataclasses import dataclass
from typing import Optional, Tuple

from . import qr_qrcodegen


@dataclass
class PairingInfo:
    session_id: str
    signaling_url: str
    pairing_url: str
    qr_svg_path: Optional[str] = None


def make_session_id(prefix: str = "c4d") -> str:
    millis = int(time.time() * 1000.0)
    return "{0}-{1}".format(prefix, millis)


def best_lan_ip() -> str:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
            if ip:
                return ip
        finally:
            sock.close()
    except OSError:
        pass
    return "127.0.0.1"


def _parse_signaling_host_port(signaling_url: str) -> Optional[Tuple[str, int]]:
    try:
        parsed = urllib.parse.urlparse(signaling_url)
        host = parsed.hostname
        port = parsed.port
        if not host or not port:
            return None
        return host, int(port)
    except Exception:
        return None


def make_pairing_url(session_id: str, signaling_url: str) -> str:
    mode = urllib.parse.quote("viewport", safe="")
    compact = _parse_signaling_host_port(signaling_url)
    if compact:
        host, port = compact
        return "omniscient://c4d?mode={0}&session={1}&signalingHost={2}&signalingPort={3}".format(
            mode,
            urllib.parse.quote(session_id, safe=""),
            urllib.parse.quote(host, safe=""),
            port,
        )
    return "omniscient://c4d?mode={0}&session={1}&signaling={2}".format(
        mode,
        urllib.parse.quote(session_id, safe=""),
        urllib.parse.quote(signaling_url, safe=""),
    )


def create_pairing_info(session_id: str, signaling_url: str) -> PairingInfo:
    pairing_url = make_pairing_url(session_id, signaling_url)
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
    except Exception:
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
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(svg)
    return path
