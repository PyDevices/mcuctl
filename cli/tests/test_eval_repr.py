# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""`eval` returns what the board printed when it isn't a Python literal.

A board's ``os.uname()`` prints as ``(sysname='...', ...)``, which is not a
literal, so ``eval`` used to fail with a SyntaxError on the host.
"""

from __future__ import annotations

import unittest

from mcuctl import sidecar

UNAME = (
    "(sysname='mimxrt', nodename='mimxrt', release='1.25.0', "
    "version='v1.25.0', machine='Arduino Giga R1 with STM32H747')"
)


class BoardError(Exception):
    pass


class Transport:
    in_raw_repl = True

    def __init__(self, reply=b"", error=None):
        self.reply = reply
        self.error = error
        self.sent = []

    def exec(self, code, data_consumer=None):
        self.sent.append(code)
        if self.error:
            raise self.error
        return self.reply


class Session(sidecar.Session):
    def __init__(self, transport):
        super().__init__()
        self.transport = transport

    def _enter_raw(self, soft_reset=False):
        pass


def evaluate(reply, expr="x", error=None):
    return Session(Transport(reply, error)).eval(expr)


class EvalReprTests(unittest.TestCase):
    def test_a_literal_comes_back_normalised(self):
        self.assertEqual(evaluate(b"[1, 2,  3]\r\n"), {"value": "[1, 2, 3]"})
        self.assertEqual(evaluate(b"'hi'\r\n"), {"value": "'hi'"})

    def test_uname_style_named_tuple_comes_back_as_the_boards_text(self):
        self.assertEqual(evaluate((UNAME + "\r\n").encode(), "os.uname()"), {"value": UNAME})

    def test_other_non_literal_reprs_come_back_as_text(self):
        for text in ("<function f at 0x20001234>", "bytearray(b'ab')", "<class 'int'>"):
            with self.subTest(text=text):
                self.assertEqual(evaluate((text + "\r\n").encode()), {"value": text})

    def test_the_expression_is_sent_inside_repr(self):
        t = Transport(b"1\r\n")
        Session(t).eval("os.uname()")
        self.assertEqual(t.sent, ["print(repr(os.uname()))"])

    def test_a_board_exception_still_raises(self):
        with self.assertRaises(BoardError):
            evaluate(b"", "nope", error=BoardError("NameError: name 'nope' isn't defined"))


if __name__ == "__main__":
    unittest.main()
