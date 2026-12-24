# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""An upload to a CIRCUITPY drive the computer can't write (mcuctl#158)."""

from __future__ import annotations

import base64
import ctypes
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock


class ReadOnlyDriveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from mcuctl import sidecar

        cls.mod = sidecar

    def _session(self, root):
        s = self.mod.Session()
        s.interpreter = "circuitpython"
        s._circuitpy_msc_root = lambda: Path(root)
        return s

    def test_a_refused_write_says_the_drive_is_read_only_to_the_computer(self):
        refused = PermissionError(13, "Permission denied", "D:\\t20k.bin")
        with tempfile.TemporaryDirectory() as tmp:
            s = self._session(tmp)
            with (
                mock.patch.object(Path, "write_bytes", side_effect=refused),
                self.assertRaises(RuntimeError) as ctx,
            ):
                s.fs_write("/t20k.bin", base64.b64encode(b"x").decode())
        text = str(ctx.exception)
        self.assertIn("[Errno 13] Permission denied", text)  # what the CLI says
        self.assertIn("read-only to the computer", text)

    def test_a_writable_drive_still_takes_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = self._session(tmp)
            s.fs_write("/a.txt", base64.b64encode(b"hi").decode())
            self.assertEqual((Path(tmp) / "a.txt").read_bytes(), b"hi")

    def test_a_usb_upload_batch_leaves_the_boards_repl_alone(self):
        # transfer_begin/transfer_end only matter for Wi-Fi power save. Over
        # USB they used to enter raw REPL twice per upload, interrupting the
        # board's program and making the REPL pane reprint its banner.
        for interp in ("circuitpython", "micropython"):
            s = self.mod.Session()
            s.interpreter = interp
            s.device = s.last_device = "COM7"
            s.transport = mock.Mock(in_raw_repl=False)
            with mock.patch.object(s, "with_raw", side_effect=AssertionError("raw REPL entered")):
                s.transfer_begin()
                s.transfer_end()
            s.transport.enter_raw_repl.assert_not_called()

    def test_an_upload_over_the_drive_never_enters_raw_repl(self):
        # Verifying and re-listing after a drive write used to go over the
        # serial line: raw REPL interrupts the running program and the REPL
        # pane reprints the banner (mcuctl#162).
        import os

        from mcuctl import panel

        with tempfile.TemporaryDirectory() as drive, tempfile.TemporaryDirectory() as local:
            s = self._session(drive)
            s.device = s.last_device = "COM7"
            s.transport = mock.Mock(in_raw_repl=False)
            src = os.path.join(local, "a.txt")
            Path(src).write_bytes(b"hello")

            def request(method, params=None, timeout=None):
                return getattr(s, method)(**(params or {}))

            host = panel.PanelHost(request, lambda tab, msg: True, lambda: [object()], local)
            host.connected_device = "COM7"
            host.interpreter = "circuitpython"
            with mock.patch.object(s, "with_raw", side_effect=AssertionError("raw REPL entered")):
                host.upload_many(object(), [src])
                host.push_state()
                self.assertEqual(s.fs_stat("/a.txt")["size"], 5)
                self.assertEqual([e["name"] for e in s.fs_listdir("/")], ["a.txt"])
                self.assertEqual(
                    base64.b64decode(s.fs_read("/a.txt")["data_b64"]), b"hello"
                )
            self.assertEqual((Path(drive) / "a.txt").read_bytes(), b"hello")
            s.transport.enter_raw_repl.assert_not_called()

    def test_the_drive_is_looked_for_once_for_a_burst_of_calls(self):
        s = self.mod.Session()
        s.interpreter = "circuitpython"
        s.device = "COM7"
        with tempfile.TemporaryDirectory() as drive:
            with mock.patch.object(
                s, "_circuitpy_roots_for_device", return_value=[drive]
            ) as find:
                for _ in range(5):
                    self.assertEqual(s._circuitpy_msc_root(), Path(drive))
            self.assertEqual(find.call_count, 1)


