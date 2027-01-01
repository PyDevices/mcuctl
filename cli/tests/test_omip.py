# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""``mcuctl omip``: the host walks a package the way omip does on a board.

The two indexes are real HTTP servers and the install runs through the real
session and mpremote's own helpers. Only the board is a stand-in, a folder.
"""

from __future__ import annotations

import argparse
import ast
import atexit
import errno
import hashlib
import http.server
import importlib.util
import io
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from mcuctl import omip
from mcuctl.cli import RpcError, SidecarClient, TcpClient, build_parser, cmd_omip, main
from mpremote.transport import TransportError, TransportExecError
from test_helpers import _load_sidecar


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def serve(root: Path):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), partial(Quiet, directory=str(root)))
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def add_package(root: Path, channel: str, name: str, files: dict[str, bytes], **keys) -> None:
    """Write a package the way an index lays it out: JSON by name, files by hash."""
    hashes = []
    for path, data in files.items():
        short = hashlib.sha256(data).hexdigest()[:8]
        blob = root / "file" / short[:2] / short
        blob.parent.mkdir(parents=True, exist_ok=True)
        blob.write_bytes(data)
        hashes.append([path, short])
    pkg = root / "package" / channel / name / "latest.json"
    pkg.parent.mkdir(parents=True, exist_ok=True)
    pkg.write_text(json.dumps({"v": 1, "hashes": hashes, "version": "1.0", **keys}))


class FolderBoard:
    """The parts of an mpremote transport an install uses, on a folder."""

    in_raw_repl = True
    circuitpython_errors = False

    def __init__(self, root: Path, mpy=6):
        self.root = root
        self.mpy = mpy
        self.platform = "esp32"
        self.identity = ((1, 29, 0, ""), "3.4.0; MicroPython v1.29.0 on 2026-12-01", (1, 3, 5), (10, 18))
        # On CircuitPython: its major version, and whether the board has its
        # drive read-only, which leaves it to the computer.
        self.major = 11
        self.readonly = True
        self.writes: list[str] = []
        # What the firmware has, by module name, and what it left out on purpose.
        self.firmware: dict[str, str] = {}
        self.builtins: dict[str, str] = {}
        self.left_out: tuple[str, ...] = ()
        self.frozen_wins = True
        # The firmware's firmware_info: each package it froze in, with its version.
        self.packages: dict[str, str] = {}
        self.features: set[str] = set()
        self.exec_heap = None
        self.feature_probes: list[tuple[list[str], bool]] = []
        # Whether a computer sees the drive over USB, which stops the board
        # remounting it for itself.
        self.usb_visible = True
        # Whether a new folder is refused for a reason other than space.
        self.denied = False
        # The bytes the drive holds, or None for room enough.
        self.space = None
        # The drive's block size, as statvfs gives it. 1 lets a write find the drive full.
        self.block = 1

    def _at(self, path: str) -> Path:
        return self.root / path.lstrip("/")

    def exec(self, code, **kwargs):
        if code.startswith("def _mcuctl_requirements("):
            probe = code.rsplit("_mcuctl_requirements", 1)[1].removesuffix("))")
            names, heap = ast.literal_eval(probe)
            self.feature_probes.append((names, heap))
            answer = ({name: name in self.features for name in names}, self.exec_heap if heap else None)
            return f"Output from an imported module\r\nMCUCTL_REQUIREMENTS {answer!r}\r\n".encode()
        if "storage.remount('/', False)" in code and not self.usb_visible:
            self.readonly = False
            return b""
        if code.startswith("import os\nos.rename("):
            src, dest = ast.literal_eval(code[len("import os\nos.rename"):])
            self.writes.append(f"mv {src} {dest}")
            self._at(src).replace(self._at(dest))
            return b""
        # The probe stores its answer in a global, so what a module prints on
        # import (upysh does) never shares a reply with it.
        if code.startswith("_mcuctl_found = _mcuctl_packages("):
            self.found = dict(self.packages) if self.frozen_wins else None
            return b""
        prefix = "_mcuctl_found = _mcuctl_firmware"
        if code.startswith(prefix):
            names = ast.literal_eval(code[len(prefix):])[0]
            self.found = None if not self.frozen_wins else (
                [self.firmware.get(n) for n in names], self.left_out, self.builtins
            )
            return b"\r\nupysh is intended to be imported using:\r\n"
        return b""

    def eval(self, expr, **kwargs):
        if expr == "sys.platform":
            return self.platform
        if expr.startswith("_mcuctl_mpy_header("):
            path = self._at(ast.literal_eval(expr[len("_mcuctl_mpy_header("):-1]))
            return path.read_bytes()[:4] if path.exists() else b""
        if "id('__name__')" in expr:
            return self.identity
        if expr == "_mcuctl_found":
            return self.found
        if expr == "sys.implementation.version[0]":
            return self.major
        if expr == "storage.getmount('/').readonly":
            return self.readonly
        if expr == "__import__('os').getcwd()":
            return "/"
        if "statvfs" in expr:
            free = 1 << 30 if self.space is None else max(self.space - self.used(), 0)
            return (self.block, self.block, 1 << 30, free // self.block)
        return self.mpy

    def fs_exists(self, path):
        # CircuitPython's os.stat refuses a trailing slash on a folder that is there.
        if self.circuitpython_errors and path.endswith("/") and path != "/" and self._at(path).exists():
            raise TransportExecError(1, "Traceback (most recent call last):\r\nOSError: [Errno 22] Invalid argument\r\n")
        if self._at(path).exists():
            return True
        if self.circuitpython_errors:
            # mpremote's fs_exists turns only an ENOENT it recognises into False.
            raise TransportExecError(1, "Traceback (most recent call last):\r\nOSError: [Errno 2] No such file/directory\r\n")
        return False

    def fs_isdir(self, path):
        return self._at(path).is_dir()

    def fs_listdir(self, path):
        return [
            SimpleNamespace(name=p.name, st_mode=p.stat().st_mode)
            for p in self._at(path).iterdir()
        ]

    def fs_readfile(self, path, chunk_size=256, progress_callback=None):
        return self._at(path).read_bytes()

    def fs_rmfile(self, path):
        self.writes.append("rm " + path)
        self._at(path).unlink()

    def used(self):
        return sum(p.stat().st_size for p in self.root.rglob("*") if p.is_file())

    def fs_rmdir(self, path):
        self.writes.append("rmdir " + path)
        self._at(path).rmdir()

    def fs_mkdir(self, path):
        if self.denied or (self.space is not None and self.used() >= self.space):
            # A full FAT drive refuses a new folder this way, as does a protected one.
            raise TransportExecError(1, "Traceback (most recent call last):\r\n  File \"<stdin>\", line 2, in <module>\r\nOSError: [Errno 13] Permission denied\r\n")
        self._at(path).mkdir()

    def fs_hashfile(self, path, algo):
        if not self._at(path).exists():
            if self.circuitpython_errors:
                # How mpremote passes on CircuitPython's missing file: not as FileNotFoundError.
                raise TransportExecError(1, f"Traceback (most recent call last):\r\nOSError: [Errno 2] No such file/directory: {path}\r\n")
            raise FileNotFoundError(path)
        return hashlib.sha256(self._at(path).read_bytes()).digest()

    def fs_writefile(self, path, data, chunk_size=256, progress_callback=None):
        self.writes.append(path)
        if self.space is not None:
            used = sum(p.stat().st_size for p in self.root.rglob("*") if p.is_file())
            if used + len(data) > self.space:
                # As CircuitPython answers, once mpremote passes it on.
                self._at(path).write_bytes(b"")
                raise TransportExecError(1, "Traceback (most recent call last):\r\nOSError: [Errno 28] No space left on device\r\n")
        self._at(path).write_bytes(data)


class Base(unittest.TestCase):
    def setUp(self):
        self.mod = _load_sidecar()
        self.real_notify = self.mod._notify
        quiet = mock.patch.object(self.mod, "_notify")
        quiet.start()
        self.addCleanup(quiet.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.ours_root = root / "ours"
        self.up_root = root / "upstream"
        self.other_root = root / "other"
        self.web_root = root / "web"
        for folder in (self.ours_root, self.up_root, self.other_root, self.web_root):
            folder.mkdir()
        self.board_root = root / "board"
        self.board_root.mkdir()

        add_package(
            self.ours_root, "6", "ourble", {"ourble/__init__.mpy": b"ours"},
            deps=[["ourhelper", "latest"]], upstream=[["aioble", "latest"]],
        )
        add_package(self.ours_root, "6", "ourhelper", {"ourhelper.mpy": b"helper"})
        add_package(self.ours_root, "py", "ourble", {"ourble/__init__.py": b"ours source"})
        add_package(self.up_root, "6", "aioble", {"aioble/core.mpy": b"aioble"}, deps=[["aioble-core", "latest"]])
        add_package(self.up_root, "6", "aioble-core", {"aioble/device.mpy": b"device"})
        add_package(self.up_root, "6", "fnmatch", {"fnmatch.mpy": b"from upstream"})
        add_package(self.up_root, "6", "both", {"both.mpy": b"from upstream"})
        add_package(self.ours_root, "6", "both", {"both.mpy": b"from ours"})
        add_package(self.other_root, "6", "ourble", {"other.mpy": b"other"}, upstream=[["aioble", "latest"]])
        (self.web_root / "omip.py").write_bytes(b"# omip\n")

        self.urls = {}
        for key, folder in (
            ("ours", self.ours_root),
            ("up", self.up_root),
            ("other", self.other_root),
            ("web", self.web_root),
        ):
            server, self.urls[key] = serve(folder)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        for name, value in (
            ("INDEX", self.urls["ours"]),
            ("ADAFRUIT", self.urls["ours"] + "/adafruit"),
            ("UPSTREAM", self.urls["up"]),
            ("OMIP_FILE", self.urls["web"] + "/omip.py"),
        ):
            patch = mock.patch.object(omip, name, value)
            patch.start()
            self.addCleanup(patch.stop)

        self.board = FolderBoard(self.board_root)
        self.session = self.mod.Session()
        self.session.interpreter = "micropython"
        self.session.transport = self.board

    def on_board(self) -> dict[str, bytes]:
        """The files on the board, leaving out the records of what was installed."""
        return {
            "/" + p.relative_to(self.board_root).as_posix(): p.read_bytes()
            for p in self.board_root.rglob("*")
            if p.is_file() and omip.RECORDS not in p.parts
        }

    def records(self, libs: str = "/lib") -> dict[str, list[str]]:
        """``{name: [version, file, ...]}`` for each record in a library folder."""
        folder = self.board_root / libs.lstrip("/") / omip.RECORDS
        return {p.name: p.read_text().splitlines() for p in sorted(folder.glob("*"))}


    def assert_interrupted_install_can_retry(self, channel: str, *, drive: bool = False):
        files = {
            "big/__init__.py": b"from .c import ready\n".ljust(3000),
            "big/a.py": b"a = 1\n".ljust(3000),
            "big/c.py": b"ready = True\n".ljust(3000),
        }
        add_package(self.ours_root, channel, "big", files)
        self.board.space = 12000
        disconnected = False
        serial_write = self.board.fs_writefile
        drive_write = Path.write_bytes
        drive_unlink = Path.unlink

        def check_link(path):
            nonlocal disconnected
            if str(path).endswith("c.py.part"):
                disconnected = True
            if disconnected:
                raise TransportError("unplugged")

        def write_serial(path, data, **kwargs):
            check_link(path)
            return serial_write(path, data, **kwargs)

        def write_drive(path, data):
            check_link(path)
            return drive_write(path, data)

        def unlink_drive(path, **kwargs):
            check_link(path)
            drive_unlink(path, **kwargs)

        def guard(method):
            def call(path):
                check_link(path)
                return method(path)
            return call

        with ExitStack() as patches:
            if drive:
                patches.enter_context(mock.patch.object(Path, "write_bytes", write_drive))
                patches.enter_context(mock.patch.object(Path, "unlink", unlink_drive))
            else:
                patches.enter_context(mock.patch.object(self.board, "fs_writefile", write_serial))
                for name in ("fs_rmfile", "fs_rmdir"):
                    patches.enter_context(mock.patch.object(self.board, name, guard(getattr(self.board, name))))
            with self.assertRaisesRegex(TransportError, "unplugged"):
                self.install_with_room("big", drive=drive)

        self.assertEqual(self.on_board(), {
            "/lib/big/__init__.py.part": files["big/__init__.py"],
            "/lib/big/a.py.part": files["big/a.py"],
        })
        # A disconnect later in the stage could also leave the package record.
        records = self.board_root / "lib" / omip.RECORDS
        records.mkdir(exist_ok=True)
        (records / "big.part").write_bytes(b"r" * 3000)
        (self.board_root / "lib" / "other.part").write_bytes(b"unrelated")

        result = self.install_with_room("big", drive=drive)

        self.assertEqual(result["skipped"], [])
        self.assertEqual(self.on_board(), {f"/lib/{path}": data for path, data in files.items()} | {
            "/lib/other.part": b"unrelated",
        })
        self.assertEqual(self.records(), {"big": ["1.0", *(f"/lib/{path}" for path in files)]})
        spec = importlib.util.spec_from_file_location("_omip_retry_fixture", self.board_root / "lib/big/__init__.py")
        module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {spec.name: module}), mock.patch.object(sys, "dont_write_bytecode", True):
            spec.loader.exec_module(module)
            self.assertTrue(module.ready)

        notice = "Cleaning up temporary files from an interrupted install before retrying."
        self.assertEqual(result["output"].splitlines().count(notice), 1)
        self.mod._notify.assert_any_call("omip_log", {"line": notice})

    def install_with_room(self, spec: str, *, drive: bool):
        if not drive:
            return self.session.omip_install([spec])
        with mock.patch.object(
            self.mod.shutil, "disk_usage",
            side_effect=lambda path: SimpleNamespace(free=self.board.space - self.board.used()),
        ):
            return self.session.omip_install([spec])

    def assert_reclaims_owner_part(self, channel: str, *, drive: bool = False):
        add_package(self.ours_root, channel, "old", {"a.py": b"old source", "keep.py": b"keep"})
        add_package(self.ours_root, channel, "unrelated", {"other.py.part": b"installed part"})
        self.session.omip_install(["old", "unrelated"])
        lib = self.board_root / "lib"
        records = lib / omip.RECORDS
        part_name = "A.MPY.PART" if drive else "a.mpy.part"
        (lib / part_name).write_bytes(b"planned part")
        (lib / "sample.py.part").mkdir()
        self.board.space = self.board.used() + 4700
        (records / "old.part").write_bytes(b"r" * 5000)
        (records / "unrelated.part").write_bytes(b"unrelated staging")
        (lib / "a.mpy.part.part").write_bytes(b"abandoned stage for a.mpy")
        add_package(self.ours_root, channel, "stock", {
            "a.mpy": b"new bytecode", part_name: b"planned part",
            "other.py": b"new other", "sample.py": b"sample",
        })

        result = self.install_with_room("stock", drive=drive)

        self.assertEqual(result["skipped"], [])
        self.assertEqual(self.on_board(), {
            "/lib/a.mpy": b"new bytecode",
            f"/lib/{part_name}": b"planned part",
            "/lib/keep.py": b"keep",
            "/lib/other.py": b"new other",
            "/lib/other.py.part": b"installed part",
            "/lib/sample.py": b"sample",
        })
        self.assertTrue((lib / "sample.py.part").is_dir())
        self.assertEqual(self.records(), {
            "old": ["1.0", "/lib/keep.py"],
            "stock": ["1.0", "/lib/a.mpy", f"/lib/{part_name}", "/lib/other.py", "/lib/sample.py"],
            "unrelated": ["1.0", "/lib/other.py.part"],
            "unrelated.part": ["unrelated staging"],
        })

    def assert_record_staging_failure(self, channel: str):
        add_package(self.ours_root, channel, "stock", {"spibus.mpy": b"old bytecode"})
        add_package(self.ours_root, channel, "extras", {"spibus.py": b"old source", "keep.py": b"keep"})
        add_package(self.ours_root, channel, "old", {"wifi.py": b"old wifi", "keep_wifi.py": b"keep wifi"})
        self.session.omip_install(["stock", "extras", "old"])
        before_files = self.on_board()
        before_records = self.records()

        add_package(
            self.ours_root, channel, "stock", {"spibus.mpy": b"new bytecode", "wifi.mpy": b"new wifi"},
            version="2.0",
        )
        add_package(self.ours_root, channel, "app", {"app.py": b"app"}, deps=[["stock", "latest"]])
        add_package(self.ours_root, channel, "unrelated", {"unrelated.py": b"unrelated"})
        # Sorting by record name makes this the second older-owner rewrite.
        first = "/lib/.omip-installed/extras.part"
        failed = "/lib/.omip-installed/old.part"
        serial_write = self.board.fs_writefile
        drive_write = Path.write_bytes
        attempts = []

        def write_serial(path, data, **kwargs):
            if path in (first, failed):
                attempts.append(path)
            if path == failed:
                serial_write(path, data[:1], **kwargs)
                raise OSError(errno.ENOSPC, "No space left on device")
            serial_write(path, data, **kwargs)

        def write_drive(path, data):
            remote = "/" + path.relative_to(self.board_root).as_posix()
            if remote in (first, failed):
                attempts.append(remote)
            if remote == failed:
                drive_write(path, data[:1])
                raise OSError(errno.ENOSPC, "No space left on device")
            return drive_write(path, data)

        fault = (
            mock.patch.object(self.board, "fs_writefile", write_serial)
            if channel == "6" else mock.patch.object(Path, "write_bytes", write_drive)
        )
        with fault:
            try:
                result = self.session.omip_install(["app", "unrelated"])
            except OSError as exc:
                self.assertEqual(exc.errno, errno.ENOSPC)
                result = None

        self.assertIn(failed, attempts)
        self.maxDiff = None
        self.assertEqual(
            (self.on_board(), self.records()),
            (before_files | {"/lib/unrelated.py": b"unrelated"},
             before_records | {"unrelated": ["1.0", "/lib/unrelated.py"]}),
        )
        self.assertIsNotNone(result)
        self.assertEqual(attempts, [first, failed])
        self.assertEqual(result["skipped"], ["stock", "app"])

        result = self.session.omip_install(["app", "unrelated"])

        self.assertEqual(result["skipped"], [])
        self.assertEqual(self.on_board(), {
            "/lib/app.py": b"app",
            "/lib/keep.py": b"keep",
            "/lib/keep_wifi.py": b"keep wifi",
            "/lib/spibus.mpy": b"new bytecode",
            "/lib/unrelated.py": b"unrelated",
            "/lib/wifi.mpy": b"new wifi",
        })
        self.assertEqual(self.records(), {
            "app": ["1.0", "/lib/app.py"],
            "extras": ["1.0", "/lib/keep.py"],
            "old": ["1.0", "/lib/keep_wifi.py"],
            "stock": ["2.0", "/lib/spibus.mpy", "/lib/wifi.mpy"],
            "unrelated": ["1.0", "/lib/unrelated.py"],
        })

    def assert_install_ignores_unreadable_records(self, channel: str):
        add_package(self.ours_root, channel, "stock", {"spibus.mpy": b"stock bus"})
        lib = self.board_root / "lib"
        records = lib / omip.RECORDS
        records.mkdir(parents=True)
        sidecar = records / "._one"
        apple_double = b"\x00\x05\x16\x07\x00\x02\x00\x00\xff"
        sidecar.write_bytes(apple_double)
        damaged = records / "gone"
        damaged_bytes = b"1.0\n\xff\xff"
        damaged.write_bytes(damaged_bytes)
        (lib / "spibus.py").write_bytes(b"user bus")

        result = self.session.omip_install(["stock"])

        self.assertEqual(result["skipped"], [])
        self.assertEqual(self.on_board(), {"/lib/spibus.mpy": b"stock bus", "/lib/spibus.py": b"user bus"})
        self.assertEqual(sidecar.read_bytes(), apple_double)
        self.assertEqual(damaged.read_bytes(), damaged_bytes)
        self.assertNotIn("._one", result["output"])
        self.assertIn("Warning: ignoring /lib/.omip-installed/gone: invalid UTF-8", result["output"])
        self.assertIn("Keeping /lib/spibus.py: it will load ahead of the newly installed .mpy", result["output"])


class HostWalk(Base):
    def test_a_package_brings_its_deps_and_what_it_names_upstream(self):
        result = self.session.omip_install(["ourble"])
        self.assertEqual(
            self.on_board(),
            {
                "/lib/ourble/__init__.mpy": b"ours",
                "/lib/ourhelper.mpy": b"helper",
                "/lib/aioble/core.mpy": b"aioble",
                "/lib/aioble/device.mpy": b"device",
            },
        )
        self.assertEqual(result["target"], "/lib")

    def test_a_name_only_upstream_has_is_found_there(self):
        self.session.omip_install(["fnmatch"])
        self.assertEqual(self.on_board(), {"/lib/fnmatch.mpy": b"from upstream"})

    def test_ours_comes_before_upstream(self):
        self.session.omip_install(["both"])
        self.assertEqual(self.on_board(), {"/lib/both.mpy": b"from ours"})

    def test_index_replaces_the_lookup_but_upstream_still_comes_from_micropython_lib(self):
        self.session.omip_install(["ourble"], index=self.urls["other"] + "/")
        self.assertEqual(
            self.on_board(),
            {
                "/lib/other.mpy": b"other",
                "/lib/aioble/core.mpy": b"aioble",
                "/lib/aioble/device.mpy": b"device",
            },
        )

    def test_no_mpy_takes_the_py_channel(self):
        self.session.omip_install(["ourble"], mpy=False, index=self.urls["ours"])
        self.assertEqual(self.on_board(), {"/lib/ourble/__init__.py": b"ours source"})

    def test_target_is_honoured(self):
        self.session.omip_install(["fnmatch"], target="/flash/lib/")
        self.assertEqual(self.on_board(), {"/flash/lib/fnmatch.mpy": b"from upstream"})

    def test_target_uses_flash_space_when_the_virtual_root_has_no_blocks(self):
        (self.board_root / "flash").mkdir()
        board_eval = self.board.eval

        def statvfs(path):
            if path == "/":
                return (0, 0, 0, 0, 0, 0, 0, 0, 0, 128)
            if path == "/flash":
                return (2048, 2048, 5618, 5612, 5612, 0, 0, 0, 0, 255)
            raise TransportExecError(1, "OSError: [Errno 2] ENOENT")

        board_os = mock.Mock(statvfs=statvfs)
        self.board.eval = lambda expr: (
            eval(expr, {"__builtins__": {"__import__": lambda _: board_os}})
            if "statvfs" in expr else board_eval(expr)
        )
        result = self.session.omip_install(["fnmatch"], target="/flash/lib")
        self.assertEqual(result["skipped"], [], result["output"])
        self.assertEqual(self.on_board(), {"/flash/lib/fnmatch.mpy": b"from upstream"})

    def test_an_unmounted_default_target_reports_how_to_choose_another(self):
        self.board.fs_hashfile = mock.Mock(side_effect=OSError(errno.ENODEV, "/lib/fnmatch.mpy"))
        with self.assertRaisesRegex(RuntimeError, "No filesystem mounted for '/lib/fnmatch.mpy'.*--target"):
            self.session.omip_install(["fnmatch"])
        self.assertEqual(self.board.writes, [])

    def test_a_short_webrepl_write_with_free_space_reports_the_transfer_error(self):
        self.board.fs_writefile = mock.Mock(
            side_effect=TransportError("/lib/fnmatch.mpy: board holds 0 of 13 bytes after upload (filesystem full?)")
        )
        with self.assertRaisesRegex(TransportError, "board holds 0 of 13 bytes"):
            self.session.omip_install(["fnmatch"])

    def test_a_relative_target_is_refused(self):
        with self.assertRaisesRegex(RuntimeError, "absolute"):
            self.session.omip_install(["fnmatch"], target="lib")

    def test_a_missing_package_says_where_it_looked_and_writes_nothing(self):
        with self.assertRaises(omip.OmipError) as ctx:
            self.session.omip_install(["fnmatch", "nothere"])
        self.assertIn(self.urls["ours"], str(ctx.exception))
        self.assertIn(self.urls["up"], str(ctx.exception))
        self.assertEqual(self.on_board(), {})

    def test_a_missing_upstream_package_fails_rather_than_half_installs(self):
        (self.up_root / "package" / "6" / "aioble" / "latest.json").unlink()
        with self.assertRaisesRegex(omip.OmipError, "aioble"):
            self.session.omip_install(["ourble"])
        self.assertEqual(self.on_board(), {})

    def test_a_missing_file_writes_nothing(self):
        for blob in (self.up_root / "file").rglob("*"):
            if blob.is_file():
                blob.unlink()
        with self.assertRaisesRegex(omip.OmipError, "File not found"):
            self.session.omip_install(["both", "ourble"])
        self.assertEqual(self.on_board(), {})
        self.assertEqual(self.board.writes, [])

    def test_a_file_already_there_is_left_alone(self):
        self.session.omip_install(["ourble"])
        self.board.writes.clear()
        result = self.session.omip_install(["ourble"])
        self.assertEqual(self.board.writes, [])
        self.assertIn("Exists: /lib/aioble/core.mpy", result["output"])


class FrozenOnTheBoard(Base):
    def setUp(self):
        super().setUp()
        add_package(
            self.ours_root, "6", "core", {"core/__init__.mpy": b"c", "core/a.mpy": b"a", "extra.mpy": b"e", "gone.mpy": b"g"},
        )
        add_package(self.ours_root, "6", "config", {"board_config.mpy": b"cfg"}, deps=[["core", "latest"]])

    def test_a_package_the_firmware_froze_is_not_copied(self):
        self.board.firmware = {"core": "frozen", "extra": "frozen", "gone": "frozen"}
        result = self.session.omip_install(["config"])
        self.assertEqual(sorted(self.on_board()), ["/lib/board_config.mpy"])
        self.assertIn("Skipping core: it's frozen into this firmware", result["output"])

    def test_only_what_a_partly_frozen_package_lacks_is_copied(self):
        self.board.firmware = {"core": "frozen", "extra": "frozen"}
        result = self.session.omip_install(["config"])
        self.assertEqual(sorted(self.on_board()), ["/lib/board_config.mpy", "/lib/gone.mpy"])
        self.assertIn("Installing only gone of core", result["output"])

    def test_what_the_firmware_left_out_on_purpose_is_not_copied(self):
        self.board.firmware = {"core": "frozen", "extra": "frozen"}
        self.board.left_out = ("gone",)
        self.session.omip_install(["config"])
        self.assertEqual(sorted(self.on_board()), ["/lib/board_config.mpy"])

    def test_a_target_ahead_of_frozen_gets_everything(self):
        self.board.firmware = {"core": "frozen", "extra": "frozen", "gone": "frozen"}
        self.board.frozen_wins = False
        self.session.omip_install(["config"])
        self.assertEqual(len(self.on_board()), 5)

    def test_a_stand_in_for_a_module_the_firmware_has_is_not_copied(self):
        add_package(self.ours_root, "6", "pyg", {"pyg/__init__.mpy": b"py"}, stands_in_for="pygmod")
        self.board.firmware = {"pygmod": "built-in"}
        result = self.session.omip_install(["pyg"])
        self.assertEqual(self.on_board(), {})
        self.assertIn("Skipping pyg: it stands in for pygmod", result["output"])

    def test_a_second_app_checks_the_builtin_version_instead_of_the_stand_in(self) -> None:
        add_package(self.ours_root, "6", "pygraphics", {"pygraphics.mpy": b"py"}, stands_in_for="pygraphics", version="0.1")
        add_package(self.ours_root, "6", "home", {"home.mpy": b"h"}, deps=[["pygraphics", "latest"]])
        add_package(self.ours_root, "6", "spectrum", {"meter.mpy": b"m"}, deps=[["pygraphics", ">=0.1.7.dev0"]])
        self.board.firmware = {"pygraphics": "built-in"}
        self.board.builtins = {"pygraphics": "0.3.1rc1"}
        self.session.omip_install(["home", "spectrum"])
        self.assertEqual(sorted(self.on_board()), ["/lib/home.mpy", "/lib/meter.mpy"])

    def test_a_builtin_must_meet_the_requirement_even_when_the_index_does(self) -> None:
        add_package(self.ours_root, "6", "pyg", {"pyg.mpy": b"py"}, stands_in_for="pygmod")
        add_package(self.ours_root, "6", "meter", {"meter.mpy": b"m"}, deps=[["pyg", ">=0.2"]])
        self.board.firmware = {"pygmod": "built-in"}
        for version in ("0.1", ""):
            with self.subTest(version=version):
                self.board.builtins = {"pygmod": version}
                with self.assertRaisesRegex(omip.OmipError, "firmware.*built-in.*Flash a firmware with pyg 0.2"):
                    self.session.omip_install(["meter"])
                self.assertEqual(self.board.writes, [])

    def test_a_second_package_can_require_a_version_already_planned(self) -> None:
        add_package(self.ours_root, "6", "helper", {"helper.mpy": b"h"})
        add_package(self.ours_root, "6", "meter", {"meter.mpy": b"m"}, deps=[["helper", ">=1.0"]])
        self.session.omip_install(["helper", "meter"])
        self.assertEqual(sorted(self.on_board()), ["/lib/helper.mpy", "/lib/meter.mpy"])

    def test_a_stand_in_is_copied_when_the_firmware_lacks_the_module(self):
        add_package(self.ours_root, "6", "pyg", {"pyg/__init__.mpy": b"py"}, stands_in_for="pygmod")
        self.session.omip_install(["pyg"])
        self.assertEqual(sorted(self.on_board()), ["/lib/pyg/__init__.mpy"])

    def test_built_in_alone_still_installs(self):
        self.board.firmware = {"core": "built-in", "extra": "built-in", "gone": "built-in"}
        self.session.omip_install(["config"])
        self.assertEqual(len(self.on_board()), 5)


class AppPackage(Base):
    """A package that names its own folder under ``target`` lands where ``omip.install`` puts it.

    The package is Home's real ``package.json`` from PyDevices/apps (copied to
    ``fixtures/apps_home_package.json``), with "target": "apps/home". The
    on-board rule is in omnipython's ``lib/omip.py``, ``_beside`` and
    ``_libs_for_app``.
    """

    def setUp(self):
        super().setUp()
        home = self.web_root / "apps" / "home"
        home.mkdir(parents=True)
        fixture = Path(__file__).parent / "fixtures" / "apps_home_package.json"
        (home / "package.json").write_bytes(fixture.read_bytes())
        (home / "__init__.py").write_bytes(b"home init")
        (home / "app.json").write_bytes(b"home json")
        self.spec = self.urls["web"] + "/apps/home/package.json"
        for name in ("appkit", "deskkit", "icons", "touchkit"):
            add_package(self.ours_root, "6", name, {f"{name}/__init__.mpy": name.encode()})
        add_package(self.up_root, "6", "requests", {"requests/__init__.mpy": b"requests"})
        self.libs = {
            "appkit/__init__.mpy": b"appkit",
            "deskkit/__init__.mpy": b"deskkit",
            "icons/__init__.mpy": b"icons",
            "touchkit/__init__.mpy": b"touchkit",
            "requests/__init__.mpy": b"requests",
        }

    def installed(self, app_folder: str, lib_folder: str) -> dict[str, bytes]:
        tree = {f"{app_folder}/__init__.py": b"home init", f"{app_folder}/app.json": b"home json"}
        tree.update({f"{lib_folder}/{path}": data for path, data in self.libs.items()})
        return tree

    def test_beside_the_default_lib_folder(self):
        self.session.omip_install([self.spec])
        self.assertEqual(self.on_board(), self.installed("/apps/home", "/lib"))

    def test_inside_a_target_that_is_not_a_lib_folder(self):
        self.session.omip_install([self.spec], target="/flash")
        self.assertEqual(self.on_board(), self.installed("/flash/apps/home", "/flash/lib"))

    def test_beside_a_target_that_is_a_lib_folder(self):
        self.session.omip_install([self.spec], target="/flash/lib")
        self.assertEqual(self.on_board(), self.installed("/flash/apps/home", "/flash/lib"))

    def test_on_the_root_drive(self):
        self.session.omip_install([self.spec], target="/")
        self.assertEqual(self.on_board(), self.installed("/apps/home", "/lib"))

    def test_an_absolute_folder_is_taken_as_written(self):
        path = self.web_root / "apps" / "home" / "package.json"
        path.write_text(path.read_text().replace('"apps/home"', '"/data/home"'))
        self.session.omip_install([self.spec], target="/flash")
        self.assertEqual(self.on_board(), self.installed("/data/home", "/flash/lib"))

    def test_a_library_installed_after_an_app_still_goes_to_the_target(self):
        self.session.omip_install([self.spec, "fnmatch"], target="/flash")
        self.assertEqual(
            self.on_board(),
            {**self.installed("/flash/apps/home", "/flash/lib"), "/flash/fnmatch.mpy": b"from upstream"},
        )

    def test_a_dependency_with_its_own_folder_gets_it(self):
        add_package(self.ours_root, "6", "extra", {"main.mpy": b"extra"}, target="apps/extra")
        add_package(self.ours_root, "6", "outer", {"outer.mpy": b"outer"}, deps=[["extra", "latest"]])
        self.session.omip_install(["outer"], target="/flash")
        self.assertEqual(
            self.on_board(), {"/flash/outer.mpy": b"outer", "/flash/apps/extra/main.mpy": b"extra"}
        )


class UrlFiles(Base):
    """A file a package fetches by URL is left alone when the package gives its sha256 and the board's copy matches."""

    KIT = b"RIFF" + bytes(range(256)) * 8

    def setUp(self):
        super().setUp()
        (self.web_root / "kit.sf2").write_bytes(self.KIT)
        (self.web_root / "loose.sf2").write_bytes(self.KIT)
        add_package(
            self.ours_root, "6", "kit", {"kit.mpy": b"kit"},
            urls=[["kit.sf2", self.urls["web"] + "/kit.sf2"], ["loose.sf2", self.urls["web"] + "/loose.sf2"]],
            url_hashes=[["kit.sf2", hashlib.sha256(self.KIT).hexdigest()]],
        )

    def test_a_second_install_leaves_a_matching_file_alone(self):
        self.session.omip_install(["kit"])
        self.board.writes.clear()
        result = self.session.omip_install(["kit"])
        self.assertIn("Exists: /lib/kit.sf2", result["output"])
        self.assertFalse([w for w in self.board.writes if "kit.sf2" in w])
        # Without a sha256, as in a package from before, it's copied each time.
        self.assertIn("mv /lib/loose.sf2.part /lib/loose.sf2", self.board.writes)

    def test_a_copy_that_differs_is_replaced(self):
        self.session.omip_install(["kit"])
        (self.board_root / "lib" / "kit.sf2").write_bytes(b"RIFF damaged")
        result = self.session.omip_install(["kit"])
        self.assertIn("Copying: /lib/kit.sf2", result["output"])
        self.assertEqual(self.on_board()["/lib/kit.sf2"], self.KIT)


