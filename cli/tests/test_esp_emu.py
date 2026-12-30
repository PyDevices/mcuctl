# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""Unit tests for ESP32 hardware emulation (emu_install, emu_detect, emu_fat32, emu_display, esp_emu)."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import socket
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import types
import unittest
import urllib.error
import urllib.request
import zlib
from contextlib import redirect_stdout
from pathlib import Path
from typing import Optional
from unittest import mock

from mcuctl import cli, emu_detect, emu_display, emu_fat32, emu_install, esp_emu, firmware, sim


def _fake_esp_header(chip_id: int, flash_size_code: int = 4) -> bytes:
    """Build a minimal 24-byte ESP32 extended image header."""
    hdr = bytearray(24)
    hdr[0] = 0xE9
    hdr[1] = 1
    hdr[2] = 2  # DIO
    hdr[3] = (flash_size_code & 0x0F) << 4
    struct.pack_into("<H", hdr, 12, chip_id)
    return bytes(hdr)


def _fake_app(chip_id: int, payload: bytes = b"", elf: bytes = b"") -> bytes:
    """Build a one-segment app image whose descriptor records the SHA-256 of ``elf``."""
    hdr = bytearray(_fake_esp_header(chip_id))
    hdr[1] = 1
    desc = bytearray(256)
    desc[0:4] = b"\x32\x54\xcd\xab"
    desc[144:176] = hashlib.sha256(elf).digest() if elf else bytes(32)
    body = bytes(desc) + payload
    image = bytes(hdr) + struct.pack("<II", 0x3C000020, len(body)) + body
    return image + bytes(16 - len(image) % 16)


def _fake_firmware(chip_id: int, payload: bytes = b"", elf: bytes = b"") -> bytes:
    """Build a raw flash image: bootloader header, partition table and a factory app at 0x10000."""
    off = int(firmware.esp32_flash_offset_for_family(firmware._MCU_BY_IMAGE_CHIP_ID[chip_id]), 16)
    buf = bytearray(b"\xff" * (0x10000 - off))
    buf[0:24] = _fake_esp_header(chip_id)
    pt_at = 0x8000 - off
    buf[pt_at : pt_at + 32] = _fake_partition_entry(0, 0, 0x10000, 0x600000, "factory")
    return bytes(buf) + _fake_app(chip_id, payload, elf)


def _fake_partition_entry(ptype: int, subtype: int, offset: int, size: int, name: str) -> bytes:
    b = bytearray(32)
    b[0:2] = b"\xaa\x50"
    b[2] = ptype
    b[3] = subtype
    struct.pack_into("<II", b, 4, offset, size)
    enc = name.encode("ascii")[:16]
    b[12 : 12 + len(enc)] = enc
    return bytes(b)


def _fake_littlefs(files: dict[str, bytes]) -> bytes:
    """Build a LittleFS v2 image holding small ``files`` inline in its root."""
    ops = [(0x0FF, 0, b"littlefs"), (0x201, 0, struct.pack("<6I", 0x20001, 4096, 2, 255, 1 << 20, 1022))]
    for i, (name, data) in enumerate(files.items(), 1):
        ops += [(0x001, i, name.encode()), (0x201, i, data)]
    block, prev = bytearray(struct.pack("<I", 1)), 0xFFFFFFFF
    for kind, ident, data in [*ops, (0x500, 0x3FF, bytes(4))]:
        tag = kind << 20 | ident << 10 | len(data)
        block += struct.pack(">I", tag ^ prev) + data
        prev = tag
    return bytes(block).ljust(8192, b"\xff")


class EmuInstallTests(unittest.TestCase):
    def test_platform_targets(self):
        self.assertEqual(emu_install.native_emu_target("Linux", "x86_64"), "x86_64-unknown-linux-gnu")
        self.assertEqual(emu_install.native_emu_target("Linux", "aarch64"), "aarch64-unknown-linux-gnu")
        self.assertEqual(emu_install.native_emu_target("Darwin", "arm64"), "aarch64-apple-darwin")
        self.assertIsNone(emu_install.native_emu_target("Darwin", "x86_64"))
        self.assertIsNone(emu_install.native_emu_target("Windows", "AMD64"))

        self.assertEqual(
            emu_install.relay_target("Windows", "AMD64"), ("x86_64-pc-windows-gnu", "zip")
        )
        self.assertEqual(
            emu_install.relay_target("Darwin", "x86_64"), ("x86_64-apple-darwin", "tar.gz")
        )
        self.assertEqual(
            emu_install.relay_target("Linux", "x86_64"), ("x86_64-unknown-linux-gnu", "tar.gz")
        )

    def test_parse_sha256sums_and_safe_tar_rejects_traversal(self):
        digest = "a" * 64
        parsed = emu_install._parse_sha256sums(f"# comment\n{digest}  *esp-emu-1.5.0.tar.gz\n")
        self.assertEqual(parsed["esp-emu-1.5.0.tar.gz"], digest)

        with tempfile.TemporaryDirectory() as td:
            tar_path = Path(td) / "evil.tar.gz"
            with tarfile.open(tar_path, "w:gz") as tf:
                info = tarfile.TarInfo("../escape.txt")
                data = b"nope"
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            with self.assertRaises(emu_install.InstallError):
                emu_install._safe_extract_tar(tar_path, Path(td) / "out")

    def test_download_verifies_sha256(self):
        payload = b"hello esp-emu archive"
        good_sha = hashlib.sha256(payload).hexdigest()
        bad_sha = "0" * 64

        class _FakeResp:
            headers = {"Content-Length": str(len(payload))}

            def __init__(self) -> None:
                self._bio = io.BytesIO(payload)

            def read(self, n: int = -1) -> bytes:
                return self._bio.read(n)

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "a.tar.gz"
            with mock.patch.object(emu_install, "_http_open", return_value=_FakeResp()):
                got = emu_install._download_file("https://example/a.tar.gz", dest, good_sha)
                self.assertEqual(got, good_sha)
            with (
                mock.patch.object(emu_install, "_http_open", return_value=_FakeResp()),
                self.assertRaises(emu_install.InstallError),
            ):
                emu_install._download_file("https://example/a.tar.gz", dest, bad_sha)

    @unittest.skipIf(os.name == "nt", "uses a shell script as the stand-in binary")
    def test_install_replaces_a_binary_that_will_not_run(self):
        with tempfile.TemporaryDirectory() as td:
            exe = Path(td) / "bin" / "esp-emu"
            exe.parent.mkdir()
            exe.write_bytes(b"\x7fELF truncated download")
            exe.chmod(0o755)
            archive = io.BytesIO()
            script = b"#!/bin/sh\necho esp-emu 1.5.0\n"
            with tarfile.open(fileobj=archive, mode="w:gz") as tf:
                info = tarfile.TarInfo("esp-emu-1.5.0/esp-emu")
                info.size, info.mode = len(script), 0o755
                tf.addfile(info, io.BytesIO(script))

            def fake_open(url, timeout=0.0):
                if url.endswith("SHA256SUMS"):
                    name = "esp-emu-1.5.0-x86_64-unknown-linux-gnu.tar.gz"
                    body = f"{hashlib.sha256(archive.getvalue()).hexdigest()}  {name}\n".encode()
                else:
                    body = archive.getvalue()
                resp = io.BytesIO(body)
                resp.headers = {"Content-Length": str(len(body))}
                return resp

            with (
                mock.patch.dict(os.environ, {"MCUCTL_EMU_DIR": td, "MCUCTL_ESP_EMU": ""}),
                mock.patch.object(
                    emu_install, "native_emu_target", return_value="x86_64-unknown-linux-gnu"
                ),
                mock.patch.object(emu_install, "resolve_latest_version", return_value="1.5.0"),
                mock.patch.object(emu_install, "_http_open", side_effect=fake_open),
            ):
                self.assertFalse(emu_install.status()["espEmu"]["installed"])
                res = emu_install.ensure_installed(["esp-emu"])
            self.assertEqual(res["actions"], ["installed esp-emu 1.5.0"])
            self.assertTrue(res["espEmu"]["installed"])
            self.assertEqual(res["espEmu"]["version"], "1.5.0")

    def test_missing_override_binary_is_an_error_not_a_silent_fallback(self):
        env = mock.patch.dict(os.environ, {"MCUCTL_ESP_EMU": "/nope/esp-emu"})
        with env, self.assertRaisesRegex(emu_install.InstallError, "MCUCTL_ESP_EMU"):
            emu_install.find_esp_emu()
        env = mock.patch.dict(os.environ, {"MCUCTL_ESP_EMU_RELAY": "/nope/relay"})
        with env, self.assertRaisesRegex(emu_install.InstallError, "MCUCTL_ESP_EMU_RELAY"):
            emu_install.find_esp_emu_relay()
        with tempfile.TemporaryDirectory() as td:
            broken = Path(td) / "esp-emu"
            broken.write_bytes(b"not a program")
            env = {"MCUCTL_EMU_DIR": td, "MCUCTL_ESP_EMU": str(broken)}
            with (
                mock.patch.dict(os.environ, env),
                mock.patch.object(emu_install, "native_emu_supported", return_value=True),
                self.assertRaisesRegex(emu_install.InstallError, "does not run"),
            ):
                emu_install.ensure_installed(["esp-emu"])

    def test_install_refuses_a_download_it_cannot_verify(self):
        archive = io.BytesIO()
        script = b"#!/bin/sh\necho esp-emu 1.5.0\n"
        with tarfile.open(fileobj=archive, mode="w:gz") as tf:
            info = tarfile.TarInfo("esp-emu-1.5.0/esp-emu")
            info.size, info.mode = len(script), 0o755
            tf.addfile(info, io.BytesIO(script))

        for sums in (None, b"# no digest for this platform\n"):
            with self.subTest(sums=sums), tempfile.TemporaryDirectory() as td:

                def fake_open(url, timeout=0.0, sums=sums):
                    if url.endswith("SHA256SUMS"):
                        if sums is None:
                            raise urllib.error.URLError("timed out")
                        return io.BytesIO(sums)
                    resp = io.BytesIO(archive.getvalue())
                    resp.headers = {"Content-Length": str(len(archive.getvalue()))}
                    return resp

                with (
                    mock.patch.dict(os.environ, {"MCUCTL_EMU_DIR": td, "MCUCTL_ESP_EMU": ""}),
                    mock.patch.object(
                        emu_install, "native_emu_target", return_value="x86_64-unknown-linux-gnu"
                    ),
                    mock.patch.object(emu_install, "_http_open", side_effect=fake_open),
                    self.assertRaisesRegex(emu_install.InstallError, "SHA256SUMS"),
                ):
                    emu_install.ensure_installed(["esp-emu"], version="1.5.0", force=True)
                self.assertFalse((Path(td) / "bin" / "esp-emu").exists())


