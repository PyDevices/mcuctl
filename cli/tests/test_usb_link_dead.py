# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""A native-USB port that stopped taking data is told apart from a quiet script (no board required)."""

from __future__ import annotations

import unittest

from mcuctl import sidecar



class FakeSerial:
    def __init__(self, takes: bool, queued: int = 0) -> None:
        self.takes = takes
        self.out_waiting = queued
        self.written = b""

    def write(self, data: bytes) -> int:
        self.written += data
        if not self.takes:
            self.out_waiting += len(data)
        return len(data)


class UsbLinkDeadTests(unittest.TestCase):
    def test_a_port_that_takes_the_byte_is_alive(self):
        s = FakeSerial(takes=True)
        self.assertFalse(sidecar.usb_link_dead(s, wait=0.2))
        self.assertEqual(s.written, b"\x00")

    def test_a_port_that_keeps_the_byte_queued_is_dead(self):
        self.assertTrue(sidecar.usb_link_dead(FakeSerial(takes=False), wait=0.2))

    def test_bytes_already_stuck_mean_dead_without_writing(self):
        s = FakeSerial(takes=True, queued=3)
        self.assertTrue(sidecar.usb_link_dead(s, wait=0.2))
        self.assertEqual(s.written, b"")

    def test_message_names_the_reset_over_webrepl(self):
        msg = sidecar.usb_link_dead_message("timeout", "COM36", "ws://192.168.1.133")
        self.assertIn("mcuctl hard-reset -d ws://192.168.1.133", msg)
        self.assertIn("COM36", msg)

    def test_it_is_a_follow_timeout(self):
        self.assertTrue(issubclass(sidecar.UsbLinkDeadError, sidecar.FollowTimeoutError))


if __name__ == "__main__":
    unittest.main()
