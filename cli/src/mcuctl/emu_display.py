# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""Auto-layered display capture, live viewer server, and WASM/UART bridge for ``esp-emu``.

Combines four display/runtime layers behind one loopback HTTP server
(``http://127.0.0.1:<port>/``) embeddable in Desktop (Tauri), VS Code webviews,
and the ``mcuctl`` browser UI:

1. **Hardware capture (``--cosim-tcp``)**: attaches to ``esp-emu`` over its
   hand-framed protobuf co-simulation socket to receive live MIPI-DSI frames
   (ESP32-P4) and SPI/QSPI LCD writes (ST7789/ILI9341/QSPI panels) and encodes
   them to PNG using only the Python standard library.
2. **HttpDisplay proxy (``/remote/``)**: detects and proxies the firmware's
   own HTTP/WebSocket ``/display/`` server (including touch/mouse/keyboard).
3. **Optional ``httpdisplay.mirror()`` trigger**: activates OmniPython's
   ``displaydev.httpdisplay.mirror()`` over the UART socket for framebuffer
   panels (such as parallel RGB displays) that have no hardware cosim sink.
4. **WASM engine host (Windows / ``--engine wasm``)**: serves the downloaded
   ``esp-emu`` WebAssembly bundle, connects it to ``esp-emu-relay``, and
   bridges UART0 over WebSocket to a loopback TCP socket so ``emu://`` and
   ``socket://`` work identically when no native ``esp-emu`` binary exists.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import http.server
import json
import os
import select
import socket
import socketserver
import struct
import subprocess
import threading
import time
import urllib.parse
import zlib
from pathlib import Path
from typing import Any, Optional

_WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

_MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".wasm": "application/wasm",
    ".json": "application/json",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}


# ---------------------------------------------------------------------------
# Pure-Python PNG encoder (RGB888 -> PNG bytes)
# ---------------------------------------------------------------------------

def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)


def encode_png_rgb(width: int, height: int, rgb: bytes) -> bytes:
    """Encode packed 24-bit RGB888 rows into a valid PNG byte string."""
    if width <= 0 or height <= 0:
        raise ValueError("PNG dimensions must be positive")
    stride = width * 3
    if len(rgb) < stride * height:
        raise ValueError(f"RGB buffer too short ({len(rgb)} < {stride * height})")
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # filter type 0 (None)
        off = y * stride
        raw.extend(rgb[off : off + stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw), level=4))
        + _png_chunk(b"IEND", b"")
    )


