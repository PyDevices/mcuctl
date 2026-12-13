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
2. **RemoteDisplay proxy (``/remote/``)**: detects and proxies the firmware's
   own HTTP/WebSocket ``/display/`` server (including touch/mouse/keyboard).
3. **Optional ``remotedisplay.mirror()`` trigger**: activates OmniPython's
   ``displaydev.remotedisplay.mirror()`` over the UART socket for framebuffer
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


def _cosim_spi_claim(cs_pin: int) -> bytes:
    return _pb_ld(3, _pb_varint(1, cs_pin))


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
    """Minimal ST7789 / ILI9341 / QSPI panel framebuffer tracker."""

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
        self.width = self.height = 0
        self.inverted = False
        self.odd = b""
        self.windows = 0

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
        elif c == 0x21:
            self.inverted = True
        elif c == 0x20:
            self.inverted = False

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
        fb, inv = self.fb, self.inverted
        for i in range(0, n, 2):
            p = (buf[i] << 8) | buf[i + 1]
            if inv:
                p ^= 0xFFFF
            if self.x < _MAX_LCD_SIDE and self.y < _MAX_LCD_SIDE:
                o = (self.y * _MAX_LCD_SIDE + self.x) * 3
                fb[o] = ((p >> 8) & 0xF8) | (p >> 13)
                fb[o + 1] = ((p >> 3) & 0xFC) | ((p >> 9) & 0x3)
                fb[o + 2] = ((p << 3) & 0xF8) | ((p >> 2) & 0x7)
                if self.x >= self.width:
                    self.width = self.x + 1
                if self.y >= self.height:
                    self.height = self.y + 1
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
            src = y * _MAX_LCD_SIDE * 3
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
    ) -> None:
        self.cosim_port = cosim_port
        self.enable_dsi = enable_dsi
        self.lcd_cs = lcd_cs
        self.lcd_dc = lcd_dc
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
            claims.append(_cosim_spi_claim(self.lcd_cs))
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

class WasmUartBridge:
    """Loopback TCP UART server bridged to the WASM emulator page over WebSocket."""

    def __init__(self, uart_port: int) -> None:
        self.uart_port = uart_port
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._tcp_sock: Optional[socket.socket] = None
        self._tcp_client: Optional[socket.socket] = None
        self._ws_send: Optional[Any] = None
        self._rx_backlog = bytearray()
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

    def attach_ws(self, send_bytes_cb: Any) -> None:
        with self._lock:
            self._ws_send = send_bytes_cb
            if self._rx_backlog:
                pending = bytes(self._rx_backlog)
                self._rx_backlog.clear()
            else:
                pending = b""
        if pending:
            try:
                send_bytes_cb(pending)
            except Exception:
                pass

    def detach_ws(self, send_bytes_cb: Any) -> None:
        with self._lock:
            if self._ws_send is send_bytes_cb:
                self._ws_send = None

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
                        cb = self._ws_send
                        if cb is None:
                            self._rx_backlog.extend(chunk)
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