class OmipItself(Base):
    def test_self_copies_the_file_as_source_on_micropython(self):
        self.session.omip_install([], omip_file=True)
        self.assertEqual(self.on_board(), {"/lib/omip.py": b"# omip\n"})

    def test_self_goes_by_the_github_address_mip_teaches(self):
        with mock.patch.object(omip, "OMIP_FILE", "github:PyDevices/omnipython/lib/omip.py"):
            plan = omip.Plan("6")
            omip.walk(plan, omip.OMIP_FILE, None, [omip.INDEX])
        self.assertEqual(
            plan.files[0].url,
            "https://raw.githubusercontent.com/PyDevices/omnipython/HEAD/lib/omip.py",
        )

    def test_self_copies_through_the_drive_on_circuitpython(self):
        self.session.interpreter = "circuitpython"
        with tempfile.TemporaryDirectory() as drive:
            self.session._circuitpy_msc_root = lambda: Path(drive)
            result = self.session.omip_install([], omip_file=True)
            self.assertEqual((Path(drive) / "lib" / "omip.py").read_bytes(), b"# omip\n")
        self.assertEqual(result["via"], "circuitpy_msc")

    def test_self_copies_over_serial_on_circuitpython_with_no_drive(self):
        self.session.interpreter = "circuitpython"
        self.board.readonly = False
        self.session._circuitpy_msc_root = lambda: None
        self.session.omip_install([], omip_file=True)
        self.assertEqual(self.on_board(), {"/lib/omip.py": b"# omip\n"})

