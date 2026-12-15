# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""A board that floods output forever must not hold connect indefinitely (mcuctl#193).

mpremote's timeouts run between bytes, so continuous output defeats them.
No board required: a fake transport streams forever.
"""

from __future__ import annotations

import os
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest import mock

from mcuctl import rawpaste, sidecar


class FloodingSerial:
    """Always has a byte to give, like a Timer printing every few ms."""

    def __init__(self):
        self.writes = []
        self.dtr = False

    def inWaiting(self):
        return 64

    def read(self, n=1):
        time.sleep(0.001)
        return b"tick tick tick\r\n"[:n] if n < 16 else b"tick tick tick\r\n"

    def write(self, data):
        self.writes.append(data)
        return len(data)

    def close(self):
        pass


class FloodingTransport:
    def __init__(self):
        self.serial = FloodingSerial()
        self.in_raw_repl = False
        self.closed = False

    def enter_raw_repl(self, soft_reset=True, timeout_overall=10.0):
        # mpremote's read_until: restarts its per-byte timer on every byte.
        while True:
            self.serial.read(1)

    def close(self):
        self.closed = True


class PromptlessSerial:
    """Sends optional boot output and one reply without a REPL prompt."""

    def __init__(self, boot: bytes = b"", reply: bytes = b"") -> None:
        self.pending = boot
        self.reply = reply
        self.closed = False

    def inWaiting(self) -> int:
        return len(self.pending)

    def read(self, size: int = 1) -> bytes:
        data = self.pending[:size]
        self.pending = self.pending[size:]
        return data

    def write(self, data: bytes) -> int:
        if b"\x01" in data:
            self.pending += self.reply
            self.reply = b""
        return len(data)

    def close(self) -> None:
        self.closed = True


class ConnectConsoleTests(unittest.TestCase):
    def _failed_connect(self, *ports: PromptlessSerial) -> str:
        session = sidecar.Session()
        cls = rawpaste._transport_class()
        transports = []
        for port in ports:
            transport = cls.__new__(cls)
            transport.serial = port
            transport.in_raw_repl = False
            transports.append(transport)

        now = 0.0

        def advance(seconds: float) -> None:
            nonlocal now
            now += seconds

        with (
            mock.patch.dict(os.environ, {"MCUCTL_CONNECT_DEADLINE": "45"}),
            mock.patch.object(session, "_open_transport", side_effect=transports),
            mock.patch("time.monotonic", side_effect=lambda: now),
            mock.patch("time.sleep", side_effect=advance),
            redirect_stdout(StringIO()),
            self.assertRaises(RuntimeError) as error,
        ):
            session.connect("COM99", attempts=len(ports))
        self.assertTrue(all(port.closed for port in ports))
        self.assertIsNone(session.transport)
        return str(error.exception)

    def test_timeout_shows_the_last_2_kib_even_if_the_retry_is_silent(self):
        boot = b"old boot output\r\n" + b"x" * 2048 + b"booting\r\n"
        reply = b"startup crashed: \xff"
        message = self._failed_connect(PromptlessSerial(boot, reply), PromptlessSerial())
        self.assertIn("could not enter raw repl", message)
        self.assertIn((boot + reply)[-2048:].decode("utf-8", "replace"), message)
        self.assertNotIn("old boot output", message)

    def test_timeout_says_when_the_board_sent_nothing(self):
        message = self._failed_connect(PromptlessSerial())
        self.assertIn("could not enter raw repl", message)
        self.assertIn("No console output received", message)


class ConnectDeadlineTests(unittest.TestCase):
    def test_endless_flood_ends_with_a_reset_button_message(self):
        s = sidecar.Session()
        t = FloodingTransport()
        started = time.monotonic()
        with mock.patch.dict(os.environ, {"MCUCTL_CONNECT_DEADLINE": "1.5"}), \
                mock.patch.object(s, "_open_transport", return_value=t), \
                mock.patch.object(s, "_serial_peek", return_value=b""), \
                self.assertRaises(RuntimeError) as cm:
            s.connect("COM99", attempts=3)
        took = time.monotonic() - started
        msg = str(cm.exception)
        self.assertIn("RESET button", msg)
        self.assertIn("kept sending output", msg)
        self.assertIn("tick tick tick", msg)
        self.assertLess(took, 6)
        self.assertTrue(t.closed)
        self.assertIsNone(s.transport)

    def test_flood_inside_our_read_ahead_transport_is_cut_off(self):
        # The real transport reads through ReadAheadSerial.read_until, which
        # checks timeout_overall only while idle, so a flood stays inside it.
        s = sidecar.Session()
        cls = rawpaste._transport_class()
        t = cls.__new__(cls)
        t.in_raw_repl = False
        t.use_raw_paste = True
        t.device_name = "COM99"
        t.mounted = False
        t.is_pty = False
        t.paced = None
        t.serial = FloodingSerial()
        started = time.monotonic()
        with mock.patch.dict(os.environ, {"MCUCTL_CONNECT_DEADLINE": "1.5"}), \
                mock.patch.object(s, "_open_transport", return_value=t), \
                mock.patch.object(s, "_serial_peek", return_value=b""), \
                self.assertRaises(RuntimeError) as cm:
            s.connect("COM99", attempts=3)
        self.assertIn("RESET button", str(cm.exception))
        self.assertLess(time.monotonic() - started, 8)

    def test_the_port_is_unwrapped_after_a_good_connect(self):
        s = sidecar.Session()
        t = FloodingTransport()
        raw = t.serial
        with mock.patch.object(s, "_open_transport", return_value=t), \
                mock.patch.object(s, "_probe_micropython", return_value=None):
            s.connect("COM99", attempts=1)
        self.assertIs(t.serial, raw)


if __name__ == "__main__":
    unittest.main()