# ---------------------------------------------------------------------------
# Control channel helper + RemoteDisplay probe / mirror helper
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
    """Start ``displaydev.remotedisplay.mirror()`` on a running MicroPython board over UART."""
    if not uart_port:
        return {"ok": False, "error": "no UART TCP port available"}
    from . import rawpaste

    tr = None
    try:
        tr = rawpaste.open_serial_transport(
            f"socket://127.0.0.1:{uart_port}", 115200, paced=lambda: False, lines_low=False
        )
        tr.enter_raw_repl(soft_reset=False, timeout_overall=8)
        out = tr.exec(
            "import board_config, displaydev.remotedisplay as _rd\n"
            "_d = getattr(board_config, 'display_drv', None)\n"
            "if _d is None:\n"
            "    raise RuntimeError('board_config has no display_drv')\n"
            "_rd.mirror(_d)\n"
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


# ---------------------------------------------------------------------------
# Display viewer HTML page (supports Native HW + RemoteDisplay + WASM engine)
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
  <button id="mirror-btn" title="Start displaydev.remotedisplay.mirror() on board">Mirror</button>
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

modeSelect.addEventListener("change", () => {
  currentMode = modeSelect.value;
  applyLayer();
});

$("reset-btn").addEventListener("click", async () => {
  if (window.__wasmReset) {
    window.__wasmReset();
    return;
  }
  await fetch("/api/reset", { method: "POST" });
  statusText.textContent = "Reset sent";
});

$("shot-btn").addEventListener("click", () => {
  const a = document.createElement("a");
  a.href = `/api/frame.png?ts=${Date.now()}`;
  a.download = `${(latestStatus && latestStatus.name) || "esp-emu"}.png`;
  a.click();
});

$("mirror-btn").addEventListener("click", async () => {
  $("mirror-btn").disabled = true;
  statusText.textContent = "Starting remotedisplay.mirror()…";
  try {
    const r = await fetch("/api/mirror", { method: "POST" });
    const data = await r.json();
    statusText.textContent = data.ok ? "Mirror active on /display/" : `Mirror: ${data.error || "failed"}`;
  } catch (e) {
    statusText.textContent = `Mirror error: ${e}`;
  } finally {
    $("mirror-btn").disabled = false;
  }
});

function applyLayer() {
  if (!latestStatus) return;
  const hwAvail = !!(latestStatus.hwFrame && latestStatus.hwFrame.available);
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
    $("inst-title").textContent = `emu://${st.name}`;
    $("chip-badge").textContent = st.chip || "esp32";
    $("engine-badge").textContent = st.engine || "native";
    const parts = [];
    if (st.uartPort) parts.push(`UART :${st.uartPort}`);
    if (st.httpPort) parts.push(`HTTP :${st.httpPort}`);
    if (st.webreplPort) parts.push(`WebREPL :${st.webreplPort}`);
    portsText.textContent = parts.join(" · ");

    const hw = st.hwFrame || {};
    const rem = st.remoteDisplay || {};
    if (rem.available && hw.available) {
      statusText.textContent = `RemoteDisplay + HW (${hw.source} ${hw.width}x${hw.height})`;
    } else if (rem.available) {
      statusText.textContent = "RemoteDisplay live (/display/)";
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
      window.__wasmBooted = true;
      void startWasm(st);
    }
    applyLayer();
    await pollFrame();
  } catch {
    statusText.textContent = "Display server disconnected";
  }
}