class Records(Base):
    """Each package gets a record in ``.omip-installed``, as ``omip`` writes on the board."""

    def test_each_package_gets_a_record_of_its_version_and_files(self):
        self.session.omip_install(["ourble"])
        self.assertEqual(
            self.records(),
            {
                "aioble": ["1.0", "/lib/aioble/core.mpy"],
                "aioble-core": ["1.0", "/lib/aioble/device.mpy"],
                "ourble": ["1.0", "/lib/ourble/__init__.mpy"],
                "ourhelper": ["1.0", "/lib/ourhelper.mpy"],
            },
        )

    def test_a_url_install_is_recorded_under_its_last_part(self):
        self.session.omip_install([], omip_file=True)
        self.assertEqual(self.records(), {"omip": ["", "/lib/omip.py"]})

    def test_reinstall_through_a_target_alias_keeps_the_installed_file(self):
        add_package(self.ours_root, "6", "stock", {"spibus.mpy": b"stock bus"})
        installed = {"/lib/spibus.mpy": b"stock bus"}
        self.session.omip_install(["stock"], target="/lib/.")
        self.assertEqual(self.on_board(), installed)

        self.board.writes.clear()
        for target in ("/lib/.", "//lib//.", "/lib/folder/.."):
            with self.subTest(target=target):
                result = self.session.omip_install(["stock"], target=target)

                self.assertEqual(result["target"], target)
                self.assertEqual(result["skipped"], [])
                self.assertEqual(self.on_board(), installed)
        self.assertEqual(self.records(), {"stock": ["1.0", "/lib/spibus.mpy"]})
        self.assertEqual(self.board.writes, [])

    def test_a_new_version_with_fewer_files_takes_the_old_ones_away(self):
        add_package(self.ours_root, "6", "shrinks", {"a.mpy": b"a", "b.mpy": b"b"})
        self.session.omip_install(["shrinks"])
        add_package(self.ours_root, "6", "shrinks", {"a.mpy": b"a2"})
        self.session.omip_install(["shrinks"])
        self.assertEqual(self.on_board(), {"/lib/a.mpy": b"a2"})
        self.assertEqual(self.records()["shrinks"], ["1.0", "/lib/a.mpy"])

    def test_an_alias_upgrade_retries_cleanup_after_its_dependency_is_installed(self):
        old = "omnipython/mp4mux/__init__.mpy"
        alias = "omnipython-mp4mux"
        shared = "omnipython/shared.mpy"
        add_package(self.ours_root, "6", alias, {old: b"old", shared: b"shared"}, version="0.10.0rc32")
        add_package(self.ours_root, "6", "other", {shared: b"shared"})
        self.session.omip_install([alias, "other"])
        (self.board_root / "lib" / "unrelated").mkdir()

        add_package(self.ours_root, "6", alias, {}, version="0.10.0rc34", deps=[["omnipython", "latest"]])
        add_package(
            self.ours_root, "6", "omnipython",
            {"omnipython/__init__.mpy": b"new", "avmp4mux.mpy": b"moved"},
            version="0.10.0rc34",
        )
        self.session.omip_install(["omnipython"])
        remove = self.board.fs_rmfile

        def disconnected(path):
            if path == "/lib/" + old:
                raise ConnectionError("lost connection during cleanup")
            remove(path)

        with (
            mock.patch.object(self.board, "fs_rmfile", side_effect=disconnected),
            self.assertRaisesRegex(ConnectionError, "lost connection during cleanup"),
        ):
            self.session.omip_install([alias])
        self.assertEqual(self.records()[alias], ["0.10.0rc32", "/lib/" + old, "/lib/" + shared])

        self.assertEqual(self.session.omip_install([alias])["skipped"], [])
        self.assertEqual(self.records()[alias], ["0.10.0rc34"])
        self.assertEqual(self.records()["other"], ["1.0", "/lib/" + shared])
        self.assertEqual(self.on_board(), {
            "/lib/avmp4mux.mpy": b"moved",
            "/lib/omnipython/__init__.mpy": b"new",
            "/lib/" + shared: b"shared",
        })
        self.assertFalse((self.board_root / "lib" / "omnipython" / "mp4mux").exists())
        self.assertTrue((self.board_root / "lib" / "unrelated").is_dir())

        self.board.writes.clear()
        self.assertEqual(self.session.omip_install([alias])["skipped"], [])
        self.assertEqual(self.board.writes, [])

    def test_bytecode_replaces_source_owned_by_other_packages(self):
        add_package(self.ours_root, "py", "spibus", {"spibus.py": b"old spibus"})
        add_package(self.ours_root, "py", "extras", {"wifi.py": b"old wifi", "keep.py": b"keep"})
        add_package(self.ours_root, "6", "stock", {"spibus.mpy": b"new spibus", "wifi.mpy": b"new wifi"})
        self.session.omip_install(["spibus", "extras"], mpy=False)
        old_record = self.board_root / "lib" / omip.RECORDS / "extras"
        old_record.write_text("1.0\nlib/wifi.py\nlib/keep.py\n")

        self.session.omip_install(["stock"])

        self.assertEqual(self.on_board(), {
            "/lib/spibus.mpy": b"new spibus",
            "/lib/wifi.mpy": b"new wifi",
            "/lib/keep.py": b"keep",
        })
        self.assertEqual(self.records(), {
            "extras": ["1.0", "/lib/keep.py"],
            "stock": ["1.0", "/lib/spibus.mpy", "/lib/wifi.mpy"],
        })

    def test_a_new_record_can_take_over_the_exact_path_an_old_record_drops(self):
        add_package(self.ours_root, "6", "stock", {"i80bus.py": b"old bus", "keep.py": b"keep"})
        self.session.omip_install(["stock"])
        add_package(self.ours_root, "py", "i80bus", {"i80bus.py": b"new bus"})
        add_package(self.ours_root, "py", "stock", {"keep.py": b"keep"}, deps=[["i80bus", "latest"]])

        self.session.omip_install(["stock"], mpy=False)

        self.assertEqual(self.on_board(), {"/lib/i80bus.py": b"new bus", "/lib/keep.py": b"keep"})
        self.assertEqual(self.records(), {
            "i80bus": ["1.0", "/lib/i80bus.py"],
            "stock": ["1.0", "/lib/keep.py"],
        })

    def test_a_serial_install_ignores_unreadable_records_of_other_packages(self):
        self.assert_install_ignores_unreadable_records("6")

    def test_a_damaged_record_for_the_package_being_installed_still_fails(self):
        add_package(self.ours_root, "6", "stock", {"spibus.mpy": b"stock bus"})
        records = self.board_root / "lib" / omip.RECORDS
        records.mkdir(parents=True)
        (records / "stock").write_bytes(b"1.0\n\xff\xff")

        with self.assertRaises(UnicodeDecodeError):
            self.session.omip_install(["stock"])

        self.assertEqual(self.on_board(), {})

    def test_unrecorded_source_survives_with_a_warning_on_reinstall(self):
        add_package(self.ours_root, "6", "stock", {"spibus.mpy": b"new spibus"})
        self.session.omip_install(["stock"])
        (self.board_root / "lib" / "spibus.py").write_bytes(b"user spibus")

        result = self.session.omip_install(["stock"])

        self.assertEqual(self.on_board(), {
            "/lib/spibus.mpy": b"new spibus",
            "/lib/spibus.py": b"user spibus",
        })
        self.assertIn(
            "Keeping /lib/spibus.py: it will load ahead of the newly installed .mpy",
            result["output"],
        )

    def test_source_replaces_recorded_bytecode_and_keeps_unrecorded_bytecode(self):
        add_package(self.ours_root, "6", "old", {"spibus.mpy": b"old spibus"})
        add_package(self.ours_root, "py", "stock", {"spibus.py": b"new spibus", "wifi.py": b"new wifi"})
        self.session.omip_install(["old"])
        (self.board_root / "lib" / "wifi.mpy").write_bytes(b"user wifi")

        self.session.omip_install(["stock"], mpy=False)

        self.assertEqual(self.on_board(), {
            "/lib/spibus.py": b"new spibus",
            "/lib/wifi.mpy": b"user wifi",
            "/lib/wifi.py": b"new wifi",
        })
        self.assertEqual(self.records(), {"stock": ["1.0", "/lib/spibus.py", "/lib/wifi.py"]})

    def test_a_replacement_that_doesnt_fit_leaves_the_source_and_its_record(self):
        add_package(self.ours_root, "py", "old", {"spibus.py": b"old spibus"})
        add_package(self.ours_root, "6", "stock", {"spibus.mpy": b"new spibus"})
        self.session.omip_install(["old"], mpy=False)
        self.board.space = self.board.used()

        result = self.session.omip_install(["stock"])

        self.assertEqual(result["skipped"], ["stock"])
        self.assertEqual(self.on_board(), {"/lib/spibus.py": b"old spibus"})
        self.assertEqual(self.records(), {"old": ["1.0", "/lib/spibus.py"]})

    def test_an_interrupted_install_can_retry_on_a_tight_filesystem(self):
        self.assert_interrupted_install_can_retry("6")

    def assert_package_survives_interruption(self, *, shared_dependency):
        extra_files = {}
        extra_records = {}
        deps = []
        if shared_dependency:
            add_package(self.ours_root, "6", "helper", {"helper.py": b"helper"})
            deps = [["helper", "latest"]]
            extra_files["/lib/helper.py"] = b"helper"
            extra_records["helper"] = ["1.0", "/lib/helper.py"]
        add_package(self.ours_root, "6", "first", {"first.py": b"first"}, deps=deps)
        add_package(self.ours_root, "6", "second", {"second.py": b"second"}, deps=deps)
        write = self.board.fs_writefile

        def disconnect(path, data, **kwargs):
            if path == "/lib/second.py.part":
                raise TransportError("unplugged")
            write(path, data, **kwargs)

        with (
            mock.patch.object(self.board, "fs_writefile", side_effect=disconnect),
            self.assertRaisesRegex(TransportError, "unplugged"),
        ):
            self.session.omip_install(["first", "second"])

        files = {"/lib/first.py": b"first"} | extra_files
        records = {"first": ["1.0", "/lib/first.py"]} | extra_records
        self.assertEqual(self.on_board(), files)
        self.assertEqual(self.records(), records)

        self.board.writes.clear()
        self.assertEqual(self.session.omip_install(["first", "second"])["skipped"], [])
        self.assertEqual(self.on_board(), files | {"/lib/second.py": b"second"})
        self.assertEqual(self.records(), records | {"second": ["1.0", "/lib/second.py"]})
        self.assertFalse(any("first" in path or "helper" in path for path in self.board.writes))

    def test_an_interruption_between_packages_keeps_the_first_installed(self):
        self.assert_package_survives_interruption(shared_dependency=False)

    def test_an_interruption_preserves_the_first_package_and_its_shared_dependency(self):
        self.assert_package_survives_interruption(shared_dependency=True)

    def test_reclaims_owner_part_and_preserves_live_parts(self):
        self.assert_reclaims_owner_part("6")

    def test_a_failed_record_rewrite_leaves_ownership_for_a_retry(self):
        self.assert_record_staging_failure("6")

    def test_both_siblings_stay_if_both_are_in_the_install(self):
        add_package(self.ours_root, "6", "source", {"spibus.py": b"old spibus"})
        add_package(self.ours_root, "6", "stock", {"spibus.mpy": b"new spibus"})

        result = self.session.omip_install(["source", "stock"])

        self.assertEqual(self.on_board(), {
            "/lib/spibus.py": b"old spibus",
            "/lib/spibus.mpy": b"new spibus",
        })
        self.assertNotIn("Keeping /lib/spibus.py", result["output"])

    def test_a_board_on_omnipython_stock_leaves_omnipython_out(self):
        add_package(self.ours_root, "6", "omnipython", {"full.mpy": b"full"})
        add_package(self.ours_root, "6", "omnipython-stock", {"stock.mpy": b"stock"})
        add_package(self.ours_root, "6", "stock-board", {"board_config.mpy": b"b"}, deps=[["omnipython", "latest"]])
        self.session.omip_install(["omnipython-stock"])
        result = self.session.omip_install(["stock-board"])
        self.assertEqual(sorted(self.on_board()), ["/lib/board_config.mpy", "/lib/stock.mpy"])
        self.assertIn("Skipping omnipython: omnipython-stock is installed in /lib", result["output"])
        # Asked for by name, it installs over the stock one all the same.
        self.session.omip_install(["omnipython"])
        self.assertIn("/lib/full.mpy", self.on_board())

    def need(self, have):
        """A board config that needs omnipython 0.8.3.dev4, and an index whose omnipython is ``have``."""
        add_package(self.ours_root, "6", "omnipython", {"full.mpy": b"full"}, version=have)
        add_package(
            self.ours_root, "6", "new-board", {"board_config.mpy": b"b"},
            deps=[["omnipython", ">=0.8.3.dev4"], ["ourhelper", "latest"]],
        )

    def test_a_need_the_index_meets_installs(self):
        self.need("0.8.3")
        self.session.omip_install(["new-board"])
        self.assertEqual(sorted(self.on_board()), ["/lib/board_config.mpy", "/lib/full.mpy", "/lib/ourhelper.mpy"])

    def test_a_need_newer_than_the_index_has_writes_nothing(self):
        self.need("0.8.3.dev3")
        with self.assertRaises(omip.OmipError) as raised:
            self.session.omip_install(["new-board"])
        self.assertIn("new-board 1.0 needs omnipython 0.8.3.dev4 or newer. The newest omnipython on", str(raised.exception))
        self.assertEqual(self.on_board(), {})

    def test_a_need_newer_than_the_frozen_copy_writes_nothing(self):
        self.need("0.8.3")
        self.board.firmware = {"full": "frozen"}
        self.board.packages = {"omnipython": "0.8.2"}
        with self.assertRaises(omip.OmipError) as raised:
            self.session.omip_install(["new-board"])
        self.assertIn("This firmware has omnipython 0.8.2 frozen in, which runs ahead of a copy in /lib", str(raised.exception))
        self.assertEqual(self.on_board(), {})

    def test_a_frozen_copy_of_no_known_version_writes_nothing(self):
        self.need("0.8.3")
        self.board.firmware = {"full": "frozen"}
        with self.assertRaises(omip.OmipError) as raised:
            self.session.omip_install(["new-board"])
        self.assertIn("This firmware has omnipython frozen in and doesn't say which version", str(raised.exception))

    def test_a_need_the_frozen_copy_meets_installs(self):
        self.need("0.8.3")
        self.board.firmware = {"full": "frozen"}
        self.board.packages = {"omnipython": "0.8.3"}
        self.session.omip_install(["new-board"])
        self.assertEqual(sorted(self.on_board()), ["/lib/board_config.mpy", "/lib/ourhelper.mpy"])

    def test_a_need_newer_than_omnipython_stock_writes_nothing(self):
        self.need("0.8.3")
        add_package(self.ours_root, "6", "omnipython-stock", {"stock.mpy": b"stock"}, version="0.8.2")
        self.session.omip_install(["omnipython-stock"])
        with self.assertRaises(omip.OmipError) as raised:
            self.session.omip_install(["new-board"])
        self.assertIn("omnipython-stock 0.8.2 in /lib stands in for it", str(raised.exception))
        self.assertEqual(sorted(self.on_board()), ["/lib/stock.mpy"])

    def test_versions_sort_as_the_boards_omip_sorts_them(self):
        order = ["0.8.2", "0.8.3.dev3", "0.8.3.dev4", "0.8.3a1", "0.8.3rc1", "0.8.3", "0.8.3.post1", "0.9"]
        keys = [omip.version_key(v) for v in order]
        self.assertEqual(keys, sorted(keys))
        with self.assertRaises(ValueError):
            omip.version_key("latest")

    def test_a_board_without_omnipython_stock_brings_omnipython(self):
        add_package(self.ours_root, "6", "omnipython", {"full.mpy": b"full"})
        add_package(self.ours_root, "6", "stock-board", {"board_config.mpy": b"b"}, deps=[["omnipython", "latest"]])
        self.session.omip_install(["stock-board"])
        self.assertEqual(sorted(self.on_board()), ["/lib/board_config.mpy", "/lib/full.mpy"])


