# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""A put, cp or edit that fails partway leaves the board's old file as it was (mcuctl#312).

Every transport truncates the file it writes before the bytes go, so a write
straight to the destination that failed partway left it empty. The serial
cases run mpremote's own writer, the one the serial and raw-paste transports
use, against a stand-in board under CPython. The WebREPL cases run the real
WebREPL transport against a stand-in board on a socketpair that keeps its
files in a dict.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import io
import re
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcuctl import cli, sidecar, webrepl
from mcuctl.webrepl import OP_BINARY, OP_TEXT
from test_binary_roundtrip import HAVE_MPREMOTE, LocalClient, PythonBoard
from test_webrepl import SessionCase

OLD = b"old = 1\n" * 64
NEW = bytes(range(256)) * 8
# A .mpy name only takes bytes that start like compiled bytecode.
NEW_MPY = b"M\x06\x00\x1f" + NEW


class FailingBoard(PythonBoard):
    """A stand-in board whose link gives out after ``fail_after`` chunks of a file."""

    def __init__(self, fail_after=None):
        super().__init__()
        self.fail_after = fail_after
        self.chunks = 0

    def exec(self, command, data_consumer=None):
        text = command.decode() if isinstance(command, bytes) else command
        if text.startswith("w(") and self.fail_after is not None:
            self.chunks += 1
            if self.chunks > self.fail_after:
                from mpremote.transport import TransportError

                # What a REPL flooded with a program's output answers.
                raise TransportError("could not exec command (response: b'ap')")
        return super().exec(command, data_consumer)