def _rgb565le_to_rgb888(row: bytes) -> bytes:
    out = bytearray((len(row) // 2) * 3)
    j = 0
    for (px,) in struct.iter_unpack("<H", row[: len(row) & ~1]):
        r = (px >> 11) & 0x1F
        g = (px >> 5) & 0x3F
        b = px & 0x1F
        out[j] = (r << 3) | (r >> 2)
        out[j + 1] = (g << 2) | (g >> 4)
        out[j + 2] = (b << 3) | (b >> 2)
        j += 3
    return bytes(out)


def _bgr888_to_rgb888(row: bytes) -> bytes:
    out = bytearray(row)
    out[0::3], out[2::3] = row[2::3], row[0::3]
    return bytes(out)


# ---------------------------------------------------------------------------
# Minimal esp-emu cosim-tcp protobuf wire codec (no external protobuf library)
# ---------------------------------------------------------------------------

def _varint(n: int) -> bytes:
    out = bytearray()
    while n > 0x7F:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def _pb_varint(num: int, val: int) -> bytes:
    return _varint(num << 3) + _varint(val)


def _pb_ld(num: int, payload: bytes) -> bytes:
    return _varint((num << 3) | 2) + _varint(len(payload)) + payload


def _pb_read_varint(buf: bytes, i: int) -> tuple[int, int]:
    v, shift = 0, 0
    while i < len(buf):
        b = buf[i]
        i += 1
        v |= (b & 0x7F) << shift
        if not (b & 0x80):
            return v, i
        shift += 7
    return v, i


def _pb_decode(buf: bytes) -> dict[int, Any]:
    out: dict[int, Any] = {}
    i = 0
    n = len(buf)
    while i < n:
        tag, i = _pb_read_varint(buf, i)
        num, wire = tag >> 3, tag & 7
        if wire == 0:
            v, i = _pb_read_varint(buf, i)
        elif wire == 1:
            v, i = buf[i : i + 8], i + 8
        elif wire == 2:
            ln, i = _pb_read_varint(buf, i)
            v, i = buf[i : i + ln], i + ln
        elif wire == 5:
            v, i = buf[i : i + 4], i + 4
        else:
            break
        out[num] = v
    return out


def _cosim_register(name: str, claims: list[bytes]) -> bytes:
    reg = _pb_varint(1, 1) + _pb_ld(2, name.encode("utf-8")) + b"".join(_pb_ld(3, c) for c in claims)
    return _pb_ld(4, reg)


def _cosim_dsi_claim(vc: int = 0) -> bytes:
    return _pb_ld(20, _pb_varint(1, vc))


def _cosim_spi_claim(cs_pin: int, clk_pin: Optional[int] = None, mosi_pin: Optional[int] = None) -> bytes:
    """Claim the device on ``cs_pin``.

    Firmware that shares the bus with another device drives the chip select as a plain
    GPIO. The emulator then finds the bus by its clock or data pin.
    """
    claim = _pb_varint(1, cs_pin)
    if clk_pin is not None:
        claim += _pb_varint(2, clk_pin)
    if mosi_pin is not None:
        claim += _pb_varint(3, mosi_pin)
    return _pb_ld(3, claim)


def _cosim_bus_reply(cid: int, data: bytes, ack: bool = True, op: int = 2) -> bytes:
    r = _pb_varint(1, cid) + _pb_varint(2, int(ack)) + _pb_ld(3, data) + _pb_varint(4, op)
    return _pb_ld(8, r)


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    chunks: list[bytes] = []
    got = 0
    while got < n:
        chunk = sock.recv(n - got)
        if not chunk:
            return b""
        chunks.append(chunk)
        got += len(chunk)
    return b"".join(chunks)


# ---------------------------------------------------------------------------
# Hardware display capture worker (MIPI-DSI + SPI/QSPI LCD)
# ---------------------------------------------------------------------------

_MAX_LCD_SIDE = 512


class _SpiLcdModel:
    """Minimal ST7789 / ILI9341 / QSPI panel framebuffer tracker.

    Inversion (INVON, INVOFF) is ignored. A driver turns it on for glass that shows
    colours inverted, so the colours it sends are the ones a viewer sees.
    """

    def __init__(self, dc_pin: Optional[int]) -> None:
        self.dc_pin = dc_pin
        self.fb = bytearray(_MAX_LCD_SIDE * _MAX_LCD_SIDE * 3)
        self.reset()

    def reset(self) -> None:
        self.cmd: Optional[int] = None
        self.args = bytearray()
        self.head = b""
        self.xs, self.xe = 0, _MAX_LCD_SIDE - 1
        self.ys, self.ye = 0, _MAX_LCD_SIDE - 1
        self.x = self.y = 0
        # The part of the controller's memory drawn on so far. Many panels are narrower
        # than the memory and start partway in, as a 170 pixel ST7789 does at column 35.
        self.left = self.top = _MAX_LCD_SIDE
        self.right = self.bottom = 0
        self.odd = b""
        self.windows = 0

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    def transfer(self, t: dict[int, Any]) -> bool:
        before = self.windows
        if 6 in t:
            phase = _pb_decode(t[6])
            data = phase.get(3, b"")
            if data:
                self._command(data[-1])
        tx = t.get(3, b"")
        if self.dc_pin is None:
            if len(self.head) < 4:
                take = 4 - len(self.head)
                self.head, tx = self.head + tx[:take], tx[take:]
                if len(self.head) == 4:
                    self._command(self.head[2])
            if tx and len(self.head) == 4:
                self._data(tx)
            if not t.get(12, 0):
                self.head = b""
        elif tx:
            dc_high = (t.get(5, 0) >> self.dc_pin) & 1
            if dc_high:
                self._data(tx)
            else:
                for b in tx:
                    self._command(b)
        return self.windows > before

    def _command(self, c: int) -> None:
        self._flush_args()
        self.cmd = c
        self.args = bytearray()
        if c == 0x01:
            self.reset()
        elif c == 0x2C:
            self.x, self.y = self.xs, self.ys
            self.odd = b""

    def _data(self, tx: bytes) -> None:
        if self.cmd in (0x2C, 0x3C):
            self._pixels(tx)
        else:
            self.args.extend(tx)

    def _flush_args(self) -> None:
        a = self.args
        if self.cmd == 0x2A and len(a) >= 4:
            self.xs, self.xe = (a[0] << 8) | a[1], (a[2] << 8) | a[3]
        elif self.cmd == 0x2B and len(a) >= 4:
            self.ys, self.ye = (a[0] << 8) | a[1], (a[2] << 8) | a[3]

    def _pixels(self, tx: bytes) -> None:
        buf = self.odd + tx
        n = len(buf) & ~1
        self.odd = buf[n:]
        fb = self.fb
        for i in range(0, n, 2):
            p = (buf[i] << 8) | buf[i + 1]
            if self.x < _MAX_LCD_SIDE and self.y < _MAX_LCD_SIDE:
                o = (self.y * _MAX_LCD_SIDE + self.x) * 3
                fb[o] = ((p >> 8) & 0xF8) | (p >> 13)
                fb[o + 1] = ((p >> 3) & 0xFC) | ((p >> 9) & 0x3)
                fb[o + 2] = ((p << 3) & 0xF8) | ((p >> 2) & 0x7)
                if self.x < self.left:
                    self.left = self.x
                if self.x >= self.right:
                    self.right = self.x + 1
                if self.y < self.top:
                    self.top = self.y
                if self.y >= self.bottom:
                    self.bottom = self.y + 1
            self.x += 1
            if self.x > self.xe:
                self.x = self.xs
                self.y += 1
                if self.y > self.ye:
                    self.y = self.ys
                    self.windows += 1

    def rgb_bytes(self) -> tuple[int, int, bytes]:
        w, h = self.width, self.height
        if w <= 0 or h <= 0:
            return 0, 0, b""
        out = bytearray(w * h * 3)
        for y in range(h):
            src = ((self.top + y) * _MAX_LCD_SIDE + self.left) * 3
            dst = y * w * 3
            out[dst : dst + w * 3] = self.fb[src : src + w * 3]
        return w, h, bytes(out)


class HardwareDisplayCapture:
    """Background ``--cosim-tcp`` consumer capturing MIPI-DSI and/or SPI/QSPI frames."""

    def __init__(
        self,
        cosim_port: int,
        *,
        enable_dsi: bool = False,
        lcd_cs: Optional[int] = None,
        lcd_dc: Optional[int] = None,
        lcd_sck: Optional[int] = None,
        lcd_mosi: Optional[int] = None,
    ) -> None:
        self.cosim_port = cosim_port
        self.enable_dsi = enable_dsi
        self.lcd_cs = lcd_cs
        self.lcd_dc = lcd_dc
        self.lcd_sck = lcd_sck
        self.lcd_mosi = lcd_mosi
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

        self._dsi_w = 0
        self._dsi_h = 0
        self._dsi_bpp = 0
        self._dsi_fb = bytearray()
        self._lcd = _SpiLcdModel(lcd_dc) if lcd_cs is not None else None

        self._seq = 0
        self._source = ""
        self._width = 0
        self._height = 0
        self._png_cache: bytes = b""
        self._png_seq = -1

    def start(self) -> None:
        if not self.enable_dsi and self.lcd_cs is None:
            return
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def info(self) -> dict[str, Any]:
        with self._lock:
            return {
                "available": self._seq > 0 and self._width > 0 and self._height > 0,
                "source": self._source or None,
                "width": self._width,
                "height": self._height,
                "seq": self._seq,
            }

    def latest_png(self) -> tuple[int, bytes]:
        with self._lock:
            if self._seq <= 0 or self._width <= 0 or self._height <= 0:
                return 0, b""
            if self._png_seq == self._seq and self._png_cache:
                return self._seq, self._png_cache
            if self._source == "dsi" and self._dsi_fb:
                w, h, bpp = self._dsi_w, self._dsi_h, self._dsi_bpp
                stride = w * bpp
                rgb = bytearray()
                conv = _bgr888_to_rgb888 if bpp == 3 else _rgb565le_to_rgb888
                for y in range(h):
                    rgb.extend(conv(bytes(self._dsi_fb[y * stride : (y + 1) * stride])))
                png = encode_png_rgb(w, h, bytes(rgb))
            elif self._source == "lcd" and self._lcd is not None:
                w, h, rgb_b = self._lcd.rgb_bytes()
                if not rgb_b:
                    return 0, b""
                png = encode_png_rgb(w, h, rgb_b)
            else:
                return 0, b""
            self._png_cache = png
            self._png_seq = self._seq
            return self._seq, png

    def _run(self) -> None:
        claims: list[bytes] = []
        if self.enable_dsi:
            claims.append(_cosim_dsi_claim(0))
        if self.lcd_cs is not None:
            claims.append(_cosim_spi_claim(self.lcd_cs, self.lcd_sck, self.lcd_mosi))
        if not claims:
            return

        while not self._stop.is_set():
            sock: Optional[socket.socket] = None
            try:
                sock = socket.create_connection(("127.0.0.1", self.cosim_port), timeout=2.0)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.settimeout(1.0)
                reg = _cosim_register("mcuctl-display", claims)
                sock.sendall(struct.pack("<I", len(reg)) + reg)
                # Read RegisterAck
                if not self._read_frame(sock):
                    continue
                while not self._stop.is_set():
                    try:
                        frame = self._read_frame(sock)
                    except socket.timeout:
                        continue
                    if frame is None:
                        break
                    topic, payload = frame
                    self._handle_frame(sock, topic, payload)
            except OSError:
                time.sleep(0.25)
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

    def _read_frame(self, sock: socket.socket) -> Optional[tuple[str, bytes]]:
        head = _recv_exact(sock, 4)
        if len(head) < 4:
            return None
        (n,) = struct.unpack("<I", head)
        if n < 2 or n > 4 * 1024 * 1024:
            return None
        body = _recv_exact(sock, n)
        if len(body) < n:
            return None
        (tlen,) = struct.unpack("<H", body[:2])
        return body[2 : 2 + tlen].decode("utf-8", "replace"), body[2 + tlen :]

    def _handle_frame(self, sock: socket.socket, topic: str, payload: bytes) -> None:
        if topic == "SIM/RESET" and self._lcd is not None:
            with self._lock:
                self._lcd.reset()
            return
        msg = _pb_decode(payload)

        # MIPI-DSI event (field 36)
        if 36 in msg:
            ev = _pb_decode(msg[36])
            if 2 in ev:  # DsiFormat
                f = _pb_decode(ev[2])
                w, h, fmt = f.get(2, 0), f.get(3, 0), f.get(4, 0)
                bpp = {1: 2, 2: 3}.get(fmt, 0)
                if w > 0 and h > 0 and bpp:
                    with self._lock:
                        if (w, h, bpp) != (self._dsi_w, self._dsi_h, self._dsi_bpp):
                            self._dsi_w, self._dsi_h, self._dsi_bpp = w, h, bpp
                            self._dsi_fb = bytearray(w * h * bpp)
                            self._width, self._height = w, h
                            self._source = "dsi"
            elif 3 in ev:  # DsiRows
                r = _pb_decode(ev[3])
                y = r.get(2, 0)
                pixels = r.get(4, b"")
                with self._lock:
                    if self._dsi_w and self._dsi_bpp:
                        at = y * self._dsi_w * self._dsi_bpp
                        end = at + len(pixels)
                        if end <= len(self._dsi_fb):
                            self._dsi_fb[at:end] = pixels
                            self._source = "dsi"
                            self._width, self._height = self._dsi_w, self._dsi_h
                            self._seq += 1

        # SPI BusRequest (field 7 -> field 3)
        if 7 in msg and self._lcd is not None:
            br = _pb_decode(msg[7])
            if 3 in br:
                cid = br.get(1, 0)
                spi = _pb_decode(br[3])
                rx_len = spi.get(4, 0)
                with self._lock:
                    updated = self._lcd.transfer(spi)
                    if updated or (self._lcd.width > 0 and self._seq == 0):
                        self._source = "lcd"
                        self._width = self._lcd.width
                        self._height = self._lcd.height
                        self._seq += 1
                if rx_len:
                    rep = _cosim_bus_reply(cid, bytes(rx_len))
                    sock.sendall(struct.pack("<I", len(rep)) + rep)


# ---------------------------------------------------------------------------
# UART TCP <-> WebSocket bridge (used when running esp-emu-wasm on Windows)
# ---------------------------------------------------------------------------

class UartBridge:
    """Loopback TCP serial port whose other end is the WASM page or a USB console."""

    def __init__(self, uart_port: int) -> None:
        self.uart_port = uart_port
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._tcp_sock: Optional[socket.socket] = None
        self._tcp_client: Optional[socket.socket] = None
        self._ws_send: Optional[Any] = None
        self._claimed = False
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", self.uart_port))
        srv.listen(2)
        srv.settimeout(0.5)
        self._tcp_sock = srv
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            for s in (self._tcp_client, self._tcp_sock):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass
            self._tcp_client = None
            self._tcp_sock = None

    def has_client(self) -> bool:
        with self._lock:
            return self._tcp_client is not None

    def has_page(self) -> bool:
        """True while a display page is running the emulator."""
        with self._lock:
            return self._claimed

    def claim(self) -> bool:
        """Make the calling page the one that runs the emulator; False when one already does."""
        with self._lock:
            if self._claimed:
                return False
            self._claimed = True
            return True

    def release(self) -> None:
        with self._lock:
            self._claimed = False
            self._ws_send = None

    def attach_ws(self, send_bytes_cb: Any) -> None:
        with self._lock:
            self._ws_send = send_bytes_cb

    def push_from_wasm(self, data: bytes) -> None:
        """Bytes emitted by the WASM chip's UART0 -> forward to the connected TCP client."""
        if not data:
            return
        with self._lock:
            client = self._tcp_client
        if client is not None:
            try:
                client.sendall(data)
            except OSError:
                with self._lock:
                    if self._tcp_client is client:
                        self._tcp_client = None

    def _accept_loop(self) -> None:
        assert self._tcp_sock is not None
        while not self._stop.is_set():
            try:
                client, _ = self._tcp_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            client.settimeout(0.2)
            with self._lock:
                old = self._tcp_client
                self._tcp_client = client
            if old is not None:
                try:
                    old.close()
                except OSError:
                    pass
            try:
                while not self._stop.is_set():
                    try:
                        chunk = client.recv(4096)
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    with self._lock:
                        # With no page open there is no chip to hear this.
                        cb = self._ws_send
                    if cb is not None:
                        try:
                            cb(chunk)
                        except Exception:
                            pass
            except OSError:
                pass
            finally:
                with self._lock:
                    if self._tcp_client is client:
                        self._tcp_client = None
                try:
                    client.close()
                except OSError:
                    pass


class StdioConsole:
    """Serves the emulator's stdin and stdout as the instance's serial port.

    ``esp-emu --uart-tcp`` carries UART0 alone. A console on USB Serial/JTAG or USB
    CDC is only on the emulator's stdin and stdout, which are FIFOs here.
    """

    def __init__(self, bridge: UartBridge, stdin_fifo: Path, stdout_fifo: Path, log_path: Path) -> None:
        self._bridge = bridge
        # Opened for both directions, so neither end sees EOF while the other is closed.
        self._stdin = os.open(stdin_fifo, os.O_RDWR)
        self._stdout = os.open(stdout_fifo, os.O_RDWR)
        self._log_path = log_path

    def start(self) -> None:
        self._bridge.attach_ws(self._write)
        threading.Thread(target=self._pump, daemon=True).start()

    def _write(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            view = view[os.write(self._stdin, view) :]

    def _pump(self) -> None:
        with open(self._log_path, "ab", buffering=0) as log:
            while True:
                try:
                    data = os.read(self._stdout, 4096)
                except OSError:
                    return
                log.write(data)
                self._bridge.push_from_wasm(data)


# ---------------------------------------------------------------------------
# Control channel helper + HttpDisplay probe / mirror helper
# ---------------------------------------------------------------------------

def send_control(control_port: int, command: str, timeout: float = 5.0) -> str:
    """Send one command line to ``esp-emu --control-tcp`` and return its reply."""
    if not control_port:
        raise RuntimeError("this emulator instance has no control channel")
    with socket.create_connection(("127.0.0.1", control_port), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall((command.strip() + "\n").encode("utf-8"))
        s.shutdown(socket.SHUT_WR)
        chunks: list[bytes] = []
        while True:
            b = s.recv(4096)
            if not b:
                break
            chunks.append(b)
    return b"".join(chunks).decode("utf-8", "replace").strip()


def probe_remote_display(http_port: int, timeout: float = 0.5) -> bool:
    """True when the emulated firmware serves ``/display/`` (or ``/``) on ``http_port``."""
    if not http_port:
        return False
    for path in ("/display/", "/"):
        conn: Optional[http.client.HTTPConnection] = None
        try:
            conn = http.client.HTTPConnection("127.0.0.1", http_port, timeout=timeout)
            conn.request("GET", path)
            resp = conn.getresponse()
            body = resp.read(2048)
            if resp.status == 200 and (path == "/display/" or b"display" in body.lower() or b"canvas" in body.lower()):
                return True
        except OSError:
            return False
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return False


def trigger_remote_mirror(uart_port: int) -> dict[str, Any]:
    """Start ``displaydev.httpdisplay.mirror()`` on a running MicroPython board over UART."""
    if not uart_port:
        return {"ok": False, "error": "no UART TCP port available"}
    from . import rawpaste

    tr = None
    try:
        tr = rawpaste.open_serial_transport(
            f"socket://127.0.0.1:{uart_port}", 115200, paced=lambda: False, lines_low=False
        )
        tr.use_raw_paste = False
        tr.enter_raw_repl(soft_reset=False, timeout_overall=10)
        # The guest may be running a firmware release from before OmniPython 0.11.
        out = tr.exec(
            "import board_config\n"
            "try:\n"
            "    from displaydev.httpdisplay import mirror\n"
            "except ImportError:\n"
            "    from displaydev.remotedisplay import mirror\n"
            "_d = getattr(board_config, 'display_drv', None)\n"
            "if _d is None:\n"
            "    raise RuntimeError('board_config has no display_drv')\n"
            "try:\n"
            "    mirror(_d, port=80, password=None, advertise=False)\n"
            "except TypeError:\n"
            "    mirror(_d)\n"
            "print('MIRROR_OK')\n"
        )
        tr.exit_raw_repl()
        text = out.decode("utf-8", "replace").strip() if isinstance(out, (bytes, bytearray)) else str(out)
        return {"ok": "MIRROR_OK" in text, "output": text}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        if tr is not None:
            try:
                tr.close()
            except Exception:
                pass


def _png_dimensions(png_bytes: bytes) -> tuple[int, int]:
    """Return ``(width, height)`` from a PNG IHDR chunk, or ``(0, 0)``."""
    if len(png_bytes) >= 24 and png_bytes[:8] == b"\x89PNG\r\n\x1a\n" and png_bytes[12:16] == b"IHDR":
        w, h = struct.unpack(">II", png_bytes[16:24])
        return int(w), int(h)
    return 0, 0


# ---------------------------------------------------------------------------
# Display viewer HTML page (supports Native HW + HttpDisplay + WASM engine)
# ---------------------------------------------------------------------------

_VIEWER_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>mcuctl ESP32 Display</title>
<style>
  :root {
    --bg: #14161a; --bar: #1e222a; --border: #2f3542;
    --fg: #e4e8ef; --muted: #8b95a7; --accent: #4c9aff;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; height: 100%; background: var(--bg); color: var(--fg);
    font: 13px/1.4 system-ui, -apple-system, Segoe UI, sans-serif; display: flex; flex-direction: column; }
  header { display: flex; align-items: center; gap: 8px; padding: 6px 10px;
    background: var(--bar); border-bottom: 1px solid var(--border); flex-wrap: wrap; }
  .title { font-weight: 600; }
  .badge { font-size: 11px; padding: 2px 6px; border-radius: 4px;
    background: #263042; color: #9ec5ff; text-transform: uppercase; letter-spacing: .04em; }
  .spacer { flex: 1; }
  button, select { background: #262b36; color: var(--fg); border: 1px solid var(--border);
    border-radius: 4px; padding: 4px 8px; font: inherit; cursor: pointer; }
  button:hover { border-color: var(--accent); }
  button:disabled { opacity: .5; cursor: default; }
  main { flex: 1; position: relative; display: flex; align-items: center; justify-content: center;
    overflow: hidden; background: #0c0e12; }
  #hw-canvas { max-width: 100%; max-height: 100%; image-rendering: pixelated; display: none; }
  #remote-frame { width: 100%; height: 100%; border: 0; display: none; background: #000; }
  #placeholder { text-align: center; color: var(--muted); padding: 24px; max-width: 460px; }
  #placeholder h2 { color: var(--fg); font-size: 15px; margin: 0 0 8px; }
  #wasm-log { height: 120px; overflow: auto; background: #0a0c10; border-top: 1px solid var(--border);
    font: 12px/1.35 ui-monospace, SFMono-Regular, Menlo, monospace; padding: 6px 10px;
    white-space: pre-wrap; display: none; }
  footer { font-size: 11px; color: var(--muted); padding: 4px 10px;
    background: var(--bar); border-top: 1px solid var(--border); display: flex; gap: 12px; }
</style>
</head>
<body>
<header>
  <span class="title" id="inst-title">ESP32 Emulator</span>
  <span class="badge" id="chip-badge">…</span>
  <span class="badge" id="engine-badge">native</span>
  <div class="spacer"></div>
  <select id="mode-select" title="Display source">
    <option value="auto">Auto</option>
    <option value="remote">Remote Display</option>
    <option value="hw">Hardware Capture</option>
  </select>
  <button id="mirror-btn" title="Start displaydev.httpdisplay.mirror() on board">Mirror</button>
  <button id="shot-btn" title="Save current hardware frame as PNG">Screenshot</button>
  <button id="reset-btn" title="Hard reset emulated chip">Reset</button>
</header>
<main>
  <canvas id="hw-canvas"></canvas>
  <iframe id="remote-frame" allow="fullscreen"></iframe>
  <div id="placeholder">
    <h2 id="ph-title">Waiting for display…</h2>
    <p id="ph-body">Hardware capture (MIPI-DSI / SPI LCD) and HTTP <code>/display/</code> appear automatically when the firmware initializes its screen.</p>
  </div>
</main>
<pre id="wasm-log"></pre>
<footer>
  <span id="status-text">Connecting…</span>
  <span class="spacer"></span>
  <span id="ports-text"></span>
</footer>
<script type="module">
const $ = (id) => document.getElementById(id);
const canvas = $("hw-canvas");
const ctx = canvas.getContext("2d");
const iframe = $("remote-frame");
const placeholder = $("placeholder");
const modeSelect = $("mode-select");
const statusText = $("status-text");
const portsText = $("ports-text");
const wasmLog = $("wasm-log");

let lastSeq = 0;
let remoteLoaded = false;
let currentMode = "auto";
let latestStatus = null;
let lastResetSeq = 0;
let lastFlushSeq = 0;
let wasmFlushNow = null;
let wasmFlashWritten = null;

modeSelect.addEventListener("change", () => {
  currentMode = modeSelect.value;
  applyLayer();
});

$("reset-btn").addEventListener("click", async () => {
  if (window.__wasmReset) {
    window.__wasmReset();
    statusText.textContent = "Reset complete";
    return;
  }
  await fetch("/api/reset", { method: "POST" });
  statusText.textContent = "Reset sent";
});

$("shot-btn").addEventListener("click", () => {
  if (window.__wasmLocalCanvas && canvas.width > 0 && canvas.height > 0) {
    canvas.toBlob((blob) => {
      if (!blob) return;
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = `${(latestStatus && latestStatus.name) || "esp-emu"}.png`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 5000);
    }, "image/png");
    return;
  }
  const a = document.createElement("a");
  a.href = `/api/frame.png?ts=${Date.now()}`;
  a.download = `${(latestStatus && latestStatus.name) || "esp-emu"}.png`;
  a.click();
});

$("mirror-btn").addEventListener("click", async () => {
  $("mirror-btn").disabled = true;
  statusText.textContent = "Starting httpdisplay.mirror()…";
  try {
    const r = await fetch("/api/mirror", { method: "POST" });
    const data = await r.json();
    if (data.queued) {
      statusText.textContent = "Mirror requested via connected REPL…";
    } else {
      statusText.textContent = data.ok ? "Mirror active on /display/" : `Mirror: ${data.error || "failed"}`;
    }
  } catch (e) {
    statusText.textContent = `Mirror error: ${e}`;
  } finally {
    $("mirror-btn").disabled = false;
  }
});

function applyLayer() {
  if (!latestStatus) return;
  const hwAvail = !!(window.__wasmHasFrame || (latestStatus.hwFrame && latestStatus.hwFrame.available));
  const remAvail = !!(latestStatus.remoteDisplay && latestStatus.remoteDisplay.available);
  let pick = "none";
  if (currentMode === "hw" && hwAvail) pick = "hw";
  else if (currentMode === "remote" && remAvail) pick = "remote";
  else if (currentMode === "auto") {
    if (remAvail) pick = "remote";
    else if (hwAvail) pick = "hw";
  }

  canvas.style.display = pick === "hw" ? "block" : "none";
  iframe.style.display = pick === "remote" ? "block" : "none";
  placeholder.style.display = pick === "none" ? "block" : "none";

  if (pick === "remote" && !remoteLoaded) {
    remoteLoaded = true;
    iframe.src = latestStatus.remoteDisplay.proxyPath || "/remote/display/";
  }
}

async function pollFrame() {
  if (window.__wasmLocalCanvas) return;
  if (!latestStatus || !latestStatus.hwFrame || !latestStatus.hwFrame.available) return;
  const seq = latestStatus.hwFrame.seq || 0;
  if (seq <= lastSeq) return;
  try {
    const resp = await fetch(`/api/frame.png?seq=${seq}`);
    if (!resp.ok) return;
    const blob = await resp.blob();
    const bmp = await createImageBitmap(blob);
    if (canvas.width !== bmp.width || canvas.height !== bmp.height) {
      canvas.width = bmp.width;
      canvas.height = bmp.height;
    }
    ctx.drawImage(bmp, 0, 0);
    bmp.close();
    lastSeq = seq;
  } catch { /* retry next tick */ }
}

async function pollStatus() {
  try {
    const resp = await fetch("/api/status");
    if (!resp.ok) return;
    const st = await resp.json();
    latestStatus = st;
    if (lastResetSeq === 0 && typeof st.wasmResetSeq === "number") {
      lastResetSeq = st.wasmResetSeq;
    } else if (typeof st.wasmResetSeq === "number" && st.wasmResetSeq > lastResetSeq) {
      lastResetSeq = st.wasmResetSeq;
      if (window.__wasmReset) window.__wasmReset();
    }
    if (lastFlushSeq === 0 && typeof st.flushFlashSeq === "number") {
      lastFlushSeq = st.flushFlashSeq;
    } else if (typeof st.flushFlashSeq === "number" && st.flushFlashSeq > lastFlushSeq) {
      lastFlushSeq = st.flushFlashSeq;
      if (wasmFlushNow) void wasmFlushNow();
    }
    if (wasmFlashWritten) wasmFlashWritten(st.flashSeq);
    $("inst-title").textContent = `emu://${st.name}`;
    $("chip-badge").textContent = st.chip || "esp32";
    $("engine-badge").textContent = st.engine || "native";
    if (st.displayKind === "rgb") {
      $("ph-title").textContent = "The emulator is running";
      $("ph-body").textContent = "An RGB panel's picture isn't shown live. mcuctl emu screen saves it as a PNG.";
    } else if (st.engine === "wasm" && st.chip !== "esp32p4" && st.displayKind !== "dsi") {
      $("ph-title").textContent = "The emulator is running";
      $("ph-body").textContent = "In a browser, only a MIPI-DSI panel's picture is shown. The firmware runs as usual.";
    }
    const parts = [];
    if (st.uartPort) parts.push(`UART :${st.uartPort}`);
    if (st.httpPort) parts.push(`HTTP :${st.httpPort}`);
    if (st.webreplPort) parts.push(`WebREPL :${st.webreplPort}`);
    portsText.textContent = parts.join(" · ");

    const hw = st.hwFrame || {};
    const rem = st.remoteDisplay || {};
    if (rem.available && hw.available) {
      statusText.textContent = `HttpDisplay + HW (${hw.source} ${hw.width}x${hw.height})`;
    } else if (rem.available) {
      statusText.textContent = "HttpDisplay live (/display/)";
    } else if (hw.available) {
      statusText.textContent = `Hardware capture (${hw.source} ${hw.width}x${hw.height} #${hw.seq})`;
    } else if (st.engine === "wasm") {
      statusText.textContent = window.__wasmState || "Starting WASM emulator…";
    } else {
      statusText.textContent = st.displayKind
        ? `Waiting for ${st.displayKind.toUpperCase()} or /display/…`
        : "Running — waiting for display";
    }

    if (st.engine === "wasm" && !window.__wasmBooted) {
      if (st.wasmPage) {
        window.__wasmState = "Running in another window; showing its display here";
      } else {
        window.__wasmBooted = true;
        void startWasm(st);
      }
    }
    applyLayer();
    await pollFrame();
  } catch {
    statusText.textContent = "Display server disconnected";
  }
}

function parseI2cDevs(specs, i2cBuses) {
  const map = new Map();
  const busEntries = Object.entries(i2cBuses || {});
  const soleBus = busEntries.length === 1 ? busEntries[0][1] : null;
  for (const raw of (specs || [])) {
    const parts = String(raw).split(",");
    const first = parts[0] || "";
    let port = null;
    let addrStr = first;
    if (first.includes(":")) {
      const [pStr, aStr] = first.split(":", 2);
      port = parseInt(pStr, 10);
      addrStr = aStr;
    }
    const addr = parseInt(addrStr, 0);
    if (!Number.isFinite(addr) || addr < 0 || addr > 0x7f) continue;
    const opts = parts.slice(1);
    const width = opts.includes("width=2") ? 2 : 1;
    const regMask = width === 2 ? 0xffff : 0xff;
    let fill = 0;
    let sclPin = null;
    let sdaPin = null;
    const regs = new Map();
    for (const opt of opts) {
      if (opt === "width=1" || opt === "width=2") {
        continue;
      } else if (opt.startsWith("fill=")) {
        fill = parseInt(opt.slice(5), 0) & 0xff;
      } else if (opt.startsWith("scl=")) {
        const v = parseInt(opt.slice(4), 0);
        if (Number.isFinite(v)) sclPin = v;
      } else if (opt.startsWith("sda=")) {
        const v = parseInt(opt.slice(4), 0);
        if (Number.isFinite(v)) sdaPin = v;
      } else if (opt.startsWith("reg=")) {
        const rest = opt.slice(4);
        if (rest.includes("=")) {
          const [rk, rv] = rest.split("=", 2);
          regs.set(parseInt(rk, 0) & regMask, parseInt(rv, 0) & 0xff);
        }
      }
    }
    if (sclPin === null || sdaPin === null) {
      const busPins = (Number.isFinite(port) ? (i2cBuses || {})[String(port)] : null) || soleBus;
      if (busPins) {
        if (sclPin === null && Number.isFinite(busPins.scl)) sclPin = busPins.scl;
        if (sdaPin === null && Number.isFinite(busPins.sda)) sdaPin = busPins.sda;
      }
    }
    if (!map.has(addr)) map.set(addr, []);
    map.get(addr).push({
      port: Number.isFinite(port) ? port : null,
      sclPin,
      sdaPin,
      width,
      fill,
      regs,
      lastReg: 0,
      peerName: null,
    });
  }
  return map;
}

// A hidden or minimised page gets its timers slowed to one a second or less,
// which would stall the emulator with it. A worker's timers keep their pace.
const timerWorker = new Worker(URL.createObjectURL(new Blob([
  "onmessage = (e) => setTimeout(() => postMessage(e.data.id), e.data.ms);",
], { type: "text/javascript" })));
const timerCalls = new Map();
let timerId = 0;
timerWorker.onmessage = (e) => {
  const fn = timerCalls.get(e.data);
  timerCalls.delete(e.data);
  if (fn) fn();
};
function steadyTimeout(fn, ms) {
  timerCalls.set(++timerId, fn);
  timerWorker.postMessage({ id: timerId, ms });
}

async function startWasm(st) {
  const appendLog = (txt) => {
    if (!txt) return;
    wasmLog.textContent += txt;
    if (wasmLog.textContent.length > 32000) {
      wasmLog.textContent = wasmLog.textContent.slice(-24000);
    }
    wasmLog.scrollTop = wasmLog.scrollHeight;
  };
  // One page runs the emulator and the rest show its frames. The server takes one
  // UART connection, so opening it first decides which page this is.
  const wsProto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${wsProto}//${location.host}/ws/uart`);
  ws.binaryType = "arraybuffer";
  const isRunner = await new Promise((resolve) => {
    ws.onopen = () => resolve(true);
    ws.onerror = () => resolve(false);
  });
  if (!isRunner) {
    window.__wasmBooted = false;
    return;
  }
  wasmLog.style.display = "block";
  try {
    window.__wasmState = "Loading esp-emu WASM module…";
    const mod = await import("/wasm/pkg/esp_emu.js");
    await mod.default("/wasm/pkg/esp_emu_bg.wasm");
    const emu = new mod.WasmEmulator(st.chip);
    const wasmCfg = st.wasm || {};

    if (wasmCfg.relayUrl && typeof emu.net_set_relay === "function") {
      try { emu.net_set_relay(wasmCfg.relayUrl); } catch (e) { appendLog(`[relay] ${e}\n`); }
    }
    if (wasmCfg.wifiSsid) {
      const pw = wasmCfg.wifiPassword || "";
      if ((wasmCfg.wifiAuth || wasmCfg.wifiSaePwe) && typeof emu.set_wifi_auth === "function") {
        try {
          emu.set_wifi_auth(wasmCfg.wifiSsid, pw, wasmCfg.wifiAuth || "wpa2-wpa3", wasmCfg.wifiSaePwe || "both");
        } catch (e) { appendLog(`[wifi] ${e}\n`); }
      } else if (typeof emu.set_wifi_config === "function") {
        try { emu.set_wifi_config(wasmCfg.wifiSsid, pw); } catch (e) { appendLog(`[wifi] ${e}\n`); }
      }
    }
    if (typeof emu.has_default_rom === "function" && emu.has_default_rom()) {
      emu.load_default_rom();
    }
    if (wasmCfg.hasEfuse && typeof emu.load_efuse === "function") {
      const efResp = await fetch("/api/efuse.bin");
      if (efResp.ok) {
        try { emu.load_efuse(new Uint8Array(await efResp.arrayBuffer())); } catch (e) { appendLog(`[efuse] ${e}\n`); }
      }
    }
    if (wasmCfg.psramBytes && typeof emu.set_psram_size === "function") {
      try { emu.set_psram_size(wasmCfg.psramBytes); } catch (e) { appendLog(`[psram] ${e}\n`); }
    }
    if (wasmCfg.csiSensor && typeof emu.set_csi_sensor === "function") {
      try { emu.set_csi_sensor(wasmCfg.csiSensor); } catch (e) { appendLog(`[csi] ${e}\n`); }
    }
    if (wasmCfg.csiFps && typeof emu.set_csi_fps === "function") {
      try { emu.set_csi_fps(wasmCfg.csiFps); } catch {}
    }
    if (wasmCfg.console && typeof emu.set_console === "function") {
      try { emu.set_console(wasmCfg.console); } catch {}
    }
    if (wasmCfg.sdUrl && typeof emu.sd_attach === "function") {
      const sdResp = await fetch(wasmCfg.sdUrl);
      if (sdResp.ok) {
        const sdBytes = new Uint8Array(await sdResp.arrayBuffer());
        try { emu.sd_attach(sdBytes, wasmCfg.sdOptions || ""); } catch (e) { appendLog(`[sd] ${e}\n`); }
      }
    }
    if (typeof emu.set_boot_from_rom === "function") {
      emu.set_boot_from_rom(!wasmCfg.skipRom);
    }

    // Attach lightweight browser co-simulation for MIPI-DSI & --i2c-dev when needed.
    // Note: when any cosim I2C virtual part is wired to a port, esp-emu disables its
    // built-in `--csi-sensor` SCCB responder on that port ("parts alone answer"), so
    // synthesize the CSI sensor's 16-bit chip-ID responder on co-simulated buses too.
    const wantDsi = st.chip === "esp32p4" || st.displayKind === "dsi";
    const csiSensors = {
      sc2336: { addr: 0x30, regs: [[0x3107, 0xcb], [0x3108, 0x3a]] },
      ov2710: { addr: 0x36, regs: [[0x300a, 0x27], [0x300b, 0x10]] },
      ov5647: { addr: 0x36, regs: [[0x300a, 0x56], [0x300b, 0x47]] },
      sc202cs: { addr: 0x36, regs: [[0x3107, 0xeb], [0x3108, 0x52]] },
    };
    const i2cMap = parseI2cDevs(wasmCfg.i2cDevs, wasmCfg.i2cBuses);
    if (wasmCfg.csiSensor && i2cMap.size > 0) {
      const [rawName, rawAddr] = String(wasmCfg.csiSensor).split("@", 2);
      const csiInfo = csiSensors[(rawName || "").toLowerCase()];
      if (csiInfo) {
        const parsedAddr = rawAddr ? parseInt(rawAddr, 0) : csiInfo.addr;
        const csiAddr = Number.isFinite(parsedAddr) && parsedAddr >= 0 && parsedAddr <= 0x7f ? parsedAddr : csiInfo.addr;
        const activeBuses = new Map();
        for (const specs of i2cMap.values()) {
          for (const sp of specs) {
            if (sp.sclPin !== null && sp.sdaPin !== null) {
              activeBuses.set(`${sp.sclPin}:${sp.sdaPin}`, { port: sp.port, sclPin: sp.sclPin, sdaPin: sp.sdaPin });
            }
          }
        }
        const existingAtCsi = i2cMap.get(csiAddr) || [];
        for (const [pinKey, bus] of activeBuses.entries()) {
          if (!existingAtCsi.some((sp) => `${sp.sclPin}:${sp.sdaPin}` === pinKey)) {
            existingAtCsi.push({
              port: bus.port,
              sclPin: bus.sclPin,
              sdaPin: bus.sdaPin,
              width: 2,
              fill: 0,
              regs: new Map(csiInfo.regs),
              lastReg: 0,
              peerName: null,
            });
          }
        }
        if (existingAtCsi.length > 0) {
          i2cMap.set(csiAddr, existingAtCsi);
        }
      }
    }
    let cosimMod = null;
    let pbv1 = null;
    let hasCosim = false;
    let dsiW = 0, dsiH = 0, dsiFmt = 0, dsiRgb = null, dsiImg = null;
    let dsiDirty = false;
    let lastFramePost = 0;

    const i2cClaimSpecs = [];
    const seenI2cClaims = new Set();
    for (const [addr, specs] of i2cMap.entries()) {
      for (const spec of specs) {
        if (spec.sclPin !== null && spec.sdaPin !== null) {
          const key = `${spec.sclPin}:${spec.sdaPin}:0x${addr.toString(16)}`;
          if (!seenI2cClaims.has(key)) {
            seenI2cClaims.add(key);
            spec.peerName = `mcuctl-i2c-${spec.port ?? 0}-0x${addr.toString(16)}`;
            i2cClaimSpecs.push({ addr, spec });
          }
        }
      }
    }

    if ((wantDsi || i2cClaimSpecs.length > 0) && typeof emu.cosim_attach === "function") {
      try {
        const [pbRes, csRes] = await Promise.all([
          import("/wasm/vendor/esp_cosim_pb.js"),
          import("/wasm/cosim.js"),
        ]);
        pbv1 = pbRes.default.esp_cosim.v1;
        cosimMod = csRes;
        emu.cosim_attach(1000);
        const registerPeer = (peerName, claims) => {
          const regMsg = pbv1.EmulatorMessage.encode(
            pbv1.EmulatorMessage.create({
              register: { protoVersion: 1, name: peerName, claims },
            })
          ).finish();
          emu.cosim_push_inbound(peerName, regMsg);
          emu.cosim_service();
        };
        if (wantDsi) {
          registerPeer("mcuctl-dsi", [{ dsi: { virtualChannel: 0 } }]);
        }
        for (const { addr, spec } of i2cClaimSpecs) {
          registerPeer(spec.peerName, [{ i2c: { addr, sclPin: spec.sclPin, sdaPin: spec.sdaPin } }]);
        }
        hasCosim = true;
      } catch (e) {
        appendLog(`[cosim] ${e}\n`);
      }
    }

    const drainCosim = () => {
      if (!hasCosim) return;
      for (;;) {
        const raw = emu.cosim_take_outbound();
        if (!raw || raw.length === 0) break;
        const { topic, payload } = cosimMod.unpackFrame(raw);
        let msg;
        try {
          msg = pbv1.EmulatorMessage.decode(payload);
        } catch {
          continue;
        }
        if (msg.registerAck && !msg.registerAck.accepted) {
          appendLog(`[cosim refused] ${msg.registerAck.rejectReason}\n`);
          continue;
        }
        if (msg.dsiEvent) {
          const ev = msg.dsiEvent;
          if (ev.format) {
            const w = ev.format.width || 0;
            const h = ev.format.height || 0;
            const f = ev.format.format || 0;
            if (w > 0 && h > 0 && (f === 1 || f === 2) && (w !== dsiW || h !== dsiH || f !== dsiFmt)) {
              dsiW = w;
              dsiH = h;
              dsiFmt = f;
              if (canvas.width !== w || canvas.height !== h) {
                canvas.width = w;
                canvas.height = h;
              }
              dsiImg = ctx.createImageData(w, h);
              dsiRgb = dsiImg.data;
              window.__wasmLocalCanvas = true;
            }
          }
          if (ev.rows && dsiRgb && dsiW > 0) {
            const y0 = ev.rows.y || 0;
            const px = ev.rows.pixels || new Uint8Array(0);
            const bpp = dsiFmt === 2 ? 3 : 2;
            const nPix = Math.floor(px.length / bpp);
            let dst = y0 * dsiW * 4;
            if (bpp === 2) {
              for (let i = 0; i < nPix && dst + 3 < dsiRgb.length; i++) {
                const v = px[i * 2] | (px[i * 2 + 1] << 8);
                const r = (v >> 11) & 0x1f;
                const g = (v >> 5) & 0x3f;
                const b = v & 0x1f;
                dsiRgb[dst++] = (r << 3) | (r >> 2);
                dsiRgb[dst++] = (g << 2) | (g >> 4);
                dsiRgb[dst++] = (b << 3) | (b >> 2);
                dsiRgb[dst++] = 255;
              }
            } else {
              for (let i = 0; i < nPix && dst + 3 < dsiRgb.length; i++) {
                dsiRgb[dst++] = px[i * 3 + 2];
                dsiRgb[dst++] = px[i * 3 + 1];
                dsiRgb[dst++] = px[i * 3];
                dsiRgb[dst++] = 255;
              }
            }
            dsiDirty = true;
            if (!window.__wasmHasFrame) {
              window.__wasmHasFrame = true;
              applyLayer();
            }
          }
        }
        if (msg.busRequest && msg.busRequest.i2c) {
          const req = msg.busRequest;
          const tr = req.i2c;
          const specs = i2cMap.get(tr.addr) || [];
          const busId = tr.bus ?? 0;
          const peerTarget = topic && topic.startsWith("@") ? topic.slice(1) : "";
          const spec =
            (peerTarget && specs.find((s) => s.peerName === peerTarget))
            || specs.find((s) => s.port === null || s.port === busId)
            || specs[0]
            || null;
          const wr = tr.write || new Uint8Array(0);
          const rlen = tr.readLen || 0;
          const outData = new Uint8Array(rlen);
          if (spec) {
            const mask = spec.width === 2 ? 0xffff : 0xff;
            if (spec.width === 2) {
              if (wr.length >= 2) {
                spec.lastReg = ((wr[0] << 8) | wr[1]) & 0xffff;
                for (let k = 2; k < wr.length; k++) {
                  spec.regs.set((spec.lastReg + k - 2) & 0xffff, wr[k]);
                }
              } else if (wr.length === 1) {
                spec.lastReg = wr[0];
              }
            } else if (wr.length > 0) {
              spec.lastReg = wr[0];
              for (let k = 1; k < wr.length; k++) {
                spec.regs.set((spec.lastReg + k - 1) & 0xff, wr[k]);
              }
            }
            for (let k = 0; k < rlen; k++) {
              const rAddr = (spec.lastReg + k) & mask;
              outData[k] = spec.regs.has(rAddr) ? spec.regs.get(rAddr) : spec.fill;
            }
          }
          const replyMsg = pbv1.EmulatorMessage.encode(
            pbv1.EmulatorMessage.create({
              busReply: {
                correlationId: req.correlationId,
                ack: !!spec,
                data: outData,
                op: pbv1.BusOp.BUS_OP_I2C,
              },
            })
          ).finish();
          const replyPeer = peerTarget || (spec && spec.peerName) || `mcuctl-i2c-${busId}-0x${Number(tr.addr || 0).toString(16)}`;
          emu.cosim_push_inbound(replyPeer, replyMsg);
          emu.cosim_service();
        }
      }
      if (dsiDirty && dsiImg) {
        ctx.putImageData(dsiImg, 0, 0);
        const now = performance.now();
        if (now - lastFramePost > 500) {
          lastFramePost = now;
          dsiDirty = false;
          canvas.toBlob((blob) => {
            if (!blob) return;
            void fetch("/api/wasm-frame", {
              method: "POST",
              headers: {
                "Content-Type": "image/png",
                "X-Frame-Width": String(dsiW),
                "X-Frame-Height": String(dsiH),
              },
              body: blob,
            }).catch(() => {});
          }, "image/png");
        }
      }
    };

    window.__wasmState = "Loading firmware image…";
    const fwResp = await fetch("/api/firmware.bin");
    const flashSeq = fwResp.headers.get("X-Flash-Seq");
    const fwBytes = new Uint8Array(await fwResp.arrayBuffer());
    emu.load_firmware(fwBytes);
    if (wasmCfg.hasElf && typeof emu.load_app_elf === "function") {
      const elfResp = await fetch("/api/firmware.elf");
      if (elfResp.ok) {
        try { emu.load_app_elf(new Uint8Array(await elfResp.arrayBuffer())); } catch {}
      }
    }
    if (hasCosim) {
      drainCosim();
    }

    // Bridge UART0 <-> loopback TCP port via WebSocket
    const uartRxQueue = [];
    // 64 bytes each 5.6 ms of the chip's time is 115200 baud, and leaves its
    // 128-byte FIFO half empty while the UART driver catches up.
    const RX_CHUNK = 64;
    const RX_CHUNK_US = 5600;
    let rxPaceCycles = 0;
    const PROMPT_SETTLE_CYCLES = 20000000;
    let rxCyclesSinceFeed = 0;
    const feedUartRx = () => {
      if (!uartRxQueue.length || typeof emu.uart_input !== "function") return;
      const head = uartRxQueue[0];
      const end = Math.min(head.off + RX_CHUNK, head.buf.length);
      emu.uart_input(head.buf.subarray(head.off, end));
      head.off = end;
      if (head.off >= head.buf.length) {
        uartRxQueue.shift();
      }
      rxCyclesSinceFeed = 0;
      rxPaceCycles = RX_CHUNK_US * emu.cycles_per_us();
    };
    ws.onmessage = (ev) => {
      const bytes = new Uint8Array(ev.data);
      if (bytes.length > 0) {
        uartRxQueue.push({ buf: bytes, off: 0 });
      }
    };

    let readySent = false;
    let uartTail = "";
    let promptCycles = -1;
    let bootText = "";
    const bootTime = performance.now();
    const markReady = () => {
      if (readySent) return;
      readySent = true;
      void fetch("/api/wasm-ready", { method: "POST" }).catch(() => {});
    };
    // run_batch() returns every console's output in one stream, so firmware with a
    // REPL on UART0 and on USB answers everything twice and the serial link breaks.
    // A second prompt before anyone has typed shows that: follow UART0 alone then.
    const settleConsole = () => {
      if ((wasmCfg.console || "auto") === "auto" && bootText.split(">>> ").length > 2) {
        try { emu.set_console("uart0"); } catch (e) { appendLog(`[console] ${e}\n`); }
      }
      bootText = "";
      markReady();
    };

    const saveFlash = async (keepalive = false) => {
      if (wasmCfg.ephemeral || typeof emu.flash_state !== "function") return;
      try {
        const snap = emu.flash_state();
        await fetch("/api/save-flash", {
          method: "POST",
          headers: { "Content-Type": "application/octet-stream", "X-Flash-Seq": flashSeq },
          body: snap,
          keepalive,
        });
      } catch {}
    };
    wasmFlushNow = () => saveFlash(false);
    // New firmware was written: boot it as a board would, from its flash.
    wasmFlashWritten = (seq) => { if (String(seq) !== flashSeq) location.reload(); };
    window.addEventListener("pagehide", () => { void saveFlash(true); });

    let running = true;
    window.__wasmReset = () => {
      uartRxQueue.length = 0;
      rxCyclesSinceFeed = rxPaceCycles;
      if (typeof emu.restart === "function") {
        emu.restart();
        appendLog("\r\n[reset]\r\n");
      }
    };
    window.__wasmState = "WASM emulator running";
    const enc = new TextEncoder();
    const batch = hasCosim ? 5000 : 50000;
    const yieldCh = new MessageChannel();
    let lastSave = performance.now();

    const step = () => {
      if (!running) return;
      const t0 = performance.now();
      let delay = 0;
      let outAll = "";
      try {
        while (running) {
          if (uartRxQueue.length && rxCyclesSinceFeed >= rxPaceCycles) {
            feedUartRx();
          }
          const out = emu.run_batch(batch);
          rxCyclesSinceFeed += batch;
          if (promptCycles >= 0) promptCycles += batch;
          if (out && out.length) {
            outAll += out;
          }
          if (hasCosim) {
            drainCosim();
          }
          if (typeof emu.needs_restart === "function" && emu.needs_restart()) {
            emu.restart();
            break;
          }
          if (typeof emu.faulted === "function" && emu.faulted()) {
            const rep = typeof emu.fault_report === "function" ? emu.fault_report() : "CPU fault";
            appendLog(`\n[wasm fault] ${rep}\n`);
            window.__wasmState = `WASM fault: ${rep}`;
            running = false;
            markReady();
            break;
          }
          if (typeof emu.throttle_delay_ms === "function") {
            const drift = emu.throttle_delay_ms(performance.now());
            if (drift > 0) {
              delay = Math.min(drift, wasmCfg.relayUrl ? 5 : 20);
              break;
            }
          }
          if (performance.now() - t0 > 12) break;
        }
      } catch (e) {
        appendLog(`\n[wasm error] ${e}\n`);
        window.__wasmState = `WASM stopped: ${e}`;
        running = false;
        markReady();
        return;
      }

      if (outAll.length) {
        appendLog(outAll);
        uartTail = (uartTail + outAll).slice(-512);
        if (!readySent) {
          bootText = (bootText + outAll).slice(-4096);
          if (promptCycles < 0 && uartTail.includes(">>>")) promptCycles = 0;
        }
        if (ws.readyState === WebSocket.OPEN) {
          ws.send(enc.encode(outAll));
        }
      }
      if (!readySent && (promptCycles > PROMPT_SETTLE_CYCLES || performance.now() - bootTime > 15000)) {
        settleConsole();
      }
      if (readySent && !wasmCfg.ephemeral && performance.now() - lastSave > 4000) {
        lastSave = performance.now();
        void saveFlash(false);
      }

      if (running) {
        if (delay > 0) steadyTimeout(step, delay);
        else yieldCh.port2.postMessage(0);
      }
    };
    yieldCh.port1.onmessage = step;
    step();
  } catch (e) {
    appendLog(`[wasm init failed] ${e}\n`);
    window.__wasmState = `WASM failed: ${e}`;
    void fetch("/api/wasm-ready", { method: "POST" }).catch(() => {});
  }
}

async function pollLoop() {
  await pollStatus();
  steadyTimeout(pollLoop, 400);
}
void pollLoop();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Threaded HTTP + WebSocket display server
# ---------------------------------------------------------------------------

class _ThreadingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _ws_handshake(handler: http.server.BaseHTTPRequestHandler) -> bool:
    key = handler.headers.get("Sec-WebSocket-Key", "")
    if not key:
        handler.send_error(400, "missing Sec-WebSocket-Key")
        return False
    accept = base64.b64encode(hashlib.sha1((key + _WS_MAGIC).encode("ascii")).digest()).decode("ascii")
    handler.send_response(101, "Switching Protocols")
    handler.send_header("Upgrade", "websocket")
    handler.send_header("Connection", "Upgrade")
    handler.send_header("Sec-WebSocket-Accept", accept)
    handler.end_headers()
    return True


def _ws_send_frame(sock: socket.socket, opcode: int, payload: bytes) -> None:
    head = bytearray([0x80 | opcode])
    n = len(payload)
    if n < 126:
        head.append(n)
    elif n < 65536:
        head.append(126)
        head.extend(struct.pack(">H", n))
    else:
        head.append(127)
        head.extend(struct.pack(">Q", n))
    sock.sendall(bytes(head) + payload)


def _ws_recv_frame(sock: socket.socket) -> Optional[tuple[int, bytes]]:
    b01 = _recv_exact(sock, 2)
    if len(b01) < 2:
        return None
    opcode = b01[0] & 0x0F
    masked = bool(b01[1] & 0x80)
    n = b01[1] & 0x7F
    if n == 126:
        ext = _recv_exact(sock, 2)
        if len(ext) < 2:
            return None
        n = struct.unpack(">H", ext)[0]
    elif n == 127:
        ext = _recv_exact(sock, 8)
        if len(ext) < 8:
            return None
        n = struct.unpack(">Q", ext)[0]
    mask = _recv_exact(sock, 4) if masked else b""
    payload = _recv_exact(sock, n) if n else b""
    if masked and mask and payload:
        full_mask = (mask * (len(payload) // 4 + 1))[: len(payload)]
        payload = (
            int.from_bytes(payload, "big") ^ int.from_bytes(full_mask, "big")
        ).to_bytes(len(payload), "big")
    return opcode, payload


def _proxy_raw_ws(client_sock: socket.socket, upstream_port: int, path: str, headers: Any) -> None:
    """Transparently relay a WebSocket upgrade to the guest's HTTP server."""
    upstream = socket.create_connection(("127.0.0.1", upstream_port), timeout=5.0)
    try:
        req_lines = [f"GET {path} HTTP/1.1", f"Host: 127.0.0.1:{upstream_port}"]
        for k, v in headers.items():
            if k.lower() != "host":
                req_lines.append(f"{k}: {v}")
        upstream.sendall(("\r\n".join(req_lines) + "\r\n\r\n").encode("latin1"))
        client_sock.setblocking(False)
        upstream.setblocking(False)
        socks = [client_sock, upstream]
        while True:
            r, _, e = select.select(socks, [], socks, 30.0)
            if e or not r:
                break
            for s in r:
                other = upstream if s is client_sock else client_sock
                try:
                    data = s.recv(65536)
                except OSError:
                    return
                if not data:
                    return
                other.setblocking(True)
                other.sendall(data)
                other.setblocking(False)
    finally:
        try:
            upstream.close()
        except OSError:
            pass


_LOOPBACK_NAMES = ("127.0.0.1", "localhost", "::1")
# The browser interface and the desktop app poll these from a page of their own.
_UI_PATHS = ("/api/status", "/api/ack-action")


def _is_ui_origin(origin: str) -> bool:
    """True for a page mcuctl itself serves: the browser interface or the desktop app."""
    try:
        url = urllib.parse.urlsplit(origin)
    except ValueError:
        return False
    if url.scheme == "tauri":
        return url.hostname == "localhost"
    return url.scheme in ("http", "https") and url.hostname in (*_LOOPBACK_NAMES, "tauri.localhost")


def _is_loopback_host(host: str) -> bool:
    """True when a request's ``Host`` is this computer, whatever the port.

    A page on another site can point its own name at 127.0.0.1, and then only
    ``Host`` tells its requests apart. A forwarded port keeps its own number.
    """
    try:
        return urllib.parse.urlsplit(f"//{host}").hostname in _LOOPBACK_NAMES
    except ValueError:
        return False


class EmuDisplayServer:
    """Loopback HTTP server providing the live display, screenshots, proxy, and WASM host."""

    def __init__(
        self,
        *,
        name: str,
        chip: str,
        engine: str,
        display_port: int,
        uart_port: int = 0,
        control_port: int = 0,
        cosim_port: int = 0,
        http_port: int = 0,
        webrepl_port: int = 0,
        display_kind: str = "",
        lcd_cs: Optional[int] = None,
        lcd_dc: Optional[int] = None,
        lcd_sck: Optional[int] = None,
        lcd_mosi: Optional[int] = None,
        flash_path: Optional[Path] = None,
        elf_path: Optional[Path] = None,
        efuse_path: Optional[Path] = None,
        sd_path: Optional[Path] = None,
        wasm_www: Optional[Path] = None,
        wasm_config: Optional[dict[str, Any]] = None,
        stdin_fifo: Optional[Path] = None,
        stdout_fifo: Optional[Path] = None,
        console_log: Optional[Path] = None,
    ) -> None:
        self.name = name
        self.chip = chip
        self.engine = engine
        self.display_port = display_port
        self.uart_port = uart_port
        self.control_port = control_port
        self.cosim_port = cosim_port
        self.http_port = http_port
        self.webrepl_port = webrepl_port
        self.display_kind = display_kind
        self.flash_path = flash_path
        self.elf_path = elf_path
        self.efuse_path = efuse_path
        self.sd_path = sd_path
        self.wasm_www = wasm_www
        self.wasm_config = dict(wasm_config or {})

        enable_dsi = engine == "native" and (chip == "esp32p4" or display_kind == "dsi")
        self.capture = (
            HardwareDisplayCapture(
                cosim_port,
                enable_dsi=enable_dsi,
                lcd_cs=lcd_cs if engine == "native" else None,
                lcd_dc=lcd_dc,
                lcd_sck=lcd_sck,
                lcd_mosi=lcd_mosi,
            )
            if cosim_port
            else None
        )
        self.stdio_console: Optional[StdioConsole] = None
        stdio = stdin_fifo is not None and stdout_fifo is not None and console_log is not None
        self.uart_bridge = (
            UartBridge(uart_port) if uart_port and (engine == "wasm" or stdio) else None
        )
        if stdio and self.uart_bridge is not None:
            assert stdin_fifo and stdout_fifo and console_log
            self.stdio_console = StdioConsole(self.uart_bridge, stdin_fifo, stdout_fifo, console_log)

        self._wasm_ready_event = threading.Event()
        if engine != "wasm":
            self._wasm_ready_event.set()
        self._wasm_frame_lock = threading.Lock()
        self._wasm_frame_png: bytes = b""
        self._wasm_frame_w = 0
        self._wasm_frame_h = 0
        self._wasm_frame_seq = 0
        self._wasm_reset_seq = 0
        self._flush_flash_seq = 0
        self._flash_saved_event = threading.Event()
        self._flash_lock = threading.Lock()
        self._flash_seq = 0
        self._pending_action: Optional[str] = None
        self._action_seq = 0

        self._remote_ok = False
        self._remote_checked = 0.0
        self._server: Optional[_ThreadingServer] = None
        self._thread: Optional[threading.Thread] = None

    def remote_available(self) -> bool:
        if self.engine == "wasm" and not self._wasm_ready_event.is_set():
            return False
        now = time.monotonic()
        if now - self._remote_checked >= 3.0:
            self._remote_checked = now
            self._remote_ok = probe_remote_display(self.http_port)
        return self._remote_ok

    def wait_ready(self, timeout: float, page_grace: float = 10.0) -> dict[str, Any]:
        """Wait for the emulator to boot. The WASM engine runs inside a display page,
        so give up after ``page_grace`` seconds when no page is open."""
        start = time.monotonic()
        seen_page = False
        while not self._wasm_ready_event.wait(0.2):
            waited = time.monotonic() - start
            seen_page = self.uart_bridge is None or self.uart_bridge.has_page()
            if waited >= timeout or (not seen_page and waited >= page_grace):
                return {"ready": False, "page": seen_page}
        return {"ready": True, "page": True}

    def status_payload(self) -> dict[str, Any]:
        if self.capture is not None:
            hw = self.capture.info()
        else:
            with self._wasm_frame_lock:
                hw = {
                    "available": self._wasm_frame_seq > 0 and self._wasm_frame_w > 0 and self._wasm_frame_h > 0,
                    "source": "wasm-cosim" if self._wasm_frame_seq > 0 else None,
                    "width": self._wasm_frame_w,
                    "height": self._wasm_frame_h,
                    "seq": self._wasm_frame_seq,
                }
        rem_ok = self.remote_available()
        return {
            "name": self.name,
            "chip": self.chip,
            "engine": self.engine,
            "uartPort": self.uart_port,
            "controlPort": self.control_port,
            "cosimPort": self.cosim_port,
            "httpPort": self.http_port,
            "webreplPort": self.webrepl_port,
            "displayPort": self.display_port,
            "displayKind": self.display_kind or None,
            "wasmReady": self._wasm_ready_event.is_set(),
            "wasmPage": self.uart_bridge.has_page() if self.uart_bridge is not None else False,
            "wasmResetSeq": self._wasm_reset_seq,
            "flushFlashSeq": self._flush_flash_seq,
            "flashSeq": self._flash_seq,
            "pendingAction": self._pending_action,
            "actionSeq": self._action_seq,
            "hwFrame": hw,
            "remoteDisplay": {
                "available": rem_ok,
                "url": f"http://127.0.0.1:{self.http_port}/display/" if self.http_port else None,
                "proxyPath": "/remote/display/",
            },
            "wasm": self.wasm_config if self.engine == "wasm" else None,
        }

    def flush_flash(self) -> bool:
        """Have the page that runs the chip save its flash; False when it keeps none.

        ``TimeoutError`` when the page doesn't answer.
        """
        if self.engine != "wasm" or self.flash_path is None or self.wasm_config.get("ephemeral"):
            return False
        if not self._wasm_ready_event.is_set():
            return False
        self._flash_saved_event.clear()
        self._flush_flash_seq += 1
        if not self._flash_saved_event.wait(5.0):
            raise TimeoutError("the display page didn't save its flash within 5 seconds")
        return True

    def _replace_flash(self, data: bytes) -> None:
        assert self.flash_path is not None
        tmp = self.flash_path.with_name(self.flash_path.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, self.flash_path)

    def save_flash(self, data: bytes, seq: Optional[str] = None) -> bool:
        """Keep the page's flash, unless `write_flash` ran after it was loaded."""
        with self._flash_lock:
            if seq is not None and seq != str(self._flash_seq):
                return False
            self._replace_flash(data)
        self._flash_saved_event.set()
        return True

    def write_flash(self, offset: int, data: bytes, erase: bool = False) -> None:
        """Write ``data`` into a WebAssembly emulator's flash. Its page then boots it again."""
        if self.engine != "wasm" or self.flash_path is None:
            raise ValueError("this emulator's flash isn't written here")
        size = self.flash_path.stat().st_size
        if not data or offset < 0 or offset + len(data) > size:
            raise ValueError(f"{len(data)} bytes at {offset:#x} don't fit the {size}-byte flash")
        if not erase:
            self.flush_flash()
        with self._flash_lock:
            flash = bytearray(b"\xff" * size if erase else self.flash_path.read_bytes())
            flash[offset : offset + len(data)] = data
            self._replace_flash(bytes(flash))
            self._flash_seq += 1
            self._wasm_ready_event.clear()

    def start(self) -> int:
        if self.capture is not None:
            self.capture.start()
        if self.uart_bridge is not None:
            self.uart_bridge.start()
        if self.stdio_console is not None:
            self.stdio_console.start()

        owner = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: object) -> None:
                if os.environ.get("MCUCTL_EMU_VERBOSE"):
                    super().log_message(fmt, *args)

            def _send_bytes(
                self, code: int, body: bytes, content_type: str, extra: Optional[dict[str, str]] = None
            ) -> None:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self._send_cors()
                if extra:
                    for k, v in extra.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, code: int, obj: Any) -> None:
                self._send_bytes(code, json.dumps(obj).encode("utf-8"), "application/json")

            def _body_length(self) -> int:
                """The size of the request's body; 0 when its header isn't a size."""
                length = self.headers.get("Content-Length") or ""
                return int(length) if length.isdecimal() else 0

            def _own_origin(self) -> bool:
                """True for this server's own page, and for callers that aren't a page."""
                host = self.headers.get("Host", "")
                return self.headers.get("Origin") in (None, f"http://{host}", f"https://{host}")

            def _from_ui(self) -> bool:
                """True when another page of mcuctl's asks for a path it may."""
                path = urllib.parse.urlsplit(self.path).path
                return (
                    not self._own_origin()
                    and path in _UI_PATHS
                    and _is_ui_origin(self.headers["Origin"])
                )

            def _send_cors(self) -> None:
                if self._from_ui():
                    self.send_header("Access-Control-Allow-Origin", self.headers["Origin"])
                    self.send_header("Vary", "Origin")

            def _refused(self) -> bool:
                """Answer 403 to a request that a page on another site made.

                This server can write the emulator's flash and knows its Wi-Fi password.
                A browser names the page's origin on every POST, WebSocket and
                cross-origin fetch; mcuctl's own commands send none.
                """
                if _is_loopback_host(self.headers.get("Host", "")) and (
                    self._own_origin() or self._from_ui()
                ):
                    return False
                self.close_connection = True
                # Closing with a body unread resets the connection, and the answer is lost.
                self.rfile.read(min(self._body_length(), 65536))
                self.send_error(403, "not from this page")
                return True

            def do_OPTIONS(self) -> None:  # noqa: N802
                if self._refused():
                    return
                self.send_response(204)
                self._send_cors()
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.end_headers()

            def do_GET(self) -> None:  # noqa: N802
                if self._refused():
                    return
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path

                if self.headers.get("Upgrade", "").lower() == "websocket":
                    if path == "/ws/uart" and owner.uart_bridge is not None:
                        self._handle_uart_ws()
                        return
                    if owner.http_port:
                        sub = path[len("/remote") :] if path.startswith("/remote/") else path
                        sub = sub or "/"
                        if parsed.query:
                            sub += "?" + parsed.query
                        _proxy_raw_ws(self.connection, owner.http_port, sub, self.headers)
                        return
                    self.send_error(404)
                    return

                if path in ("", "/", "/index.html"):
                    self._send_bytes(200, _VIEWER_HTML.encode("utf-8"), "text/html; charset=utf-8")
                    return
                if path == "/api/status":
                    status = owner.status_payload()
                    if self._from_ui():
                        del status["wasm"]  # the Wi-Fi password and the relay's token
                    self._send_json(200, status)
                    return
                if path == "/api/wait-ready":
                    qs = urllib.parse.parse_qs(parsed.query)
                    try:
                        timeout = min(max(float(qs.get("timeout", ["25"])[0]), 0.1), 60.0)
                    except ValueError:
                        timeout = 25.0
                    self._send_json(200, owner.wait_ready(timeout))
                    return
                if path == "/api/frame.png":
                    if owner.capture is not None:
                        seq, png = owner.capture.latest_png()
                        if png:
                            self._send_bytes(200, png, "image/png", {"X-Frame-Seq": str(seq)})
                            return
                    with owner._wasm_frame_lock:
                        if owner._wasm_frame_png:
                            self._send_bytes(
                                200,
                                owner._wasm_frame_png,
                                "image/png",
                                {"X-Frame-Seq": str(owner._wasm_frame_seq)},
                            )
                            return
                    self._send_bytes(204, b"", "image/png")
                    return
                if path == "/api/firmware.bin" and owner.flash_path and owner.flash_path.is_file():
                    with owner._flash_lock:
                        seq, flash = owner._flash_seq, owner.flash_path.read_bytes()
                    self._send_bytes(200, flash, "application/octet-stream", {"X-Flash-Seq": str(seq)})
                    return
                if path == "/api/firmware.elf" and owner.elf_path and owner.elf_path.is_file():
                    self._send_file(owner.elf_path, "application/octet-stream")
                    return
                if path == "/api/efuse.bin" and owner.efuse_path and owner.efuse_path.is_file():
                    self._send_file(owner.efuse_path, "application/octet-stream")
                    return
                if path == "/api/sd.img" and owner.sd_path and owner.sd_path.is_file():
                    self._send_file(owner.sd_path, "application/octet-stream")
                    return
                if path.startswith("/wasm/") and owner.wasm_www is not None:
                    rel = path[len("/wasm/") :].lstrip("/") or "index.html"
                    root = owner.wasm_www.resolve()
                    target = (root / rel).resolve()
                    if (target == root or root in target.parents) and target.is_file():
                        self._send_file(target, _MIME.get(target.suffix.lower(), "application/octet-stream"))
                        return
                    self.send_error(404)
                    return
                if path.startswith("/remote/") and owner.http_port:
                    self._proxy_http("GET", path[len("/remote") :] or "/", parsed.query)
                    return
                if owner.http_port and not path.startswith(("/api/", "/wasm/")):
                    self._proxy_http("GET", path, parsed.query)
                    return
                self.send_error(404)

            def do_POST(self) -> None:  # noqa: N802
                if self._refused():
                    return
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                length = self._body_length()
                raw = self.rfile.read(length) if length > 0 else b""
                if path == "/api/wasm-ready":
                    owner._wasm_ready_event.set()
                    self._send_json(200, {"ok": True})
                    return
                if path == "/api/wasm-frame":
                    w, h = _png_dimensions(raw)
                    if not (w and h):
                        try:
                            w = int(self.headers.get("X-Frame-Width") or 0)
                            h = int(self.headers.get("X-Frame-Height") or 0)
                        except ValueError:
                            w = h = 0
                    if raw.startswith(b"\x89PNG") and w > 0 and h > 0:
                        with owner._wasm_frame_lock:
                            owner._wasm_frame_png = raw
                            owner._wasm_frame_w = w
                            owner._wasm_frame_h = h
                            owner._wasm_frame_seq += 1
                            seq = owner._wasm_frame_seq
                        self._send_json(200, {"ok": True, "seq": seq})
                    else:
                        self._send_json(400, {"ok": False, "error": "invalid PNG frame"})
                    return
                if path == "/api/save-flash":
                    if owner.flash_path is None or not raw:
                        self._send_json(400, {"ok": False, "error": "no writable flash path"})
                    elif owner.save_flash(raw, self.headers.get("X-Flash-Seq")):
                        self._send_json(200, {"ok": True, "bytes": len(raw)})
                    else:
                        self._send_json(409, {"ok": False, "error": "the flash was written since"})
                    return
                if path == "/api/flush-flash":
                    try:
                        self._send_json(200, {"ok": True, "flushed": owner.flush_flash()})
                    except TimeoutError as e:
                        self._send_json(504, {"ok": False, "error": str(e)})
                    return
                if path == "/api/write-flash":
                    query = urllib.parse.parse_qs(parsed.query)
                    try:
                        offset = int(query["offset"][0], 0)
                        owner.write_flash(offset, raw, erase="erase" in query)
                    except (KeyError, ValueError, OSError) as e:
                        self._send_json(400, {"ok": False, "error": str(e)})
                        return
                    self._send_json(200, {"ok": True, "bytes": len(raw)})
                    return
                if path == "/api/ack-action":
                    owner._pending_action = None
                    self._send_json(200, {"ok": True})
                    return
                if path == "/api/reset":
                    try:
                        body = json.loads(raw.decode("utf-8")) if raw else {}
                    except Exception:
                        body = {}
                    if owner.control_port:
                        cmd = "reset --soft" if body.get("soft") else "reset"
                        try:
                            reply = send_control(owner.control_port, cmd)
                            self._send_json(200, {"ok": True, "reply": reply})
                        except Exception as e:
                            self._send_json(500, {"ok": False, "error": str(e)})
                    elif owner.engine == "wasm":
                        owner._wasm_reset_seq += 1
                        self._send_json(200, {"ok": True, "reply": "wasm reset queued", "seq": owner._wasm_reset_seq})
                    else:
                        self._send_json(400, {"ok": False, "error": "no reset channel"})
                    return
                if path == "/api/mirror":
                    if owner.uart_bridge is not None and owner.uart_bridge.has_client():
                        owner._pending_action = "mirror"
                        owner._action_seq += 1
                        self._send_json(200, {"ok": True, "queued": True})
                        return
                    res = trigger_remote_mirror(owner.uart_port)
                    if not res.get("ok") and owner.engine == "native":
                        owner._pending_action = "mirror"
                        owner._action_seq += 1
                        self._send_json(200, {"ok": True, "queued": True})
                        return
                    self._send_json(200 if res.get("ok") else 500, res)
                    return
                if path.startswith("/remote/") and owner.http_port:
                    self._proxy_http("POST", path[len("/remote") :] or "/", parsed.query, raw)
                    return
                if owner.http_port and not path.startswith(("/api/", "/wasm/")):
                    self._proxy_http("POST", path, parsed.query, raw)
                    return
                self.send_error(404)

            def _send_file(self, path: Path, content_type: str) -> None:
                size = path.stat().st_size
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(size))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                with open(path, "rb") as f:
                    while True:
                        chunk = f.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)

            def _proxy_http(self, method: str, target_path: str, query: str, body: Optional[bytes] = None) -> None:
                full = target_path + (f"?{query}" if query else "")
                conn: Optional[http.client.HTTPConnection] = None
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", owner.http_port, timeout=10.0)
                    fwd_headers = {}
                    ct = self.headers.get("Content-Type")
                    if ct:
                        fwd_headers["Content-Type"] = ct
                    conn.request(method, full, body=body, headers=fwd_headers)
                    resp = conn.getresponse()
                    data = resp.read()
                    resp_ct = resp.getheader("Content-Type") or "application/octet-stream"
                    self._send_bytes(resp.status, data, resp_ct)
                except OSError as e:
                    self._send_json(502, {"ok": False, "error": str(e)})
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass

            def _handle_uart_ws(self) -> None:
                assert owner.uart_bridge is not None
                if not owner.uart_bridge.claim():
                    self.send_error(409, "another page is running this emulator")
                    return
                try:
                    if _ws_handshake(self):
                        self._serve_uart_ws()
                finally:
                    # The chip went with its page, and so did the picture.
                    owner._wasm_ready_event.clear()
                    with owner._wasm_frame_lock:
                        owner._wasm_frame_png = b""
                        owner._wasm_frame_w = owner._wasm_frame_h = 0
                    owner.uart_bridge.release()

            def _serve_uart_ws(self) -> None:
                assert owner.uart_bridge is not None
                send_lock = threading.Lock()

                def send_to_wasm(data: bytes) -> None:
                    with send_lock:
                        _ws_send_frame(self.connection, 0x2, data)

                owner.uart_bridge.attach_ws(send_to_wasm)
                try:
                    while True:
                        frame = _ws_recv_frame(self.connection)
                        if frame is None:
                            break
                        opcode, payload = frame
                        if opcode == 0x8:
                            break
                        if opcode == 0x9:
                            with send_lock:
                                _ws_send_frame(self.connection, 0xA, payload)
                            continue
                        if opcode in (0x1, 0x2) and payload:
                            owner.uart_bridge.push_from_wasm(payload)
                except OSError:
                    pass

        self._server = _ThreadingServer(("127.0.0.1", self.display_port), _Handler)
        self.display_port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.display_port

    def stop(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
        if self.capture is not None:
            self.capture.stop()
        if self.uart_bridge is not None:
            self.uart_bridge.stop()


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return bool(ok and code.value == 259)  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def process_start(pid: int) -> str:
    """When process ``pid`` started, or ``""`` if it isn't running.

    A PID is used again after its process ends, or after a reboot. The PID together
    with this value names one process for good. Only compare it for equality.
    """
    if pid <= 0:
        return ""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32")
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k32.CloseHandle.argtypes = (wintypes.HANDLE,)
        k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        k32.GetProcessTimes.argtypes = (wintypes.HANDLE, *[ctypes.POINTER(wintypes.FILETIME)] * 4)
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            code = wintypes.DWORD()
            times = [wintypes.FILETIME() for _ in range(4)]
            running = k32.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value == 259
            if not running or not k32.GetProcessTimes(handle, *map(ctypes.byref, times)):
                return ""
            return f"{times[0].dwHighDateTime:08x}{times[0].dwLowDateTime:08x}"
        finally:
            k32.CloseHandle(handle)
    if os.path.isdir("/proc/self"):
        try:
            # The name, in brackets, may hold spaces: the fields count from after it.
            fields = Path(f"/proc/{pid}/stat").read_text("utf-8", "replace").rpartition(")")[2].split()
            boot = Path("/proc/sys/kernel/random/boot_id").read_text("ascii").strip()
        except OSError:
            return ""
        return "" if fields[0] in "ZX" else f"{boot}:{fields[19]}"
    r = subprocess.run(
        ["ps", "-o", "stat=,lstart=", "-p", str(pid)],
        capture_output=True,
        text=True,
        env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
    )
    state, _, started = r.stdout.strip().partition(" ")
    return "" if state.startswith("Z") else started.strip()


def run_display_daemon(config_json: Path) -> None:
    """Entry point for running ``EmuDisplayServer`` as a detached helper process."""
    cfg = json.loads(config_json.read_text("utf-8"))
    srv = EmuDisplayServer(
        name=cfg["name"],
        chip=cfg["chip"],
        engine=cfg["engine"],
        display_port=int(cfg["displayPort"]),
        uart_port=int(cfg.get("uartPort") or 0),
        control_port=int(cfg.get("controlPort") or 0),
        cosim_port=int(cfg.get("cosimPort") or 0),
        http_port=int(cfg.get("httpPort") or 0),
        webrepl_port=int(cfg.get("webreplPort") or 0),
        display_kind=str(cfg.get("displayKind") or ""),
        lcd_cs=cfg.get("lcdCs"),
        lcd_dc=cfg.get("lcdDc"),
        lcd_sck=cfg.get("lcdSck"),
        lcd_mosi=cfg.get("lcdMosi"),
        flash_path=Path(cfg["flashPath"]) if cfg.get("flashPath") else None,
        elf_path=Path(cfg["elfPath"]) if cfg.get("elfPath") else None,
        efuse_path=Path(cfg["efusePath"]) if cfg.get("efusePath") else None,
        sd_path=Path(cfg["sdPath"]) if cfg.get("sdPath") else None,
        wasm_www=Path(cfg["wasmWww"]) if cfg.get("wasmWww") else None,
        wasm_config=cfg.get("wasmConfig"),
        stdin_fifo=Path(cfg["stdinFifo"]) if cfg.get("stdinFifo") else None,
        stdout_fifo=Path(cfg["stdoutFifo"]) if cfg.get("stdoutFifo") else None,
        console_log=Path(cfg["consoleLog"]) if cfg.get("consoleLog") else None,
    )
    srv.start()
    parent_pid = int(cfg.get("watchPid") or 0)
    try:
        while True:
            time.sleep(0.5)
            if parent_pid > 0 and not _pid_alive(parent_pid):
                break
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()


if __name__ == "__main__":
    import sys

    if len(sys.argv) != 2:
        raise SystemExit("usage: python -m mcuctl.emu_display <config.json>")
    run_display_daemon(Path(sys.argv[1]))