class MicroPythonRules(Base):
    def setUp(self):
        super().setUp()
        add_package(self.ours_root, "6", "mp-only-need", {"mp_only.mpy": b"m"}, micropython=[["ourhelper", "latest"]])
        add_package(self.ours_root, "6", "twin-board", {"board_config.mpy": b"mp"})
        add_package(self.ours_root, "6", "cp-twin-board", {"board_config.py": b"cp"})

    def test_what_only_micropython_takes_lands_on_micropython(self):
        self.session.omip_install(["mp-only-need"])
        self.assertEqual(sorted(self.on_board()), ["/lib/mp_only.mpy", "/lib/ourhelper.mpy"])

    def test_a_boards_plain_name_brings_its_micropython_config(self):
        self.session.omip_install(["twin-board"])
        self.assertEqual(self.on_board(), {"/lib/board_config.mpy": b"mp"})

    def test_a_circuitpython_config_stops_before_a_file_is_written(self):
        with self.assertRaisesRegex(omip.OmipError, "board config for CircuitPython. On MicroPython, install twin-board"):
            self.session.omip_install(["fnmatch", "cp-twin-board"])
        self.assertEqual(self.on_board(), {})

    def test_a_frozen_upstream_need_is_skipped_when_upstream_cant_be_reached(self):
        self.board.firmware = {"aioble": "frozen"}
        with mock.patch.object(omip, "UPSTREAM", "http://127.0.0.1:9"):
            result = self.session.omip_install(["ourble"])
        self.assertIn("Skipping aioble: it's frozen into this firmware, and http://127.0.0.1:9 didn't answer", result["output"])
        self.assertEqual(sorted(self.on_board()), ["/lib/ourble/__init__.mpy", "/lib/ourhelper.mpy"])

    def test_an_upstream_need_that_isnt_frozen_still_fails_when_upstream_cant_be_reached(self):
        with mock.patch.object(omip, "UPSTREAM", "http://127.0.0.1:9"), self.assertRaisesRegex(omip.OmipError, "Can't reach"):
            self.session.omip_install(["ourble"])
        self.assertEqual(self.on_board(), {})


