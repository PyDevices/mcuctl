# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""A boot.py that doesn't end must not keep exec and eval from the board (mcuctl#262).

No board required: a fake transport answers the soft reset the way a board
stuck in boot.py does, and the raw REPL only after Ctrl-C.
"""

from __future__ import annotations

import unittest


class StuckBootSerial:
    def __init__(self):
        self.writes = []

    def inWaiting(self):
        return 0

    def read(self, n=1):
        return b""

    def write(self, data):
        self.writes.append(data)
        return len(data)


class StuckBootTransport:
    device_name = "COM9"

    def __init__(self):
        self.serial = StuckBootSerial()
        self.in_raw_repl = True
        self.calls = []

    def exit_raw_repl(self):
        self.in_raw_repl = False

    def enter_raw_repl(self, soft_reset=True, timeout_overall=10.0):
        self.calls.append(soft_reset)
        if soft_reset:
            raise RuntimeError("could not enter raw repl")
        self.in_raw_repl = True


class BootRerunTests(unittest.TestCase):
    def test_soft_reset_that_never_ends_falls_back_to_interrupt(self):
        from mcuctl import sidecar

        s = sidecar.Session()
        s.interpreter = "micropython"
        t = StuckBootTransport()
        s._detect_interpreter = lambda _t: "micropython"
        s._finish_clean_after_raw(t)
        self.assertEqual(t.calls, [True, False])
        self.assertIn(b"\x03", t.serial.writes)
        self.assertIn("boot.py", s.boot_warning)

    def test_a_clean_soft_reset_leaves_no_warning(self):
        from mcuctl import sidecar

        s = sidecar.Session()
        t = StuckBootTransport()
        t.enter_raw_repl = lambda soft_reset=True, timeout_overall=10.0: None
        s._detect_interpreter = lambda _t: "micropython"
        s._finish_clean_after_raw(t)
        self.assertIsNone(s.boot_warning)


if __name__ == "__main__":
    unittest.main()
