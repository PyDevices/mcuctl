# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""An ESP32 image built for other chip revisions is refused before anything is written.

mcuctl#392: an ESP32-P4 at revision v3.0 was flashed with MicroPython
1.29.0's ``ESP32_GENERIC_P4`` C6 download, whose header allows revisions v0.1
to v1.99. esptool noted the mismatch and wrote it anyway, mcuctl reported the
flash done, and the board didn't boot. Each test plants that header and that
chip, or the minimum-revision twin of it, and checks nothing reaches the write.
"""

from __future__ import annotations

import argparse
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcuctl import firmware

P4_ID = 0x12
NO_MAX = 0xFFFF


def setUpModule():
    # flash_esp32 records each flash in ~/.mcuctl/activity.log, where a test's
    # made-up port would read as a real flash of whatever board is on it.
    patcher = mock.patch.object(firmware, "log_activity")
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def header(chip_id: int = P4_ID, lowest: int = 0, highest: int = NO_MAX, legacy: int = 0) -> bytes:
    """An image's first 24 bytes: the common header, then the extended one
    with the chip and its revision fields."""
    common = bytes([0xE9, 1, 2, 0x20]) + b"\x00" * 4
    extended = (
        b"\x00" * 4
        + struct.pack("<HBHH", chip_id, legacy, lowest, highest)
        + b"\x00" * 5
    )
    return common + extended


def entry(name: str, ptype: int, subtype: int, offset: int, size: int) -> bytes:
    return (
        b"\xaa\x50"
        + bytes([ptype, subtype])
        + struct.pack("<II", offset, size)
        + name.encode().ljust(16, b"\x00")
        + struct.pack("<I", 0)
    )


TABLE = (
    entry("nvs", 1, 0x02, 0x9000, 0x6000)
    + entry("factory", 0, 0x00, 0x10000, 0x300000)
    + entry("vfs", 1, 0x81, 0x400000, 0x100000)
).ljust(0xC00, b"\xff")


def combined(path: Path, head: bytes) -> Path:
    """A P4 firmware.bin: written at 0x2000, so its table sits 0x6000 in."""
    with path.open("wb") as out:
        out.write(head)
        out.seek(0x8000 - 0x2000)
        out.write(TABLE)
    return path


def chip_line(rev: str) -> str:
    return f"Connecting....\nChip type:          ESP32-P4 (revision {rev})\n"


class FakeEsptool:
    """Stands in for the esptool runs ahead of the flash: each prints the
    chip line, and a read-flash writes the device's table where asked."""

    def __init__(self, revision: str):
        self.revision = revision
        self.runs: list[list[str]] = []

    def __call__(self, cmd, **_kw):
        import subprocess

        self.runs.append(list(cmd))
        if "read-flash" in cmd:
            Path(cmd[-1]).write_bytes(TABLE)
        out = chip_line(self.revision) if self.revision else "Connecting....\n"
        return subprocess.CompletedProcess(cmd, 0, out, "")