def native_mpy(arch: str, version: int = 6, sub: int = 3) -> int:
    """A board's sys.implementation._mpy for native code of ``arch``."""
    return version | (sub | omip.ARCHS.index(arch) << 2) << 8


class InstallProtection(Base):
    def test_package_folder_cannot_shadow_native_module_until_forced(self):
        native = b"M\x06\x2b\x1fxtensawin"
        folder = self.board.root / "lib"
        folder.mkdir()
        (folder / "gifio.mpy").write_bytes(native)
        add_package(self.ours_root, "6", "gifio", {"gifio/helpers/reader.py": b"python"})
        with self.assertRaisesRegex(omip.OmipError, r"would shadow native /lib/gifio\.mpy.*--force"):
            self.session.omip_install(["gifio"])
        self.assertEqual(self.on_board(), {"/lib/gifio.mpy": native})
        self.session.omip_install(["gifio"], force=True)
        self.assertEqual(self.on_board()["/lib/gifio/helpers/reader.py"], b"python")

    def test_folder_that_still_shadows_mpy_is_reported_after_install(self):
        folder = self.board.root / "lib" / "gifio"
        folder.mkdir(parents=True)
        (folder / "reader.py").write_bytes(b"python")
        add_package(self.ours_root, "6", "gifio", {"gifio.mpy": b"M\x06\x2b\x1fxtensawin"})
        result = self.session.omip_install(["gifio"])
        self.assertIn("Keeping /lib/gifio: it will load ahead of the newly installed .mpy", result["output"])
        self.assertIn("/lib/gifio.mpy", self.on_board())

    def test_python_install_keeps_a_native_module_until_forced(self):
        self.board.mpy = native_mpy("xtensawin")
        native = b"M\x06\x2b\x1fxtensawin"
        gifio = self.board_root / "lib" / "gifio.mpy"
        gifio.parent.mkdir()
        gifio.write_bytes(native)
        for path, data in (("gifio.mpy", b"M\x06\x00\x1fbytecode"), ("gifio.py", b"PYTHON = True\n")):
            with self.subTest(path=path):
                add_package(self.ours_root, "6", "gifio", {"other.py": b"", path: data})
                with self.assertRaisesRegex(omip.OmipError, "would replace native.*--force"):
                    self.session.omip_install(["gifio"])
                self.assertEqual(self.on_board(), {"/lib/gifio.mpy": native})
                self.assertEqual(self.records(), {})
                self.assertEqual(self.board.writes, [])

        upgrade = b"M\x06\x2b\x1fupgrade"
        add_package(self.ours_root, "6", "gifio", {"gifio.mpy": upgrade})
        self.session.omip_install(["gifio"])
        self.assertEqual(gifio.read_bytes(), upgrade)
        bytecode = b"M\x06\x00\x1fbytecode"
        add_package(self.ours_root, "6", "gifio", {"gifio.mpy": bytecode})
        add_package(self.ours_root, "6", "viewer", {"viewer.py": b""}, deps=[["gifio", "latest"]])
        with self.assertRaisesRegex(omip.OmipError, "Installing gifio would replace native"):
            self.session.omip_install(["viewer"], force=True)
        self.assertEqual(gifio.read_bytes(), upgrade)
        self.session.omip_install(["gifio"], force=True)
        self.assertEqual(gifio.read_bytes(), bytecode)

    def test_desktop_only_package_requires_a_host_port_or_force(self):
        add_package(self.ours_root, "6", "desktop-tool", {"desktop_tool.mpy": b"desktop"},
                    deps=[["desktop-support", "latest"]], desktop_only=True)
        add_package(self.ours_root, "6", "desktop-support", {"desktop_support.mpy": b"support"}, desktop_only=True)
        with self.assertRaisesRegex(omip.OmipError, "desktop-tool is desktop-only.*esp32.*--force"):
            self.session.omip_install(["desktop-tool"])
        self.assertEqual(self.board.writes, [])
        self.session.omip_install(["desktop-tool"], force=True)
        self.assertEqual(self.on_board(), {"/lib/desktop_tool.mpy": b"desktop", "/lib/desktop_support.mpy": b"support"})
        for platform in ("unix", "linux", "webassembly"):
            with self.subTest(platform=platform):
                self.board.platform = platform
                self.session.omip_install(["desktop-tool"])


class FirmwareRequirements(Base):
    def test_a_named_package_needs_the_firmware_feature_unless_forced(self):
        add_package(self.ours_root, "6", "meter", {"meter.py": b""}, requires=["machine.CAN"])
        with self.assertRaisesRegex(omip.OmipError, r"^meter needs machine\.CAN, which this board lacks\. Use --force to install anyway$"):
            self.session.omip_install(["meter"])
        self.assertEqual(self.board.writes, [])
        self.assertEqual(self.board.feature_probes, [(["machine.CAN"], False)])
        self.board.feature_probes.clear()
        self.session.omip_install(["meter"], force=True)
        self.assertEqual(self.board.feature_probes, [])
        self.assertEqual(self.on_board(), {"/lib/meter.py": b""})

    def test_missing_dependency_is_skipped_with_its_subtree_and_minimum(self):
        add_package(self.ours_root, "6", "meter", {"meter.py": b""},
                    requires=["lvgl"], exec_heap=40000, deps=[["canio", ">=1.0"], ["helper", "latest"]])
        add_package(self.ours_root, "6", "canio", {"canio.py": b""}, version="1.0",
                    requires=["machine.CAN"], deps=[["can-controller", "latest"]])
        add_package(self.ours_root, "6", "helper", {"helper.py": b""}, requires=["lvgl"])
        self.board.features.add("lvgl")
        self.board.exec_heap = 40000
        result = self.session.omip_install(["meter"])
        self.assertEqual(self.board.feature_probes, [(["lvgl", "machine.CAN"], True)])
        self.assertEqual(result["output"].count("Skipping canio: it needs machine.CAN, which this board lacks"), 1)
        self.assertEqual(self.on_board(), {"/lib/meter.py": b"", "/lib/helper.py": b""})
        self.assertEqual(set(self.records()), {"meter", "helper"})
        with self.assertRaisesRegex(omip.OmipError, "^canio needs machine.CAN"):
            self.session.omip_install(["meter", "canio"])
        add_package(self.ours_root, "6", "can-controller", {"controller.py": b""})
        self.session.omip_install(["meter"], force=True)
        self.assertIn("/lib/canio.py", self.on_board())
        self.assertIn("/lib/controller.py", self.on_board())

    def test_exec_heap_warns_below_the_largest_block_even_with_force(self):
        add_package(self.ours_root, "6", "meter", {"meter.py": b""}, exec_heap=40000)
        self.board.exec_heap = 39999
        result = self.session.omip_install(["meter"], force=True)
        self.assertIn("Warning: meter needs 40000 bytes of executable heap; largest free block is 39999 bytes",
                      result["output"])
        self.assertEqual(self.board.feature_probes, [([], True)])
        self.board.exec_heap = 40000
        self.assertNotIn("Warning:", self.session.omip_install(["meter"])["output"])
        self.board.platform = "rp2"
        self.board.feature_probes.clear()
        self.assertNotIn("Warning:", self.session.omip_install(["meter"])["output"])
        self.assertEqual(self.board.feature_probes, [])

    def test_another_dependency_can_use_a_release_hidden_by_a_skipped_branch(self):
        add_package(self.ours_root, "6", "meter", {"meter.py": b""},
                    deps=[["canio", "latest"], ["helper", "latest"]])
        add_package(self.ours_root, "6", "canio", {"canio.py": b""},
                    requires=["machine.CAN"], deps=[["helper", "1.0"]])
        add_package(self.ours_root, "6", "helper", {"helper.py": b"old"})
        latest = self.ours_root / "package/6/helper/latest.json"
        latest.rename(latest.with_name("1.0.json"))
        add_package(self.ours_root, "6", "helper", {"helper.py": b"new"}, version="2.0", requires=["lvgl"])
        self.board.features.add("lvgl")
        self.session.omip_install(["meter"])
        self.assertEqual(self.board.feature_probes, [(["lvgl", "machine.CAN"], False)])
        self.assertEqual(self.on_board(), {"/lib/meter.py": b"", "/lib/helper.py": b"new"})

    def test_packages_without_requirements_do_not_probe(self):
        self.session.omip_install(["ourble"])
        self.assertEqual(self.board.feature_probes, [])