class EmuFat32Tests(unittest.TestCase):
    def test_builds_valid_fat32_with_lfn_and_subdirs(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "sd"
            (src / "models").mkdir(parents=True)
            (src / "HELLO.TXT").write_bytes(b"short 8.3 file")
            (src / "models" / "yolo11n_coco.espdl").write_bytes(b"A" * 4096)
            (src / "models" / "empty.bin").write_bytes(b"")

            img = Path(td) / "sd.img"
            info = emu_fat32.build_fat32_image(img, src, min_mb=36)
            self.assertEqual(info["files"], 3)
            self.assertEqual(info["dirs"], 1)
            self.assertGreaterEqual(info["clusters"], emu_fat32.MIN_FAT32_CLUSTERS)
            self.assertEqual(img.stat().st_size, info["bytes"])
            self.assertEqual(info["bytes"] % emu_fat32.ALIGN_BYTES, 0)

            raw = img.read_bytes()
            # Boot sector signature + FAT32 string
            self.assertEqual(raw[510:512], b"\x55\xaa")
            self.assertEqual(raw[82:90], b"FAT32   ")
            # Backup boot sector matches sector 0
            self.assertEqual(raw[6 * 512 : 7 * 512], raw[:512])
            # FSInfo signatures
            self.assertEqual(struct.unpack_from("<I", raw, 512)[0], 0x41615252)
            self.assertEqual(struct.unpack_from("<I", raw, 512 + 484)[0], 0x61417272)
            self.assertEqual(struct.unpack_from("<I", raw, 512 + 508)[0], 0xAA550000)
            # The root folder starts with the label the boot sector names
            fat_bytes = struct.unpack_from("<I", raw, 36)[0] * 512
            root = 32 * 512 + 2 * fat_bytes
            self.assertEqual(raw[root : root + 12], raw[71:82] + b"\x08")
            # LFN UTF-16LE fragment present
            self.assertIn("yolo11n_co".encode("utf-16le")[:10], raw)


class EmuDetectTests(unittest.TestCase):
    def test_detects_browser_display_in_source_and_bytecode(self):
        for name in ("HttpDisplay", "RemoteDisplay"):
            with self.subTest(name=name):
                source = emu_detect.DetectedConfig("fw.bin", "esp32p4", 0x2000, False, 8 << 20)
                bytecode = emu_detect.DetectedConfig("fw.bin", "esp32p4", 0x2000, False, 8 << 20)
                emu_detect.scan_python_sources({"/board_config.py": f"display_drv = {name}(480, 320)"}, source)
                emu_detect._scan_mpy_bytes("/board_config.mpy", name.encode(), bytecode)
                self.assertEqual(source.display_kind, "remote")
                self.assertEqual(bytecode.display_kind, "remote")

    def test_detects_all_supported_chips_raw_and_padded(self):
        chip_ids = {v: k for k, v in firmware._MCU_BY_IMAGE_CHIP_ID.items()}
        with tempfile.TemporaryDirectory() as td:
            for chip in sorted(emu_detect.SUPPORTED_CHIPS):
                off = int(firmware.esp32_flash_offset_for_family(chip), 16)
                # Raw flashable .bin (bootloader at byte 0)
                raw_bin = Path(td) / f"{chip}_raw.bin"
                buf = bytearray(0x10000)
                buf[0:24] = _fake_esp_header(chip_ids[chip], flash_size_code=3)  # 8MB
                pt_at = 0x8000 - off
                buf[pt_at : pt_at + 32] = _fake_partition_entry(0, 0, 0x10000, 0x200000, "factory")
                buf = buf[: 0x10000 - off] + _fake_app(chip_ids[chip])
                raw_bin.write_bytes(buf)

                det = emu_detect.inspect_firmware(raw_bin)
                self.assertEqual(det.chip, chip)
                self.assertEqual(det.bootloader_offset, off)
                self.assertEqual(det.needs_padding, off > 0)
                self.assertEqual(det.flash_size_bytes, 8 * 1024 * 1024)

                # Whole-flash padded image (0xFF before bootloader offset)
                if off > 0:
                    pad_bin = Path(td) / f"{chip}_padded.bin"
                    pbuf = bytearray(b"\xff" * off) + buf
                    pad_bin.write_bytes(pbuf)
                    det2 = emu_detect.inspect_firmware(pad_bin)
                    self.assertEqual(det2.chip, chip)
                    self.assertFalse(det2.needs_padding)

    def test_sibling_elf_and_cosim_board_detected_without_confusing_mp_board_json(self):
        chip_ids = {v: k for k, v in firmware._MCU_BY_IMAGE_CHIP_ID.items()}
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            fw = d / "app.bin"
            fw.write_bytes(_fake_esp_header(chip_ids["esp32c6"], flash_size_code=2) + b"\xff" * 0x9000)
            elf = d / "app.elf"
            elf.write_bytes(b"\x7fELFdummy")
            # MicroPython build board.json (no "parts") must NOT be treated as --cosim-board
            (d / "board.json").write_text(json.dumps({"mcu": "esp32c6", "deploy": []}), "utf-8")
            det = emu_detect.inspect_firmware(fw)
            self.assertEqual(det.elf_path, str(elf.resolve()))
            self.assertIsNone(det.cosim_board_path)

            # A real cosim board.json (with "parts") IS picked up
            cosim = d / "app.board.json"
            cosim.write_text(json.dumps({"parts": {"btn": {"module": "pushbutton.wasm"}}}), "utf-8")
            det2 = emu_detect.inspect_firmware(fw)
            self.assertEqual(det2.cosim_board_path, str(cosim.resolve()))

    def test_images_that_cannot_boot_are_refused(self):
        chip_ids = {v: k for k, v in firmware._MCU_BY_IMAGE_CHIP_ID.items()}
        for chip in ("esp32s3", "esp32", "esp32p4"):
            good = _fake_firmware(chip_ids[chip], b"x" * 40000)
            app_at = 0x10000 - int(firmware.esp32_flash_offset_for_family(chip), 16)
            cases = {
                "before the partition table": (good[:0x3000], "before the end of the partition table"),
                "before the app": (good[:app_at], "no app at 0x10000"),
                "inside the app": (good[:-30000], r"app at 0x10000 needs \d+ more bytes"),
                "an app on its own": (good[app_at:], "app image on its own"),
            }
            with tempfile.TemporaryDirectory() as td:
                fw = Path(td) / "fw.bin"
                fw.write_bytes(good)
                self.assertEqual(emu_detect.inspect_firmware(fw).chip, chip)
                for label, (blob, message) in cases.items():
                    with self.subTest(chip=chip, cut=label):
                        fw.write_bytes(blob)
                        with self.assertRaisesRegex(ValueError, message):
                            emu_detect.inspect_firmware(fw)

    def test_sibling_elf_must_be_the_one_the_app_was_built_from(self):
        chip_ids = {v: k for k, v in firmware._MCU_BY_IMAGE_CHIP_ID.items()}
        ours, other = b"\x7fELF ours", b"\x7fELF other esp_psram"
        with tempfile.TemporaryDirectory() as td:
            fw = Path(td) / "board.bin"
            fw.write_bytes(_fake_firmware(chip_ids["esp32s3"], elf=ours))
            stray = Path(td) / "another-board.elf"
            stray.write_bytes(other)
            (Path(td) / "firmware.elf").write_bytes(other)
            det = emu_detect.inspect_firmware(fw)
            self.assertIsNone(det.elf_path)
            self.assertIsNone(det.psram_size)

            stray.write_bytes(ours)
            self.assertEqual(emu_detect.inspect_firmware(fw).elf_path, str(stray.resolve()))

    def test_psram_default_does_not_grow_with_the_image(self):
        chip_ids = {v: k for k, v in firmware._MCU_BY_IMAGE_CHIP_ID.items()}
        with tempfile.TemporaryDirectory() as td:
            fw = Path(td) / "fw.bin"
            for chip, want in (("esp32s3", "8M"), ("esp32c5", "8M"), ("esp32s31", "16M"), ("esp32p4", "32M")):
                for size in (1000, 4 * 1024 * 1024):
                    with self.subTest(chip=chip, size=size):
                        fw.write_bytes(_fake_firmware(chip_ids[chip], b"esp_psram" + bytes(size)))
                        self.assertEqual(emu_detect.inspect_firmware(fw).psram_size, want)

    def test_generic_ast_scanner_extracts_display_camera_i2c_sd_and_wifi_without_leaking_pw(self):
        cfg = emu_detect.DetectedConfig(
            firmware_path="/tmp/fw.bin",
            chip="esp32p4",
            bootloader_offset=0x2000,
            needs_padding=False,
            flash_size_bytes=16 * 1024 * 1024,
        )
        sources = {
            "/lib/board_config.py": (
                "from machine import Pin, I2C\n"
                "i2c0 = I2C(0, scl=Pin(8), sda=Pin(7))\n"
                "bus = SPIBus(cs=Pin(10), dc=Pin(9), sck=12, mosi=11)\n"
                "display_drv = FBDisplay(bus, width=320, height=240)\n"
                "touch = Touch(i2c0, addr=0x38)\n"
            ),
            "/lib/board_peripherals.py": (
                "import cameraif\n"
                "from machine import SDCard\n"
                "cam = cameraif.Camera(i2c_port=1, sda=7, scl=8)\n"
                "sd = SDCard(slot=0)\n"
            ),
            "/boot.py": (
                "WIFI_SSID = 'test-net'\n"
                "WIFI_PASSWORD = 'super-secret-value'\n"
            ),
            "/webrepl_cfg.py": "PASS = '1234'\n",
        }
        emu_detect.scan_python_sources(sources, cfg)
        self.assertEqual(cfg.display_kind, "spi")
        self.assertEqual(cfg.lcd_cs, 10)
        self.assertEqual(cfg.lcd_dc, 9)
        self.assertEqual((cfg.lcd_sck, cfg.lcd_mosi), (12, 11))
        self.assertEqual((cfg.display_width, cfg.display_height), (320, 240))
        self.assertEqual(cfg.csi_sensor, "ov5647")
        self.assertEqual(cfg.sd_spec, "slot=0")
        self.assertEqual(cfg.i2c_devs, ["0:0x38"])
        self.assertEqual(cfg.wifi_ssid, "test-net")
        self.assertEqual(cfg.wifi_password, "super-secret-value")
        self.assertTrue(cfg.has_webrepl)

        pub = cfg.to_public_dict()
        self.assertNotIn("super-secret-value", json.dumps(pub))
        self.assertTrue(pub["hasWifiPassword"])


class EmuDisplayTests(unittest.TestCase):
    def test_mirror_uses_the_display_module_available_in_firmware(self):
        for name in ("httpdisplay", "remotedisplay"):
            with self.subTest(name=name):
                package = types.ModuleType("displaydev")
                package.__path__ = []
                config = types.ModuleType("board_config")
                config.display_drv = object()
                display = types.ModuleType(f"displaydev.{name}")
                display.mirror = mock.Mock()
                transport = mock.Mock()

                def execute(source):
                    with redirect_stdout(io.StringIO()) as output:
                        exec(source, {})
                    return output.getvalue().encode()

                transport.exec.side_effect = execute
                with (
                    mock.patch("mcuctl.rawpaste.open_serial_transport", return_value=transport),
                    mock.patch.dict(sys.modules, {"board_config": config, "displaydev": package, display.__name__: display}),
                ):
                    result = emu_display.trigger_remote_mirror(1234)
                self.assertEqual(result, {"ok": True, "output": "MIRROR_OK"})
                display.mirror.assert_called_once_with(config.display_drv, port=80, password=None, advertise=False)

    def test_png_encoder_and_color_conversions(self):
        # 2x2 RGB image
        rgb = bytes([255, 0, 0, 0, 255, 0, 0, 0, 255, 255, 255, 255])
        png = emu_display.encode_png_rgb(2, 2, rgb)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertIn(b"IHDR", png)
        self.assertIn(b"IDAT", png)
        self.assertTrue(png.endswith(b"IEND\xaeB`\x82"))

        # RGB565 pure red (0xF800) -> (255, 0, 0)
        self.assertEqual(emu_display._rgb565le_to_rgb888(struct.pack("<H", 0xF800)), bytes([255, 0, 0]))
        # BGR888 -> RGB888
        self.assertEqual(emu_display._bgr888_to_rgb888(bytes([10, 20, 30])), bytes([30, 20, 10]))

    def test_spi_claim_names_the_bus_for_a_chip_select_driven_as_a_gpio(self):
        def fields(claim):
            return emu_display._pb_decode(emu_display._pb_decode(claim)[3])

        self.assertEqual(fields(emu_display._cosim_spi_claim(3, 8, 10)), {1: 3, 2: 8, 3: 10})
        self.assertEqual(fields(emu_display._cosim_spi_claim(0)), {1: 0})

    def test_spi_lcd_model_renders_pixels(self):
        lcd = emu_display._SpiLcdModel(dc_pin=9)
        # INVON suits the panel's glass and leaves the picture alone
        lcd.transfer({3: bytes([0x21]), 5: 0})
        # CASET 35..36, RASET 1..1, RAMWR, 2 pixels (red 0xF800, blue 0x001F)
        lcd.transfer({3: bytes([0x2A]), 5: 0})
        lcd.transfer({3: bytes([0, 35, 0, 36]), 5: 1 << 9})
        lcd.transfer({3: bytes([0x2B]), 5: 0})
        lcd.transfer({3: bytes([0, 1, 0, 1]), 5: 1 << 9})
        lcd.transfer({3: bytes([0x2C]), 5: 0})
        done = lcd.transfer({3: bytes([0xF8, 0x00, 0x00, 0x1F]), 5: 1 << 9})
        self.assertTrue(done)
        w, h, rgb = lcd.rgb_bytes()
        self.assertEqual((w, h), (2, 1))
        self.assertEqual(rgb[:3], bytes([255, 0, 0]))
        self.assertEqual(rgb[3:6], bytes([0, 0, 255]))

    def test_display_http_server_serves_status_and_page(self):
        srv = emu_display.EmuDisplayServer(
            name="unit", chip="esp32s31", engine="native", display_port=0
        )
        port = srv.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=3) as r:
                st = json.loads(r.read().decode("utf-8"))
            self.assertEqual(st["name"], "unit")
            self.assertEqual(st["chip"], "esp32s31")
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as r:
                html = r.read().decode("utf-8")
            self.assertIn("mcuctl ESP32 Display", html)
        finally:
            srv.stop()