class FlashTests(unittest.TestCase):
    def flash(self, head: bytes, revision: str, erase: bool = False,
              name: str = "firmware.bin") -> tuple[mock.Mock, mock.Mock, FakeEsptool, list[str]]:
        esptool = FakeEsptool(revision)
        with tempfile.TemporaryDirectory() as tmp:
            fw = combined(Path(tmp) / name, head)
            ns = argparse.Namespace(
                port="esp32", board="", family="", offset="", device="/dev/ttyACM0",
                baud=460800, erase=erase, before="", after="", board_dir="",
            )
            with mock.patch.object(firmware, "emit_result") as result, \
                    mock.patch.object(firmware, "emit_log") as log, \
                    mock.patch.object(firmware, "HOST", "linux"), \
                    mock.patch.object(firmware, "_esptool_cmd", return_value=["esptool"]), \
                    mock.patch.object(firmware.subprocess, "run", side_effect=esptool), \
                    mock.patch.object(firmware, "stream_process", return_value=0) as write:
                firmware.flash_esp32(ns, None, fw)
        return result, write, esptool, [c.args[0] for c in log.call_args_list]

    def assert_refused(self, result: mock.Mock, write: mock.Mock) -> str:
        write.assert_not_called()
        result.assert_called_once()
        self.assertFalse(result.call_args.args[0])
        return result.call_args.kwargs["error"]

    def test_a_v3_chip_is_refused_the_image_that_stops_at_v1_99(self):
        result, write, esptool, _ = self.flash(header(lowest=1, highest=199), "v3.0")
        error = self.assert_refused(result, write)
        self.assertIn("chip revision v3.0", error)
        self.assertIn("revisions v0.1 to v1.99", error)
        self.assertIn("Flash an image built for chip revision v3.0", error)
        # The revision came from the partition-table read: no extra esptool run.
        self.assertEqual([c for c in esptool.runs if "chip-id" in c], [])
        self.assertEqual(len(esptool.runs), 1, esptool.runs)

    def test_with_erase_the_revision_is_read_once_and_the_image_refused(self):
        result, write, esptool, _ = self.flash(header(lowest=1, highest=199), "v3.0", erase=True)
        self.assert_refused(result, write)
        self.assertEqual(len(esptool.runs), 1, esptool.runs)
        cmd = esptool.runs[0]
        self.assertIn("chip-id", cmd)
        self.assertEqual(cmd[cmd.index("--after") + 1], "no-reset")

    def test_a_chip_inside_the_range_is_flashed(self):
        result, write, esptool, log = self.flash(header(lowest=1, highest=199), "v1.3")
        write.assert_called_once()
        self.assertTrue(result.call_args.args[0])
        self.assertEqual(len(esptool.runs), 1, esptool.runs)
        self.assertIn("[mcuctl] chip revision v1.3 is one the image accepts", log)

    def test_the_top_of_the_range_is_inside_it(self):
        result, write, _, _ = self.flash(header(lowest=1, highest=199), "v1.99")
        write.assert_called_once()
        self.assertTrue(result.call_args.args[0])

    def test_a_chip_below_the_minimum_is_refused(self):
        result, write, _, _ = self.flash(header(lowest=300), "v1.3")
        error = self.assert_refused(result, write)
        self.assertIn("chip revision v1.3", error)
        self.assertIn("revision v3.0 or later", error)

    def test_a_chip_at_the_minimum_is_flashed(self):
        result, write, _, _ = self.flash(header(lowest=300), "v3.0")
        write.assert_called_once()
        self.assertTrue(result.call_args.args[0])

    def test_a_legacy_minimum_major_version_is_checked(self):
        # Images from before the full fields carry only a major version, and a
        # maximum of 0.
        result, write, _, _ = self.flash(header(legacy=3, highest=0), "v1.0", erase=True)
        error = self.assert_refused(result, write)
        self.assertIn("revision v3.0 or later", error)

    def test_an_image_for_every_revision_asks_nothing_extra(self):
        result, write, esptool, _ = self.flash(header(), "v3.0", erase=True)
        write.assert_called_once()
        self.assertEqual(esptool.runs, [])

    def test_a_v3_chip_refused_a_pre_rev3_download_gets_no_twin(self):
        # The download without PRE_REV3 stops at v1.99 too (1.29.0), so this
        # check would refuse it as well: naming it would send you round.
        result, write, _, _ = self.flash(
            header(highest=199), "v3.0",
            name="ESP32_GENERIC_P4-PRE_REV3_C6_WIFI-20260824-v1.29.0.bin",
        )
        error = self.assert_refused(result, write)
        self.assertNotIn("mcuctl firmware download", error)
        self.assertIn("Flash an image built for chip revision v3.0", error)

    def test_a_v3_download_on_an_older_chip_names_its_pre_rev3_twin(self):
        result, write, _, _ = self.flash(
            header(lowest=300), "v1.3",
            name="ESP32_GENERIC_P4-C6_WIFI-20260824-v1.29.0.bin",
        )
        error = self.assert_refused(result, write)
        self.assertIn("--variant PRE_REV3_C6_WIFI --version 1.29.0", error)

    def test_an_unread_revision_is_said_and_the_flash_goes_on(self):
        result, write, _, log = self.flash(header(lowest=1, highest=199), "")
        write.assert_called_once()
        self.assertIn(
            "[mcuctl] could not read the chip revision, so the image's revision range was not checked",
            log,
        )


class HeaderTests(unittest.TestCase):
    def read(self, data: bytes):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.bin"
            path.write_bytes(data)
            return firmware.esp32_image_revision_range(path)

    def test_the_full_fields_give_the_range(self):
        self.assertEqual(self.read(header(lowest=1, highest=199)), (1, 199))
        self.assertEqual(self.read(header(lowest=300)), (300, NO_MAX))

    def test_an_open_range_and_a_non_image_give_none(self):
        self.assertIsNone(self.read(header()))
        self.assertIsNone(self.read(header(highest=0)))
        self.assertIsNone(self.read(b"\x00" * 64))
        self.assertIsNone(self.read(header()[:18]))

    def test_a_c3_legacy_minimum_is_left_to_esptool(self):
        # The C3's legacy field is a minor version, which a range can't hold.
        self.assertIsNone(self.read(header(chip_id=0x05, legacy=3, highest=0)))

    def test_esptool_v4_and_v5_chip_lines(self):
        parse = firmware.parse_esptool_chip_revision
        self.assertEqual(parse(chip_line("v3.0")), 300)
        self.assertEqual(parse("Chip is ESP32-D0WD-V3 (revision v3.1)\n"), 301)
        self.assertEqual(parse("Chip is ESP32-S3 (QFN56) (revision v0.2)\n"), 2)
        self.assertIsNone(parse("Connecting....\n"))


if __name__ == "__main__":
    unittest.main()