class NativeBuilds(Base):
    """A package with a native module installs the build that fits the board, or its Python files."""

    def setUp(self):
        super().setUp()
        self.native = {}
        for arch in ("xtensawin", "armv6m", "armv7emsp"):
            data = arch.encode()
            short = hashlib.sha256(data).hexdigest()[:8]
            blob = self.ours_root / "file" / short[:2] / short
            blob.parent.mkdir(parents=True, exist_ok=True)
            blob.write_bytes(data)
            self.native[arch] = [["gfx/__init__.mpy", short], ["gfx/_font.mpy", self.font_hash()]]
        add_package(
            self.ours_root, "6", "gfx",
            {"gfx/__init__.mpy": b"python", "gfx/_draw.mpy": b"draw", "gfx/_font.mpy": b"font"},
            native_v2={"6.3": {arch: {"A": files} for arch, files in self.native.items()}},
        )

    def font_hash(self) -> str:
        short = hashlib.sha256(b"font").hexdigest()[:8]
        blob = self.ours_root / "file" / short[:2] / short
        blob.parent.mkdir(parents=True, exist_ok=True)
        blob.write_bytes(b"font")
        return short

    def test_object_representation_probe_matches_stock_tags(self):
        for small, qstrs, expected in (
            ((1, 3, 5), (10, 18), "A"),
            ((1, 3, 5), (22, 38), "C"),
            ((1, 5, 9), (11, 19), "B"),
            (((1 << 48) | 1, (1 << 48) | 3, (1 << 48) | 5), ((2 << 48) | 1, (2 << 48) | 3), "D"),
            ((1, 3, 5), (10, 10), None),
            ((1, 3, 5), (10, 22), None),
        ):
            with self.subTest(expected=expected, qstrs=qstrs):
                self.assertEqual(omip._object_repr_from_ids(small, qstrs), expected)
        for identity in (None, (), ((1, 29, 0, ""),), ((1, 28, 0, ""), "3.4.0; MicroPython v1.29.0 on 2026-12-01", (1, 3, 5), (10, 18)), ((1, 29, 0, ""), "other", (1, 3, 5), (10, 18))):
            self.assertIsNone(omip._object_repr_from_identity(identity))

    # sys.version as the boards and bin/micropython print it: Python's version, "; ", then the banner.
    def test_release_identities_are_read_from_the_boards_tags(self):
        tags = {"A": ((1, 3, 5), (10, 18)), "B": ((1, 5, 9), (11, 19)), "C": ((1, 3, 5), (22, 38))}
        for version, banner in (
            ((1, 29, 0, ""), "3.4.0; MicroPython v1.29.0 on 2026-12-01"),
            ((1, 30, 0, ""), "3.4.0; MicroPython v1.30.0 on 2026-12-31"),
            ((1, 30, 1, ""), "3.4.0; MicroPython v1.30.1 on 2027-01-10"),
            ((1, 30, 0, "preview"), "3.4.0; MicroPython v1.30.0-preview.395.gced2dfa37c on 2026-12-31"),
            ((1, 31, 0, ""), "3.4.0; MicroPython v1.31.0 on 2027-03-01"),
        ):
            for expected, (small, qstrs) in tags.items():
                with self.subTest(banner=banner, expected=expected):
                    self.assertEqual(omip._object_repr_from_identity((version, banner, small, qstrs)), expected)

    def test_identities_that_are_not_stock_one_29_or_later_are_refused(self):
        small, qstrs = (1, 3, 5), (10, 18)
        for version, banner in (
            ((1, 28, 0, ""), "3.4.0; MicroPython v1.28.0 on 2026-06-01"),
            ((2, 0, 0, ""), "3.4.0; MicroPython v2.0.0 on 2027-06-01"),
            ((1, 30, 0, ""), "3.4.0; MicroPython v1.29.0 on 2026-12-01"),
            ((1, 30, 0, ""), "3.4.0; MicroPython v1.30.00 on 2026-12-31"),
            ((1, 30, 0, ""), "3.4.0; Fork of MicroPython v1.30.0 on 2026-12-31"),
            ((1, 30, 0, ""), "Fork of MicroPython v1.30.0 on 2026-12-31"),
            ((1, 30, 0, ""), "3.4.0; CircuitPython v1.30.0 on 2026-12-31"),
            ((1, 30, 0), "3.4.0; MicroPython v1.30.0 on 2026-12-31"),
        ):
            with self.subTest(banner=banner):
                self.assertIsNone(omip._object_repr_from_identity((version, banner, small, qstrs)))

    def test_final_release_identity_selects_a_build(self):
        self.board.mpy = native_mpy("xtensawin")
        self.board.identity = ((1, 30, 0, ""), "3.4.0; MicroPython v1.30.0 on 2026-12-31",
                               (1, 3, 5), (186, 170))
        self.session.omip_install(["gfx"])
        self.assertEqual(self.on_board()["/lib/gfx/__init__.mpy"], b"xtensawin")

    def test_checked_preview_identity_selects_a_build(self):
        self.board.mpy = native_mpy("xtensawin")
        self.board.identity = ((1, 30, 0, "preview"), "3.4.0; MicroPython v1.30.0-preview.478.g2c0bd59892 on 2026-12-31",
                               (1, 3, 5), (186, 170))
        self.session.omip_install(["gfx"])
        self.assertEqual(self.on_board()["/lib/gfx/__init__.mpy"], b"xtensawin")

    def test_giga_representation_c_rejects_both_a_arm_fallbacks(self):
        self.board.mpy = native_mpy("armv7emdp")
        self.board.identity = ((1, 29, 0, ""), "3.4.0; MicroPython v1.29.0 on 2026-12-01", (1, 3, 5), (22, 38))
        self.session.omip_install(["gfx"])
        self.assertEqual(self.on_board()["/lib/gfx/__init__.mpy"], b"python")

    def test_giga_representation_c_rejects_an_a_armv6m_only(self):
        self.board.mpy = native_mpy("armv7emdp")
        self.board.identity = ((1, 29, 0, ""), "3.4.0; MicroPython v1.29.0 on 2026-12-01", (1, 3, 5), (22, 38))
        add_package(self.ours_root, "6", "gfx", {"gfx/__init__.mpy": b"python"},
                    native_v2={"6.3": {"armv6m": {"A": self.native["armv6m"]}}})
        self.session.omip_install(["gfx"])
        self.assertEqual(self.on_board()["/lib/gfx/__init__.mpy"], b"python")

    def test_matching_c_build_wins_over_a_fallback(self):
        self.board.mpy = native_mpy("armv7emdp")
        self.board.identity = ((1, 29, 0, ""), "3.4.0; MicroPython v1.29.0 on 2026-12-01", (1, 3, 5), (22, 38))
        add_package(self.ours_root, "6", "gfx", {"gfx/__init__.mpy": b"python"},
                    native_v2={"6.3": {"armv7emsp": {"C": self.native["armv7emsp"]},
                                         "armv6m": {"A": self.native["armv6m"]}}})
        self.session.omip_install(["gfx"])
        self.assertEqual(self.on_board()["/lib/gfx/__init__.mpy"], b"armv7emsp")

    def test_rp2040_representation_a_accepts_armv6m(self):
        self.board.mpy = native_mpy("armv6m")
        self.session.omip_install(["gfx"])
        self.assertEqual(self.on_board()["/lib/gfx/__init__.mpy"], b"armv6m")

    def test_legacy_and_unknown_identity_never_select_native(self):
        self.board.mpy = native_mpy("xtensawin")
        add_package(self.ours_root, "6", "oldgfx", {"oldgfx.py": b"python"}, native={"6.3": self.native})
        self.session.omip_install(["oldgfx"])
        self.assertEqual(self.on_board()["/lib/oldgfx.py"], b"python")
        self.board.identity = None
        self.session.omip_install(["gfx"])
        self.assertEqual(self.on_board()["/lib/gfx/__init__.mpy"], b"python")

    def test_the_build_for_the_boards_architecture_goes_on(self):
        self.board.mpy = native_mpy("xtensawin")
        result = self.session.omip_install(["gfx"])
        self.assertIn("Installing gfx native, built for xtensawin (.mpy 6.3)", result["output"])
        self.assertEqual(self.on_board(), {"/lib/gfx/__init__.mpy": b"xtensawin", "/lib/gfx/_font.mpy": b"font"})
        self.assertEqual(result["channel"], "6")

    def test_an_arm_board_takes_the_newest_arm_build_it_loads(self):
        self.board.mpy = native_mpy("armv7emdp")
        result = self.session.omip_install(["gfx"])
        self.assertIn("built for armv7emsp", result["output"])
        self.assertEqual(self.on_board()["/lib/gfx/__init__.mpy"], b"armv7emsp")

    def test_with_no_build_that_fits_the_python_goes_on_and_it_says_so(self):
        self.board.mpy = native_mpy("rv32imc")
        result = self.session.omip_install(["gfx"])
        self.assertIn("No native gfx for this MicroPython (rv32imc, .mpy 6.3, object representation A): installing the Python one", result["output"])
        self.assertEqual(sorted(self.on_board()), ["/lib/gfx/__init__.mpy", "/lib/gfx/_draw.mpy", "/lib/gfx/_font.mpy"])
        self.assertEqual(self.on_board()["/lib/gfx/__init__.mpy"], b"python")

    def test_another_sub_version_gets_the_python(self):
        self.board.mpy = native_mpy("xtensawin", sub=2)
        result = self.session.omip_install(["gfx"])
        self.assertIn("No native gfx for this MicroPython (xtensawin, .mpy 6.2, object representation A)", result["output"])

    def test_a_board_without_native_code_gets_the_python(self):
        result = self.session.omip_install(["gfx"])
        self.assertIn("No native gfx for this MicroPython (no native code, .mpy 6.0, object representation A)", result["output"])

    def test_the_python_files_go_when_the_native_build_replaces_them(self):
        self.board.mpy = native_mpy("rv32imc")
        self.session.omip_install(["gfx"])
        self.board.mpy = native_mpy("xtensawin")
        self.session.omip_install(["gfx"])
        self.assertEqual(self.on_board(), {"/lib/gfx/__init__.mpy": b"xtensawin", "/lib/gfx/_font.mpy": b"font"})
        self.assertEqual(self.records()["gfx"], ["1.0", "/lib/gfx/__init__.mpy", "/lib/gfx/_font.mpy"])

    def test_a_native_only_package_with_no_build_that_fits_stops_before_a_write(self):
        add_package(self.ours_root, "6", "pngcodec", {}, native_v2={"6.3": {"xtensawin": {"A": self.native["xtensawin"]}}})
        self.board.mpy = native_mpy("rv32imc")
        with self.assertRaisesRegex(omip.OmipError, "No native pngcodec for this MicroPython .rv32imc, .mpy 6.3, object representation A., and it has no Python version. Verified builds: xtensawin"):
            self.session.omip_install(["pngcodec"])
        self.assertEqual(self.on_board(), {})


    def test_a_native_only_package_another_needs_is_skipped_when_none_fits(self):
        add_package(self.ours_root, "6", "pngcodec", {}, native_v2={"6.3": {"xtensawin": {"A": [["pngcodec.mpy", self.font_hash()]]}}})
        add_package(self.ours_root, "6", "draws", {"draws.mpy": b"draws"}, deps=[["pngcodec", "latest"]])
        self.board.mpy = native_mpy("rv32imc")
        result = self.session.omip_install(["draws"])
        self.assertIn("Skipping pngcodec: no native build for this MicroPython (rv32imc, .mpy 6.3, object representation A), and it has no Python version", result["output"])
        self.assertEqual(self.on_board(), {"/lib/draws.mpy": b"draws"})
        self.board.mpy = native_mpy("xtensawin")
        self.session.omip_install(["draws"])
        self.assertEqual(sorted(self.on_board()), ["/lib/draws.mpy", "/lib/pngcodec.mpy"])