@unittest.skipUnless(HAVE_MPREMOTE, "mpremote not installed")
class SerialPutTests(unittest.TestCase):
    """Serial and raw-paste: mpremote's writer, failing partway."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        # The stand-in board's "filesystem" is a folder of the host's own.
        self.remote_dir = self.dir / "board" / "models"
        self.remote_dir.mkdir(parents=True)
        self.remote = str(self.remote_dir / "net.espdl")
        Path(self.remote).write_bytes(OLD)
        self.src = self.dir / "new.bin"
        self.src.write_bytes(NEW)

        self.board = FailingBoard()
        session = sidecar.Session()
        session.transport = self.board
        session.device = "COM4"
        session.interpreter = "micropython"
        client = LocalClient(session)
        patches = (
            mock.patch.object(cli, "get_client", lambda prefer_rpc=True: (client, "tcp")),
            mock.patch.object(cli, "ensure_device", lambda *a, **k: None),
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def _run(self, fn, **kw) -> None:
        base = dict(device=None, baud=115200, recursive=False, verify=True, mpy=False)
        base.update(kw)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            fn(argparse.Namespace(**base))

    def _left_beside(self) -> list[str]:
        return sorted(p.name for p in self.remote_dir.iterdir())

    def _put_fails(self, fn, **kw) -> None:
        with self.assertRaises(Exception) as cm:
            self._run(fn, **kw)
        self.assertIn("could not exec command", str(cm.exception))

    def test_a_put_that_fails_partway_keeps_the_old_file(self):
        self.board.fail_after = 3
        self._put_fails(cli.cmd_put, local=str(self.src), remote=self.remote)
        self.assertEqual(Path(self.remote).read_bytes(), OLD)
        self.assertEqual(self._left_beside(), ["net.espdl"])

    def test_a_put_without_verify_that_fails_partway_keeps_the_old_file(self):
        self.board.fail_after = 3
        self._put_fails(cli.cmd_put, local=str(self.src), remote=self.remote, verify=False)
        self.assertEqual(Path(self.remote).read_bytes(), OLD)

    def test_a_put_that_lands_replaces_the_file_and_leaves_nothing_beside_it(self):
        self._run(cli.cmd_put, local=str(self.src), remote=self.remote)
        self.assertEqual(Path(self.remote).read_bytes(), NEW)
        self.assertEqual(self._left_beside(), ["net.espdl"])

    def test_a_put_that_lands_wrong_keeps_the_old_file(self):
        with (
            mock.patch.object(self.board, "fs_hashfile", return_value=b"\x00" * 32),
            self.assertRaises(RuntimeError) as cm,
        ):
            self._run(cli.cmd_put, local=str(self.src), remote=self.remote)
        self.assertIn("kept its old copy", str(cm.exception))
        self.assertEqual(Path(self.remote).read_bytes(), OLD)
        self.assertEqual(self._left_beside(), ["net.espdl"])

    def test_a_put_into_a_missing_folder_still_fails_before_any_bytes_go(self):
        missing = str(self.remote_dir / "nope" / "x.bin")
        with self.assertRaises(OSError):
            self._run(cli.cmd_put, local=str(self.src), remote=missing)
        self.assertEqual(self.board.chunks, 0)

    def test_a_cp_that_fails_partway_keeps_the_old_file(self):
        self.board.fail_after = 3
        self._put_fails(cli.cmd_cp, src=str(self.src), dest=":" + self.remote)
        self.assertEqual(Path(self.remote).read_bytes(), OLD)
        self.assertEqual(self._left_beside(), ["net.espdl"])

    def test_a_cp_of_a_folder_that_fails_partway_keeps_the_old_file(self):
        folder = self.dir / "models"
        folder.mkdir()
        (folder / "net.espdl").write_bytes(NEW)
        self.board.fail_after = 3
        self._put_fails(cli.cmd_put, local=str(folder) + "/", remote=str(self.remote_dir), recursive=True)
        self.assertEqual(Path(self.remote).read_bytes(), OLD)
        self.assertEqual(self._left_beside(), ["net.espdl"])

    def test_a_board_to_board_cp_that_fails_partway_keeps_the_old_file(self):
        other = self.remote_dir / "new.espdl"
        other.write_bytes(NEW)
        self.board.fail_after = 3
        self._put_fails(cli.cmd_cp, src=":" + str(other), dest=":" + self.remote)
        self.assertEqual(Path(self.remote).read_bytes(), OLD)
        self.assertEqual(self._left_beside(), ["net.espdl", "new.espdl"])

    def test_a_board_to_board_cp_replaces_the_file(self):
        other = self.remote_dir / "new.espdl"
        other.write_bytes(NEW)
        self._run(cli.cmd_cp, src=":" + str(other), dest=":" + self.remote)
        self.assertEqual(Path(self.remote).read_bytes(), NEW)
        self.assertEqual(self._left_beside(), ["net.espdl", "new.espdl"])


_OPEN = re.compile(rb"open\('([^']*)','wb'\)\.close\(\)")
_STAT = re.compile(rb"stat\('([^']*)'\)")
_REMOVE = re.compile(rb"os\.remove\('([^']*)'\)")
_RENAME = re.compile(rb"os\.rename\('([^']*)','([^']*)'\)")
_ENOENT = b"Traceback (most recent call last):\r\nOSError: [Errno 2] ENOENT\r\n"


class FileBoard:
    """A WebREPL board's REPL and file channel, with a dict for its filesystem.

    It answers the commands a put sends: the open that makes the file, the
    stat that sizes it, rename and remove. ``drop_after`` hangs up once that
    many bytes of a file have arrived; ``flood`` answers the first command
    that holds it with console output where the REPL's "OK" should be.
    """

    def __init__(self, files, drop_after=None, flood=None):
        self.files = dict(files)
        self.drop_after = drop_after
        self.flood = flood
        self.commands: list[bytes] = []

    def __call__(self, board) -> None:
        board.login()
        board.send(OP_TEXT, b">")
        while True:
            try:
                op, payload = board.next_data_frame()
            except (ConnectionError, OSError):
                return
            if op == OP_BINARY:
                if not self._put(board, payload):
                    return
                continue
            command = payload
            while not command.endswith(b"\x04"):
                command += board.next_data_frame()[1]
            command = command[:-1]
            self.commands.append(command)
            if self.flood and self.flood in command:
                self.flood = None
                board.send(OP_TEXT, b"ap>")
                continue
            out, err = self._run(command)
            board.send(OP_TEXT, b"OK" + out + b"\x04" + err + b"\x04>")

    def _run(self, command: bytes) -> tuple[bytes, bytes]:
        m = _OPEN.search(command)
        if m:
            self.files[m.group(1).decode()] = b""
            return b"", b""
        m = _STAT.search(command)
        if m:
            path = m.group(1).decode()
            if path not in self.files:
                return b"", _ENOENT
            return b"%d\r\n" % len(self.files[path]), b""
        for m in _REMOVE.finditer(command):
            self.files.pop(m.group(1).decode(), None)
        m = _RENAME.search(command)
        if m:
            src, dest = m.group(1).decode(), m.group(2).decode()
            if src not in self.files:
                return b"", _ENOENT
            self.files[dest] = self.files.pop(src)
        return b"", b""

    def _put(self, board, header: bytes) -> bool:
        _, _, _, _, size, nlen, fname = struct.unpack("<2sBBQLH64s", header)
        name = fname[:nlen].decode()
        self.files[name] = b""  # modwebrepl opens the file for writing first
        board.send(OP_BINARY, b"WB\x00\x00")
        got = b""
        while len(got) < size:
            got += board.next_data_frame()[1]
            self.files[name] = got
            if self.drop_after is not None and len(got) >= self.drop_after:
                board.sock.close()
                return False
        board.send(OP_BINARY, b"WB\x00\x00")
        return True


class WebReplPutTests(SessionCase):
    """WebREPL: the file channel, failing partway, through the sidecar's fs_write."""

    def _write(self, files, path, data, **kw):
        fake = FileBoard(files, **kw)
        ws, board = self.connect(fake)
        ws.open()
        t = webrepl._transport_class()(ws)
        t.in_raw_repl = True
        s = sidecar.Session()
        s.transport = t
        s.device = "COM4"
        s.interpreter = "micropython"
        s.with_raw = lambda fn, soft_reset=False: fn(t)
        error = None
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                s.fs_write(path, base64.b64encode(data).decode())
        except Exception as e:
            error = e
        return fake, error

    def test_a_dropped_link_partway_keeps_the_old_file(self):
        data = b"M\x06\x00\x1f" + bytes(range(256)) * 160  # 40 KB: three 16 KB steps
        fake, error = self._write({"/lib/synth.mpy": OLD}, "/lib/synth.mpy", data, drop_after=16 * 1024)
        self.assertIsNotNone(error)
        self.assertEqual(fake.files["/lib/synth.mpy"], OLD)
        self.assertFalse(any(b"'/lib/synth.mpy','wb'" in c for c in fake.commands), fake.commands)

    def test_a_flooded_repl_after_the_bytes_keeps_the_old_file_and_takes_the_part_off(self):
        fake, error = self._write({"/lib/synth.mpy": OLD}, "/lib/synth.mpy", NEW_MPY, flood=b"stat(")
        self.assertIn("could not exec command", str(error))
        self.assertEqual(fake.files, {"/lib/synth.mpy": OLD})

    def test_a_put_that_lands_replaces_the_file(self):
        fake, error = self._write({"/lib/synth.mpy": OLD}, "/lib/synth.mpy", NEW_MPY)
        self.assertIsNone(error)
        self.assertEqual(fake.files, {"/lib/synth.mpy": NEW_MPY})

    def test_a_long_path_still_lands_through_the_file_channel(self):
        dest = "/sd/" + "d" * 70 + "/x.wav"
        fake, error = self._write({dest: OLD}, dest, NEW)
        self.assertIsNone(error)
        self.assertEqual(fake.files, {dest: NEW})

    def test_a_long_path_that_drops_partway_keeps_the_old_file(self):
        dest = "/sd/" + "d" * 70 + "/x.wav"
        data = bytes(range(256)) * 160
        fake, error = self._write({dest: OLD}, dest, data, drop_after=16 * 1024)
        self.assertIsNotNone(error)
        self.assertEqual(fake.files[dest], OLD)


if __name__ == "__main__":
    unittest.main()
