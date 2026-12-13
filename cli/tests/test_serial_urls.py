# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""Serial URLs (socket:// and rfc2217://) across firmware, CLI, and sidecar."""

import argparse
import sys
import unittest
from unittest import mock

from mcuctl import cli, firmware, sidecar


def _ns(device="", before="", after="", esptool=None):
    return argparse.Namespace(device=device, before=before, after=after, esptool=esptool)


class SerialUrlTests(unittest.TestCase):
    def test_is_serial_and_socket_url(self):
        self.assertTrue(firmware.is_socket_url("socket://127.0.0.1:5555"))
        self.assertTrue(firmware.is_socket_url("SOCKET://localhost:5555"))
        self.assertFalse(firmware.is_socket_url("rfc2217://127.0.0.1:2217"))
        self.assertTrue(firmware.is_serial_url("socket://127.0.0.1:5555"))
        self.assertTrue(firmware.is_serial_url("rfc2217://127.0.0.1:2217"))
        self.assertFalse(firmware.is_serial_url("COM7"))
        self.assertFalse(firmware.is_serial_url("/dev/ttyUSB0"))

    def test_wsl_esptool_keeps_serial_urls_on_linux(self):
        with mock.patch.object(firmware, "HOST", "wsl"):
            for dev in (
                "socket://127.0.0.1:5555",
                "rfc2217://127.0.0.1:2217",
                "emu://default",
            ):
                self.assertFalse(firmware._windows_esptool(dev), dev)
                self.assertFalse(firmware._esptool_cmd(_ns(dev))[0].endswith("python.exe"), dev)

    def test_wsl_resolve_python_keeps_serial_urls_on_linux(self):
        for dev in ("socket://127.0.0.1:5555", "rfc2217://127.0.0.1:2217", "emu://default"):
            self.assertTrue(cli._is_linux_device(dev), dev)

    def test_flash_reset_modes_for_socket_and_rfc2217(self):
        self.assertEqual(
            firmware._flash_reset_modes(_ns("socket://127.0.0.1:5555"), False),
            ("no-reset", "no-reset"),
        )
        self.assertEqual(
            firmware._flash_reset_modes(
                _ns("socket://127.0.0.1:5555", before="default-reset", after="hard-reset"),
                False,
            ),
            ("default-reset", "hard-reset"),
        )
        self.assertEqual(
            firmware._flash_reset_modes(_ns("rfc2217://127.0.0.1:2217"), False),
            ("default-reset", "hard-reset"),
        )

    def test_detect_probe_args_for_socket_url(self):
        self.assertEqual(
            firmware._detect_probe_args(False, socket_url=True),
            ["--before", "no-reset", "--after", "no-reset"],
        )
        self.assertEqual(
            firmware._detect_probe_args(False, socket_url=False),
            ["--before", "default-reset", "--after", "hard-reset"],
        )

    def test_port_usb_id_skips_enumeration_for_serial_urls(self):
        with mock.patch.object(firmware, "_esptool_cmd") as cmd:
            self.assertIsNone(firmware._port_usb_id(_ns("socket://127.0.0.1:5555")))
            self.assertIsNone(firmware._port_usb_id(_ns("rfc2217://127.0.0.1:2217")))
            cmd.assert_not_called()

    def test_sidecar_port_helpers_skip_urls(self):
        self.assertFalse(sidecar.port_is_uart_bridge("socket://127.0.0.1:5555"))
        self.assertFalse(sidecar.port_is_native_cdc("socket://127.0.0.1:5555"))
        self.assertFalse(sidecar.port_can_be_esp_download("socket://127.0.0.1:5555"))
        self.assertTrue(sidecar.port_can_be_esp_download("rfc2217://127.0.0.1:2217"))

    def test_ptable_accepts_short_d_flag(self):
        parser = cli.build_parser()
        ns = parser.parse_args(["firmware", "ptable", "fw.bin", "-d", "socket://127.0.0.1:5555"])
        self.assertEqual(ns.device, "socket://127.0.0.1:5555")
        self.assertEqual(ns.image, "fw.bin")


if __name__ == "__main__":
    unittest.main()
