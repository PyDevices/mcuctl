# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""A read-only board filesystem and a CIRCUITPY drive WSL hasn't mounted (mcuctl#285)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock


class ReadOnlyBoardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from mcuctl import sidecar

        cls.mod = sidecar

    def test_errno_30_is_read_only(self):
        board_said = RuntimeError("OSError: [Errno 30] Read-only filesystem\r\n")
        self.assertTrue(self.mod.is_read_only_error(board_said))
        self.assertTrue(self.mod.is_read_only_error(OSError(30, "EROFS")))
        self.assertFalse(self.mod.is_read_only_error(OSError(2, "ENOENT")))

    def test_a_read_only_mkdir_names_the_cause_not_a_missing_folder(self):
        t = mock.Mock()
        t.fs_mkdir.side_effect = RuntimeError("OSError: [Errno 30] Read-only filesystem")
        t.fs_stat.side_effect = OSError(2, "ENOENT")
        s = self.mod.Session.__new__(self.mod.Session)
        s._circuitpy_msc_root = lambda: None
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "a.py").write_text("v = 1\n")
            with self.assertRaises(RuntimeError) as cm:
                s._cp_local_to_remote(t, d, "/lib/pkg", True, [], [])
        text = str(cm.exception)
        self.assertIn("read-only to the board", text)
        self.assertIn("CIRCUITPY drive is mounted on the computer", text)
        self.assertNotIn("isn't on the board", text)
        t.fs_writefile.assert_not_called()

    def test_a_missing_parent_is_still_a_missing_parent(self):
        t = mock.Mock()
        t.fs_mkdir.side_effect = OSError(2, "ENOENT")
        t.fs_stat.side_effect = OSError(2, "ENOENT")
        s = self.mod.Session.__new__(self.mod.Session)
        s._circuitpy_msc_root = lambda: None
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(RuntimeError) as cm:
                s._cp_local_to_remote(t, d, "/lib/pkg", True, [], [])
        self.assertIn("/lib isn't on the board", str(cm.exception))


class WslDriveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from mcuctl import sidecar

        cls.mod = sidecar

    def _session(self):
        s = self.mod.Session.__new__(self.mod.Session)
        s._unmounted_drives = []
        return s

    def test_windows_python_reaches_the_drive_by_letter(self):
        s = self._session()
        with mock.patch.object(self.mod.os, "name", "nt"):
            self.assertEqual(s._host_path_for_drive("d"), "D:\\")

    def test_an_empty_mount_point_is_not_the_drive(self):
        # WSL leaves /mnt/d as an empty folder for a drive it hasn't mounted.
        s = self._session()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(self.mod.os, "name", "posix"):
            real = Path
            with mock.patch.object(self.mod, "Path", lambda *a: real(tmp, *a[1:]) if a[0] == "/mnt/d" else real(*a)):
                self.assertEqual(s._host_path_for_drive("D"), "")
        self.assertEqual(s._unmounted_drives, ["D"])

    def test_a_mounted_drive_is_used_at_its_mount_point(self):
        s = self._session()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(self.mod.os, "name", "posix"):
            (Path(tmp) / "boot_out.txt").write_text("UID:E462A052C73E4A29\n")
            real = Path
            with mock.patch.object(self.mod, "Path", lambda *a: real(tmp, *a[1:]) if a[0] == "/mnt/d" else real(*a)):
                self.assertEqual(s._host_path_for_drive("D"), "/mnt/d")
        self.assertEqual(s._unmounted_drives, [])

    def test_the_hint_gives_the_mount_command_for_an_unmounted_drive(self):
        s = self._session()
        s._unmounted_drives = ["D"]
        hint = s._circuitpy_drive_hint()
        self.assertIn("sudo mount -t drvfs D: /mnt/d", hint)

    def test_the_hint_without_a_drive_says_what_to_check(self):
        hint = self._session()._circuitpy_drive_hint()
        self.assertIn("no CIRCUITPY drive", hint)
        self.assertIn("storage.disable_usb_drive()", hint)


if __name__ == "__main__":
    unittest.main()