@unittest.skipIf(os.name == "nt", "plants the fault in POSIX statvfs")
class WriteProtectedDriveTests(unittest.TestCase):
    """The board took its filesystem, so the computer's drive is write-protected (mcuctl#412)."""

    @classmethod
    def setUpClass(cls):
        from mcuctl import sidecar

        cls.mod = sidecar

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.drive = Path(tmp.name)
        self.board = mock.Mock()
        s = self.s = self.mod.Session()
        s.interpreter = "circuitpython"
        s.device = "COM7"
        s._circuitpy_roots_for_device = lambda: [str(self.drive)]
        s.with_raw = lambda fn: fn(self.board)
        s._pm_enter = s._sync_remote_fs = s._ensure_cp_writable = lambda t: None
        s._pm_exit = lambda t: None

    def _write_protect(self):
        self.drive.chmod(0o500)
        self.addCleanup(self.drive.chmod, 0o700)
        patch = mock.patch.object(self.mod.os, "statvfs", return_value=mock.Mock(f_flag=os.ST_RDONLY))
        patch.start()
        self.addCleanup(patch.stop)

    def test_put_and_mkdir_go_by_serial(self):
        self._write_protect()
        with mock.patch.object(self.mod, "_put_whole", return_value=None) as put:
            self.assertNotIn("via", self.s.fs_write("/a.txt", base64.b64encode(b"hi").decode()))
        self.assertEqual(put.call_args.args[:3], (self.board, "/a.txt", b"hi"))
        self.assertNotIn("via", self.s.fs_mkdir("/sub"))
        self.board.fs_mkdir.assert_called_once_with("/sub")

    def test_a_read_comes_from_the_board_not_the_computers_copy(self):
        (self.drive / "a.txt").write_bytes(b"old")
        self._write_protect()
        self.board.fs_stat.return_value = mock.Mock(st_mode=0x8000, st_size=3)
        self.assertNotIn("via", self.s.fs_stat("/a.txt"))
        self.board.fs_stat.assert_called_once_with("/a.txt")

    def test_a_writable_drive_still_takes_the_put(self):
        self.assertEqual(self.s.fs_mkdir("/sub")["via"], "circuitpy_msc")
        self.board.fs_mkdir.assert_not_called()

    def test_a_drive_that_cannot_be_asked_stops_the_command(self):
        with (
            mock.patch.object(self.mod.os, "statvfs", side_effect=OSError(5, "Input/output error")),
            self.assertRaisesRegex(RuntimeError, "can't tell whether .* takes writes"),
        ):
            self.s.fs_mkdir("/sub")
        self.assertFalse((self.drive / "sub").exists())
        self.board.fs_mkdir.assert_not_called()

    def _wsl_drive(self, **powershell):
        """A drvfs mount of X:, which is always rw to statvfs whatever Windows says."""
        self.s._circuitpy_roots_for_device = lambda: ["/mnt/x"]
        for patch in (
            mock.patch.object(Path, "is_dir", return_value=True),
            mock.patch.object(Path, "mkdir"),
            mock.patch.object(self.mod.os, "statvfs", return_value=mock.Mock(f_flag=0)),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(self.mod.subprocess, "check_output", **powershell)
        self.addCleanup(patch.stop)
        return patch.start()

    def test_wsl_asks_windows_and_goes_by_serial(self):
        ask = self._wsl_drive(return_value=f"{0x000A0206}\r\n")
        self.assertNotIn("via", self.s.fs_mkdir("/sub"))
        self.board.fs_mkdir.assert_called_once_with("/sub")
        self.assertIn("'X:\\'", ask.call_args.args[0][-1])

    def test_wsl_uses_a_drive_windows_can_write(self):
        self._wsl_drive(return_value=f"{0x00020206}\r\n")
        self.assertEqual(self.s.fs_mkdir("/sub")["via"], "circuitpy_msc")

    def test_wsl_stops_when_windows_cannot_be_asked(self):
        self._wsl_drive(side_effect=subprocess.CalledProcessError(1, "powershell.exe", stderr="not ready"))
        with self.assertRaisesRegex(RuntimeError, "takes writes: not ready"):
            self.s.fs_mkdir("/sub")
        self.board.fs_mkdir.assert_not_called()


class WindowsVolumeFlagTests(unittest.TestCase):
    """Windows says a write-protected drive with FILE_READ_ONLY_VOLUME."""

    def _takes_writes(self, volume_flags, found=1):
        from mcuctl import sidecar

        def info(root, name, name_len, serial, max_len, flags, fs, fs_len):
            flags._obj.value = volume_flags
            return found

        root = Path("H:/")
        with (
            mock.patch.object(sidecar.os, "name", "nt"),
            mock.patch.object(ctypes, "WinDLL", create=True) as dll,
            mock.patch.object(ctypes, "get_last_error", create=True, return_value=21),
            mock.patch.object(ctypes, "WinError", create=True, return_value=OSError(21, "not ready")),
        ):
            dll.return_value.GetVolumeInformationW = info
            return sidecar._drive_takes_writes(root)

    def test_the_flag_decides(self):
        self.assertFalse(self._takes_writes(0x000A0206))  # a CircuitPython 11 drive, remounted
        self.assertTrue(self._takes_writes(0x00020206))

    def test_a_failed_query_is_an_error(self):
        with self.assertRaisesRegex(RuntimeError, "not ready"):
            self._takes_writes(0, found=0)


if __name__ == "__main__":
    unittest.main()