class CircuitPython(Base):
    """The board's CircuitPython rules, through the drive or over serial."""

    def setUp(self):
        super().setUp()
        self.session.interpreter = "circuitpython"
        # The board has its filesystem, so the files go over serial, unless a
        # test hands it to the computer and gives a drive.
        self.board.readonly = False
        self.board.circuitpython_errors = True
        self.session._circuitpy_msc_root = lambda: None
        adafruit = self.ours_root / "adafruit"
        for channel in ("py", "10.x", "11.x"):
            add_package(
                self.ours_root, channel, "cpble", {"cpble.py": f"ours {channel}".encode()},
                upstream=[["aioble", "latest"]], circuitpython=[["asyncio", "latest"]],
                micropython=[["ourhelper", "latest"]],
            )
            add_package(self.ours_root, channel, "core", {"core.py": b"core"})
            # A MicroPython config is compiled on the .mpy channels, as the index has it.
            config = "board_config.py" if channel == "py" else "board_config.mpy"
            add_package(self.ours_root, channel, "twin-board", {config: b"import machine"}, deps=[["core", "latest"]])
            add_package(self.ours_root, channel, "cp-twin-board", {"board_config.py": b"cp"}, deps=[["core", "latest"]])
            add_package(self.ours_root, channel, "mp-only-board", {config: b"import machine"})
            add_package(self.ours_root / "untested", channel, "cp-mp-only-board", {"board_config.py": b"cp"})
            # A board whose package is its peripherals only, with no board_config, for each interpreter.
            peripherals = "board_peripherals.py" if channel == "py" else "board_peripherals.mpy"
            add_package(self.ours_root, channel, "twin-peripherals", {peripherals: b"import machine"})
            add_package(self.ours_root, channel, "cp-twin-peripherals", {"board_peripherals.py": b"cp"})
        for major in ("10.x", "11.x"):
            add_package(adafruit, major, "asyncio", {"asyncio/__init__.mpy": f"bundle {major}".encode()}, deps=[["adafruit_ticks", "latest"]])
            add_package(adafruit, major, "adafruit_ticks", {"adafruit_ticks.mpy": f"ticks {major}".encode()})
        home = self.web_root / "apps" / "home"
        home.mkdir(parents=True)
        (home / "main.py").write_bytes(b"import home")
        self.main = self.urls["web"] + "/apps/home/main.py"

    def test_takes_the_mpy_channel_for_its_major_and_adafruits_libraries_in_place_of_micropythons(self):
        result = self.session.omip_install(["cpble"])
        self.assertEqual(
            self.on_board(),
            {
                "/lib/cpble.py": b"ours 11.x",
                "/lib/asyncio/__init__.mpy": b"bundle 11.x",
                "/lib/adafruit_ticks.mpy": b"ticks 11.x",
            },
        )
        self.assertIn("Skipping aioble: it's for MicroPython", result["output"])
        self.assertEqual(result["channel"], "11.x")
        self.assertEqual(sorted(self.records()), ["adafruit_ticks", "asyncio", "cpble"])

    def test_a_second_install_reads_the_records_folder_without_a_trailing_slash(self):
        # CircuitPython's os.stat raises Errno 22 for "/lib/.omip-installed/" once
        # the folder exists, so every install after the first used to fail.
        self.session.omip_install(["core"])
        self.assertEqual(sorted(self.records()), ["core"])
        self.session.omip_install(["twin-peripherals"])
        self.assertEqual(sorted(self.records()), ["core", "cp-twin-peripherals"])

    def test_a_micropython_need_many_share_is_skipped_once_in_the_output(self):
        for channel in ("py", "10.x", "11.x"):
            add_package(self.ours_root, channel, "cpble2", {"cpble2.py": b"two"}, upstream=[["aioble", "latest"]])
            add_package(self.ours_root, channel, "both", {"both.py": b"both"}, deps=[["cpble", "latest"], ["cpble2", "latest"]])
        result = self.session.omip_install(["both"])
        self.assertEqual(result["output"].count("Skipping aioble: it's for MicroPython"), 1)
        result = self.session.omip_install(["cpble", "cpble2"])
        self.assertEqual(result["output"].count("Skipping aioble: it's for MicroPython"), 1)

    def test_the_bundle_follows_the_major_too(self):
        self.board.major = 10
        self.session.omip_install(["cpble"])
        self.assertEqual(self.on_board()["/lib/asyncio/__init__.mpy"], b"bundle 10.x")
        self.assertEqual(self.on_board()["/lib/cpble.py"], b"ours 10.x")

    def test_a_major_without_an_mpy_channel_takes_py(self):
        self.board.major = 9
        add_package(self.ours_root / "adafruit", "9.x", "asyncio", {"asyncio/__init__.mpy": b"bundle 9.x"})
        self.session.omip_install(["cpble"])
        self.assertEqual(self.on_board()["/lib/cpble.py"], b"ours py")

    def test_no_mpy_takes_py(self):
        self.session.omip_install(["cpble"], mpy=False)
        self.assertEqual(self.on_board()["/lib/cpble.py"], b"ours py")

    def test_a_bare_name_ours_lacks_comes_from_adafruits_bundle_for_this_major(self):
        self.session.omip_install(["adafruit_ticks"])
        self.assertEqual(self.on_board(), {"/lib/adafruit_ticks.mpy": b"ticks 11.x"})

    def test_a_boards_plain_name_brings_its_circuitpython_config(self):
        result = self.session.omip_install(["twin-board"])
        self.assertIn("Installing cp-twin-board, the CircuitPython config for twin-board", result["output"])
        self.assertEqual(self.on_board(), {"/lib/board_config.py": b"cp", "/lib/core.py": b"core"})
        self.assertEqual(sorted(self.records()), ["core", "cp-twin-board"])

    def test_a_boards_peripherals_by_plain_name_bring_circuitpythons(self):
        result = self.session.omip_install(["twin-peripherals"])
        self.assertIn("Installing cp-twin-peripherals, the CircuitPython config for twin-peripherals", result["output"])
        self.assertEqual(self.on_board(), {"/lib/board_peripherals.py": b"cp"})

    def test_a_board_with_only_a_micropython_config_stops_before_a_file_is_written(self):
        with self.assertRaises(omip.OmipError) as ctx:
            self.session.omip_install(["core", "mp-only-board"])
        self.assertIn("mp-only-board is a board config for MicroPython, and there's no CircuitPython one, cp-mp-only-board", str(ctx.exception))
        self.assertIn(f"mcuctl omip cp-mp-only-board --index {self.urls['ours']}/untested", str(ctx.exception))
        self.assertEqual(self.on_board(), {})

    def add_sized(self):
        for channel in ("py", "10.x", "11.x"):
            add_package(self.ours_root, channel, "small", {"small.py": b"s" * 100})
            add_package(self.ours_root, channel, "big", {"big/a.py": b"a" * 100, "big/kit.sf2": b"k" * 5000})
            add_package(self.ours_root, channel, "after", {"after.py": b"f" * 100})
            add_package(self.ours_root, channel, "suite", {"suite.py": b"x"}, deps=[["small", "latest"], ["big", "latest"], ["after", "latest"]])

    def test_a_package_that_doesnt_fit_is_skipped_and_the_rest_land(self):
        self.add_sized()
        self.board.space = 2000
        result = self.session.omip_install(["small", "big", "after"])
        self.assertEqual(sorted(self.on_board()), ["/lib/after.py", "/lib/small.py"])
        self.assertEqual(result["skipped"], ["big"])
        self.assertIn("Skipping big: the drive is full", result["output"])
        self.assertIn("Not installed, for want of space: big.", result["output"])
        self.assertEqual(sorted(self.records()), ["after", "small"])
        self.assertFalse((self.board_root / "lib" / "big").exists())

    def test_a_package_whose_dependency_doesnt_fit_comes_off_too(self):
        self.add_sized()
        self.board.space = 2000
        result = self.session.omip_install(["suite"])
        self.assertEqual(self.on_board(), {})
        self.assertEqual(result["skipped"], ["big", "suite", "small", "after"])
        self.assertIn("Skipping suite: it needs big, which didn't fit", result["output"])
        self.assertIn("Removing small: it was there only for big, suite", result["output"])
        self.assertEqual(self.records(), {})

    def test_a_dependency_another_package_asked_for_needs_stays(self):
        self.add_sized()
        self.board.space = 2000
        result = self.session.omip_install(["suite", "small"])
        self.assertEqual(sorted(self.on_board()), ["/lib/small.py"])
        self.assertEqual(sorted(result["skipped"]), ["after", "big", "suite"])

    def test_a_dependency_already_on_the_board_stays(self):
        self.add_sized()
        self.session.omip_install(["small"])
        self.board.space = 2000
        result = self.session.omip_install(["suite"])
        self.assertEqual(sorted(self.on_board()), ["/lib/small.py"])
        self.assertEqual(sorted(result["skipped"]), ["after", "big", "suite"])

    def test_a_package_that_clearly_wont_fit_is_never_written(self):
        # A drive filled to its last block can take minutes to answer a write.
        self.add_sized()
        self.board.space = 2000
        self.board.block = 512
        result = self.session.omip_install(["big"])
        self.assertEqual(result["skipped"], ["big"])
        self.assertEqual(self.board.writes, [])
        self.assertIn("Skipping big: the drive is full (it needs", result["output"])

    def test_an_app_whose_dependency_doesnt_fit_leaves_no_trace(self):
        # As app-midiengine and soundmodule did on a full 8 MB ESP32 (mcuctl#324).
        add_package(self.ours_root, "11.x", "sound", {"sound/__init__.py": b"s" * 100, "sound/kit.sf2": b"k" * 5000})
        add_package(self.ours_root, "11.x", "app-synth", {"main.py": b"m" * 100}, target="apps/synth", deps=[["sound", "latest"]])
        self.board.space = 2000
        result = self.session.omip_install(["app-synth"], target="/apps")
        self.assertEqual(result["skipped"], ["sound", "app-synth"])
        self.assertEqual(self.on_board(), {})
        self.assertFalse((self.board_root / "lib" / "sound").exists())
        self.assertFalse((self.board_root / "apps" / "synth").exists())
        self.assertEqual(self.records(), {})

    def test_a_full_drive_that_refuses_a_new_folder_skips_the_package(self):
        self.add_sized()
        self.board.space = 0
        result = self.session.omip_install(["suite"])
        self.assertEqual(sorted(result["skipped"]), ["after", "big", "small", "suite"])
        self.assertEqual(self.on_board(), {})

    def test_a_folder_refused_with_room_to_spare_stops_the_install(self):
        self.add_sized()
        self.board.denied = True
        with self.assertRaisesRegex(Exception, "Permission denied"):
            self.session.omip_install(["big"])

    def test_a_file_that_doesnt_fit_leaves_the_one_it_was_replacing(self):
        self.add_sized()
        self.board.space = 2000
        (self.board_root / "lib" / "big").mkdir(parents=True)
        (self.board_root / "lib" / "big" / "kit.sf2").write_bytes(b"old kit")
        result = self.session.omip_install(["big"])
        self.assertEqual(result["skipped"], ["big"])
        self.assertEqual(self.on_board(), {"/lib/big/kit.sf2": b"old kit"})

    def test_a_package_that_doesnt_fit_the_drive_is_skipped_there_too(self):
        self.add_sized()
        self.board.readonly = True
        real = Path.write_bytes

        def write_bytes(path, data):
            if path.name == "kit.sf2.part":
                raise OSError(errno.ENOSPC, "No space left on device")
            return real(path, data)

        with tempfile.TemporaryDirectory() as drive, mock.patch.object(Path, "write_bytes", write_bytes):
            self.session._circuitpy_msc_root = lambda: Path(drive)
            result = self.session.omip_install(["suite"])
            landed = sorted(p.relative_to(drive).as_posix() for p in Path(drive).rglob("*.py"))
        self.assertEqual(landed, [])
        self.assertEqual(result["skipped"], ["big", "suite", "small", "after"])

    def test_a_drive_install_ignores_unreadable_records_of_other_packages(self):
        self.board.readonly = True
        self.session._circuitpy_msc_root = lambda: self.board_root
        self.assert_install_ignores_unreadable_records("11.x")

    def test_an_interrupted_drive_install_can_retry_on_a_tight_filesystem(self):
        self.board.readonly = True
        self.session._circuitpy_msc_root = lambda: self.board_root
        self.assert_interrupted_install_can_retry("11.x", drive=True)

    def test_reclaims_drive_owner_part_and_preserves_live_parts(self):
        self.board.readonly = True
        self.session._circuitpy_msc_root = lambda: self.board_root
        self.assert_reclaims_owner_part("11.x", drive=True)

    def test_a_failed_drive_record_rewrite_leaves_ownership_for_a_retry(self):
        self.board.readonly = True
        self.session._circuitpy_msc_root = lambda: self.board_root
        self.assert_record_staging_failure("11.x")

    def test_a_replacement_on_the_drive_prunes_the_old_record(self):
        add_package(self.ours_root, "11.x", "old", {"spibus.py": b"old spibus", "keep.py": b"keep"})
        add_package(self.ours_root, "11.x", "new", {"spibus.mpy": b"new spibus"})
        self.board.readonly = True
        self.session._circuitpy_msc_root = lambda: self.board_root
        self.session.omip_install(["old"])

        self.session.omip_install(["new"])

        self.assertEqual(self.on_board(), {"/lib/spibus.mpy": b"new spibus", "/lib/keep.py": b"keep"})
        self.assertEqual(self.records(), {
            "old": ["1.0", "/lib/keep.py"],
            "new": ["1.0", "/lib/spibus.mpy"],
        })

    def test_through_the_drive_while_the_board_has_it_read_only(self):
        self.board.readonly = True
        with tempfile.TemporaryDirectory() as drive:
            self.session._circuitpy_msc_root = lambda: Path(drive)
            result = self.session.omip_install(["twin-board"])
            self.assertEqual((Path(drive) / "lib" / "board_config.py").read_bytes(), b"cp")
            self.assertTrue((Path(drive) / "lib" / omip.RECORDS / "cp-twin-board").is_file())
            again = self.session.omip_install(["twin-board"])
        self.assertEqual(result["via"], "circuitpy_msc")
        self.assertEqual(self.board.writes, [])
        self.assertIn("Exists: /lib/board_config.py", again["output"])

    def test_over_serial_when_the_board_took_its_drive(self):
        with tempfile.TemporaryDirectory() as drive:
            self.session._circuitpy_msc_root = lambda: Path(drive)
            result = self.session.omip_install(["twin-board"])
            self.assertEqual(list(Path(drive).iterdir()), [])
        self.assertEqual(result["via"], "serial")
        self.assertEqual(self.on_board(), {"/lib/board_config.py": b"cp", "/lib/core.py": b"core"})

    def test_a_drive_left_to_the_computer_but_not_mounted_stops_before_a_download(self):
        self.board.readonly = True
        with mock.patch.object(omip, "fetch", side_effect=AssertionError("fetched")), self.assertRaisesRegex(RuntimeError, "isn't mounted here"):
            self.session.omip_install(["twin-board"])
        self.assertEqual(self.on_board(), {})

    def test_a_board_no_computer_sees_takes_its_filesystem_back_for_serial(self):
        self.board.readonly = True
        self.board.usb_visible = False
        result = self.session.omip_install(["twin-board"])
        self.assertEqual(result["via"], "serial")
        self.assertEqual(self.on_board()["/lib/board_config.py"], b"cp")

    def test_main_py_at_the_root_takes_the_place_of_the_default_code_py(self):
        for default in (b'print("Hello World!")\n', b""):
            with self.subTest(default=default):
                (self.board_root / "code.py").write_bytes(default)
                result = self.session.omip_install([self.main], target="/")
                self.assertEqual(self.on_board(), {"/main.py": b"import home"})
                self.assertIn("Removing /code.py: CircuitPython's default", result["output"])

    def test_a_code_py_of_your_own_stops_it_before_a_write(self):
        (self.board_root / "code.py").write_bytes(b"print('mine')\n")
        with self.assertRaisesRegex(omip.OmipError, "/code.py runs ahead of /main.py"):
            self.session.omip_install(["core", self.main], target="/")
        self.assertEqual(self.on_board(), {"/code.py": b"print('mine')\n"})

    def test_a_code_py_stays_when_no_main_py_goes_to_the_root(self):
        (self.board_root / "code.py").write_bytes(b"print('mine')\n")
        self.session.omip_install(["core"])
        self.assertEqual(self.on_board(), {"/code.py": b"print('mine')\n", "/lib/core.py": b"core"})


