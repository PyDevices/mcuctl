# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""Write a DFU board's firmware files with ``dfu-util``: an Arduino Giga's two firmwares and its ROMFS.

OmniPython's releases name where each file goes (``...firmware0-at-0x08040000.bin``,
``...firmware1-at-0x90F00000.bin``, ``...romfs-at-0x90B00000.img``), so the file
`mcuctl firmware download` returns is enough to find the rest beside it.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable, Optional

#: Where the board's own bootloader and an STM32's ROM present DFU.
DFU_IDS = ("2341:0366", "0483:df11")

#: Memory at or above this address is the external (QSPI) flash, written before the internal one.
EXTERNAL_FLASH = 0x90000000

_AT = re.compile(r"^(?P<stem>.+?)\.(?P<part>[A-Za-z0-9]+)-at-(?P<offset>0x[0-9A-Fa-f]+)\.(?P<ext>bin|img)$")
_ALT = re.compile(r'Found DFU: \[(?P<id>[0-9a-fA-F]{4}:[0-9a-fA-F]{4})\].*?alt=(?P<alt>\d+), name="(?P<name>[^"]*)"')
_ALT_START = re.compile(r"/0x(?P<start>[0-9A-Fa-f]+)/")


class DfuError(RuntimeError):
    pass


def parts_for(artifact: Path) -> list[tuple[int, Path]]:
    """Every file written with ``artifact``: its own and the ones named like it, with their addresses.

    External-flash files come first and the internal firmware last, because
    the board leaves DFU when that one is done.
    """
    m = _AT.match(artifact.name)
    if not m:
        raise DfuError(
            f"{artifact.name} doesn't say where it goes; a file from `mcuctl firmware download` "
            "is named ...<part>-at-0x<address>.bin"
        )
    found: list[tuple[int, Path]] = []
    for path in sorted(artifact.parent.iterdir()):
        n = _AT.match(path.name)
        if n and n["stem"] == m["stem"]:
            found.append((int(n["offset"], 16), path))
    found.sort(key=lambda p: (p[0] < EXTERNAL_FLASH, p[0]))
    return found


def find_tool() -> str:
    for name in ("dfu-util", "dfu-util.exe"):
        path = shutil.which(name)
        if path:
            return path
    raise DfuError("dfu-util isn't installed (on Debian: sudo apt install dfu-util)")


def alternates(listing: str, ids: tuple[str, ...] = DFU_IDS) -> dict[str, dict[int, int]]:
    """From ``dfu-util -l``: for each device id, each alternate setting's start address."""
    out: dict[str, dict[int, int]] = {}
    for line in listing.splitlines():
        m = _ALT.search(line)
        if not m or m["id"].lower() not in ids:
            continue
        start = _ALT_START.search(m["name"])
        if start:
            out.setdefault(m["id"].lower(), {})[int(m["alt"])] = int(start["start"], 16)
    return out


def alt_for(starts: dict[int, int], address: int) -> int:
    """The alternate setting whose memory begins nearest below ``address``."""
    below = {alt: s for alt, s in starts.items() if s <= address}
    if not below:
        raise DfuError(f"no DFU memory starts at or below 0x{address:08X}")
    return max(below, key=lambda a: below[a])


def flash(
    artifact: Path,
    *,
    log: Callable[[str], None],
    run: Optional[Callable[[list[str]], subprocess.CompletedProcess]] = None,
) -> dict[str, Any]:
    """Write ``artifact`` and the files beside it, skipping any whose bytes the board already holds."""
    parts = parts_for(artifact)
    tool = find_tool()

    def go(args: list[str]) -> subprocess.CompletedProcess:
        cmd = [tool, *args]
        log("$ " + " ".join(cmd))
        if run is not None:
            return run(cmd)
        return subprocess.run(cmd, capture_output=True, text=True, timeout=600)

    listing = go(["-l"])
    devices = alternates(listing.stdout + listing.stderr)
    if not devices:
        raise DfuError(
            "no board in DFU mode. Put it there (`mcuctl bootloader -d PORT`, or double-tap reset), "
            "and on WSL attach it first: `usbipd attach --wsl --busid <id>`."
        )
    if len(devices) > 1:
        raise DfuError("more than one board is in DFU mode (" + ", ".join(sorted(devices)) + "); leave one")
    dev_id, starts = next(iter(devices.items()))
    written: list[dict[str, Any]] = []
    for offset, path in parts:
        data = path.read_bytes()
        alt = alt_for(starts, offset)
        base = ["-d", dev_id, "-a", str(alt)]
        last = (offset, path) == parts[-1]
        same = False
        with tempfile.TemporaryDirectory() as tmp:
            back = Path(tmp) / "readback.bin"
            r = go([*base, "-s", f"0x{offset:08X}:{len(data)}", "-U", str(back)])
            if r.returncode == 0 and back.is_file():
                same = hashlib.sha256(back.read_bytes()[: len(data)]).digest() == hashlib.sha256(data).digest()
        if same:
            log(f"[mcuctl] {path.name}: the board already holds it at 0x{offset:08X}")
            written.append({"file": path.name, "offset": hex(offset), "skipped": True})
            continue
        log(f"[mcuctl] writing {path.name} ({len(data)} bytes) at 0x{offset:08X}")
        target = f"0x{offset:08X}:leave" if last else f"0x{offset:08X}"
        r = go([*base, "-s", target, "-D", str(path)])
        if r.returncode != 0:
            raise DfuError(f"dfu-util failed writing {path.name} (exit {r.returncode}): {(r.stdout + r.stderr).strip()[-400:]}")
        written.append({"file": path.name, "offset": hex(offset), "skipped": False})
    if written[-1]["skipped"]:
        # The write that would have left DFU didn't happen: an upload can leave too.
        offset, path = parts[-1]
        with tempfile.TemporaryDirectory() as tmp:
            left = go(
                [
                    "-d", dev_id, "-a", str(alt_for(starts, offset)),
                    "-s", f"0x{offset:08X}:{path.stat().st_size}:leave",
                    "-U", str(Path(tmp) / "leave.bin"),
                ]
            )
        if left.returncode != 0:
            raise DfuError(
                f"the files are written, but the board didn't leave DFU (exit {left.returncode}): "
                f"{(left.stdout + left.stderr).strip()[-300:]}"
            )
    return {"method": "dfu", "device": dev_id, "files": written}
