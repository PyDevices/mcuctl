# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""Binary partition tables: decode, diff, and find one inside a firmware image.

The check these back exists because a T-Embed S3 was flashed through its ROM
download port with an image whose ``vfs`` sat at 0x390000 where every image that
board had run has it at 0x3a0000. esptool verified the write; the board then
never enumerated, because MicroPython's ``_boot.py`` found a first block that
was neither blank nor mountable and sat in ``inisetup.fs_corrupted()`` before
the runtime USB device starts. No panic, no core dump, nothing on the bus.

So each test here plants the fault it is meant to catch, rather than asserting
that a good table looks good -- a comparison that cannot fail is not evidence.
"""

from __future__ import annotations

import argparse
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcuctl import firmware
from mcuctl.firmware import (
    _PARTITION_TABLE_OFFSET,
    _filesystem_in_place,
    diff_partition_tables,
    esp32_flash_offset,
    image_flash_offset,
    parse_partition_table,
    partition_table_from_image,
)


def entry(name: str, ptype: int, subtype: int, offset: int, size: int) -> bytes:
    return (
        b"\xaa\x50"
        + bytes([ptype, subtype])
        + struct.pack("<II", offset, size)
        + name.encode().ljust(16, b"\x00")
        + struct.pack("<I", 0)
    )


# The layout the S3 image really carries, read off firmware-s3-bounce.bin.
GOOD = (
    entry("nvs", 1, 0x02, 0x9000, 0x6000)
    + entry("phy_init", 1, 0x01, 0xF000, 0x1000)
    + entry("factory", 0, 0x00, 0x10000, 0x380000)
    + entry("coredump", 1, 0x03, 0x390000, 0x10000)
    + entry("vfs", 1, 0x81, 0x3A0000, 0x60000)
)
# The T-Embed's fault: vfs 64 KB low, on top of where the core dump lives.
MOVED_VFS = (
    entry("nvs", 1, 0x02, 0x9000, 0x6000)
    + entry("phy_init", 1, 0x01, 0xF000, 0x1000)
    + entry("factory", 0, 0x00, 0x10000, 0x380000)
    + entry("coredump", 1, 0x03, 0x390000, 0x10000)
    + entry("vfs", 1, 0x81, 0x390000, 0x60000)
)


class ParseTests(unittest.TestCase):
    def test_it_decodes_names_offsets_and_subtypes(self):
        rows = parse_partition_table(GOOD)
        self.assertEqual(
            ["nvs", "phy_init", "factory", "coredump", "vfs"],
            [r["name"] for r in rows],
        )
        vfs = rows[-1]
        self.assertEqual(("data", "fat", 0x3A0000, 0x60000),
                         (vfs["type"], vfs["subtype"], vfs["offset"], vfs["size"]))

    def test_it_stops_at_the_checksum_entry(self):
        blob = GOOD + b"\xeb\xeb" + b"\x00" * 30 + b"\xff" * 64
        self.assertEqual(5, len(parse_partition_table(blob)))

    def test_it_stops_at_erase_padding(self):
        self.assertEqual(5, len(parse_partition_table(GOOD + b"\xff" * 256)))

    def test_a_region_that_is_not_a_table_decodes_to_nothing(self):
        self.assertEqual([], parse_partition_table(b"\xff" * 0xC00))


class DiffTests(unittest.TestCase):
    def test_identical_tables_produce_no_differences(self):
        # The control. Without it, a differ that always complains would pass
        # every other test in this class.
        rows = parse_partition_table(GOOD)
        self.assertEqual([], diff_partition_tables(rows, rows))

    def test_it_names_the_partition_the_field_and_both_values(self):
        got = diff_partition_tables(
            parse_partition_table(GOOD), parse_partition_table(MOVED_VFS)
        )
        self.assertEqual(1, len(got), got)
        self.assertIn("vfs", got[0])
        self.assertIn("offset", got[0])
        self.assertIn(hex(0x390000), got[0])   # what the device has
        self.assertIn(hex(0x3A0000), got[0])   # what the image wants

    def test_it_reports_a_partition_the_device_does_not_have(self):
        shorter = parse_partition_table(GOOD[: 4 * 32])
        got = diff_partition_tables(parse_partition_table(GOOD), shorter)
        self.assertTrue(any("vfs" in d and "absent on the device" in d for d in got), got)

    def test_it_reports_a_partition_the_image_does_not_have(self):
        shorter = parse_partition_table(GOOD[: 4 * 32])
        got = diff_partition_tables(shorter, parse_partition_table(GOOD))
        self.assertTrue(any("vfs" in d and "absent from the image" in d for d in got), got)

    def test_it_reports_a_resized_partition(self):
        resized = GOOD[: 4 * 32] + entry("vfs", 1, 0x81, 0x3A0000, 0x50000)
        got = diff_partition_tables(
            parse_partition_table(GOOD), parse_partition_table(resized)
        )
        self.assertTrue(any("vfs" in d and "size" in d for d in got), got)


# The Audio Kit's change from staged-rc6 to staged-final: the app slot grew and
# the ROMFS behind it shrank, with vfs at 0x3da000 in both.
KIT_OLD = (
    entry("factory", 0, 0x00, 0x10000, 0x3C4000)
    + entry("romfs", 1, 0x0A, 0x3D4000, 0x6000)
    + entry("vfs", 1, 0x81, 0x3DA000, 0x26000)
)
KIT_NEW = (
    entry("factory", 0, 0x00, 0x10000, 0x3C6000)
    + entry("romfs", 1, 0x0A, 0x3D6000, 0x4000)
    + entry("vfs", 1, 0x81, 0x3DA000, 0x26000)
)


class FilesystemInPlaceTests(unittest.TestCase):
    def test_a_table_that_moves_only_other_partitions_keeps_the_filesystem(self):
        want, got = parse_partition_table(KIT_NEW), parse_partition_table(KIT_OLD)
        self.assertTrue(diff_partition_tables(want, got))
        self.assertTrue(_filesystem_in_place(want, got))

    def test_a_moved_vfs_is_not_in_place(self):
        # The planted fault: the same check must refuse the T-Embed's case.
        self.assertFalse(
            _filesystem_in_place(parse_partition_table(GOOD), parse_partition_table(MOVED_VFS))
        )

    def test_a_resized_vfs_is_not_in_place(self):
        resized = GOOD[: 4 * 32] + entry("vfs", 1, 0x81, 0x3A0000, 0x50000)
        self.assertFalse(
            _filesystem_in_place(parse_partition_table(GOOD), parse_partition_table(resized))
        )

    def test_tables_with_no_filesystem_partition_say_nothing(self):
        rows = parse_partition_table(GOOD[: 4 * 32])
        self.assertFalse(_filesystem_in_place(rows, rows))


class FlashLayoutTests(unittest.TestCase):
    # The LCD-7 uses the space after coredump for its filesystem.
    dump = entry("coredump", 1, 3, 0x5D0000, 0x10000)
    lcd7 = (
        entry("factory", 0, 0, 0x10000, 0x3B8000)
        + entry("romfs", 1, 0x8F, 0x3C8000, 0x208000)
        + dump
    )

    def flash(self, image: bytes, device: bytes, end: int, offset: int = 0) -> dict:
        ns = argparse.Namespace(
            board="", device="mock", port="esp32", baud=460800, offset=hex(offset), erase=False,
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "firmware.bin"
            with path.open("wb") as out:
                out.seek(_PARTITION_TABLE_OFFSET - offset)
                out.write(image.ljust(0xC00, b"\xff"))
                out.truncate(end - offset)
            with mock.patch.object(firmware, "_read_device_partition_table", return_value=device.ljust(0xC00, b"\xff")), \
                    mock.patch.object(firmware, "_esptool_cmd", return_value=["esptool"]), \
                    mock.patch.object(firmware, "_is_s2_rom_usb", return_value=False), \
                    mock.patch.object(firmware, "stream_process", return_value=0) as write, \
                    mock.patch.object(firmware, "emit_log"), mock.patch.object(firmware, "log_activity"), \
                    mock.patch.object(firmware, "emit_result") as result:
                firmware.flash_esp32(ns, None, path)
            result.assert_called_once()
            if result.call_args.args[0]:
                write.assert_called_once()
                self.assertNotIn("--erase-all", write.call_args.args[0])
                return {}
            write.assert_not_called()
            return result.call_args.kwargs["needEraseConfirm"]

    def test_earlier_partitions_can_change_before_an_implicit_filesystem(self):
        previous = entry("factory", 0, 0, 0x10000, 0x5C0000) + self.dump
        shifted = (
            entry("factory", 0, 0, 0x10000, 0x3B7000)
            + entry("romfs", 1, 0x8F, 0x3C7000, 0x209000)
            + self.dump
        )
        self.assertFalse(self.flash(self.lcd7, previous, 5954892))
        self.assertFalse(self.flash(self.lcd7, shifted, 0x5E0000))

    def test_a_moved_filesystem_still_requires_erase_even_if_the_write_stops_short(self):
        moved = self.lcd7[:-32] + entry("coredump", 1, 3, 0x5D0000, 0x11000)
        for image, device in ((self.lcd7, moved), (GOOD, MOVED_VFS), (GOOD, GOOD[:-32]), (GOOD, b"")):
            self.assertEqual(self.flash(image, device, 0x10000)["reason"], "partition_layout_changed")

    def test_a_single_byte_of_overlap_requires_erase_even_with_identical_tables(self):
        for table, start in ((self.lcd7, 0x5E0000), (GOOD, 0x3A0000)):
            self.assertFalse(self.flash(table, table, start, offset=0x1000))
            error = self.flash(table, table, start + 1, offset=0x1000)
            self.assertEqual(error["reason"], "filesystem_overlap")
            self.assertIn(hex(start), error["message"])

    def test_overlap_with_the_live_filesystem_takes_priority_over_a_layout_change(self):
        error = self.flash(GOOD, MOVED_VFS, 0x390001)
        self.assertEqual(error["reason"], "filesystem_overlap")
        self.assertIn("0x390000", error["message"])


class FromImageTests(unittest.TestCase):
    def _image(self, table: bytes) -> Path:
        tmp = Path(tempfile.mkdtemp()) / "firmware.bin"
        blob = bytearray(b"\x00" * (_PARTITION_TABLE_OFFSET + 0xC00))
        blob[_PARTITION_TABLE_OFFSET : _PARTITION_TABLE_OFFSET + len(table)] = table
        for i in range(_PARTITION_TABLE_OFFSET + len(table), len(blob)):
            blob[i] = 0xFF
        tmp.write_bytes(bytes(blob))
        return tmp

    def test_it_finds_the_table_a_whole_flash_image_carries(self):
        # This is the case that used to skip the check entirely: a saved .bin
        # flashed with --artifact has no sibling partition_table/ directory.
        rows = parse_partition_table(partition_table_from_image(self._image(GOOD), 0))
        self.assertEqual("vfs", rows[-1]["name"])

    def test_it_declines_a_partial_image(self):
        # Written at a non-zero offset, the file is not a whole-flash image and
        # 0x8000 into it is application code, not a table.
        self.assertIsNone(partition_table_from_image(self._image(GOOD), 0x10000))

    def test_it_declines_a_file_with_no_table_where_one_should_be(self):
        tmp = Path(tempfile.mkdtemp()) / "notfirmware.bin"
        tmp.write_bytes(b"\x00" * (_PARTITION_TABLE_OFFSET + 0xC00))
        self.assertIsNone(partition_table_from_image(tmp, 0))

    def test_it_declines_a_file_too_short_to_reach_the_table(self):
        tmp = Path(tempfile.mkdtemp()) / "short.bin"
        tmp.write_bytes(b"\x00" * 16)
        self.assertIsNone(partition_table_from_image(tmp, 0))



def firmware_bin(chip_id: int, written_at: int, table: bytes) -> Path:
    """A combined firmware.bin as the build writes it: it starts with the
    bootloader's image header (magic 0xE9, chip id at byte 12) and is written
    at ``written_at``, so the flash's 0x8000 is ``0x8000 - written_at`` in."""
    tmp = Path(tempfile.mkdtemp()) / "firmware.bin"
    at = _PARTITION_TABLE_OFFSET - written_at
    blob = bytearray(b"\xff" * (at + 0xC00 + 0x100))
    blob[:16] = bytes([0xE9, 3, 2, 0x20]) + bytes(8) + struct.pack("<H", chip_id) + bytes(2)
    blob[at : at + len(table)] = table
    tmp.write_bytes(bytes(blob))
    return tmp


