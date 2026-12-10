# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""An exec whose link drops after the code was sent isn't sent again (mcuctl#322).

``machine.reset()`` over WebREPL closes the link without a reply. The session
used to reclaim the link and run the code once more, which reset the board a
second time while its program was starting.
"""

from __future__ import annotations

import unittest

from mcuctl import sidecar

LOST = "ws://board:8266: no data for 20 s; port is closed (WebREPL connection stalled)"


class Transport:
    in_raw_repl = True

    def __init__(self, log):
        self.log = log

    def exec_raw(self, code, timeout=None, data_consumer=None):
        self.log.append(code)
        raise RuntimeError(LOST)


class Session(sidecar.Session):
    def __init__(self, fail_entering=False):
        super().__init__()
        self.sent = []
        self.reclaims = 0
        self.fail_entering = fail_entering
        self.transport = Transport(self.sent)

    def _enter_raw(self, soft_reset=False):
        if self.fail_entering:
            self.fail_entering = False
            raise RuntimeError(LOST)

    def _release_dead_transport(self, reason):
        pass

    def _reclaim_session(self, clean=False):
        self.reclaims += 1
        def exec_raw(code, timeout=None, data_consumer=None):
            self.sent.append(code)
            data_consumer(b"ok\x04")
            return b"", b""

        self.transport.exec_raw = exec_raw


class ExecIsSentOnce(unittest.TestCase):
    def test_a_link_lost_after_sending_is_reported_not_resent(self):
        s = Session()
        with self.assertRaises(RuntimeError) as caught:
            s.exec("import machine; machine.reset()")
        self.assertEqual(s.sent, ["import machine; machine.reset()"])
        self.assertEqual(s.reclaims, 0)
        self.assertIn("it was not sent again", str(caught.exception))

    def test_a_link_lost_before_sending_is_reclaimed_and_the_code_sent(self):
        s = Session(fail_entering=True)
        self.assertEqual(s.exec("print(1)")["output"], "ok")
        self.assertEqual(s.sent, ["print(1)"])
        self.assertEqual(s.reclaims, 1)


if __name__ == "__main__":
    unittest.main()
