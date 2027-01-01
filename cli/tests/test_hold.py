# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""``mcuctl hold``: a REPL kept open across commands.

The parsing tests pin down how a reply is cut out of a stream the app also
prints into. The end-to-end tests start a real holder on a pseudo terminal
(CPython's own REPL, and Linux MicroPython when it is installed) and drive
it through the same functions the CLI calls.
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from mcuctl import cli, hold


class KeyTests(unittest.TestCase):
    def test_keys(self):
        self.assertEqual(hold.key_for("com42"), "COM42")
        self.assertEqual(hold.key_for("/dev/ttyACM0"), "dev-ttyACM0")
        self.assertEqual(hold.key_for("ws://192.168.1.9:8266"), "ws-192.168.1.9-8266")
        self.assertEqual(hold.spawn_name(["micropython", "-X", "heapsize=8M"]), "micropython")
        self.assertEqual(hold.spawn_name(["/x/bin/micropython.exe"]), "micropython-exe")


class HelpTests(unittest.TestCase):
    def test_ask_help_says_to_pass_the_started_name(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.build_parser().parse_args(["hold", "ask", "--help"])
        text = " ".join(out.getvalue().split())
        self.assertIn("pass the name given to `hold start --name`", text)
        self.assertIn("not found by its COM port", text)


class ParseReplyTests(unittest.TestCase):
    def test_reply_between_echo_and_prompt(self):
        r = hold.parse_reply("x = 6*7; print(x)\n42\n>>> ", "x = 6*7; print(x)")
        self.assertTrue(r["prompt"])
        self.assertEqual(r["output"], "42\n")

    def test_app_output_stays_in_the_reply(self):
        text = "print('@@', 1)\ntick 5\n@@ 1\ntick 6\n>>> "
        r = hold.parse_reply(text, "print('@@', 1)")
        self.assertEqual(hold.marked(r["output"], "@@"), ["1"])
        self.assertIn("tick 5", r["output"])

    def test_a_prompt_from_before_the_echo_does_not_count(self):
        # The interpreter was busy with an earlier line; its prompt arrives
        # first, then our echo, then our answer.
        text = "done\n>>> print(2)\n2\n>>> "
        r = hold.parse_reply(text, "print(2)")
        self.assertEqual(r["output"], "2\n")

    def test_no_prompt_yet(self):
        r = hold.parse_reply("long_call()\n", "long_call()")
        self.assertFalse(r["prompt"])
        self.assertFalse(r["continuation"])

    def test_prompt_must_start_a_line(self):
        r = hold.parse_reply("print('>>> ')\n>>> \n", "print('>>> ')")
        # The printed '>>> ' starts a line too; the real prompt is the next one.
        self.assertTrue(r["prompt"])

    def test_continuation_with_auto_indent(self):
        r = hold.parse_reply("if True:\n...     ", "if True:")
        self.assertFalse(r["prompt"])
        self.assertTrue(r["continuation"])

    def test_paste_mode_reply_starts_after_the_last_paste_prompt(self):
        text = (
            "\npaste mode; Ctrl-C to cancel, Ctrl-D to finish\n=== a = 1\n"
            "=== print(a)\n=== \n1\n>>> "
        )
        r = hold.parse_reply(text, None, hold.PASTE_PROMPT)
        self.assertEqual(r["output"], "1\n")

    def test_raw_reply(self):
        self.assertIsNone(hold.parse_raw_reply("OKpartial"))
        r = hold.parse_raw_reply("OK42\r\n\x04\x04>")
        self.assertEqual(r, {"output": "42\r\n", "error": ""})

    def test_compound_one_liners_get_a_second_enter(self):
        self.assertTrue(hold._COMPOUND.match("for i in range(3): print(i)"))
        self.assertTrue(hold._COMPOUND.match("if x:"))
        self.assertFalse(hold._COMPOUND.match("print('a:b')"))

    def test_offset_of_skips_carriage_returns_and_counts_utf8(self):
        raw = "é\r\nab".encode("utf-8")
        self.assertEqual(hold._offset_of(len("é\nab"), raw), len(raw))
        self.assertEqual(hold._offset_of(1, raw), 2)


class VtTests(unittest.TestCase):
    def test_cursor_forward_is_spaces(self):
        # A full ConPTY screen writes the prompt's space as ESC[1C.
        self.assertEqual(hold.vt_to_text(b"\r\n>>>\x1b[1C"), (b"\r\n>>> ", b""))

    def test_other_escapes_go(self):
        text, carry = hold.vt_to_text(b"\x1b[?25l\x1b[2J\x1b[HMicro\x1b]0;title\x07Python")
        self.assertEqual((text, carry), (b"MicroPython", b""))

    def test_a_split_escape_waits_for_its_end(self):
        self.assertEqual(hold.vt_to_text(b"ab\x1b[1"), (b"ab", b"\x1b[1"))


class _HoldHome(unittest.TestCase):
    """A holder whose state lives in a temporary home."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        holds = Path(self.tmp.name) / ".mcuctl" / "holds"
        env = {"HOME": self.tmp.name}
        patches = [
            mock.patch.dict(os.environ, env),
            mock.patch.object(hold, "HOLDS_DIR", holds),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.key = None

    def tearDown(self):
        if self.key:
            hold.stop(self.key)

    def start_holder(self, **kwargs):
        # The CLI exits after starting a holder. The test runner stays alive
        # and needs to reap the child even if start fails before returning.
        popen = subprocess.Popen

        def start_process(*args, **kwargs):
            process = popen(*args, **kwargs)
            self.addCleanup(self.reap_holder, process)
            return process

        with mock.patch.object(hold.subprocess, "Popen", side_effect=start_process):
            result = hold.start(**kwargs)
        self.key = result["key"]
        return result

    @staticmethod
    def reap_holder(process: subprocess.Popen) -> None:
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


class RawExecTests(_HoldHome):
    """A board with room for one window. Overflow disappears without an error."""

    window = 128
    supported = True
    unsupported_reply = b"R\x00>"
    credit = b"\x01"
    ack = b"\x04"
    drop = 0

    def setUp(self) -> None:
        super().setUp()
        self.home = hold.hold_dir("board")
        self.home.mkdir(parents=True)
        hold._write_json(self.home / hold.STATE, {"endpoint": {"port": "COM7"}})
        self.received = bytearray()
        self.pending = bytearray()
        self.pasting = False
        self.ran = False
        self.writes = []
        self.read_stream = hold.read_stream
        for patch in (
            mock.patch.object(hold, "ask_lease"),
            mock.patch.object(hold, "holder_pid", return_value=1),
            mock.patch.object(hold, "write", self.write),
            mock.patch.object(hold, "read_stream", self.read),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def reply(self, data: bytes) -> None:
        with (self.home / hold.STREAM).open("ab") as stream:
            stream.write(data)

    def read(self, key: str, start: int, end: int | None = None) -> bytes:
        # Only drain the buffer when the host waits for a fresh credit.
        if self.pending and start == hold.stream_size(key):
            self.received.extend(self.pending)
            if len(self.pending) == self.window:
                self.reply(self.credit)
            self.pending.clear()
        return self.read_stream(key, start, end)

    def write(self, key: str, data: bytes) -> int:
        offset = hold.stream_size(key)
        self.writes.append(data)
        if data == b"\x01":
            self.reply(hold.RAW_BANNER.encode())
        elif data == b"\x05A\x01":
            self.pasting = self.supported
            if self.supported:
                self.reply(b"R\x01" + self.window.to_bytes(2, "little") + b"\x01")
            else:
                self.reply(self.unsupported_reply)
        elif data == b"\x02":
            if self.unsupported_reply == b"ra":
                # The rest of the legacy banner can arrive after Ctrl-B.
                self.reply(hold.RAW_BANNER[2:].encode())
            self.reply(b"\r\n>>> ")
        elif data == b"\x03":
            self.reply(b"\x04\x04KeyboardInterrupt\x04>")
        elif data == b"\x04":
            if self.credit.endswith(b"\x04"):
                self.reply(b"\x04SyntaxError\x04>")
            elif self.ack:
                self.received.extend(self.pending)
                self.ran = True
                prefix = self.ack if self.pasting else b"OK"
                count = self.received.count(b"n += 1")
                self.reply(prefix + f"N {count} OK\r\n".encode() + b"\x04\x04>")
        elif self.pasting:
            self.pending.extend(data[self.drop : self.window - len(self.pending)])
        else:
            self.received.extend(data[: self.window])
        return offset

    def test_only_serial_ports_use_raw_paste(self) -> None:
        code = "n += 1\n" * 40
        for device, endpoint, paste in (
            ("COM7", {"port": "COM7"}, True),
            ("/dev/ttyACM0", {"port": "/dev/ttyACM0"}, True),
            ("emu://demo", {"port": "socket://127.0.0.1:6666"}, False),
            ("ws://board", {"url": "ws://board"}, False),
            ("micropython", {"argv": ["micropython"], "pid": 123}, False),
        ):
            with self.subTest(device=device):
                hold._write_json(self.home / hold.STATE, {"device": device, "endpoint": endpoint})
                self.writes.clear()
                self.received.clear()
                self.pasting = False
                self.window = 128 if paste else 256
                result = hold.raw_exec("board", code, timeout=0.1)
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["output"], "N 40 OK\n")
                self.assertEqual(b"\x05A\x01" in self.writes, paste)
                if not paste:
                    self.assertEqual(self.writes[1:-2], [code[:256].encode(), code[256:].encode()])

    def test_busy_board_runs_every_line(self) -> None:
        # Each increment fits in 64 bytes. Dropping a pair still leaves valid code.
        code = (
            "n = 0".ljust(127) + "\n"
            + ("n += 1".ljust(63) + "\n") * 76
            + "print('N', n, 'OK')"
        )
        result = hold.raw_exec("board", code, timeout=1)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["output"], "N 76 OK\n")
        self.assertEqual(self.received.rstrip(), code.encode())
        self.assertEqual(self.writes[-1], b"\x02")
        self.assertFalse((self.home / hold.RAW_FLAG).exists())
        self.assertEqual(result["next"], hold.get_cursor("board"))
        self.assertEqual(result["next"], hold.stream_size("board"))
        self.assertGreaterEqual(result["elapsed_ms"], 0)

    def test_binary_window_and_utf8_across_windows(self) -> None:
        self.window = 269  # Low byte is CR, which clean() would strip.
        code = "#" + "é" * 133 + "aé\nn += 1"
        result = hold.raw_exec("board", code, timeout=0.1)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.received.rstrip(), code.encode())

    def test_embedded_paste_terminators_never_reach_the_board(self) -> None:
        for char in ("\x03", "\x04"):
            with self.assertRaisesRegex(hold.HoldError, "end raw-paste"):
                hold.raw_exec("board", f"pass\n#{char}\nprint(42)")
        self.assertFalse(self.writes)

    def test_early_stop_is_acknowledged_and_reported(self) -> None:
        self.credit = b"\x04"
        result = hold.raw_exec("board", "pass\n" * 60, timeout=0.1)
        self.assertFalse(result["ok"])
        self.assertIn("stopped", result["error"])
        self.assertIn("SyntaxError", result["error"])
        self.assertIn(b"\x04", self.writes)
        self.assertFalse(self.ran)
        self.assertEqual(len(self.received), self.window)

    def test_stop_with_last_credit_is_not_an_ack(self) -> None:
        self.credit = b"\x01\x04"
        result = hold.raw_exec("board", "pass", timeout=0.1)
        self.assertFalse(result["ok"])
        self.assertIn("stopped", result["error"])
        self.assertFalse(self.ran)

    def test_missing_credit_never_finishes_the_paste(self) -> None:
        self.credit = b""
        result = hold.raw_exec("board", "pass\n" * 60, timeout=0.02)
        self.assertFalse(result["ok"])
        self.assertIn("credit", result["error"])
        self.assertIn("hold interrupt", result["error"])
        self.assertEqual(len(self.received), self.window)
        self.assertNotIn(b"\x04", self.writes)
        self.assertTrue((self.home / hold.RAW_FLAG).exists())
        self.assertTrue(hold.interrupt("board")["ok"])
        self.assertFalse((self.home / hold.RAW_FLAG).exists())

    def test_missing_credit_for_short_tail_prevents_execution(self) -> None:
        self.drop = 1
        result = hold.raw_exec("board", "print(42)", timeout=0.02)
        self.assertFalse(result["ok"])
        self.assertIn("credit", result["error"])
        self.assertEqual(len(self.received), self.window - 1)
        self.assertNotIn(b"\x04", self.writes)
        self.assertFalse(self.ran)

    def test_missing_final_ack(self) -> None:
        self.ack = b""
        result = hold.raw_exec("board", "pass", timeout=0.02)
        self.assertFalse(result["ok"])
        self.assertIn("acknowledgement", result["error"])
        self.assertIn("hold interrupt", result["error"])
        self.assertTrue((self.home / hold.RAW_FLAG).exists())

    def test_unsupported_raw_paste_sends_no_source(self) -> None:
        self.supported = False
        result = hold.raw_exec("board", "print(42)", timeout=0.1)
        self.assertFalse(result["ok"])
        self.assertIn("does not support raw-paste", result["error"])
        self.assertFalse(self.received)
        self.assertFalse(self.ran)
        self.assertEqual(self.writes[-1], b"\x02")
        self.assertFalse((self.home / hold.RAW_FLAG).exists())

    def test_legacy_banner_restores_friendly_prompt_without_sending_source(self) -> None:
        self.supported = False
        self.unsupported_reply = b"ra"
        result = hold.raw_exec("board", "print(42)", timeout=0.1)
        self.assertFalse(result["ok"])
        self.assertIn("does not support raw-paste", result["error"])
        self.assertEqual(self.writes, [b"\x01", b"\x05A\x01", b"\x02"])
        self.assertNotIn("warning", result)
        self.assertEqual(result["output"], "")
        self.assertEqual(hold.get_cursor("board"), hold.stream_size("board"))
        self.assertFalse((self.home / hold.RAW_FLAG).exists())


@unittest.skipIf(sys.platform == "win32", "POSIX pseudo terminal")
class CPythonReplTests(_HoldHome):
    output_timeout = 20.0

    def test_start_ask_read_stop(self):
        res = self.start_holder(
            spawn=f"{sys.executable} -q -i", name="cpy", env={"PYTHON_BASIC_REPL": "1"}
        )
        self.assertTrue(res["prompt"], res)
        r = hold.ask(self.key, "print('@@', 6 * 7)", marker="@@")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["marked"], ["42"])
        # The same interpreter answers the next, separate call.
        hold.ask(self.key, "x = 5")
        self.assertEqual(hold.ask(self.key, "print('@@', x + 1)", marker="@@")["marked"], ["6"])
        # One holder per name.
        with self.assertRaises(hold.HoldError):
            hold.start(spawn=f"{sys.executable} -q -i", name="cpy")
        off = hold.write(self.key, b"print('later')\r")
        got = hold.read(self.key, since=off, wait=self.output_timeout, until="^later$")
        self.assertTrue(got["matched"], got)
        stopped = hold.stop(self.key)
        self.key = None
        self.assertTrue(stopped["was_running"])
        self.assertIsNone(hold.holder_pid("cpy"))

    def test_busy_says_no_prompt_yet_then_interrupt(self):
        self.start_holder(
            spawn=f"{sys.executable} -q -i", name="cpy2", env={"PYTHON_BASIC_REPL": "1"}
        )
        r = hold.ask(
            self.key, "import threading; print('ready'); threading.Event().wait()", timeout=1.0
        )
        self.assertFalse(r["ok"])
        self.assertIn("no prompt yet", r["error"])
        ready = hold.read(self.key, since=r["next"], wait=self.output_timeout, until="^ready$")
        self.assertTrue(ready["matched"], ready)
        i = hold.interrupt(self.key, timeout=self.output_timeout)
        self.assertTrue(i["ok"], i)
        self.assertIn("KeyboardInterrupt", i["output"])

    def test_overlapping_asks_take_turns(self):
        self.start_holder(
            spawn=f"{sys.executable} -q -i", name="cpy3", env={"PYTHON_BASIC_REPL": "1"}
        )
        first = {}
        slow = "import time; time.sleep(1.5); print('@@', 'first')"
        t = threading.Thread(
            target=lambda: first.update(hold.ask(self.key, slow, timeout=10, marker="@@"))
        )
        t.start()
        time.sleep(0.3)  # the first ask is still running
        second = hold.ask(self.key, "print('@@', 'second')", timeout=10, marker="@@")
        t.join()
        self.assertEqual(first.get("marked"), ["first"], first)
        self.assertEqual(second["marked"], ["second"], second)

    def test_a_second_ask_that_cannot_wait_is_busy(self):
        self.start_holder(
            spawn=f"{sys.executable} -q -i", name="cpy4", env={"PYTHON_BASIC_REPL": "1"}
        )
        t = threading.Thread(target=lambda: hold.ask(self.key, "import time; time.sleep(2)"))
        t.start()
        time.sleep(0.3)
        with self.assertRaisesRegex(hold.HoldError, "busy"):
            hold.ask(self.key, "1 + 1", timeout=0.5)
        t.join()


@unittest.skipUnless(shutil.which("micropython") and sys.platform != "win32", "Linux MicroPython")
class MicroPythonReplTests(_HoldHome):
    def test_paste_and_exec_then_back_to_the_friendly_prompt(self):
        res = self.start_holder(spawn="micropython", name="mp")
        self.assertTrue(res["prompt"], res)
        code = "def f(n):\n    return n * 2\n\nprint('@@', f(21))\n"
        self.assertEqual(hold.ask(self.key, code, marker="@@")["marked"], ["42"])
        r = hold.raw_exec(self.key, "print(f(4))\n1/0")
        self.assertFalse(r["ok"])
        self.assertEqual(r["output"].strip(), "8")
        self.assertIn("ZeroDivisionError", r["error"])
        # Back at the friendly prompt afterwards.
        self.assertEqual(hold.ask(self.key, "print('@@', f(1))", marker="@@")["marked"], ["2"])


class SerialEndLinesTests(unittest.TestCase):
    """DTR and RTS never reach the bridge high before the port is open (mcuctl#229)."""

    def _open(self, vid, close=False):
        events = []

        class FakePort:
            is_open = False

            def __setattr__(self, name, value):
                if name in ("dtr", "rts"):
                    events.append((name, value, "open" if self.is_open else "closed"))
                object.__setattr__(self, name, value)

            def open(self):
                events.append(("open",))
                self.is_open = True

        fake_serial = mock.Mock(__version__="3.5")
        fake_serial.serial_for_url.return_value = FakePort()
        tools = mock.Mock()
        tools.grep.return_value = [mock.Mock(vid=vid)]
        with mock.patch.dict(
            sys.modules,
            {"serial": fake_serial, "serial.tools": mock.Mock(), "serial.tools.list_ports": tools},
        ):
            end = hold.SerialEnd({"port": "COM7"})
            if close:
                events.clear()
                end.s.close = lambda: events.append(("close",))
                end.close()
        return events

    def test_every_bridge_opens_with_both_lines_low(self):
        for vid in (0x1A86, 0x10C4, 0x0403, 0x303A, None):
            with self.subTest(vid=vid):
                events = self._open(vid)
                self.assertEqual(
                    events,
                    [
                        ("dtr", False, "closed"),
                        ("rts", False, "closed"),
                        ("open",),
                        ("dtr", True, "open"),
                        ("rts", True, "open"),
                    ],
                )

    def test_close_lowers_rts_then_dtr_first(self):
        # Closing with both high lets Windows clear DTR first; on an ESP32's
        # USB-Serial-JTAG port that is DTR low, RTS high: a reset
        # (omnipython-builds#904).
        events = self._open(0x303A, close=True)
        self.assertEqual(
            events,
            [("rts", False, "open"), ("dtr", False, "open"), ("close",)],
        )


if __name__ == "__main__":
    unittest.main()