class PlainMip(Base):
    """``mcuctl mip --index`` is mpremote's mip: one index, and upstream ignored."""

    def test_mip_index_ignores_upstream_and_stays_on_its_one_index(self):
        with mock.patch.object(self.session, "_take_control_resilient", side_effect=lambda t, **k: t):
            self.session.mip_install(["ourble"], index=self.urls["ours"])
        self.assertEqual(
            self.on_board(),
            {"/lib/ourble/__init__.mpy": b"ours", "/lib/ourhelper.mpy": b"helper"},
        )


class Progress(Base):
    """A big install over serial runs for minutes, so its log lines go to the
    computer as they happen, not only in the result at the end."""

    def test_each_line_is_sent_as_it_is_logged(self):
        result = self.session.omip_install(["ourble"])
        sent = [c.args[1]["line"] for c in self.mod._notify.call_args_list if c.args[0] == "omip_log"]
        self.assertEqual(sent, result["output"].split("\n"))
        self.assertTrue(any(line.startswith("Copying: /lib/ourhelper.mpy") for line in sent))
        self.assertNotIn("interrupted install", result["output"])

    def test_the_sidecar_client_passes_notes_on_while_it_waits(self):
        client = SidecarClient.__new__(SidecarClient)
        client._id = 0
        client.proc = mock.Mock()
        client.proc.stdout = io.StringIO(
            json.dumps({"type": "notify", "method": "omip_log", "params": {"line": "Copying: /lib/a.mpy"}}) + "\n"
            + json.dumps({"type": "result", "id": 1, "result": {"output": "Copying: /lib/a.mpy"}}) + "\n"
        )
        notes = []
        result = client.call("omip_install", {}, on_notify=lambda m, p: notes.append((m, p)))
        self.assertEqual(notes, [("omip_log", {"line": "Copying: /lib/a.mpy"})])
        self.assertEqual(result, {"output": "Copying: /lib/a.mpy"})

    def test_sidecar_tags_only_the_requested_installs_progress(self):
        def install(_):
            self.mod._notify("omip_log", {"line": "Copying"})
            self.mod._notify("repl_data", {"data": "background"})
            return {}

        requests = [
            json.dumps({"id": 1, "method": "omip_install", "_omip_wait": True}),
            json.dumps({"id": 2, "method": "omip_install"}),
        ]
        with ExitStack() as patches:
            patches.enter_context(redirect_stdout(io.StringIO()))
            patches.enter_context(mock.patch.object(self.mod, "_rpc_out", None))
            patches.enter_context(mock.patch.dict(os.environ))
            patches.enter_context(mock.patch.object(atexit, "register"))
            patches.enter_context(mock.patch("mcuctl.config.adopt_legacy_state_dir"))
            patches.enter_context(mock.patch.object(self.mod, "_notify", self.real_notify))
            patches.enter_context(mock.patch.object(self.mod, "_requests", return_value=requests))
            patches.enter_context(mock.patch.object(self.mod, "SESSION", self.session))
            patches.enter_context(mock.patch.dict(self.mod.METHODS, omip_install=install))
            for name in ("kill_children_with_me", "exit_with_parent", "claim_sidecar_pid",
                         "release_sidecar_pid", "cleanup_stale_sidecars"):
                patches.enter_context(mock.patch.object(self.mod, name, return_value=None))
            emit = patches.enter_context(mock.patch.object(self.mod, "_emit"))
            self.mod.main()
        notes = [c.args[0] for c in emit.call_args_list if c.args[0].get("method") in ("omip_log", "repl_data")]
        self.assertEqual([(m["method"], m.get("id")) for m in notes],
                         [("omip_log", 1), ("repl_data", None), ("omip_log", None), ("repl_data", None)])

    def test_the_cli_prints_them_to_stderr(self):
        ns = build_parser().parse_args(["omip", "ourble"])

        class Client:
            def call(self, method, params=None, on_notify=None):
                on_notify("mip_progress", {"package": "ourble", "phase": "start"})
                on_notify("omip_log", {"line": "Copying: /lib/a.mpy from http://x/a.mpy"})
                on_notify("transfer_progress", {"path": "/lib/a.mpy", "done": 10, "total": 20})
                on_notify("transfer_progress", {"path": "/lib/a.mpy", "done": 20, "total": 20})
                return {}

        err = io.StringIO()
        with (
            mock.patch("mcuctl.cli.get_client", return_value=(Client(), "tcp")),
            mock.patch("mcuctl.cli.ensure_device"),
            redirect_stdout(io.StringIO()),
            redirect_stderr(err),
        ):
            ns.func(ns)
        self.assertEqual(
            err.getvalue().splitlines(),
            [
                "mcuctl omip: looking up ourble and what it needs",
                "mcuctl omip: Copying: /lib/a.mpy from http://x/a.mpy",
                "mcuctl omip: Writing: /lib/a.mpy",
            ],
        )


class TcpProgress(Base):
    def test_cli_waits_for_the_result_of_an_install_longer_than_the_stock_timeout(self):
        client = TcpClient("127.0.0.1", 1234)
        ns = build_parser().parse_args(["omip", "ourble"])
        connection = mock.MagicMock()
        connection.__enter__.return_value = connection
        stdout = io.StringIO()
        stderr = io.StringIO()
        elapsed = 0
        replies = []
        notes_seen_during_install = []

        def frame(msg):
            return (json.dumps(msg) + "\n").encode()

        def send(payload):
            request = json.loads(payload)
            self.assertEqual(request["method"], "omip_install")
            if request.get("_omip_wait"):
                replies.extend([
                    (0, frame({"type": "notify", "id": request["id"], "method": "_omip_wait"})),
                    (60, frame({"type": "notify", "id": request["id"], "method": "omip_log",
                                "params": {"line": "Copying: /lib/ourhelper.mpy"}})),
                    (110, frame({"type": "notify", "id": request["id"], "method": "_omip_wait"})),
                ])
            result = self.session.omip_install(**request["params"])
            replies.append((150, frame({"type": "result", "id": request["id"], "result": result})))

        def receive(_size):
            nonlocal elapsed
            at, payload = replies.pop(0)
            if at - elapsed > client.call_timeout:
                raise TimeoutError("timed out")
            if at == 150:
                notes_seen_during_install.extend(stderr.getvalue().splitlines())
                self.assertEqual(stdout.getvalue(), "")
            elapsed = at
            return payload

        connection.sendall.side_effect = send
        connection.recv.side_effect = receive
        with (
            mock.patch("mcuctl.cli.get_client", return_value=(client, "tcp")),
            mock.patch("mcuctl.cli.socket", wraps=socket) as sockets,
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            sockets.create_connection.return_value = connection
            try:
                cmd_omip(ns)
            finally:
                self.assertEqual(self.on_board()["/lib/ourhelper.mpy"], b"helper")
        sockets.create_connection.assert_called_once_with(("127.0.0.1", 1234), timeout=120)
        self.assertGreater(elapsed, 120)
        self.assertEqual(json.loads(stdout.getvalue())["skipped"], [])
        self.assertIn("mcuctl omip: Copying: /lib/ourhelper.mpy", notes_seen_during_install)
        self.assertTrue(any("waiting" in line.lower() for line in notes_seen_during_install))


class TcpOmipReplies(unittest.TestCase):
    def reply(self, *chunks):
        conn = mock.MagicMock()
        conn.__enter__.return_value = conn
        conn.recv.side_effect = chunks
        return conn

    def call(self, *connections):
        notes = []
        client = TcpClient("127.0.0.1", 1234)
        with mock.patch("mcuctl.cli.socket.create_connection", side_effect=connections):
            result = client.call("omip_install", {"packages": ["ourble"]},
                                 on_notify=lambda method, _: notes.append(method))
        return result, notes

    def test_final_reply_from_an_older_server(self):
        conn = self.reply(b'{"type":"result","id":1,"result":{"target":"/lib"}}\n')
        self.assertEqual(self.call(conn), ({"target": "/lib"}, []))

    def test_legacy_timeout_reports_uncertainty(self):
        with self.assertRaisesRegex(RuntimeError, "install may still be running"):
            self.call(self.reply(TimeoutError("timed out")))

    def test_reconnect_reads_the_original_result_without_resubmitting(self):
        initial = self.reply(b'{"type":"notify","id":1,"method":"_omip_wait"}\n', b"")
        recovered = self.reply(
            b'{"type":"notify","id":1,"method":"_omip_wait"}\n{"type":"res',
            b'ult","id":1,"result":{"target":"/lib"}}\n',
        )
        result, notes = self.call(initial, recovered)
        self.assertEqual(result, {"target": "/lib"})
        self.assertEqual(notes, ["_omip_wait", "_omip_reconnecting", "_omip_wait"])
        first = json.loads(initial.sendall.call_args.args[0])
        second = json.loads(recovered.sendall.call_args.args[0])
        self.assertEqual(second, {"id": first["id"], "_omip_wait": first["_omip_wait"]})

    def test_terminal_error_is_preserved(self):
        conn = self.reply(
            b'{"type":"notify","id":1,"method":"_omip_wait"}\n'
            b'{"type":"error","id":1,"error":"no space left","partialOutput":"copied a"}\n',
        )
        with self.assertRaisesRegex(RpcError, "^no space left$") as error:
            self.call(conn)
        self.assertEqual(error.exception.partial_output, "copied a")

    def test_unknown_recovery_still_reports_uncertainty(self):
        initial = self.reply(b'{"type":"notify","id":1,"method":"_omip_wait"}\n', b"")
        recovery = self.reply(b'{"type":"error","id":1,"error":"omip install result unavailable"}\n')
        with self.assertRaisesRegex(RuntimeError, "install may still be running"):
            self.call(initial, recovery)


class BoardError(Base):
    """A board error names only ``<stdin>``: which call raised is in the
    traceback the session sends with it."""

    def printed(self, raised: Exception) -> dict:
        """What ``mcuctl omip`` prints when the board raises ``raised``."""
        def fs_exists(path):
            raise raised

        self.board.fs_exists = fs_exists
        replies = io.StringIO()
        try:
            self.session.omip_install(["ourble"])
        except Exception as e:
            with mock.patch.object(self.mod, "_rpc_out", replies):
                self.mod._error_from_exception(1, e)
        client = SidecarClient.__new__(SidecarClient)
        client._id = 0
        client.proc = mock.Mock()
        client.proc.stdout = io.StringIO(replies.getvalue())
        printed = io.StringIO()
        with (
            mock.patch("mcuctl.cli.get_client", return_value=(client, "tcp")),
            mock.patch("mcuctl.cli.ensure_device"),
            mock.patch("mcuctl.config.adopt_legacy_state_dir"),
            redirect_stdout(printed),
            self.assertRaises(SystemExit),
        ):
            main(["omip", "ourble"])
        return json.loads(printed.getvalue())

    def test_the_cli_prints_which_call_the_board_raised_on(self):
        board = (
            'Traceback (most recent call last):\r\n  File "<stdin>", line 1, in <module>\r\n'
            "OSError: [Errno 22] Invalid argument\r\n"
        )
        envelope = self.printed(TransportExecError(1, board))
        self.assertIn("OSError: [Errno 22]", envelope["error"])
        self.assertIn("in present", envelope["traceback"])
        self.assertIn('File "<stdin>", line 1', envelope["traceback"])

    def test_an_error_that_is_not_the_boards_has_no_traceback(self):
        envelope = self.printed(RuntimeError("no room"))
        self.assertEqual(envelope, {"ok": False, "error": "no room"})


class Cli(unittest.TestCase):
    class Client:
        def __init__(self):
            self.calls = []

        def call(self, method, params=None, on_notify=None):
            self.calls.append((method, params))
            return {}

    def _run(self, *argv):
        ns = build_parser().parse_args(["omip", *argv])
        client = self.Client()
        with (
            mock.patch("mcuctl.cli.get_client", return_value=(client, "tcp")),
            mock.patch("mcuctl.cli.ensure_device"),
            redirect_stdout(io.StringIO()),
        ):
            ns.func(ns)
        return client.calls[-1]

    def test_names_and_flags_reach_the_sidecar(self):
        method, params = self._run("bledev", "--index", "http://x", "--target", "/flash/lib", "--no-mpy")
        self.assertEqual(method, "omip_install")
        self.assertEqual(
            params,
            {"packages": ["bledev"], "target": "/flash/lib", "mpy": False, "omip_file": False, "index": "http://x"},
        )

    def test_self_needs_no_name(self):
        _, params = self._run("--self")
        self.assertEqual(params["packages"], [])
        self.assertTrue(params["omip_file"])

    def test_force_reaches_the_sidecar(self):
        _, params = self._run("desktop-tool", "--force")
        self.assertTrue(params["force"])

    def test_nothing_to_do_is_an_error_not_a_quiet_success(self):
        ns = argparse.Namespace(packages=[], self_file=False)
        with self.assertRaisesRegex(SystemExit, "--self"):
            cmd_omip(ns)

    def test_mip_keeps_its_own_method(self):
        ns = build_parser().parse_args(["mip", "bledev", "--index", "http://x"])
        client = self.Client()
        with (
            mock.patch("mcuctl.cli.get_client", return_value=(client, "tcp")),
            mock.patch("mcuctl.cli.ensure_device"),
            redirect_stdout(io.StringIO()),
        ):
            ns.func(ns)
        self.assertEqual(client.calls[-1][0], "mip_install")


if __name__ == "__main__":
    unittest.main()
