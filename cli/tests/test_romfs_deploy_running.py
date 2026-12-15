# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""romfs deploy while modules from /rom are loaded: one scheduled step, then a reset.

The board side runs here under CPython against a fake partition, through a
fake serial link, so the host and board halves of the protocol are tested
together.
"""

from __future__ import annotations

import builtins
import contextlib
import errno
import hashlib
import io
import json
import queue
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import zlib
from pathlib import Path
from unittest import mock

from mcuctl import cli, sidecar
from mcuctl import firmware_download as fd
from mcuctl.sidecar import Session
from mpremote.romfs import VfsRomWriter

ROM_SIZE = 64 * 1024
BLOCK = 4096


class _Reset(BaseException):
    pass


class FakeBoard:
    """A ROMFS partition, the modules the deploy script imports, and a link."""

    def __init__(self, fail_write_at=None):
        self.rom = bytearray(b"\x5a" * ROM_SIZE)
        self.erased = []
        self.writes = []
        self.reset = threading.Event()
        self.fail_write_at = fail_write_at
        self.to_board = queue.Queue()
        self.from_board = bytearray()
        self.lock = threading.Lock()

    # The board's stdin and stdout.
    def board_read(self, n):
        out = b""
        while len(out) < n:
            out += self.to_board.get(timeout=5)
        extra = out[n:]
        if extra:
            # Put back what this read didn't ask for, ahead of anything newer.
            rest = [extra]
            while not self.to_board.empty():
                rest.append(self.to_board.get())
            for r in rest:
                self.to_board.put(r)
        return out[:n]

    def board_write(self, s):
        with self.lock:
            self.from_board += s.encode() if isinstance(s, str) else s

    def rom_ioctl(self, cmd, rom_id, *args):
        if cmd == 2:
            return memoryview(self.rom)
        if cmd == 3:
            off, n = args
            self.rom[off : off + n] = b"\xff" * n
            self.erased.append((off, n))
            return 4
        if cmd == 4:
            off, data = args
            if self.fail_write_at is not None and off == self.fail_write_at:
                return -5
            self.writes.append(off)
            self.rom[off : off + len(data)] = data
            return 0
        if cmd == 5:
            return 0
        if cmd == 6:
            return BLOCK
        raise AssertionError(cmd)

    def modules(self):
        board = self

        class _Stdin:
            buffer = types.SimpleNamespace(read=board_read_wrapper(board))

        def umount(_p):
            raise OSError(22)

        def reset():
            board.reset.set()
            raise _Reset

        def schedule(fn, arg):
            fn(arg)

        class DeflateIO:
            def __init__(self, stream, _fmt, _wbits):
                self.stream = stream

            def read(self):
                return zlib.decompress(self.stream.read(), wbits=-9)

        return {
            "sys": types.SimpleNamespace(
                stdin=_Stdin,
                stdout=types.SimpleNamespace(buffer=types.SimpleNamespace(write=board.board_write)),
            ),
            "vfs": types.SimpleNamespace(rom_ioctl=board.rom_ioctl, umount=umount),
            "machine": types.SimpleNamespace(reset=reset),
            "micropython": types.SimpleNamespace(schedule=schedule),
            "time": types.SimpleNamespace(sleep_ms=lambda _ms: None),
            "binascii": __import__("binascii"),
            "io": types.SimpleNamespace(BytesIO=io.BytesIO),
            "deflate": types.SimpleNamespace(DeflateIO=DeflateIO, RAW=0),
        }

    def run_script(self, script):
        mods = self.modules()
        real_import = builtins.__import__

        def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name in mods:
                return mods[name]
            return real_import(name, globals, locals, fromlist, level)

        env = {"__builtins__": dict(vars(builtins), __import__=fake_import)}

        def go():
            try:
                exec(script, env)
            except _Reset:
                pass

        threading.Thread(target=go, daemon=True).start()


def board_read_wrapper(board):
    return lambda n: board.board_read(n)


class FakeSerial:
    def __init__(self, board):
        self.board = board

    def write(self, data):
        self.board.to_board.put(bytes(data))
        return len(data)

    def inWaiting(self):  # noqa: N802
        with self.board.lock:
            return len(self.board.from_board)

    def read(self, n=1):
        with self.board.lock:
            out = bytes(self.board.from_board[:n])
            del self.board.from_board[:n]
        return out


class FakeTransport:
    def __init__(self, board):
        self.board = board
        self.serial = FakeSerial(board)
        self.in_raw_repl = True

    def exec(self, code):
        return b""

    def eval(self, expr):
        answers = {
            "hasattr(vfs,'rom_ioctl')": True,
            "isinstance(dev,int) and dev<0": False,
            "hasattr(dev,'ioctl')": False,
            "len(dev)": ROM_SIZE,
            "vfs.rom_ioctl(6,0)": BLOCK,
        }
        return answers[expr]

    def exec_raw_no_follow(self, script):
        self.board.run_script(script)


def make_image(size):
    body = bytes((i * 7) & 0xFF for i in range(size - 3))
    return b"\xd2\xcd\x31" + body


class DeployWhileRunningTests(unittest.TestCase):
    def deploy(self, board, image):
        session = Session()
        session.transport = FakeTransport(board)
        closed = []
        with tempfile.TemporaryDirectory() as td, mock.patch.object(
            Session, "_require", lambda self: self.transport
        ), mock.patch.object(
            Session, "_force_close_transport", lambda self, graceful=False: closed.append(graceful)
        ):
            path = Path(td) / "app.romfs"
            path.write_bytes(image)
            result = session._romfs_deploy_and_reset(str(path), 0, True, ["appkit"])
        self.assertTrue(board.reset.wait(5), "the board was never reset")
        self.assertEqual(closed, [False])
        return result

    def test_writes_the_image_header_last_and_resets(self):
        board = FakeBoard()
        image = make_image(3 * BLOCK + 100)
        result = self.deploy(board, image)
        self.assertTrue(result["ok"], result)
        self.assertEqual(bytes(board.rom[: len(image)]), image)
        self.assertEqual(board.writes[-1], 0)
        self.assertEqual(sorted(board.writes), [0, BLOCK, 2 * BLOCK, 3 * BLOCK])
        self.assertEqual(board.erased, [(0, 4 * BLOCK)])

    def test_a_failed_write_is_reported_and_still_resets(self):
        board = FakeBoard(fail_write_at=BLOCK)
        result = self.deploy(board, make_image(2 * BLOCK))
        self.assertFalse(result["ok"])
        self.assertIn("OSError", result["error"])
        # The header chunk never went in, so nothing valid is left to mount.
        self.assertNotIn(0, board.writes)

    def test_deploy_takes_this_path_only_with_modules_from_rom(self):
        session = Session()
        session.interpreter = "micropython"
        transport = mock.Mock(in_raw_repl=True)
        transport.eval.return_value = ["appkit", "events"]
        session.transport = transport
        with mock.patch.object(Session, "_require", lambda self: transport), mock.patch.object(
            Session, "_romfs_deploy_and_reset", return_value={"ok": True}
        ) as locked, mock.patch.object(Session, "_require_micropython", lambda self, what: None):
            self.assertEqual(session.romfs_deploy("x.romfs"), {"ok": True})
        locked.assert_called_once_with("x.romfs", 0, True, ["appkit", "events"])

    def test_wifi_always_takes_this_path(self):
        session = Session()
        session.interpreter = "micropython"
        session.device = "ws://192.168.1.50"
        transport = mock.Mock(in_raw_repl=True)
        transport.eval.return_value = []
        session.transport = transport
        with mock.patch.object(Session, "_require", lambda self: transport), mock.patch.object(
            Session, "_romfs_deploy_and_reset", return_value={"ok": True}
        ) as locked, mock.patch.object(Session, "_require_micropython", lambda self, what: None):
            session.romfs_deploy("x.romfs")
        locked.assert_called_once_with("x.romfs", 0, True, [])


class MarkerReaderTests(unittest.TestCase):
    def test_a_quiet_board_is_reported(self):
        board = FakeBoard()
        with self.assertRaisesRegex(RuntimeError, "went quiet"):
            sidecar._romfs_read_marker(FakeSerial(board), b"R", 0.05)

    def test_an_error_line_is_reported(self):
        board = FakeBoard()
        board.board_write("EEXOSError(5,)\n")
        start = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, r"OSError\(5,\)"):
            sidecar._romfs_read_marker(FakeSerial(board), b"R", 5)
        self.assertLess(time.monotonic() - start, 1)


class StockBoard(FakeBoard):
    def __init__(self):
        super().__init__()
        self.version = (1, 29, 0)
        self.abi = 6
        self.has_romfs = True
        self.has_partition = True
        self.block_device = False
        self.firmware_packages = {}
        self.rom_paths = set()

    def rom_ioctl(self, cmd, rom_id, *args):
        if cmd == 2:
            if not self.has_partition:
                return -22
            if self.block_device:
                return types.SimpleNamespace(ioctl=self.block_ioctl, writeblocks=self.writeblocks)
        if cmd == 3 and len(args) == 1:
            # mpremote 1.28 passes just the length. The firmware erases full blocks.
            args = (0, (args[0] + BLOCK - 1) // BLOCK * BLOCK)
        return super().rom_ioctl(cmd, rom_id, *args)

    def block_ioctl(self, cmd, block):
        if cmd == 4:
            return len(self.rom) // BLOCK
        if cmd == 5:
            return BLOCK
        if cmd == 6:
            return self.rom_ioctl(3, 0, block * BLOCK, BLOCK)
        raise AssertionError(cmd)

    def writeblocks(self, block, data, offset):
        return self.rom_ioctl(4, 0, block * BLOCK + offset, data)

    def modules(self):
        modules = super().modules()
        modules["sys"].path = ["", ".frozen", "/rom/lib", "/lib"]
        modules["sys"].modules = {}
        modules["sys"].implementation = types.SimpleNamespace(version=self.version, _mpy=self.abi)
        vfs = modules["vfs"]
        if not self.has_romfs:
            del vfs.rom_ioctl

        def stat(path):
            if path in self.rom_paths:
                return ()
            raise OSError(errno.ENOENT)

        def romfs(_dev):
            if not self.rom_paths:
                raise OSError(errno.ENODEV)
            return types.SimpleNamespace(stat=stat)

        vfs.VfsRom = romfs
        modules["os"] = types.SimpleNamespace(getcwd=lambda: "/")
        modules["errno"] = errno
        if self.firmware_packages:
            modules["firmware_info"] = types.SimpleNamespace(PACKAGES=self.firmware_packages)
        return modules


class StockTransport(FakeTransport):
    def __init__(self, board):
        super().__init__(board)
        modules = board.modules()

        def board_import(name, *args):
            if name == "builtins":
                return board_builtins
            if name not in modules:
                raise ImportError(f"no module named '{name}'")
            return modules[name]

        board_builtins = types.SimpleNamespace(__import__=board_import)
        self.env = {"__builtins__": dict(vars(builtins), __import__=board_import)}

    def exec(self, code):
        exec(code, self.env)
        return b""

    def eval(self, expr):
        return eval(expr, self.env)


class ReleaseServer:
    def __init__(self, image):
        self.image = image
        self.pages = {1: []}
        self.requests = []
        self.list_error = None

    def release(self, tag, *, asset=True, preview=False, draft=False, page=1):
        assets = []
        if asset:
            name = f"omnipython-stock-{tag.removeprefix('v')}-mpy6.romfs"
            assets.append({
                "name": name,
                "digest": "sha256:" + hashlib.sha256(self.image).hexdigest(),
                "url": f"{fd.GITHUB_API}/repos/{fd.OMNIPYTHON_LIBRARY_REPO}/releases/assets/123",
                "browser_download_url": f"https://github.com/{fd.OMNIPYTHON_LIBRARY_REPO}/releases/download/{tag}/{name}",
            })
        self.pages.setdefault(page, []).append({
            "tag_name": tag, "prerelease": preview, "draft": draft, "assets": assets,
        })

    def open(self, req, timeout):
        self.requests.append(req)
        if "/releases?" in req.full_url:
            if self.list_error:
                raise self.list_error
            page = int(req.full_url.rsplit("=", 1)[-1])
            data = json.dumps(self.pages.get(page, [])).encode()
        else:
            urls = {asset[key] for page in self.pages.values() for release in page
                    for asset in release["assets"] for key in ("url", "browser_download_url")}
            if req.full_url not in urls:
                raise AssertionError(f"Unexpected request to {req.full_url}")
            data = self.image
        resp = io.BytesIO(data)
        resp.headers = {"Content-Length": str(len(data))}
        return resp


class StockRomfsDeployTests(unittest.TestCase):
    def setUp(self):
        cache = tempfile.TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        patches = contextlib.ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(mock.patch.object(fd, "CACHE_ROOT", Path(cache.name)))
        patches.enter_context(mock.patch.dict("os.environ", {"GH_TOKEN": "", "GITHUB_TOKEN": ""}))
        writer = VfsRomWriter()
        writer.opendir("lib")
        writer.mkfile(".omip-stock-romfs", b"")
        writer.opendir("omnipython")
        writer.mkfile("__init__.mpy", b"M\x06\x00\x1f" + bytes(2 * BLOCK))
        writer.closedir()
        writer.closedir()
        self.image = bytes(writer.finalise())
        self.server = ReleaseServer(self.image)
        patches.enter_context(mock.patch.object(fd, "_open", self.server.open))
        self.board = StockBoard()
        self.session = Session()
        patches.enter_context(mock.patch.object(sidecar, "SESSION", self.session))

    def deploy(self, **params):
        self.session.transport = StockTransport(self.board)
        return sidecar.METHODS["romfs_deploy"]({"from_release": "", **params})

    def assert_no_write(self):
        self.assertEqual(self.board.writes, [])
        self.assertEqual(self.board.erased, [])
        self.assertFalse(self.board.reset.is_set())

    def test_cli_skips_releases_without_an_image_and_pre_releases(self):
        self.server.release("v1.1.0", asset=False)
        self.server.release("v1.1.0rc1", preview=True)
        self.server.release("v1.0.0")
        self.board.block_device = True
        self.session.transport = StockTransport(self.board)
        client = mock.Mock()
        client.call.side_effect = lambda method, params: sidecar.METHODS[method](params)
        output = io.StringIO()
        with mock.patch.object(cli, "get_client", return_value=(client, "fake")), contextlib.redirect_stdout(output):
            ns = cli.build_parser().parse_args(["romfs", "deploy", "--from-release"])
            cli.cmd_romfs(ns)
        result = json.loads(output.getvalue())
        self.assertEqual(result["version"], "v1.0.0")
        self.assertFalse(result["cached"])
        self.assertEqual(result["next"], "Reset the board, then run `import omnipython`.")
        self.assertIn("ROMFS image deployed", result["output"])
        self.assertEqual(bytes(self.board.rom[:len(self.image)]), self.image)

    def test_upgrade_stock_image_over_wifi_reuses_cache_and_resets(self):
        self.server.release("v1.0.0")
        self.deploy()
        self.board.rom_paths = {"/lib/omnipython", "/lib/.omip-stock-romfs"}
        self.session.device = "ws://board.invalid"
        result = self.deploy()
        self.assertTrue(self.board.reset.wait(5))
        self.assertTrue(result["cached"])
        self.assertTrue(result["reset"])
        self.assertIn("Reconnect", result["next"])
        self.assertEqual(self.board.writes[-1], 0)
        self.assertEqual(len(self.server.requests), 2)

    def test_preview_can_be_requested_or_named(self):
        self.server.release("v1.0.1rc2", preview=True)
        self.server.release("v1.0.1rc1", preview=True)
        self.server.release("v1.0.0")
        self.assertEqual(self.deploy(preview=True)["version"], "v1.0.1rc2")
        self.assertEqual(self.deploy(from_release="1.0.1rc1")["version"], "v1.0.1rc1")

    def test_searches_past_first_release_page(self):
        for number in range(100):
            self.server.release(f"v2.0.{number}", asset=False)
        self.server.release("v1.0.0", page=2)
        self.assertEqual(self.deploy()["version"], "v1.0.0")

    def test_names_release_without_image_and_never_falls_back(self):
        self.server.release("v1.1.0", asset=False)
        self.server.release("v1.0.0")
        with self.assertRaisesRegex(RuntimeError, "release v1.1.0 has no stock ROMFS image"):
            self.deploy(from_release="v1.1.0")
        self.assert_no_write()
        self.assertEqual(len(self.server.requests), 1)

    def test_unknown_release_is_not_reported_as_missing_image(self):
        self.server.release("v1.0.0")
        with self.assertRaisesRegex(RuntimeError, "No OmniPython release named 9.9.9 was found"):
            self.deploy(from_release="9.9.9")
        self.assert_no_write()

    def test_image_without_digest_is_refused(self):
        self.server.release("v1.0.0")
        del self.server.pages[1][0]["assets"][0]["digest"]
        with self.assertRaisesRegex(RuntimeError, "lists no SHA-256 digest"):
            self.deploy()
        self.assert_no_write()
        self.assertFalse((fd.CACHE_ROOT / "files").exists() and any((fd.CACHE_ROOT / "files").iterdir()))

    def test_no_stable_release_with_image(self):
        self.server.release("v1.1.0rc1", preview=True)
        self.server.release("v1.0.0", asset=False)
        with self.assertRaisesRegex(RuntimeError, "No stable OmniPython release carries a stock ROMFS image"):
            self.deploy()
        self.assert_no_write()

    def test_no_preview_release_with_image(self):
        self.server.release("v1.0.0")
        with self.assertRaisesRegex(RuntimeError, "No OmniPython pre-release carries a stock ROMFS image"):
            self.deploy(preview=True)
        self.assert_no_write()

    def test_named_draft_uses_api_and_token(self):
        self.server.release("v1.0.0rc1", draft=True, preview=True)
        with mock.patch.dict("os.environ", {"GH_TOKEN": "fake-token"}):
            self.assertEqual(self.deploy(from_release="v1.0.0rc1")["version"], "v1.0.0rc1")
        self.assertIn("/releases/assets/", self.server.requests[-1].full_url)
        self.assertTrue(all(req.get_header("Authorization") == "Bearer fake-token" for req in self.server.requests))

    def test_rate_limit_error_is_reported_without_trying_another_source(self):
        self.server.list_error = urllib.error.HTTPError("", 403, "rate limit exceeded", None, io.BytesIO())
        self.addCleanup(self.server.list_error.close)
        with self.assertRaisesRegex(urllib.error.HTTPError, "403: rate limit exceeded"):
            self.deploy()
        self.assertEqual(len(self.server.requests), 1)
        self.assert_no_write()

    def test_checksum_mismatch_removes_new_download(self):
        self.server.release("v1.0.0")
        self.server.image += b"corruption"
        with self.assertRaisesRegex(RuntimeError, "has sha256 .* but the release lists"):
            self.deploy()
        self.assert_no_write()
        self.assertEqual(list((fd.CACHE_ROOT / "files").iterdir()), [])

    def test_bad_cached_image_requires_force(self):
        self.server.release("v1.0.0")
        path, _, _, _ = fd.download_stock_romfs()
        path.write_bytes(b"corrupt cached image")
        with self.assertRaisesRegex(RuntimeError, "run again with --force"):
            self.deploy()
        self.assert_no_write()
        self.assertFalse(self.deploy(force=True)["cached"])

    def test_invalid_image_header(self):
        self.server.image = b"not a ROMFS image"
        self.server.release("v1.0.0")
        with self.assertRaisesRegex(RuntimeError, "is not a ROMFS image"):
            self.deploy()
        self.assert_no_write()

    def test_no_romfs(self):
        self.server.release("v1.0.0")
        self.board.has_romfs = False
        with self.assertRaisesRegex(RuntimeError, "has no ROMFS partition"):
            self.deploy()
        self.assert_no_write()

    def test_missing_partition(self):
        self.server.release("v1.0.0")
        self.board.has_partition = False
        with self.assertRaisesRegex(RuntimeError, "ROMFS0 partition not found"):
            self.deploy()
        self.assert_no_write()

    def test_partition_too_small_reports_both_sizes(self):
        self.server.release("v1.0.0")
        self.board.rom = bytearray(BLOCK)
        with self.assertRaisesRegex(RuntimeError, rf"{len(self.image)} bytes.*ROMFS0.*{BLOCK} bytes"):
            self.deploy()
        self.assert_no_write()

    def test_old_firmware_even_with_matching_abi(self):
        self.server.release("v1.0.0")
        self.board.version = (1, 28, 0)
        with self.assertRaisesRegex(RuntimeError, r"MicroPython 1\.28\.0.*requires MicroPython 1\.29"):
            self.deploy()
        self.assert_no_write()

    def test_incompatible_mpy_version_even_on_new_firmware(self):
        self.server.release("v1.0.0")
        self.board.abi = 7
        with self.assertRaisesRegex(RuntimeError, r"uses \.mpy version 7;.*with \.mpy version 6"):
            self.deploy()
        self.assert_no_write()

    def test_firmware_library_is_refused_even_with_the_stock_marker(self):
        self.server.release("v1.0.0")
        self.board.firmware_packages = {"omnipython": "1.0.0"}
        self.board.rom_paths = {"/lib/.omip-stock-romfs"}
        with self.assertRaisesRegex(RuntimeError, "firmware already carries the OmniPython library"):
            self.deploy()
        self.assert_no_write()

    def test_firmware_romfs_without_stock_marker_is_refused(self):
        self.server.release("v1.0.0")
        self.board.rom_paths = {"/lib/omnipython"}
        with self.assertRaisesRegex(RuntimeError, "firmware already carries the OmniPython library"):
            self.deploy()
        self.assert_no_write()

    def test_release_uses_partition_zero_and_precompiled_bytecode(self):
        for args in ({"partition": 1}, {"mpy": False}):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, "requires partition 0"):
                self.deploy(**args)
        self.assert_no_write()
        self.assertEqual(self.server.requests, [])


if __name__ == "__main__":
    unittest.main()
