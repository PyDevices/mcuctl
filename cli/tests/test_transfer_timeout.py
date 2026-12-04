# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""A transfer's writes and hashes wait longer than mpremote's 10 s (mcuctl#304)."""

from __future__ import annotations

import unittest

from mcuctl.sidecar import TRANSFER_EXEC_TIMEOUT_SECS, _patient_exec


class FakeTransport:
    def __init__(self):
        self.seen = []

    def exec_raw(self, command, timeout=10, data_consumer=None):
        self.seen.append(timeout)
        return b"", b""

    def exec(self, command):
        return self.exec_raw(command)[0]


class PatientExecTests(unittest.TestCase):
    def test_exec_waits_longer_inside_and_restores_after(self):
        t = FakeTransport()
        with _patient_exec(t):
            t.exec("w(b'x')")
        t.exec("after")
        self.assertEqual(t.seen, [TRANSFER_EXEC_TIMEOUT_SECS, 10])
        self.assertNotIn("exec_raw", vars(t))

    def test_explicit_timeout_still_wins(self):
        t = FakeTransport()
        with _patient_exec(t):
            t.exec_raw("x", timeout=3)
        self.assertEqual(t.seen, [3])

    def test_restores_after_an_error(self):
        t = FakeTransport()
        with self.assertRaises(RuntimeError), _patient_exec(t):
            raise RuntimeError("boom")
        self.assertNotIn("exec_raw", vars(t))


if __name__ == "__main__":
    unittest.main()