class OffsetImageTests(unittest.TestCase):
    """mcuctl#106: a classic ESP32 or S2 firmware.bin is written at 0x1000 and
    a P4's at 0x2000, so their table is not at 0x8000 in the file."""

    def test_a_classic_esp32_image_is_written_at_0x1000(self):
        self.assertEqual(0x1000, image_flash_offset(firmware_bin(0x0000, 0x1000, GOOD)))

    def test_an_s2_image_is_written_at_0x1000(self):
        self.assertEqual(0x1000, image_flash_offset(firmware_bin(0x0002, 0x1000, GOOD)))

    def test_a_p4_image_is_written_at_0x2000(self):
        self.assertEqual(0x2000, image_flash_offset(firmware_bin(0x0012, 0x2000, GOOD)))

    def test_an_s31_image_is_written_at_0x2000(self):
        self.assertEqual(0x2000, image_flash_offset(firmware_bin(0x0020, 0x2000, GOOD)))

    def test_an_s31_board_name_is_not_read_as_a_classic_esp32(self):
        # "ESP32_GENERIC_S31" starts with "ESP32": the guess took it for 0x1000.
        with mock.patch("mcuctl.firmware_download.resolve_remote_flash_offset", return_value=None), \
                mock.patch("mcuctl.firmware_download.fetch_board_json", return_value=None):
            self.assertEqual("0x2000", esp32_flash_offset(None, "ESP32_GENERIC_S31"))
            self.assertEqual("0x0", esp32_flash_offset(None, "ESP32_GENERIC_S3"))
            self.assertEqual("0x2000", esp32_flash_offset(None, "ESP32_GENERIC_P4"))
            self.assertEqual("0x1000", esp32_flash_offset(None, "ESP32_GENERIC"))

    def test_an_s3_image_is_written_at_0x0(self):
        self.assertEqual(0, image_flash_offset(firmware_bin(0x0009, 0, GOOD)))

    def test_a_padded_whole_flash_image_is_written_at_0x0(self):
        # Padded by hand with 0xFF up to the bootloader: no header at byte 0.
        tmp = Path(tempfile.mkdtemp()) / "padded.bin"
        tmp.write_bytes(b"\xff" * 0x1000 + firmware_bin(0x0002, 0x1000, GOOD).read_bytes())
        self.assertEqual(0, image_flash_offset(tmp))
        rows = parse_partition_table(partition_table_from_image(tmp, 0))
        self.assertEqual("vfs", rows[-1]["name"])

    def test_it_finds_the_table_in_an_image_written_at_0x1000(self):
        image = firmware_bin(0x0002, 0x1000, GOOD)
        self.assertIsNone(partition_table_from_image(image, 0))  # not at 0x8000
        rows = parse_partition_table(partition_table_from_image(image, 0x1000))
        self.assertEqual(("vfs", 0x3A0000), (rows[-1]["name"], rows[-1]["offset"]))

    def test_it_finds_the_table_in_an_image_written_at_0x2000(self):
        image = firmware_bin(0x0012, 0x2000, MOVED_VFS)
        rows = parse_partition_table(partition_table_from_image(image, 0x2000))
        self.assertEqual(("vfs", 0x390000), (rows[-1]["name"], rows[-1]["offset"]))


if __name__ == "__main__":
    unittest.main()
