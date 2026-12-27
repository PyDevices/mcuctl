# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""An Arduino Giga's firmware: a download cell of three files, written with dfu-util.

No network and no board: the release list is built here, downloads write fixed
bytes, and dfu-util is a stand-in that keeps the board's memory in a dict.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcuctl import dfuflash
from mcuctl import firmware_download as fd

TAG = "staged-final-20261126"
STEM = f"omnipython-mp-arduino_giga-display_shield-{TAG}"
FILES = {
    "flash": (f"{STEM}.firmware0-at-0x08040000.bin", b"A" * 300),
    "wifi": (f"{STEM}.firmware1-at-0x90F00000.bin", b"W" * 100),
    "romfs": (f"{STEM}.romfs-at-0x90B00000.img", b"R" * 200),
}
API = "https://api.github.com/repos/PyDevices/omnipython-builds/releases?per_page=100&page=1"


def manifest() -> dict:
    files = [
        {"role": role, "name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        for role, (name, data) in FILES.items()
    ]
    files.append({"role": "elf", "name": f"{STEM}.elf", "size": 1, "sha256": "0" * 64})
    return {
        "tag": TAG,
        "built": "2026-11-26T17:00:00Z",
        "preview": True,
        "builds": [
            {
                "id": "mp-giga-shield",
                "label": "Arduino GIGA R1 WiFi + GIGA Display Shield",
                "chip": "stm32h747",
                "flash_offset": "0x08040000",
                "files": files,
            }
        ],
    }


def release() -> dict:
    names = ["firmware.json"] + [n for n, _ in FILES.values()] + [f"{STEM}.elf"]
    base = f"https://github.com/PyDevices/omnipython-builds/releases/download/{TAG}"
    assets = [
        {"name": n, "url": f"https://api.github.com/assets/{i}", "browser_download_url": f"{base}/{n}"}
        for i, n in enumerate(names)
    ]
    return {"tag_name": TAG, "draft": False, "prerelease": True, "assets": assets}


def network(url: str, timeout: float = 30.0) -> str:
    if url == API:
        return json.dumps([release()])
    return json.dumps(manifest())


class Isolated(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        for patcher in (
            mock.patch.object(fd, "CACHE_ROOT", self.tmp),
            mock.patch.dict("os.environ", {"GH_TOKEN": "", "GITHUB_TOKEN": ""}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)


class DownloadTests(Isolated):
    def fake_download(self, bad: str = ""):
        by_name = {name: data for name, data in FILES.values()}

        def download(url, *, dest_dir=None, progress=None, force=False, name=""):
            path = self.tmp / name
            path.write_bytes(by_name[name] + (b"!" if name == bad else b""))
            return path

        return mock.patch.object(fd, "download_file", download)

    def test_the_giga_is_a_cell_and_a_micropython_org_stm32_board_is_not(self):
        cat = fd.load_catalog(fetch=network, source="omnipython")
        self.assertEqual([b["board"] for b in cat], ["mp-giga-shield"])
        self.assertEqual(cat[0]["port"], "stm32")
        board = {"source": "micropython.org", "board": "PYBV11", "port": "stm32"}
        self.assertNotEqual(board["source"], fd.OmnipythonBuilds.name)

    def test_all_three_files_come_down_with_their_addresses(self):
        with self.fake_download():
            out = fd.download_board("mp-giga-shield", preview=True, fetch=network, source="omnipython")
        parts = {p["role"]: p for p in out["parts"]}
        self.assertEqual({r: p["offset"] for r, p in parts.items()},
                         {"flash": "0x8040000", "wifi": "0x90f00000", "romfs": "0x90b00000"})
        self.assertTrue(out["artifact"].endswith("firmware0-at-0x08040000.bin"))
        self.assertEqual([p["role"] for p in out["parts"]], ["wifi", "romfs", "flash"])

    def test_a_file_that_isnt_the_published_one_is_refused(self):
        with self.fake_download(bad=FILES["romfs"][0]), self.assertRaisesRegex(RuntimeError, "sha256"):
            fd.download_board("mp-giga-shield", preview=True, fetch=network, source="omnipython")


LISTING = """\
Found DFU: [2341:0366] ver=0200, devnum=7, cfg=1, intf=0, path="3-3", alt=1, name="@External Flash  /0x90000000/4096*4Kg", serial="X"
Found DFU: [2341:0366] ver=0200, devnum=7, cfg=1, intf=0, path="3-3", alt=0, name="@Internal Flash  /0x08000000/16*128Kg", serial="X"
"""


class Board:
    """dfu-util's side of a board: a memory by address, uploads read it, downloads write it."""

    def __init__(self, listing=LISTING):
        self.listing = listing
        self.memory: dict[int, bytes] = {}
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(cmd)
        if cmd[1:] == ["-l"]:
            return subprocess.CompletedProcess(cmd, 0, self.listing, "")
        spec = cmd[cmd.index("-s") + 1].split(":")
        address = int(spec[0], 16)
        if "-U" in cmd:
            held = self.memory.get(address)
            if held is None:
                return subprocess.CompletedProcess(cmd, 74, "", "no such memory")
            Path(cmd[cmd.index("-U") + 1]).write_bytes(held)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        self.memory[address] = Path(cmd[cmd.index("-D") + 1]).read_bytes()
        return subprocess.CompletedProcess(cmd, 0, "", "")


class FlashTests(Isolated):
    def setUp(self):
        super().setUp()
        for name, data in FILES.values():
            (self.tmp / name).write_bytes(data)
        self.app = self.tmp / FILES["flash"][0]
        patcher = mock.patch.object(dfuflash, "find_tool", return_value="dfu-util")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_files_beside_the_application_are_found_external_first(self):
        (self.tmp / f"{STEM}.elf").write_bytes(b"x")
        offsets = [hex(o) for o, _ in dfuflash.parts_for(self.app)]
        self.assertEqual(offsets, ["0x90b00000", "0x90f00000", "0x8040000"])

    def test_a_file_that_doesnt_say_where_it_goes_is_refused(self):
        with self.assertRaisesRegex(dfuflash.DfuError, "doesn't say where"):
            dfuflash.parts_for(self.tmp / f"{STEM}.elf")

    def test_each_file_goes_to_the_alternate_that_holds_its_address(self):
        board = Board()
        dfuflash.flash(self.app, log=lambda _m: None, run=board)
        writes = [c for c in board.calls if "-D" in c]
        self.assertEqual([c[c.index("-a") + 1] for c in writes], ["1", "1", "0"])
        self.assertTrue(writes[-1][writes[-1].index("-s") + 1].endswith(":leave"))
        self.assertFalse(any(":leave" in c[c.index("-s") + 1] for c in writes[:-1]))
        self.assertEqual(board.memory[0x08040000], FILES["flash"][1])

    def test_a_part_the_board_already_holds_is_not_written_again(self):
        board = Board()
        board.memory = {0x90B00000: FILES["romfs"][1], 0x90F00000: b"stale"}
        result = dfuflash.flash(self.app, log=lambda _m: None, run=board)
        skipped = {f["file"]: f["skipped"] for f in result["files"]}
        self.assertEqual(skipped[FILES["romfs"][0]], True)
        self.assertEqual(skipped[FILES["wifi"][0]], False)
        self.assertEqual(skipped[FILES["flash"][0]], False)
        self.assertEqual(board.memory[0x90F00000], FILES["wifi"][1])

    def test_the_board_leaves_dfu_even_when_its_last_file_is_skipped(self):
        board = Board()
        board.memory = {0x08040000: FILES["flash"][1]}
        dfuflash.flash(self.app, log=lambda _m: None, run=board)
        self.assertTrue(any("-s" in c and ":leave" in c[c.index("-s") + 1] for c in board.calls))

    def test_a_board_that_isnt_in_dfu_says_how_to_get_it_there(self):
        with self.assertRaisesRegex(dfuflash.DfuError, "no board in DFU mode"):
            dfuflash.flash(self.app, log=lambda _m: None, run=Board(listing=""))

    def test_a_failed_write_stops_and_says_which_file(self):
        board = Board()
        real = board.__call__

        def failing(cmd):
            if "-D" in cmd and cmd[cmd.index("-D") + 1].endswith(".img"):
                return subprocess.CompletedProcess(cmd, 74, "", "Error: Last page at 0x90b0ffff is not writeable")
            return real(cmd)

        with self.assertRaisesRegex(dfuflash.DfuError, r"romfs-at-0x90B00000\.img"):
            dfuflash.flash(self.app, log=lambda _m: None, run=failing)


if __name__ == "__main__":
    unittest.main()
