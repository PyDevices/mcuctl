# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""Finding boards over SSDP: the question, the answers, and which boards a
scan returns. No board or network required."""

from __future__ import annotations

import socket
import unittest
from unittest import mock

from mcuctl import ssdp


def _answer(name, location, st=ssdp.BOARD_TYPE, usn="uuid:1::x"):
    return (
        "HTTP/1.1 200 OK\r\nCACHE-CONTROL: max-age=180\r\nEXT:\r\n"
        f"LOCATION: {location}\r\nST: {st}\r\nUSN: {usn}\r\n"
        f"NAME.OMNIPYTHON.ORG: {name}\r\n\r\n"
    ).encode()


def _description(page):
    link = f"<presentationURL>{page}</presentationURL>" if page else ""
    return (
        '<?xml version="1.0"?><root xmlns="urn:schemas-upnp-org:device-1-0"><device>'
        f"<deviceType>{ssdp.BOARD_TYPE}</deviceType><friendlyName>b</friendlyName>{link}"
        "</device></root>"
    ).encode()


class FakeSocket:
    """Hands out queued datagrams, then times out; records what is sent."""

    inbox: list = []
    sent: list = []

    def __init__(self, *args):
        pass

    def connect(self, addr):
        pass

    def getsockname(self):
        return ("10.0.0.2", 50000)

    def bind(self, addr):
        self.bound = addr

    def setsockopt(self, *args):
        pass

    def settimeout(self, t):
        pass

    def sendto(self, data, addr):
        FakeSocket.sent.append((data, addr))

    def recvfrom(self, n):
        if FakeSocket.inbox:
            return FakeSocket.inbox.pop(0)
        raise socket.timeout()

    def close(self):
        pass


class Parsing(unittest.TestCase):
    def test_question(self):
        q = ssdp.build_search().decode()
        self.assertTrue(q.startswith("M-SEARCH * HTTP/1.1\r\n"))
        self.assertIn("ST: urn:omnipython-org:device:board:1\r\n", q)
        self.assertTrue(q.endswith("\r\n\r\n"))

    def test_answer(self):
        h = ssdp.parse_answer(_answer("kitchen", "http://10.0.0.5:8901/a.xml"))
        self.assertEqual(h["name.omnipython.org"], "kitchen")
        self.assertEqual(h["location"], "http://10.0.0.5:8901/a.xml")
        self.assertIsNone(ssdp.parse_answer(b"NOTIFY * HTTP/1.1\r\nNT: x\r\n\r\n"))
        self.assertIsNone(ssdp.parse_answer(b"\xff\xfe"))

    def test_page_and_device(self):
        self.assertEqual(ssdp.presentation_url(_description("http://10.0.0.5:8266/")), "http://10.0.0.5:8266/")
        self.assertIsNone(ssdp.presentation_url(_description(None)))
        self.assertEqual(ssdp.device_for("http://10.0.0.5:8266/"), "ws://10.0.0.5")
        self.assertEqual(ssdp.device_for("http://10.0.0.5:8300/"), "ws://10.0.0.5:8300")
        self.assertIsNone(ssdp.device_for("not a url"))


class Scan(unittest.TestCase):
    def setUp(self):
        FakeSocket.sent = []
        patcher = mock.patch.object(ssdp.socket, "socket", FakeSocket)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_boards_with_webrepl_on(self):
        FakeSocket.inbox = [
            (_answer("kitchen", "http://10.0.0.5:8901/k.xml", usn="uuid:k::b"), ("10.0.0.5", 1900)),
            (_answer("kitchen", "http://10.0.0.5:8901/k.xml", usn="uuid:k::b"), ("10.0.0.5", 1900)),
            (_answer("attic", "http://10.0.0.6:8901/a.xml", usn="uuid:a::b"), ("10.0.0.6", 1900)),
            (_answer("quiet", "http://10.0.0.7:8901/q.xml", usn="uuid:q::b"), ("10.0.0.7", 1900)),
            (_answer("tv", "http://10.0.0.8/d.xml", st="roku:ecp", usn="uuid:t"), ("10.0.0.8", 1900)),
        ]
        pages = {
            "http://10.0.0.5:8901/k.xml": _description("http://10.0.0.5:8266/"),
            "http://10.0.0.6:8901/a.xml": _description("http://10.0.0.6:8266/"),
            "http://10.0.0.7:8901/q.xml": _description(None),
        }
        boards = ssdp.scan(0.2, fetch=lambda url, timeout: pages[url])
        self.assertEqual(
            [(b["name"], b["device"]) for b in boards],
            [("attic", "ws://10.0.0.6"), ("kitchen", "ws://10.0.0.5")],
            "each board once, by name; one without a page and other devices left out",
        )
        self.assertTrue(FakeSocket.sent and all(to == (ssdp.GROUP, ssdp.PORT) for _, to in FakeSocket.sent))

    def test_a_description_that_fails_is_left_out(self):
        FakeSocket.inbox = [(_answer("gone", "http://10.0.0.9:8901/g.xml"), ("10.0.0.9", 1900))]

        def fetch(url, timeout):
            raise OSError("connection refused")

        self.assertEqual(ssdp.scan(0.2, fetch=fetch), [])


if __name__ == "__main__":
    unittest.main()
