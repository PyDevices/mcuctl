# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""Find the boards on this network that list themselves over SSDP.

An OmniPython board in Home lists itself in computers' Network folder (the
Settings app has the switch), as an SSDP device of type
``urn:omnipython-org:device:board:1``. Its answer carries its name, and the
description it points to gives its WebREPL page as the presentation URL.
`scan` asks once, reads each description, and returns a ``ws://`` device for
every board whose WebREPL is on. A board that answers with no page has
WebREPL off, and is left out.

Standard library only: the sidecar runs on whatever Python the user has.
From WSL, multicast replies don't reach the VM (NAT mode, or mirrored mode
with the Hyper-V firewall on), so use the Windows-side Python (the sidecar),
which is what the UIs do.
"""

from __future__ import annotations

import re
import socket
import time
import urllib.parse
import urllib.request
from typing import Any, Optional

GROUP = "239.255.255.250"
PORT = 1900
BOARD_TYPE = "urn:omnipython-org:device:board:1"
NAME_HEADER = "name.omnipython.org"
WEBREPL_PORT = 8266


def build_search(st: str = BOARD_TYPE, mx: int = 1) -> bytes:
    return (
        "M-SEARCH * HTTP/1.1\r\n"
        f"HOST: {GROUP}:{PORT}\r\n"
        'MAN: "ssdp:discover"\r\n'
        f"MX: {mx}\r\n"
        f"ST: {st}\r\n\r\n"
    ).encode()


def parse_answer(data: bytes) -> Optional[dict[str, str]]:
    """The headers of an M-SEARCH answer, lower-cased; None for anything else."""
    lines = data.decode("utf-8", "replace").split("\r\n")
    if not lines or not lines[0].upper().startswith("HTTP/1.1 200"):
        return None
    headers: dict[str, str] = {}
    for line in lines[1:]:
        key, sep, value = line.partition(":")
        if sep:
            headers[key.strip().lower()] = value.strip()
    return headers


def presentation_url(description: bytes) -> Optional[str]:
    m = re.search(rb"<presentationURL>\s*([^<\s]+)\s*</presentationURL>", description)
    return m.group(1).decode() if m else None


def device_for(url: str) -> Optional[str]:
    """``http://HOST:8266/`` -> ``ws://HOST``; another port is kept."""
    parts = urllib.parse.urlsplit(url)
    if not parts.hostname:
        return None
    port = parts.port or WEBREPL_PORT
    return f"ws://{parts.hostname}" + ("" if port == WEBREPL_PORT else f":{port}")


def _routed_address() -> Optional[str]:
    """This computer's address on the route out, so the question leaves by
    the LAN and not a virtual adapter (WSL's, Hyper-V's)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))  # TEST-NET-1: nothing is sent
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def _fetch(url: str, timeout: float) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read(16384)


def scan(timeout: float = 2.0, fetch=_fetch) -> list[dict[str, Any]]:
    """``[{name, ip, device, location}, ...]`` for each board that answers,
    sorted by name. Blocks for ``timeout`` seconds, plus a short read of
    each board's description."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        own = _routed_address()
        s.bind((own or "", 0))
        if own:
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(own))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        question = build_search()
        answers: dict[str, dict[str, str]] = {}
        end = time.monotonic() + timeout
        s.sendto(question, (GROUP, PORT))
        resent = False
        while True:
            left = end - time.monotonic()
            if left <= 0:
                break
            if not resent and left < timeout / 2:
                s.sendto(question, (GROUP, PORT))  # one more, for a lost datagram
                resent = True
            s.settimeout(min(left, timeout / 2))
            try:
                data, addr = s.recvfrom(2048)
            except socket.timeout:
                continue
            h = parse_answer(data)
            if h is None or h.get("st") != BOARD_TYPE or "location" not in h:
                continue
            h["host"] = addr[0]
            answers[h.get("usn", h["location"])] = h
    finally:
        s.close()
    boards = []
    for h in answers.values():
        try:
            page = presentation_url(fetch(h["location"], 2.0))
        except OSError:
            continue  # it answered, then didn't serve its description
        device = device_for(page) if page else None
        if device is None:
            continue  # no page: its WebREPL is off
        boards.append(
            {
                "name": h.get(NAME_HEADER) or h["host"],
                "ip": h["host"],
                "device": device,
                "location": h["location"],
            }
        )
    boards.sort(key=lambda b: b["name"])
    return boards