class EspEmuCoreTests(unittest.TestCase):
    def test_prepare_flash_pads_without_mutating_source_and_reuses_until_fresh(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "raw.bin"
            orig = b"\xe9" + b"\x42" * 511
            src.write_bytes(orig)
            dest = Path(td) / "inst" / "flash.bin"

            r1 = esp_emu.prepare_flash_image(
                src, dest, bootloader_offset=0x2000, needs_padding=True, flash_size_bytes=2 * 1024 * 1024
            )
            self.assertFalse(r1["reused"])
            self.assertEqual(src.read_bytes(), orig)  # source untouched
            padded = dest.read_bytes()
            self.assertEqual(len(padded), 2 * 1024 * 1024)
            self.assertEqual(padded[:0x2000], b"\xff" * 0x2000)
            self.assertEqual(padded[0x2000 : 0x2000 + len(orig)], orig)

            # Simulate --save-state mutation inside working flash copy
            with open(dest, "r+b") as f:
                f.seek(0x9000)
                f.write(b"SAVED_NVS")
            r2 = esp_emu.prepare_flash_image(
                src, dest, bootloader_offset=0x2000, needs_padding=True, flash_size_bytes=2 * 1024 * 1024
            )
            self.assertTrue(r2["reused"])
            self.assertEqual(dest.read_bytes()[0x9000:0x9009], b"SAVED_NVS")

            # --fresh resets from source
            r3 = esp_emu.prepare_flash_image(
                src, dest, bootloader_offset=0x2000, needs_padding=True, flash_size_bytes=2 * 1024 * 1024, fresh=True
            )
            self.assertFalse(r3["reused"])
            self.assertEqual(dest.read_bytes()[0x9000:0x9009], b"\xff" * 9)

    def test_build_native_argv_passthrough_and_overrides_and_redaction(self):
        det = emu_detect.DetectedConfig(
            firmware_path="/tmp/fw.bin",
            chip="esp32p4",
            bootloader_offset=0x2000,
            needs_padding=False,
            flash_size_bytes=16 * 1024 * 1024,
            elf_path="/tmp/fw.elf",
            psram_size="32M",
            csi_sensor="ov5647",
            wifi_ssid="lab",
            wifi_password="my-password",
        )
        argv = esp_emu.build_native_argv(
            Path("/usr/bin/esp-emu"),
            det,
            Path("/tmp/flash.bin"),
            uart_port=5555,
            control_port=5556,
            cosim_port=5557,
            http_port=18080,
            webrepl_port=18266,
            extra_args=["--psram-size", "16M", "--i2s-wav", "out.wav", "--trace", "t.json"],
        )
        # Explicit --psram-size 16M must win (no duplicate 32M)
        self.assertEqual(argv.count("--psram-size"), 1)
        self.assertEqual(argv[argv.index("--psram-size") + 1], "16M")
        # Autodetected flags present
        self.assertIn("--csi-sensor", argv)
        self.assertIn("ov5647", argv)
        self.assertIn("--i2s-wav", argv)
        self.assertIn("--trace", argv)
        # Redaction removes Wi-Fi password
        redacted = esp_emu._redact_argv(argv)
        self.assertNotIn("my-password", redacted)
        self.assertIn("***", redacted)

    def test_cli_emu_normalization_and_uri_schemes(self):
        self.assertTrue(sim.is_sim_device("sim://simulator"))
        self.assertFalse(sim.is_sim_device("emu://default"))
        self.assertTrue(esp_emu.is_emu_device("emu://default"))
        self.assertFalse(esp_emu.is_emu_device("sim://simulator"))

        norm, pt = cli._normalize_emu_argv(["emu", "fw.bin", "--i2s-wav", "a.wav"])
        self.assertEqual(norm, ["emu", "start", "fw.bin", "--i2s-wav", "a.wav"])
        self.assertTrue(pt)

        norm2, pt2 = cli._normalize_emu_argv(["emu", "status"])
        self.assertEqual(norm2, ["emu", "status"])
        self.assertFalse(pt2)

        norm3, pt3 = cli._normalize_emu_argv(["ls", "-d", "emu://default"])
        self.assertEqual(norm3, ["ls", "-d", "emu://default"])
        self.assertFalse(pt3)

    def test_cli_emu_no_prefix_hijack_for_sd_and_hosted(self):
        parser = cli.build_parser()
        norm, pt = cli._normalize_emu_argv(
            ["emu", "start", "fw.bin", "--sd", "card.img,slot=0", "--hosted", "bridge:host:/tmp/s"]
        )
        self.assertTrue(pt)
        ns, extra = parser.parse_known_args(norm)
        self.assertEqual(ns.sd_dir, "")
        self.assertEqual(ns.hosted_slave, "")
        self.assertEqual(extra, ["--sd", "card.img,slot=0", "--hosted", "bridge:host:/tmp/s"])

    def test_alloc_ports_returns_distinct_ports(self):
        ports = esp_emu._alloc_ports(6)
        self.assertEqual(len(ports), 6)
        self.assertEqual(len(set(ports)), 6)
        self.assertTrue(all(p > 0 for p in ports))

    def test_p4_esp_hosted_pins_sd_slot0_and_non_hosted_omits_slot(self):
        with tempfile.TemporaryDirectory() as td:
            p4_fw = Path(td) / "p4_hosted.bin"
            hdr = _fake_esp_header(0x0012, 0x04)
            pt = _fake_partition_entry(0x00, 0x00, 0x10000, 0x20000, "factory") + b"\xff" * 32
            buf = bytearray(b"\xff" * 0x30000)
            buf[0x2000 : 0x2000 + len(hdr)] = hdr
            buf[0x8000 : 0x8000 + len(pt)] = pt
            app = _fake_app(0x0012, b"esp_hosted_sdio_drv\x00")
            buf[0x10000 : 0x10000 + len(app)] = app
            p4_fw.write_bytes(bytes(buf))
            det = emu_detect.inspect_firmware(p4_fw)
            self.assertTrue(det.uses_esp_hosted)
            self.assertEqual(det.sd_spec, "slot=0")

            s31_fw = Path(td) / "s31_plain.bin"
            hdr2 = _fake_esp_header(0x0020, 0x04)
            buf2 = bytearray(b"\xff" * 0x30000)
            buf2[0x2000 : 0x2000 + len(hdr2)] = hdr2
            buf2[0x8000 : 0x8000 + len(pt)] = pt
            app2 = _fake_app(0x0020)
            buf2[0x10000 : 0x10000 + len(app2)] = app2
            s31_fw.write_bytes(bytes(buf2))
            det2 = emu_detect.inspect_firmware(s31_fw)
            self.assertFalse(det2.uses_esp_hosted)
            self.assertIsNone(det2.sd_spec)

    def test_do_ptable_reads_running_emu_via_control_channel(self):
        with tempfile.TemporaryDirectory() as td:
            fw = Path(td) / "fw.bin"
            pt = (
                _fake_partition_entry(0x01, 0x02, 0x9000, 0x6000, "nvs")
                + _fake_partition_entry(0x00, 0x00, 0x10000, 0x20000, "factory")
                + b"\xff" * 32
            )
            hdr = _fake_esp_header(0x0012, 0x04)
            buf = bytearray(b"\xff" * 0x30000)
            buf[0x2000 : 0x2000 + len(hdr)] = hdr
            buf[0x8000 : 0x8000 + len(pt)] = pt
            fw.write_bytes(bytes(buf))

            def fake_send_control(port, cmd, timeout=5.0):
                self.assertEqual(port, 49123)
                parts = cmd.split(" ", 3)
                self.assertEqual(parts[0], "read-region")
                Path(parts[3]).write_bytes(pt.ljust(int(parts[2], 16), b"\xff"))
                return "ok"

            out = []
            ns = type("NS", (), {"image": str(fw), "compare": "", "device": "emu://demo", "offset": "", "baud": 460800})()
            with (
                mock.patch.object(
                    esp_emu, "_running_instance", return_value={"name": "demo", "controlPort": 49123}
                ),
                mock.patch.object(emu_display, "send_control", side_effect=fake_send_control),
                mock.patch.object(firmware, "print_json", side_effect=out.append),
            ):
                firmware.do_ptable(ns)
                with mock.patch.object(emu_display, "send_control", return_value="err: no"):
                    firmware.do_ptable(ns)
            self.assertEqual(len(out), 2)
            self.assertIn("err: no", out[1]["deviceError"])
            self.assertNotIn("deviceError", out[0])
            self.assertEqual(out[0]["deviceDifferences"], [])
            self.assertEqual(len(out[0]["deviceRows"]), 2)

    def test_wasm_display_server_ready_frame_flash_reset_and_mirror_queue(self):
        with tempfile.TemporaryDirectory() as td:
            flash_p = Path(td) / "flash.bin"
            flash_p.write_bytes(b"\xff" * 4096)
            srv = emu_display.EmuDisplayServer(
                name="wtest",
                chip="esp32p4",
                engine="wasm",
                display_port=0,
                uart_port=esp_emu._alloc_port(),
                flash_path=flash_p,
            )
            port = srv.start()
            base = f"http://127.0.0.1:{port}"
            try:
                # Initially wasmReady is false
                with urllib.request.urlopen(f"{base}/api/status", timeout=2) as r:
                    self.assertIsNone(r.headers.get("Access-Control-Allow-Origin"))
                    st0 = json.loads(r.read().decode("utf-8"))
                self.assertFalse(st0["wasmReady"])

                # Mark WASM ready and verify wait-ready answers immediately
                req = urllib.request.Request(f"{base}/api/wasm-ready", data=b"{}", method="POST")
                with urllib.request.urlopen(req, timeout=2) as r:
                    self.assertTrue(json.loads(r.read().decode("utf-8"))["ok"])
                with urllib.request.urlopen(f"{base}/api/wait-ready?timeout=1", timeout=2) as r:
                    self.assertTrue(json.loads(r.read().decode("utf-8"))["ready"])

                # Upload WASM PNG frame -> /api/frame.png and status.hwFrame
                png = emu_display.encode_png_rgb(4, 2, b"\xff\x00\x00" * 8)
                req = urllib.request.Request(
                    f"{base}/api/wasm-frame",
                    data=png,
                    method="POST",
                    headers={"Content-Type": "image/png"},
                )
                with urllib.request.urlopen(req, timeout=2) as r:
                    self.assertEqual(json.loads(r.read().decode("utf-8"))["seq"], 1)
                with urllib.request.urlopen(f"{base}/api/frame.png", timeout=2) as r:
                    self.assertEqual(r.read(), png)

                # Reset in WASM mode increments wasmResetSeq
                req = urllib.request.Request(f"{base}/api/reset", data=b"{}", method="POST")
                with urllib.request.urlopen(req, timeout=2) as r:
                    self.assertTrue(json.loads(r.read().decode("utf-8"))["ok"])
                with urllib.request.urlopen(f"{base}/api/status", timeout=2) as r:
                    st1 = json.loads(r.read().decode("utf-8"))
                self.assertTrue(st1["hwFrame"]["available"])
                self.assertEqual(st1["hwFrame"]["width"], 4)
                self.assertEqual(st1["wasmResetSeq"], 1)

                # Flash persistence upload updates flash.bin cleanly
                req = urllib.request.Request(f"{base}/api/save-flash", data=b"ABC123", method="POST")
                with urllib.request.urlopen(req, timeout=2) as r:
                    self.assertEqual(json.loads(r.read().decode("utf-8"))["bytes"], 6)
                self.assertEqual(flash_p.read_bytes(), b"ABC123")

                # Mirror queues when UART bridge already has a client
                with mock.patch.object(srv.uart_bridge, "has_client", return_value=True):
                    req = urllib.request.Request(f"{base}/api/mirror", data=b"{}", method="POST")
                    with urllib.request.urlopen(req, timeout=2) as r:
                        self.assertTrue(json.loads(r.read().decode("utf-8"))["queued"])
                with urllib.request.urlopen(f"{base}/api/status", timeout=2) as r:
                    st2 = json.loads(r.read().decode("utf-8"))
                self.assertEqual(st2["pendingAction"], "mirror")
                req = urllib.request.Request(f"{base}/api/ack-action", data=b"{}", method="POST")
                with urllib.request.urlopen(req, timeout=2) as r:
                    self.assertTrue(json.loads(r.read().decode("utf-8"))["ok"])
            finally:
                srv.stop()

    def _wasm_server(self) -> tuple[emu_display.EmuDisplayServer, int]:
        srv = emu_display.EmuDisplayServer(
            name="wtest", chip="esp32s3", engine="wasm", display_port=0, uart_port=esp_emu._alloc_port()
        )
        self.addCleanup(srv.stop)
        return srv, srv.start()

    def _open_page(self, port: int) -> tuple[socket.socket, bytes]:
        s = socket.create_connection(("127.0.0.1", port), timeout=3)
        self.addCleanup(s.close)
        s.sendall(
            b"GET /ws/uart HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        return s, s.recv(4096)

    def test_only_one_page_runs_a_wasm_emulator(self) -> None:
        srv, port = self._wasm_server()
        self.assertFalse(srv.status_payload()["wasmPage"])
        first, reply = self._open_page(port)
        self.assertIn(b"101", reply.split(b"\r\n")[0])
        self.assertTrue(srv.status_payload()["wasmPage"])
        _second, reply = self._open_page(port)
        self.assertIn(b"409", reply.split(b"\r\n")[0])

        # Closing the page takes the chip, its ready mark and its picture with it.
        srv._wasm_ready_event.set()
        srv._wasm_frame_png, srv._wasm_frame_w, srv._wasm_frame_h, srv._wasm_frame_seq = b"x", 4, 2, 1
        first.close()
        deadline = time.monotonic() + 3
        while srv.status_payload()["wasmPage"] and time.monotonic() < deadline:
            time.sleep(0.02)
        st = srv.status_payload()
        self.assertEqual((st["wasmPage"], st["wasmReady"], st["hwFrame"]["available"]), (False, False, False))
        _third, reply = self._open_page(port)
        self.assertIn(b"101", reply.split(b"\r\n")[0])

    def test_connecting_without_a_display_page_names_the_page(self) -> None:
        srv, port = self._wasm_server()
        self.assertEqual(srv.wait_ready(5, page_grace=0.1), {"ready": False, "page": False})
        inst = {"name": "wtest", "engine": "wasm", "displayPort": port, "displayUrl": f"http://127.0.0.1:{port}/"}
        with self.assertRaises(esp_emu.EmuError) as ctx:
            esp_emu.wait_until_booted(inst, timeout=0.3)
        self.assertIn(inst["displayUrl"], str(ctx.exception))
        srv._wasm_ready_event.set()
        esp_emu.wait_until_booted(inst, timeout=0.3)
        esp_emu.wait_until_booted({**inst, "engine": "native", "displayPort": 1})

    def test_emu_start_opens_the_page_the_wasm_engine_needs(self) -> None:
        def opened(engine: str, *flags: str) -> bool:
            state = {"name": "d", "engine": engine, "displayUrl": "http://127.0.0.1:9/"}
            with (
                mock.patch.object(esp_emu, "start_instance", return_value=state),
                mock.patch("mcuctl.cli.out"),
                mock.patch("webbrowser.open", return_value=True) as op,
                mock.patch.object(sys, "argv", ["mcuctl", "emu", "start", "fw.bin", *flags]),
                mock.patch("sys.stderr"),
            ):
                cli.main()
            return op.called

        self.assertTrue(opened("wasm"))
        self.assertFalse(opened("wasm", "--no-open"))
        self.assertFalse(opened("native"))
        self.assertTrue(opened("native", "--open"))

    def test_py_and_mpy_i2c_bus_pin_and_device_autodetection(self):
        # 1) Python AST factory + writeto_mem + address kwarg extraction
        cfg_py = emu_detect.DetectedConfig(firmware_path="fw.bin", chip="esp32p4", bootloader_offset=0x2000, needs_padding=False, flash_size_bytes=8 << 20)
        emu_detect.scan_python_sources(
            {
                "/board_config.py": (
                    "from machine import I2C, Pin\n"
                    "SCL = 8\nSDA = 7\n"
                    "i2c = I2C(1, scl=Pin(SCL), sda=Pin(SDA), freq=100000)\n"
                    "i2c.writeto_mem(0x45, 0x85, b'\\x01')\n"
                    "Touch(i2c, address=0x38)\n"
                )
            },
            cfg_py,
        )
        self.assertEqual(cfg_py.i2c_buses, {1: (8, 7)})
        self.assertIn("1:0x45", cfg_py.i2c_devs)
        self.assertIn("1:0x38", cfg_py.i2c_devs)
        self.assertEqual(esp_emu._strip_wasm_i2c_pin_opts("1:0x45,scl=8,sda=7,fill=0"), "1:0x45,fill=0")

        # 2) Compiled .mpy v6 bytecode extraction (synthetic header + qstr table + bytecode)
        qstrs = ["bc.py", "<module>", "I2C", "Pin", "scl", "sda", "i2c", "writeto_mem", "Touch", "address"]
        def enc_uint(v: int) -> bytes:
            out = bytearray([v & 0x7F])
            v >>= 7
            while v:
                out.insert(0, 0x80 | (v & 0x7F))
                v >>= 7
            return bytes(out)

        blob = bytearray(b"\x4d\x06\x00\x1f")
        blob += enc_uint(len(qstrs)) + enc_uint(0)  # n_qstr, n_obj
        for s in qstrs:
            raw = s.encode("utf-8")
            blob += enc_uint(len(raw) << 1) + raw + b"\x00"
        # Bytecode:
        # i2c = I2C(1, scl=Pin(8), sda=Pin(7)) -> 0x34 (CALL_FUNCTION) arg=(2<<8)|1 = 513
        # i2c.writeto_mem(0x45) -> 0x36 (CALL_METHOD) arg=1
        # Touch(i2c, address=0x38) -> 0x34 arg=(1<<8)|1 = 257
        bc = bytes([
            0x20, 0x02, 0x01,  # prelude (sig, info=1 byte, cell=0, simple_name=qstr 1)
            0x12, 2,           # LOAD_GLOBAL I2C
            0x81,              # SMALL_INT 1
            0x10, 4,           # LOAD_CONST_STRING 'scl'
            0x12, 3, 0x88, 0x34, 1,  # Pin(8)
            0x10, 5,           # LOAD_CONST_STRING 'sda'
            0x12, 3, 0x87, 0x34, 1,  # Pin(7)
            0x34, *enc_uint(0x201),  # I2C(1, scl=8, sda=7)
            0x17, 6,           # STORE_GLOBAL 'i2c'
            0x12, 6, 0x14, 7,  # i2c.writeto_mem
            0x22, 0x80, 0x45,  # SMALL_INT 0x45
            0x36, 1, 0x59,     # CALL_METHOD(1), POP_TOP
            0x12, 8, 0x12, 6,  # Touch, i2c
            0x10, 9, 0x22, 0x38,  # 'address', 0x38
            0x34, *enc_uint(0x101), 0x59,  # Touch(i2c, address=0x38), POP_TOP
            0x51, 0x63,        # LOAD_CONST_NONE, RETURN_VALUE
        ])
        blob += enc_uint((len(bc) << 3) | 0) + bc
        cfg_mpy = emu_detect.DetectedConfig(firmware_path="fw.bin", chip="esp32p4", bootloader_offset=0x2000, needs_padding=False, flash_size_bytes=8 << 20)
        emu_detect._scan_mpy_bytes("/lib/board_config.mpy", bytes(blob), cfg_mpy)
        self.assertEqual(cfg_mpy.i2c_buses, {1: (8, 7)})
        self.assertIn("1:0x45", cfg_mpy.i2c_devs)
        self.assertIn("1:0x38", cfg_mpy.i2c_devs)

    def test_usb_only_console_detected_from_the_interpreter(self) -> None:
        def console(chip: str, blob: bytes) -> str:
            cfg = emu_detect.DetectedConfig(
                firmware_path="fw.bin", chip=chip, bootloader_offset=0, needs_padding=False, flash_size_bytes=8 << 20
            )
            emu_detect._scan_binary_hints(blob, cfg)
            return cfg.console

        mp = b"MicroPython v1.30.0\x00"
        cp = b"Adafruit CircuitPython 11.0.0\x00"
        self.assertEqual(console("esp32c5", mp), "usb-jtag")
        self.assertEqual(console("esp32c5", mp + b"UART(%d) is the REPL UART\x00"), "auto")
        self.assertEqual(console("esp32s3", mp + b"Board CDC\x00"), "usb-cdc")
        self.assertEqual(console("esp32s3", cp + b"usb_cdc\x00"), "usb-cdc")
        self.assertEqual(console("esp32p4", cp), "usb-jtag")
        # The original ESP32 has no USB, and naming CircuitPython doesn't make it one.
        self.assertEqual(console("esp32", cp), "auto")
        self.assertEqual(console("esp32c3", mp + b"REPL UART\x00CircuitPython\x00"), "auto")

    def test_usb_console_taken_off_uart_tcp(self) -> None:
        cfg = emu_detect.DetectedConfig(
            firmware_path="fw.bin", chip="esp32c5", bootloader_offset=0x2000, needs_padding=False, flash_size_bytes=8 << 20
        )
        self.assertFalse(esp_emu._uses_usb_console(cfg, []))
        self.assertTrue(esp_emu._uses_usb_console(cfg, ["--console", "usb-jtag"]))
        cfg.console = "usb-cdc"
        self.assertTrue(esp_emu._uses_usb_console(cfg, []))
        self.assertFalse(esp_emu._uses_usb_console(cfg, ["--console=uart0"]))
        self.assertFalse(esp_emu._uses_usb_console(cfg, ["--uart-tcp", "5555"]))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs FIFOs")
    def test_usb_console_is_served_on_the_uart_port(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fifos = esp_emu._make_console_fifos(Path(td))
            log = Path(td) / "console.log"
            echo = "import os\nos.write(1, b'boot\\n')\nwhile True: os.write(1, os.read(0, 99).upper())"
            proc = esp_emu._spawn_detached([sys.executable, "-c", echo], log, fifos=fifos)
            port = esp_emu._alloc_port()
            srv = emu_display.EmuDisplayServer(
                name="usb", chip="esp32c5", engine="native", display_port=0, uart_port=port,
                stdin_fifo=fifos[0], stdout_fifo=fifos[1], console_log=log,
            )
            srv.start()
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
                    s.sendall(b"hello")
                    got = b""
                    while b"HELLO" not in got:
                        chunk = s.recv(99)
                        self.assertTrue(chunk, got)
                        got += chunk
                self.assertEqual(log.read_bytes(), b"boot\nHELLO")
            finally:
                proc.kill()
                proc.wait()
                srv.stop()

    def test_bus_settings_unpacked_from_a_dict_are_detected(self) -> None:
        for settings in ("dict(command=19, chip_select=18)", "{'command': 19, 'chip_select': 18}"):
            with self.subTest(settings=settings):
                cfg = emu_detect.DetectedConfig(
                    firmware_path="fw.bin", chip="esp32p4", bootloader_offset=0, needs_padding=False,
                    flash_size_bytes=8 << 20,
                )
                src = f"kw = {settings}\ndisplay_bus = SPIBus(dma=32768, **kw)\n"
                emu_detect.scan_python_sources({"/board_config.py": src}, cfg)
                self.assertEqual((cfg.lcd_cs, cfg.lcd_dc), (18, 19))

    def test_chip_with_fixed_i2c_addresses_is_detected(self) -> None:
        cfg = emu_detect.DetectedConfig(
            firmware_path="fw.bin", chip="esp32s3", bootloader_offset=0, needs_padding=False, flash_size_bytes=8 << 20
        )
        src = "i2c = I2C(1, sda=Pin(8), scl=Pin(9))\nio_expander = CH422G(i2c, initial=223)\n"
        emu_detect.scan_python_sources({"/board_config.py": src}, cfg)
        self.assertEqual(cfg.i2c_devs, ["1:0x23", "1:0x24", "1:0x26", "1:0x38"])

    def test_board_config_saved_on_an_earlier_run_is_detected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fw = Path(td) / "fw.bin"
            fw.write_bytes(_fake_firmware(18, b"esp_lcd_new_panel_dpi"))
            flash = Path(td) / "flash.bin"
            esp_emu.prepare_flash_image(
                fw, flash, bootloader_offset=0x2000, needs_padding=True, flash_size_bytes=8 << 20
            )
            detected = emu_detect.inspect_firmware(fw)
            self.assertIsNone(detected.lcd_cs)
            self.assertEqual(detected.display_kind, "dsi")
            with open(flash, "r+b") as f:
                f.seek(detected.vfs_offset)
                f.write(_fake_littlefs({"board_config.py": b"display_bus = SPIBus(command=13, chip_select=10)\n"}))
            self.assertIsNone(emu_detect.inspect_firmware(fw).lcd_cs)
            detected = emu_detect.inspect_firmware(fw, working_flash=flash)
            self.assertEqual((detected.lcd_cs, detected.lcd_dc), (10, 13))
            self.assertEqual(detected.vfs_files_scanned, ["/board_config.py"])
            self.assertEqual(detected.display_kind, "spi")

    def test_dual_usb_phy_console_autodetection(self) -> None:
        p4_dual = emu_detect.DetectedConfig(
            firmware_path="p4.bin",
            chip="esp32p4",
            bootloader_offset=0x2000,
            needs_padding=False,
            flash_size_bytes=16 << 20,
        )
        emu_detect._scan_binary_hints(b"TinyUSB\x00uart_driver_install\x00", p4_dual)
        self.assertEqual(p4_dual.console, "uart0")

        s31_dual = emu_detect.DetectedConfig(
            firmware_path="s31.bin",
            chip="esp32s31",
            bootloader_offset=0x2000,
            needs_padding=False,
            flash_size_bytes=16 << 20,
        )
        emu_detect._scan_binary_hints(b"Board CDC\x00UART0\x00", s31_dual)
        self.assertEqual(s31_dual.console, "uart0")

        s3_dual = emu_detect.DetectedConfig(
            firmware_path="s3.bin",
            chip="esp32s3",
            bootloader_offset=0,
            needs_padding=False,
            flash_size_bytes=8 << 20,
        )
        emu_detect._scan_binary_hints(b"TinyUSB\x00uart_driver_install\x00", s3_dual)
        self.assertEqual(s3_dual.console, "auto")

        p4_tinyusb_only = emu_detect.DetectedConfig(
            firmware_path="p4_cdc.bin",
            chip="esp32p4",
            bootloader_offset=0x2000,
            needs_padding=False,
            flash_size_bytes=16 << 20,
        )
        emu_detect._scan_binary_hints(b"TinyUSB\x00", p4_tinyusb_only)
        self.assertEqual(p4_tinyusb_only.console, "auto")

        argv_auto = esp_emu.build_native_argv(
            Path("esp-emu"), p4_dual, Path("flash.bin"), http_port=0, webrepl_port=0
        )
        self.assertIn("--console", argv_auto)
        self.assertEqual(argv_auto[argv_auto.index("--console") + 1], "uart0")

        argv_override = esp_emu.build_native_argv(
            Path("esp-emu"),
            p4_dual,
            Path("flash.bin"),
            http_port=0,
            webrepl_port=0,
            extra_args=["--console", "usb-cdc"],
        )
        self.assertEqual(argv_override.count("--console"), 1)
        self.assertEqual(argv_override[argv_override.index("--console") + 1], "usb-cdc")

    def test_wasm_viewer_paces_uart_rx(self) -> None:
        html = emu_display._VIEWER_HTML
        self.assertIn("uartRxQueue", html)
        self.assertIn("feedUartRx", html)
        self.assertIn("rxCyclesSinceFeed >= rxPaceCycles", html)
        self.assertIn("0x300a", html)

    def test_wasm_viewer_follows_uart0_when_two_consoles_answer(self) -> None:
        html = emu_display._VIEWER_HTML
        self.assertIn('bootText.split(">>> ").length > 2', html)
        self.assertIn('emu.set_console("uart0")', html)

    def test_emu_connect_skips_destructive_soft_reset(self) -> None:
        from mcuctl import sidecar

        class FakeTransport:
            def __init__(self) -> None:
                self.device_name = "socket://127.0.0.1:55555"
                self._mcuctl_emu = True
                self.in_raw_repl = True
                self.soft_resets = 0

            def exec(self, _code: str) -> bytes:
                return b""

            def eval(self, _expr: str) -> str:
                return "micropython"

            def enter_raw_repl(self, soft_reset: bool = True, **_kw: object) -> None:
                if soft_reset:
                    self.soft_resets += 1

        sess = sidecar.Session()
        tr = FakeTransport()
        sess._finish_clean_after_raw(tr, want_clean=True)
        self.assertEqual(tr.soft_resets, 0)


class FramebufferCaptureTest(unittest.TestCase):
    """``emu screen`` reading an RGB panel's framebuffer over the serial port."""

    def capture(self, out, output=None, error=None):
        transport = mock.Mock(use_raw_paste=True)

        def run(code):
            if error:
                raise RuntimeError(error)
            # A raw paste stalls on the WebAssembly engine's serial port.
            self.assertFalse(transport.use_raw_paste)
            return output

        transport.exec.side_effect = run
        inst = {
            "name": "rgb",
            "engine": "wasm",
            "displayPort": 1,
            "uartPort": 2,
            "detected": {"display": {"kind": "rgb"}},
        }
        with (
            mock.patch.object(esp_emu, "get_instance", return_value=inst),
            mock.patch.object(esp_emu.urllib.request, "urlopen", side_effect=OSError),
            mock.patch("mcuctl.rawpaste.open_serial_transport", return_value=transport),
        ):
            return esp_emu.capture_screenshot(out, "rgb", timeout=0)

    def test_saves_the_framebuffer_without_a_raw_paste(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "rgb.png"
            res = self.capture(out, output=b"FB 4 2 rows\r\nF 00f8\r\nS 1\r\nEND_FB\r\n")
            self.assertTrue(res["ok"], res)
            self.assertEqual((res["source"], res["width"], res["height"]), ("framebuffer", 4, 2))
            self.assertTrue(out.read_bytes().startswith(b"\x89PNG"))

    def test_says_why_there_is_no_picture(self):
        missing = "no module named 'board_config'"
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(esp_emu.EmuError, missing):
            self.capture(Path(tmp) / "x.png", error=missing)


class InstanceProcessTests(unittest.TestCase):
    """A saved PID is only a process of mcuctl's while its start time still matches."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        env = mock.patch.dict(os.environ, {"MCUCTL_EMU_DIR": str(self.dir)})
        env.start()
        self.addCleanup(env.stop)

    def _spawn(self, code: str = "import time; time.sleep(60)") -> subprocess.Popen:
        proc = subprocess.Popen([sys.executable, "-c", code])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc

    def _save(self, **state) -> None:
        esp_emu._write_state(esp_emu.instance_dir("demo") / "state.json", {"name": "demo", **state})

    def test_a_stale_pid_is_neither_running_nor_killed(self) -> None:
        other = self._spawn()
        real = emu_display.process_start(other.pid)
        for engine, key in (("native", "pid"), ("wasm", "displayPid")):
            for starts in ({}, {key: "an earlier process"}):
                with self.subTest(engine=engine, starts=starts):
                    self._save(engine=engine, processStarts=starts, **{key: other.pid})
                    self.assertEqual(esp_emu.list_instances(), [])
                    self.assertEqual(esp_emu.stop_instance("demo")["stopped"], [])
                    self.assertEqual(esp_emu.stop_instance(stop_all=True)["stopped"], [])
                    self.assertIsNone(other.poll())
        # The same PID with its own start time is the process mcuctl started.
        self._save(engine="native", pid=other.pid, processStarts={"pid": real})
        self.assertEqual(esp_emu.stop_instance("demo")["stopped"], ["demo"])
        self.assertIsNotNone(other.wait(timeout=10))
        self.assertEqual(emu_display.process_start(other.pid), "")

    def _start_native(self, spawn, **options):
        fw = self.dir / "fw.bin"
        fw.write_bytes(_fake_firmware(0x0012))
        with (
            mock.patch.object(emu_install, "native_emu_supported", return_value=True),
            mock.patch.object(emu_install, "ensure_installed"),
            mock.patch.object(emu_install, "find_esp_emu", return_value=Path("esp-emu")),
            mock.patch.object(esp_emu, "_spawn_detached", side_effect=spawn),
            mock.patch.object(esp_emu, "_START_TIMEOUT", 3.0),
        ):
            return esp_emu.start_instance(fw, name="demo", engine="native", **options)

    def test_a_failed_display_server_stops_the_emulator(self) -> None:
        procs = []

        def spawn(argv, log_path, env=None, fifos=None, lock_fd=None):
            if "mcuctl.emu_display" in argv:
                log_path.write_text("no module named numpty")
                procs.append(self._spawn("raise SystemExit(3)"))
            else:
                port = argv[argv.index("--control-tcp") + 1].rpartition(":")[2]
                procs.append(
                    self._spawn(
                        "import socket, time\n"
                        f"s = socket.create_server(('127.0.0.1', {port}))\ntime.sleep(60)"
                    )
                )
            return procs[-1]

        with self.assertRaisesRegex(esp_emu.EmuError, "(?s)display server exited with code 3.*numpty"):
            self._start_native(spawn)
        self.assertEqual(len(procs), 2)
        self.assertIsNotNone(procs[0].wait(timeout=10))
        self.assertEqual(esp_emu.list_instances(), [])

    @unittest.skipIf(os.name == "nt", "--hosted-slave needs Unix sockets")
    def test_a_co_processor_that_never_answers_is_an_error_and_is_stopped(self) -> None:
        procs = []

        def spawn(argv, log_path, env=None, fifos=None, lock_fd=None):
            log_path.write_text("slave is stuck")
            procs.append(self._spawn())
            return procs[-1]

        slave = self.dir / "slave.bin"
        slave.write_bytes(_fake_firmware(0x000D))
        with self.assertRaisesRegex(esp_emu.EmuError, "(?s)hosted-slave.*in time.*slave is stuck"):
            self._start_native(spawn, hosted_slave=slave)
        self.assertEqual(len(procs), 1)
        self.assertIsNotNone(procs[0].wait(timeout=10))

    def test_wasm_refuses_options_it_would_drop(self) -> None:
        fw = self.dir / "fw.bin"
        fw.write_bytes(_fake_firmware(0x0012))
        for extra, why in (
            (["--sd", str(self.dir / "gone.img")], "no such file"),
            (["--efuse", str(self.dir / "gone.bin")], "no such file"),
            (["--csi-fps", "fast"], "--csi-fps fast"),
            (["--psram-size=12M"], "--psram-size 12M"),
            (["--i2s-wav", "out.wav"], "doesn't take --i2s-wav"),
        ):
            with self.subTest(extra=extra), self.assertRaisesRegex(esp_emu.EmuError, why):
                esp_emu.start_instance(fw, name="demo", engine="wasm", extra_args=extra)
        with self.assertRaisesRegex(esp_emu.EmuError, "--hosted-slave"):
            esp_emu.start_instance(fw, name="demo", engine="wasm", hosted_slave=fw)

    def test_native_by_name_is_an_error_where_there_is_none(self) -> None:
        fw = self.dir / "fw.bin"
        fw.write_bytes(_fake_firmware(0x0012))
        with (
            mock.patch.object(emu_install, "native_emu_supported", return_value=False),
            self.assertRaisesRegex(esp_emu.EmuError, "no native esp-emu"),
        ):
            esp_emu.start_instance(fw, name="demo", engine="native")

    def test_one_emulator_at_a_time_has_an_instance(self) -> None:
        fw = self.dir / "fw.bin"
        fw.write_bytes(_fake_firmware(0x0012))
        flash = esp_emu.instance_dir("demo") / "flash.bin"

        def refused(call, **options) -> None:
            with self.assertRaisesRegex(esp_emu.EmuError, "'demo' is already running"):
                call(fw, name="demo", fresh=True, **options)
            self.assertFalse(flash.exists())

        with (
            mock.patch.object(emu_install, "native_emu_supported", return_value=True),
            mock.patch.object(emu_install, "ensure_installed"),
            mock.patch.object(emu_install, "find_esp_emu", return_value=Path("esp-emu")),
        ):
            # Beside one that `start` left running.
            other = self._spawn()
            starts = {"pid": emu_display.process_start(other.pid)}
            self._save(engine="native", pid=other.pid, processStarts=starts)
            refused(esp_emu.run_foreground)
            refused(esp_emu.start_instance)
            (esp_emu.instance_dir("demo") / "state.json").unlink()
            # Beside a `run`, which keeps no state.
            with esp_emu._own_instance("demo"):
                refused(esp_emu.run_foreground)
                refused(esp_emu.start_instance)

    @unittest.skipIf(os.name == "nt", "the native engine doesn't run on Windows")
    def test_an_emulator_keeps_its_instance_when_mcuctl_is_gone(self) -> None:
        with esp_emu._own_instance("demo") as fd:
            proc = esp_emu._spawn_detached(
                [sys.executable, "-c", "import time; time.sleep(60)"], self.dir / "log", lock_fd=fd
            )
            self.addCleanup(proc.wait)
            self.addCleanup(proc.kill)
        with self.assertRaises(esp_emu.EmuError), esp_emu._own_instance("demo"):
            pass
        proc.kill()
        proc.wait()
        with esp_emu._own_instance("demo"):
            pass

    def test_console_and_control_ports_are_ones_no_browser_opens(self) -> None:
        ports = esp_emu._alloc_unbrowsable_ports(2)
        self.assertEqual(len(set(ports)), 2)
        self.assertLessEqual(set(ports), set(esp_emu._UNBROWSABLE_PORTS))
        with (
            socket.create_server(("127.0.0.1", ports[0])),
            mock.patch.object(esp_emu, "_UNBROWSABLE_PORTS", tuple(ports)),
        ):
            self.assertEqual(esp_emu._alloc_unbrowsable_ports(1), [ports[1]])
            with self.assertRaisesRegex(esp_emu.EmuError, "is taken"):
                esp_emu._alloc_unbrowsable_ports(2)

    def test_an_unreachable_release_list_is_an_error(self) -> None:
        with (
            mock.patch.dict(os.environ, {"ESP_EMU_RELAY_VERSION": ""}),
            mock.patch.object(emu_install, "_http_open", side_effect=urllib.error.URLError("rate limit")),
            self.assertRaisesRegex(emu_install.InstallError, "(?s)rate limit.*--relay-version"),
        ):
            emu_install.resolve_latest_relay_version()


class DisplayServerAccessTests(unittest.TestCase):
    """The display server answers mcuctl's own pages and commands, and no other site's."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.flash = Path(tmp.name) / "flash.bin"
        self.flash.write_bytes(bytes(0x9000))
        self.srv = emu_display.EmuDisplayServer(
            name="w", chip="esp32s3", engine="wasm", display_port=0, uart_port=esp_emu._alloc_port(),
            flash_path=self.flash, wasm_config={"wifiPassword": "hunter2"},
        )
        self.addCleanup(self.srv.stop)
        self.port = self.srv.start()
        self.inst = {
            "name": "w", "engine": "wasm", "displayPort": self.port, "flashPath": str(self.flash),
        }

    def _ask(self, method: str, path: str, body: Optional[bytes] = None, **headers: str):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request(method, path, body=body, headers={k.replace("_", "-"): v for k, v in headers.items()})
        resp = conn.getresponse()
        return resp, resp.read() if resp.status != 101 else b""

    def test_other_sites_are_refused(self) -> None:
        here = f"127.0.0.1:{self.port}"
        ws = {"Upgrade": "websocket", "Connection": "Upgrade", "Sec_WebSocket_Key": "eA=="}
        for origin in ("https://evil.example", "null", "http://127.0.0.1.evil.example", "http://localhost:8000"):
            with self.subTest(origin=origin):
                for path in ("/api/save-flash", "/api/write-flash?offset=0", "/api/reset", "/api/mirror"):
                    self.assertEqual(self._ask("POST", path, b"x", Origin=origin)[0].status, 403)
                self.assertEqual(self._ask("GET", "/ws/uart", Origin=origin, **ws)[0].status, 403)
                self.assertEqual(self._ask("GET", "/api/firmware.bin", Origin=origin)[0].status, 403)
        # A site that points its own name at 127.0.0.1 is same-origin, but names itself in Host.
        for path in ("/api/status", "/"):
            resp, _ = self._ask("GET", path, Host=f"evil.example:{self.port}")
            self.assertEqual(resp.status, 403)
        resp, body = self._ask("GET", "/api/status", Origin="https://evil.example")
        self.assertEqual(resp.status, 403)
        self.assertNotIn(b"hunter2", body)
        self.assertEqual(self.flash.read_bytes(), bytes(0x9000))
        # Its own page may do all of it, and so may a forwarded port's.
        for host in (here, "localhost:50123"):
            resp, body = self._ask("GET", "/api/status", Host=host, Origin=f"http://{host}")
            self.assertEqual(json.loads(body)["wasm"]["wifiPassword"], "hunter2")
        self.assertEqual(self._ask("GET", "/ws/uart", Origin=f"http://{here}", **ws)[0].status, 101)

    def test_the_interface_polls_status_without_the_secrets(self) -> None:
        for origin in (
            "http://127.0.0.1:8765", "http://localhost:8765", "http://tauri.localhost", "tauri://localhost",
        ):
            with self.subTest(origin=origin):
                resp, body = self._ask("GET", "/api/status", Origin=origin)
                self.assertEqual(resp.headers["Access-Control-Allow-Origin"], origin)
                self.assertNotIn(b"hunter2", body)
                resp, _ = self._ask("POST", "/api/ack-action", b"", Origin=origin)
                self.assertEqual((resp.status, resp.headers["Access-Control-Allow-Origin"]), (200, origin))

    def test_flash_and_ptable_reach_a_wasm_emulator(self) -> None:
        image = self.flash.with_name("my app.bin")
        image.write_bytes(b"APP!")
        with mock.patch.object(esp_emu, "_running_instance", return_value=self.inst):
            esp_emu.write_flash("emu://w", 0x8000, image)
            self.assertEqual(esp_emu.read_flash("emu://w", 0x7FFE, 8), b"\0\0APP!\0\0")
            # The page still running the old flash can't put it back.
            resp, _ = self._ask("POST", "/api/save-flash", b"old", X_Flash_Seq="0")
            self.assertEqual(resp.status, 409)
            esp_emu.write_flash("emu://w", 0x1000, image, erase=True)
            self.assertEqual(esp_emu.read_flash("emu://w", 0x0FFF, 6), b"\xffAPP!\xff")
            with self.assertRaisesRegex(esp_emu.EmuError, "don't fit"):
                esp_emu.write_flash("emu://w", 0x8FFE, image)

    def test_a_body_length_that_is_no_size_gets_an_answer(self) -> None:
        for length in ("-1", "many"):
            resp, _ = self._ask("POST", "/api/reset", Origin="https://evil.example", Content_Length=length)
            self.assertEqual(resp.status, 403)

    def test_a_display_server_that_answers_nonsense_is_still_stopped(self) -> None:
        inst = {"name": "w", "engine": "wasm", "displayPort": 1}
        with (
            mock.patch.object(esp_emu, "get_instance", return_value=inst),
            mock.patch.object(esp_emu, "_terminate_instance") as terminate,
            mock.patch.object(esp_emu.urllib.request, "urlopen", side_effect=http.client.BadStatusLine("?")),
        ):
            res = esp_emu.stop_instance("w")
        terminate.assert_called_once_with(inst)
        self.assertIn("may be lost", res["note"])

    def test_a_page_that_never_saves_is_an_error(self) -> None:
        image = self.flash.with_name("app.bin")
        image.write_bytes(b"APP!")
        self.srv._wasm_ready_event.set()
        with (
            mock.patch.object(esp_emu, "_running_instance", return_value=self.inst),
            mock.patch.object(self.srv._flash_saved_event, "wait", return_value=False),
        ):
            with self.assertRaisesRegex(esp_emu.EmuError, "didn't save its flash"):
                esp_emu.write_flash("emu://w", 0, image)
            with self.assertRaisesRegex(esp_emu.EmuError, "didn't save its flash"):
                esp_emu.read_flash("emu://w", 0, 4)
        self.assertEqual(self.flash.read_bytes(), bytes(0x9000))

    @unittest.skipIf(os.name == "nt", "the native engine doesn't run on Windows")
    def test_native_flash_and_ptable_paths_have_no_spaces(self) -> None:
        sent = []
        spaced = self.flash.with_name("a temp dir")
        spaced.mkdir()
        image = spaced / "my app.bin"
        image.write_bytes(b"APP!")

        def control(_port, cmd, **_kw):
            words = cmd.split()
            sent.append(words[0])
            if words[0] == "write-region":
                self.assertTrue(Path(words[2]).is_absolute())
                self.assertEqual(Path(words[2]).read_bytes(), b"APP!")
            elif words[0] == "read-region":
                Path(words[3]).write_bytes(b"1234")
            return "ok"

        cwd = os.getcwd()
        os.chdir(spaced)
        self.addCleanup(os.chdir, cwd)
        inst = {"name": "n", "engine": "native", "controlPort": 1}
        with (
            mock.patch.object(esp_emu, "_running_instance", return_value=inst),
            mock.patch.object(tempfile, "tempdir", str(spaced)),
            mock.patch.object(emu_display, "send_control", side_effect=control),
        ):
            esp_emu.write_flash("emu://n", 0x10000, Path(image.name))
            self.assertEqual(esp_emu.read_flash("emu://n", 0x8000, 4), b"1234")
        self.assertEqual(sent, ["write-region", "reset", "read-region"])



if __name__ == "__main__":
    unittest.main()