async function startWasm(st) {
  wasmLog.style.display = "block";
  const appendLog = (txt) => {
    if (!txt) return;
    wasmLog.textContent += txt;
    if (wasmLog.textContent.length > 32000) {
      wasmLog.textContent = wasmLog.textContent.slice(-24000);
    }
    wasmLog.scrollTop = wasmLog.scrollHeight;
  };
  try {
    window.__wasmState = "Loading esp-emu WASM module…";
    const mod = await import("/wasm/pkg/esp_emu.js");
    await mod.default("/wasm/pkg/esp_emu_bg.wasm");
    const emu = new mod.WasmEmulator(st.chip);
    const wasmCfg = st.wasm || {};
    if (wasmCfg.psramBytes && typeof emu.set_psram_size === "function") {
      try { emu.set_psram_size(wasmCfg.psramBytes); } catch (e) { appendLog(`[psram] ${e}\n`); }
    }
    if (wasmCfg.csiSensor && typeof emu.set_csi_sensor === "function") {
      try { emu.set_csi_sensor(wasmCfg.csiSensor); } catch (e) { appendLog(`[csi] ${e}\n`); }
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
    if (wasmCfg.wifiSsid && typeof emu.set_wifi_credentials === "function") {
      try { emu.set_wifi_credentials(wasmCfg.wifiSsid, wasmCfg.wifiPassword || ""); } catch {}
    }
    if (wasmCfg.relayUrl && typeof emu.net_set_relay === "function") {
      try { emu.net_set_relay(wasmCfg.relayUrl); } catch (e) { appendLog(`[relay] ${e}\n`); }
    }
    window.__wasmState = "Loading firmware image…";
    const fwResp = await fetch("/api/firmware.bin");
    const fwBytes = new Uint8Array(await fwResp.arrayBuffer());
    emu.load_firmware(fwBytes);
    if (wasmCfg.hasElf && typeof emu.load_app_elf === "function") {
      const elfResp = await fetch("/api/firmware.elf");
      if (elfResp.ok) {
        try { emu.load_app_elf(new Uint8Array(await elfResp.arrayBuffer())); } catch {}
      }
    }

    // Bridge UART0 <-> loopback TCP port via WebSocket
    const wsProto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${wsProto}//${location.host}/ws/uart`);
    ws.binaryType = "arraybuffer";
    const dec = new TextDecoder();
    ws.onmessage = (ev) => {
      const bytes = new Uint8Array(ev.data);
      if (typeof emu.uart_write === "function") {
        emu.uart_write(bytes);
      } else if (typeof emu.send_uart === "function") {
        emu.send_uart(dec.decode(bytes));
      }
    };

    window.__wasmReset = () => {
      if (typeof emu.restart === "function") emu.restart();
    };
    window.__wasmState = "WASM emulator running";
    const enc = new TextEncoder();
    const step = () => {
      try {
        const out = emu.run_batch(50000);
        if (out && out.length) {
          const text = typeof out === "string" ? out : dec.decode(out);
          appendLog(text);
          if (ws.readyState === WebSocket.OPEN) {
            ws.send(typeof out === "string" ? enc.encode(out) : out);
          }
        }
        if (typeof emu.needs_restart === "function" && emu.needs_restart()) {
          emu.restart();
        }
      } catch (e) {
        appendLog(`\n[wasm error] ${e}\n`);
        window.__wasmState = `WASM stopped: ${e}`;
        return;
      }
      setTimeout(step, 4);
    };
    step();
  } catch (e) {
    appendLog(`[wasm init failed] ${e}\n`);
    window.__wasmState = `WASM failed: ${e}`;
  }
}

setInterval(pollStatus, 400);
void pollStatus();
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
        flash_path: Optional[Path] = None,
        elf_path: Optional[Path] = None,
        sd_path: Optional[Path] = None,
        wasm_www: Optional[Path] = None,
        wasm_config: Optional[dict[str, Any]] = None,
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
            )
            if cosim_port
            else None
        )
        self.uart_bridge = WasmUartBridge(uart_port) if (engine == "wasm" and uart_port) else None

        self._remote_ok = False
        self._remote_checked = 0.0
        self._server: Optional[_ThreadingServer] = None
        self._thread: Optional[threading.Thread] = None

    def remote_available(self) -> bool:
        now = time.monotonic()
        if now - self._remote_checked >= 1.5:
            self._remote_checked = now
            self._remote_ok = probe_remote_display(self.http_port)
        return self._remote_ok

    def status_payload(self) -> dict[str, Any]:
        hw = self.capture.info() if self.capture else {"available": False, "source": None, "width": 0, "height": 0, "seq": 0}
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
            "hwFrame": hw,
            "remoteDisplay": {
                "available": rem_ok,
                "url": f"http://127.0.0.1:{self.http_port}/display/" if self.http_port else None,
                "proxyPath": "/remote/display/",
            },
            "wasm": self.wasm_config if self.engine == "wasm" else None,
        }

    def start(self) -> int:
        if self.capture is not None:
            self.capture.start()
        if self.uart_bridge is not None:
            self.uart_bridge.start()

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
                if extra:
                    for k, v in extra.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, code: int, obj: Any) -> None:
                self._send_bytes(code, json.dumps(obj).encode("utf-8"), "application/json")

            def do_GET(self) -> None:  # noqa: N802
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
                    self._send_json(200, owner.status_payload())
                    return
                if path == "/api/frame.png":
                    if owner.capture is not None:
                        seq, png = owner.capture.latest_png()
                        if png:
                            self._send_bytes(200, png, "image/png", {"X-Frame-Seq": str(seq)})
                            return
                    self._send_bytes(204, b"", "image/png")
                    return
                if path == "/api/firmware.bin" and owner.flash_path and owner.flash_path.is_file():
                    self._send_file(owner.flash_path, "application/octet-stream")
                    return
                if path == "/api/firmware.elf" and owner.elf_path and owner.elf_path.is_file():
                    self._send_file(owner.elf_path, "application/octet-stream")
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
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                if path == "/api/reset":
                    try:
                        body = json.loads(raw.decode("utf-8")) if raw else {}
                    except Exception:
                        body = {}
                    cmd = "reset --soft" if body.get("soft") else "reset"
                    try:
                        reply = send_control(owner.control_port, cmd)
                        self._send_json(200, {"ok": True, "reply": reply})
                    except Exception as e:
                        self._send_json(500, {"ok": False, "error": str(e)})
                    return
                if path == "/api/control":
                    try:
                        body = json.loads(raw.decode("utf-8")) if raw else {}
                        cmd = str(body.get("command") or "").strip()
                        if not cmd:
                            raise ValueError("missing command")
                        reply = send_control(owner.control_port, cmd)
                        self._send_json(200, {"ok": True, "reply": reply})
                    except Exception as e:
                        self._send_json(400, {"ok": False, "error": str(e)})
                    return
                if path == "/api/mirror":
                    res = trigger_remote_mirror(owner.uart_port)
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
                if not _ws_handshake(self):
                    return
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
                finally:
                    owner.uart_bridge.detach_ws(send_to_wasm)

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
        flash_path=Path(cfg["flashPath"]) if cfg.get("flashPath") else None,
        elf_path=Path(cfg["elfPath"]) if cfg.get("elfPath") else None,
        sd_path=Path(cfg["sdPath"]) if cfg.get("sdPath") else None,
        wasm_www=Path(cfg["wasmWww"]) if cfg.get("wasmWww") else None,
        wasm_config=cfg.get("wasmConfig"),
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
