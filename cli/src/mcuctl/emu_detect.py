# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""Generic firmware, ELF, LittleFS v2, and ``board.json`` autodetection for ``esp-emu``.

Derives chip family, flash offset/padding, flash size, partitions, sibling ELF
and cosim board files, PSRAM hints, display bus pins, CSI camera sensors, I2C
devices, SD card wiring, and Wi-Fi SSID/password strictly from the firmware
artifacts on disk — with no hard-coded board names or per-board tables.
"""

from __future__ import annotations

import ast
import hashlib
import json
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from . import firmware

#: Chips emulated by ``espressif/esp-emulator``.
SUPPORTED_CHIPS = frozenset(
    {"esp32", "esp32c3", "esp32c5", "esp32c6", "esp32h2", "esp32p4", "esp32s3", "esp32s31"}
)

#: Chips that accept ``--psram-size``.
PSRAM_CHIPS = frozenset({"esp32", "esp32c5", "esp32p4", "esp32s3", "esp32s31"})

#: Built-in MIPI-CSI sensors supported by ``esp-emu --csi-sensor`` (ESP32-P4).
CSI_SENSORS = ("ov5647", "sc2336", "ov2710", "sc202cs")

#: Default 7-bit I2C addresses of the built-in CSI sensors (never shadowed with --i2c-dev).
_CSI_SENSOR_ADDRS = {
    "ov5647": 0x36,
    "sc2336": 0x30,
    "ov2710": 0x36,
    "sc202cs": 0x36,
}

#: ESP image header byte 3 upper nibble -> flash size in bytes.
_FLASH_SIZE_CODE_BYTES = {
    0: 1 * 1024 * 1024,
    1: 2 * 1024 * 1024,
    2: 4 * 1024 * 1024,
    3: 8 * 1024 * 1024,
    4: 16 * 1024 * 1024,
    5: 32 * 1024 * 1024,
    6: 64 * 1024 * 1024,
    7: 128 * 1024 * 1024,
}


#: First word of the descriptor that follows an app's first segment header.
_APP_DESC_MAGIC = b"\x32\x54\xcd\xab"

#: End of the first entry in the partition table at flash 0x8000.
_PARTITION_TABLE_END = 0x8020


@dataclass
class DetectedConfig:
    """Autodetected simulator parameters for a firmware image."""

    firmware_path: str
    chip: str
    bootloader_offset: int
    needs_padding: bool
    flash_size_bytes: int
    partitions: list[dict[str, Any]] = field(default_factory=list)
    vfs_offset: int = 0
    vfs_size: int = 0
    elf_path: Optional[str] = None
    cosim_board_path: Optional[str] = None
    efuse_path: Optional[str] = None
    psram_size: Optional[str] = None
    uses_esp_hosted: bool = False
    console: str = "auto"
    display_kind: str = ""  # "dsi" | "spi" | "qspi" | "rgb" | "i80" | "remote" | ""
    display_width: int = 0
    display_height: int = 0
    lcd_cs: Optional[int] = None
    lcd_dc: Optional[int] = None
    lcd_sck: Optional[int] = None
    lcd_mosi: Optional[int] = None
    csi_sensor: Optional[str] = None
    i2c_devs: list[str] = field(default_factory=list)
    i2c_buses: dict[int, tuple[int, int]] = field(default_factory=dict)
    sd_spec: Optional[str] = None
    wifi_ssid: Optional[str] = None
    wifi_password: Optional[str] = None
    has_webrepl: bool = False
    vfs_files_scanned: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_public_dict(self) -> dict[str, Any]:
        """Serializable summary with secrets (Wi-Fi password) omitted."""
        return {
            "firmware": self.firmware_path,
            "chip": self.chip,
            "bootloaderOffset": hex(self.bootloader_offset),
            "needsPadding": self.needs_padding,
            "flashSizeBytes": self.flash_size_bytes,
            "flashSizeMb": self.flash_size_bytes // (1024 * 1024),
            "elf": self.elf_path,
            "cosimBoard": self.cosim_board_path,
            "efuse": self.efuse_path,
            "psramSize": self.psram_size,
            "usesEspHosted": self.uses_esp_hosted,
            "console": self.console,
            "display": {
                "kind": self.display_kind or None,
                "width": self.display_width or None,
                "height": self.display_height or None,
                "lcdCs": self.lcd_cs,
                "lcdDc": self.lcd_dc,
                "lcdSck": self.lcd_sck,
                "lcdMosi": self.lcd_mosi,
            },
            "csiSensor": self.csi_sensor,
            "i2cDevs": list(self.i2c_devs),
            "i2cBuses": {
                str(k): {"scl": v[0], "sda": v[1]} for k, v in sorted(self.i2c_buses.items())
            },
            "sdSpec": self.sd_spec,
            "wifiSsid": self.wifi_ssid,
            "hasWifiPassword": self.wifi_password is not None,
            "hasWebrepl": self.has_webrepl,
            "vfsFilesScanned": list(self.vfs_files_scanned),
            "partitions": self.partitions,
            "notes": list(self.notes),
        }


# ---------------------------------------------------------------------------
# Pure-Python read-only LittleFS v2 extractor
# ---------------------------------------------------------------------------

_LFS_BLOCK_SIZE = 4096


def _ctz_npointers(idx: int) -> int:
    if idx == 0:
        return 0
    # Count trailing zeros + 1
    tz = (idx & -idx).bit_length() - 1
    return tz + 1


def _lfs_parse_mdir_block(block: bytes) -> Optional[tuple[int, dict[int, dict[str, Any]], tuple[int, int], bool]]:
    """Parse one LittleFS v2 metadata block.

    Returns ``(rev, entries_by_id, tail_pair, hard_tail)`` or None if empty/invalid.
    """
    if len(block) < 8:
        return None
    rev = struct.unpack_from("<I", block, 0)[0]
    if rev == 0xFFFFFFFF:
        return None

    pos = 4
    prev_tag = 0xFFFFFFFF
    entries: dict[int, dict[str, Any]] = {}
    tail = (0xFFFFFFFF, 0xFFFFFFFF)
    hard_tail = False
    commit_ops: list[tuple[int, int, bytes]] = []
    any_commit = False

    while pos + 4 <= len(block):
        raw_tag = struct.unpack_from(">I", block, pos)[0]
        tag = raw_tag ^ prev_tag
        if tag & 0x80000000:
            break
        pos += 4
        prev_tag = tag

        ttype = (tag >> 20) & 0x7FF
        tid = (tag >> 10) & 0x3FF
        tsize = tag & 0x3FF

        if tsize == 0x3FF:
            # Deleted/null tag carries no payload bytes.
            data = b""
        else:
            if pos + tsize > len(block):
                break
            data = block[pos : pos + tsize]
            pos += tsize

        if (ttype & 0x700) == 0x500:
            # LFS_TYPE_CRC — commit boundary. Apply buffered ops.
            any_commit = True
            for op_type, op_id, op_data in commit_ops:
                _apply_lfs_op(entries, op_type, op_id, op_data)
                if op_type in (0x600, 0x601) and len(op_data) == 8:
                    tail = struct.unpack("<II", op_data)
                    hard_tail = op_type == 0x601
            commit_ops.clear()
            continue

        commit_ops.append((ttype, tid, data))

    if not any_commit:
        return None
    return rev, entries, tail, hard_tail


def _apply_lfs_op(entries: dict[int, dict[str, Any]], ttype: int, tid: int, data: bytes) -> None:
    if ttype == 0x401:  # LFS_TYPE_CREATE: shift ids >= tid up by 1
        shifted: dict[int, dict[str, Any]] = {}
        for k, v in entries.items():
            shifted[k + 1 if k >= tid else k] = v
        entries.clear()
        entries.update(shifted)
        return
    if ttype == 0x4FF:  # LFS_TYPE_DELETE: remove tid and shift > tid down by 1
        shifted = {}
        for k, v in entries.items():
            if k < tid:
                shifted[k] = v
            elif k > tid:
                shifted[k - 1] = v
        entries.clear()
        entries.update(shifted)
        return
    if ttype in (0x001, 0x002, 0x0FF):  # REG / DIR / SUPERBLOCK name
        ent = entries.setdefault(tid, {})
        ent["kind"] = {0x001: "reg", 0x002: "dir", 0x0FF: "super"}[ttype]
        ent["name"] = data.decode("utf-8", "replace")
    elif ttype == 0x201:  # INLINESTRUCT
        ent = entries.setdefault(tid, {})
        ent.pop("ctz", None)
        ent["inline"] = data
    elif ttype == 0x202 and len(data) == 8:  # CTZSTRUCT
        ent = entries.setdefault(tid, {})
        ent.pop("inline", None)
        ent["ctz"] = struct.unpack("<II", data)
    elif ttype == 0x200 and len(data) == 8:  # DIRSTRUCT
        ent = entries.setdefault(tid, {})
        ent["dir"] = struct.unpack("<II", data)


class LittleFSReader:
    """Minimal read-only LittleFS v2 reader over an in-memory partition slice."""

    def __init__(self, image: bytes, block_size: int = _LFS_BLOCK_SIZE) -> None:
        self.image = image
        self.block_size = block_size
        self.block_count = len(image) // block_size
        self.root_pair: Optional[tuple[int, int]] = None
        self._init_superblock()

    def _block(self, idx: int) -> bytes:
        if idx < 0 or idx >= self.block_count:
            return b""
        off = idx * self.block_size
        return self.image[off : off + self.block_size]

    def _read_pair(self, pair: tuple[int, int]) -> Optional[tuple[dict[int, dict[str, Any]], tuple[int, int], bool]]:
        best_rev = -1
        best: Optional[tuple[dict[int, dict[str, Any]], tuple[int, int], bool]] = None
        for blk in pair:
            parsed = _lfs_parse_mdir_block(self._block(blk))
            if parsed is None:
                continue
            rev, entries, tail, hard = parsed
            if best is None or ((rev - best_rev) & 0xFFFFFFFF) < 0x80000000:
                best_rev = rev
                best = (entries, tail, hard)
        return best

    def _init_superblock(self) -> None:
        if self.block_count < 2:
            return
        res = self._read_pair((0, 1))
        if res is None:
            return
        entries, _tail, _hard = res
        for ent in entries.values():
            if ent.get("kind") == "super" and ent.get("name") == "littlefs":
                inline = ent.get("inline", b"")
                if len(inline) >= 12:
                    _ver, bsize, bcount = struct.unpack_from("<III", inline, 0)
                    if bsize in (512, 1024, 2048, 4096, 8192):
                        self.block_size = bsize
                        self.block_count = min(bcount, len(self.image) // bsize)
                self.root_pair = (0, 1)
                return

    @property
    def valid(self) -> bool:
        return self.root_pair is not None

    def _list_pair_chain(self, start: tuple[int, int]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        seen: set[tuple[int, int]] = set()
        pair = start
        while pair != (0xFFFFFFFF, 0xFFFFFFFF) and pair not in seen:
            seen.add(pair)
            res = self._read_pair(pair)
            if res is None:
                break
            entries, tail, hard = res
            for ent in entries.values():
                name = ent.get("name")
                if name and ent.get("kind") in ("reg", "dir"):
                    out[name] = ent
            if not hard or tail[0] >= self.block_count or tail[1] >= self.block_count:
                break
            pair = tail
        return out

    def _read_ctz(self, head: int, size: int) -> bytes:
        if size == 0:
            return b""
        # Compute index of the head block from total payload size.
        bsize = self.block_size
        # Sum data capacity of blocks 0..k until >= size
        capacities: list[int] = []
        total = 0
        idx = 0
        while total < size and idx < self.block_count:
            cap = bsize - 4 * _ctz_npointers(idx)
            if cap <= 0:
                return b""
            capacities.append(cap)
            total += cap
            idx += 1
        n_blocks = len(capacities)
        if n_blocks == 0:
            return b""
        # Walk backwards from head (index n_blocks - 1) to 0 using pointer[0].
        chunks: list[bytes] = [b""] * n_blocks
        cur_block = head
        for i in range(n_blocks - 1, -1, -1):
            raw = self._block(cur_block)
            if not raw:
                return b""
            nptrs = _ctz_npointers(i)
            data_off = 4 * nptrs
            chunks[i] = raw[data_off:]
            if i > 0:
                if data_off < 4:
                    return b""
                cur_block = struct.unpack_from("<I", raw, 0)[0]
        return b"".join(chunks)[:size]

    def read_file(self, path: str) -> Optional[bytes]:
        if not self.root_pair:
            return None
        parts = [p for p in path.strip("/").split("/") if p]
        if not parts:
            return None
        cur_pair = self.root_pair
        for i, name in enumerate(parts):
            listing = self._list_pair_chain(cur_pair)
            ent = listing.get(name)
            if ent is None:
                return None
            if i + 1 < len(parts):
                if ent.get("kind") != "dir" or "dir" not in ent:
                    return None
                cur_pair = ent["dir"]
            else:
                if ent.get("kind") != "reg":
                    return None
                if "inline" in ent:
                    return bytes(ent["inline"])
                if "ctz" in ent:
                    head, size = ent["ctz"]
                    return self._read_ctz(head, size)
                return b""
        return None


# ---------------------------------------------------------------------------
# Generic Python AST scanner for board_config.py / board_peripherals.py / boot.py
# ---------------------------------------------------------------------------

def _int_const(node: Optional[ast.AST], env: dict[str, Any]) -> Optional[int]:
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
        return int(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        v = _int_const(node.operand, env)
        return -v if v is not None else None
    if isinstance(node, ast.Name) and node.id in env and isinstance(env[node.id], int):
        return int(env[node.id])
    # Pin(N) -> N
    if isinstance(node, ast.Call):
        fn = _call_name(node.func)
        if fn.endswith("Pin") and node.args:
            return _int_const(node.args[0], env)
    return None


def _str_const(node: Optional[ast.AST], env: dict[str, Any]) -> Optional[str]:
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and node.id in env and isinstance(env[node.id], str):
        return env[node.id]
    return None


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _call_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return ""


def _kwarg(call: ast.Call, *names: str) -> Optional[ast.AST]:
    for kw in call.keywords:
        if kw.arg in names:
            return kw.value
    return None


def _inline_unpacked_kwargs(tree: ast.Module) -> None:
    """Write out ``f(**settings)`` where ``settings`` is a dict of keywords in this file."""
    dicts: dict[str, list[ast.keyword]] = {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)):
            continue
        value = node.value
        if isinstance(value, ast.Call) and _call_name(value.func) == "dict" and not value.args:
            dicts[node.targets[0].id] = value.keywords
        elif isinstance(value, ast.Dict):
            dicts[node.targets[0].id] = [
                ast.keyword(arg=k.value, value=v)
                for k, v in zip(value.keys, value.values)
                if isinstance(k, ast.Constant) and isinstance(k.value, str)
            ]
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            node.keywords = [
                inlined
                for kw in node.keywords
                for inlined in (
                    dicts.get(kw.value.id, [kw]) if kw.arg is None and isinstance(kw.value, ast.Name) else [kw]
                )
            ]


def _mpy_read_uint(data: bytes, pos: int) -> tuple[int, int]:
    val = 0
    while True:
        b = data[pos]
        pos += 1
        val = (val << 7) | (b & 0x7F)
        if not (b & 0x80):
            return val, pos


def _mpy_read_obj(data: bytes, pos: int) -> tuple[Any, int]:
    t = data[pos]
    pos += 1
    if t in (0, 1, 2, 3, 4):
        return None, pos
    ln, pos = _mpy_read_uint(data, pos)
    if t == 10:  # tuple
        items = []
        for _ in range(ln):
            item, pos = _mpy_read_obj(data, pos)
            items.append(item)
        return tuple(items), pos
    buf = data[pos : pos + ln]
    pos += ln
    if t in (5, 6):  # str / bytes + NUL
        pos += 1
        return (buf.decode("utf-8", "replace") if t == 5 else bytes(buf)), pos
    if t == 7:  # int
        return int(buf.decode("ascii", "replace"), 10), pos
    return None, pos


def _mpy_prelude_opcodes_offset(bc: bytes) -> int:
    ip = 0
    z = bc[ip]
    ip += 1
    a = z & 0x3
    k = 0
    n = 0
    while z & 0x80:
        z = bc[ip]
        ip += 1
        a |= (z & 0x4) << n
        k |= ((z & 0x08) >> 3) << n
        n += 1
    i = 0
    c = 0
    n2 = 0
    while True:
        z = bc[ip]
        ip += 1
        i |= ((z & 0x7E) >> 1) << (6 * n2)
        c |= (z & 1) << n2
        if not (z & 0x80):
            break
        n2 += 1
    arg_start = ip
    for _ in range(1 + a + k):
        _, ip = _mpy_read_uint(bc, ip)
    return arg_start + i + c


# Chips that answer at fixed addresses, so their drivers are never passed one. The
# CH422G expander is addressed by command: 0x23, 0x24 and 0x38 write, 0x26 reads.
_FIXED_I2C_ADDRS = {"ch422g": (0x23, 0x24, 0x26, 0x38)}


def _merge_i2c_devs(found: list[tuple[int, int]], cfg: DetectedConfig) -> None:
    csi_addr = _CSI_SENSOR_ADDRS.get((cfg.csi_sensor or "").split("@", 1)[0]) if cfg.csi_sensor else None
    existing = set(cfg.i2c_devs)
    for port, addr in found:
        if csi_addr is not None and addr == csi_addr:
            continue
        spec = f"{port}:0x{addr:02x}"
        if spec not in existing:
            existing.add(spec)
            cfg.i2c_devs.append(spec)


def _scan_mpy_v6_bytecode(data: bytes, cfg: DetectedConfig) -> None:
    """Extract I2C bus pins/addresses, display geometry, and SD hints from ``.mpy`` v6 bytecode."""
    if len(data) < 6 or data[0] != 0x4D or data[1] != 6:
        return
    pos = 4
    if data[2] & 0x40:
        _, pos = _mpy_read_uint(data, pos)
    n_qstr, pos = _mpy_read_uint(data, pos)
    n_obj, pos = _mpy_read_uint(data, pos)
    qstrs: list[str] = []
    for _ in range(n_qstr):
        ln, pos = _mpy_read_uint(data, pos)
        if ln & 1:
            qstrs.append("")
        else:
            ln >>= 1
            qstrs.append(data[pos : pos + ln].decode("utf-8", "replace"))
            pos += ln + 1
    objs: list[Any] = []
    for _ in range(n_obj):
        obj, pos = _mpy_read_obj(data, pos)
        objs.append(obj)

    env: dict[str, Any] = {}
    found_i2c_devs: list[tuple[int, int]] = []

    def _pop(stack: list[Any]) -> Any:
        return stack.pop() if stack else ("other", None)

    def _default_port() -> int:
        if len(cfg.i2c_buses) == 1:
            return next(iter(cfg.i2c_buses))
        return 0

    def _walk_raw_code(cur: int) -> int:
        kind_len, cur = _mpy_read_uint(data, cur)
        kind = (kind_len & 3) + 2
        has_children = (kind_len >> 2) & 1
        fun_len = kind_len >> 3
        bc = data[cur : cur + fun_len]
        cur += fun_len
        if kind != 2:
            return cur
        ip = _mpy_prelude_opcodes_offset(bc)
        stack: list[Any] = []
        while ip < len(bc):
            op = bc[ip]
            fmt = (0x000003A4 >> (2 * (op >> 4))) & 3
            ip += 1
            arg: Optional[int] = None
            if fmt in (1, 2):
                arg = bc[ip] & 0x7F
                if op == 0x22 and (arg & 0x40):
                    arg |= -1 << 7
                while bc[ip] & 0x80:
                    ip += 1
                    arg = (arg << 7) | (bc[ip] & 0x7F)
                ip += 1
            elif fmt == 3:
                ip += 2 if (bc[ip] & 0x80) else 1
            if (op & 0x9E) == 0:
                ip += 1

            if 0x70 <= op < 0xB0:
                stack.append(("int", op - 0x80))
            elif op == 0x22 and arg is not None:
                stack.append(("int", arg))
            elif op == 0x23 and arg is not None and 0 <= arg < len(objs):
                v = objs[arg]
                stack.append(("int", v) if isinstance(v, int) and not isinstance(v, bool) else ("other", v))
            elif op == 0x10 and arg is not None and 0 <= arg < len(qstrs):
                stack.append(("str", qstrs[arg]))
            elif op in (0x11, 0x12) and arg is not None and 0 <= arg < len(qstrs):
                q = qstrs[arg]
                stack.append(env.get(q, ("sym", q)))
            elif op in (0x13, 0x14) and arg is not None and 0 <= arg < len(qstrs):
                recv = _pop(stack)
                stack.append(("method" if op == 0x14 else "attr", recv, qstrs[arg]))
            elif op in (0x16, 0x17) and arg is not None and 0 <= arg < len(qstrs):
                val = _pop(stack)
                q = qstrs[arg]
                if q and val[0] in ("int", "i2c_bus"):
                    env[q] = val
            elif op == 0x57:  # DUP_TOP
                stack.append(stack[-1] if stack else ("other", None))
            elif op == 0x59:  # POP_TOP
                _pop(stack)
            elif op == 0x1B:  # IMPORT_NAME (pops level, fromlist)
                _pop(stack)
                _pop(stack)
                stack.append(("sym", qstrs[arg] if arg is not None and arg < len(qstrs) else ""))
            elif op == 0x1C:  # IMPORT_FROM (leaves module on stack, pushes attr)
                q = qstrs[arg] if arg is not None and arg < len(qstrs) else ""
                stack.append(("sym", q))
            elif op in (0x28, 0x2B, 0x2D) and arg is not None:  # BUILD_TUPLE/LIST/SET
                for _ in range(arg):
                    _pop(stack)
                stack.append(("other", None))
            elif op == 0x2C:  # BUILD_MAP
                stack.append(("other", None))
            elif op in (0x34, 0x36) and arg is not None:  # CALL_FUNCTION / CALL_METHOD
                n_pos = arg & 0xFF
                n_kw = (arg >> 8) & 0xFF
                kws: dict[str, Any] = {}
                for _ in range(n_kw):
                    kv = _pop(stack)
                    kn = _pop(stack)
                    if kn[0] == "str" and kn[1]:
                        kws[str(kn[1])] = kv
                pos_args = [_pop(stack) for _ in range(n_pos)]
                pos_args.reverse()
                target = _pop(stack)
                short = ""
                recv = None
                if target[0] in ("sym", "attr"):
                    short = str(target[1] if target[0] == "sym" else target[2])
                elif target[0] == "method":
                    recv = target[1]
                    short = str(target[2])
                short_low = short.lower()
                pushed: Any = ("other", None)

                if short == "Pin" and pos_args and pos_args[0][0] == "int":
                    pushed = ("int", pos_args[0][1])
                elif short == "I2C":
                    p_arg = kws.get("id") or kws.get("port") or (pos_args[0] if pos_args else None)
                    port_id = int(p_arg[1]) if p_arg and p_arg[0] == "int" else 0
                    scl_v = kws.get("scl")
                    sda_v = kws.get("sda")
                    if (
                        port_id >= 0
                        and scl_v and scl_v[0] == "int" and scl_v[1] >= 0
                        and sda_v and sda_v[0] == "int" and sda_v[1] >= 0
                    ):
                        cfg.i2c_buses.setdefault(port_id, (int(scl_v[1]), int(sda_v[1])))
                    pushed = ("i2c_bus", port_id)
                else:
                    if short_low in ("display", "fbdisplay", "busdisplay", "lvgldisplay"):
                        w_v = kws.get("width") or kws.get("h_res")
                        h_v = kws.get("height") or kws.get("v_res")
                        if w_v and h_v and w_v[0] == "int" and h_v[0] == "int" and not cfg.display_width:
                            cfg.display_width, cfg.display_height = int(w_v[1]), int(h_v[1])
                    if short_low == "sdcard" and cfg.sd_spec is None:
                        sl = kws.get("slot")
                        cs = kws.get("cs")
                        if sl and sl[0] == "int":
                            cfg.sd_spec = f"slot={int(sl[1])}"
                        elif cs and cs[0] == "int":
                            cfg.sd_spec = f"cs={int(cs[1])}"
                    if short_low in (
                        "writeto", "writeto_mem", "readfrom", "readfrom_mem",
                        "readfrom_into", "readfrom_mem_into",
                    ) and pos_args and pos_args[0][0] == "int":
                        addr = int(pos_args[0][1])
                        if 0x08 <= addr <= 0x77 and addr != 0x50:
                            port = int(recv[1]) if recv and recv[0] == "i2c_bus" else _default_port()
                            found_i2c_devs.append((port, addr))
                    addr_v = (
                        kws.get("addr") or kws.get("address")
                        or kws.get("i2c_addr") or kws.get("device_address")
                    )
                    if addr_v and addr_v[0] == "int":
                        addr = int(addr_v[1])
                        if 0x08 <= addr <= 0x77 and addr != 0x50:
                            bus_v = kws.get("i2c") or kws.get("bus") or kws.get("i2c_bus") or (pos_args[0] if pos_args else None)
                            port = int(bus_v[1]) if bus_v and bus_v[0] == "i2c_bus" else _default_port()
                            found_i2c_devs.append((port, addr))
                    elif short_low in _FIXED_I2C_ADDRS:
                        bus_v = kws.get("i2c") or kws.get("bus") or (pos_args[0] if pos_args else None)
                        port = int(bus_v[1]) if bus_v and bus_v[0] == "i2c_bus" else _default_port()
                        found_i2c_devs.extend((port, addr) for addr in _FIXED_I2C_ADDRS[short_low])
                stack.append(pushed)
            elif op in (0x35, 0x37) and arg is not None:  # CALL_*_VAR_KW
                n_pos = arg & 0xFF
                n_kw = (arg >> 8) & 0xFF
                _pop(stack)
                for _ in range(n_kw):
                    _pop(stack)
                    _pop(stack)
                for _ in range(n_pos):
                    _pop(stack)
                _pop(stack)
                stack.append(("other", None))

        if has_children:
            n_ch, cur = _mpy_read_uint(data, cur)
            for _ in range(n_ch):
                cur = _walk_raw_code(cur)
        return cur

    _walk_raw_code(pos)
    if found_i2c_devs:
        _merge_i2c_devs(found_i2c_devs, cfg)


def _scan_mpy_bytes(name: str, data: bytes, cfg: DetectedConfig) -> None:
    """Extract generic bus and peripheral hints from compiled ``.mpy`` bytecode."""
    try:
        _scan_mpy_v6_bytecode(data, cfg)
    except Exception:
        pass
    low = data.lower()
    if not cfg.display_kind:
        if b"mipidsi" in low or b"dsibus" in low:
            cfg.display_kind = "dsi"
        elif b"dotclockframebuffer" in low or b"rgbbus" in low:
            cfg.display_kind = "rgb"
        elif b"i80bus" in low:
            cfg.display_kind = "i80"
        elif b"qspibus" in low:
            cfg.display_kind = "qspi"
        elif b"spibus" in low or b"fourwire" in low:
            cfg.display_kind = "spi"
        elif b"remotedisplay" in low:
            cfg.display_kind = "remote"
    if cfg.chip == "esp32p4" and not cfg.csi_sensor and (b"cameraif" in low or b"camera" in low):
        for sensor in CSI_SENSORS:
            if sensor.encode("ascii") in low:
                cfg.csi_sensor = sensor
                break
        if not cfg.csi_sensor and b"cameraif" in low:
            cfg.csi_sensor = "ov5647"
    # Omit sd_spec when scanning compiled .mpy so esp-emu auto-attaches to whichever
    # SDMMC slot the firmware brings up.
    cfg.vfs_files_scanned.append(name)


def _scan_settings_toml(text: str, cfg: DetectedConfig) -> None:
    """Extract Wi-Fi SSID/password from CircuitPython ``settings.toml``."""
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        key = k.strip()
        val = v.strip().strip('"').strip("'")
        if key == "CIRCUITPY_WIFI_SSID" and val and not cfg.wifi_ssid:
            cfg.wifi_ssid = val
        elif key == "CIRCUITPY_WIFI_PASSWORD" and cfg.wifi_password is None:
            cfg.wifi_password = val


def scan_python_sources(sources: dict[str, str], cfg: DetectedConfig) -> None:
    """Populate ``cfg`` by statically inspecting Python board/boot files via ``ast``.

    Zero board names or per-board mappings are consulted; every inference comes
    directly from bus constructors, pin arguments, I2C addresses, and standard
    driver calls found in the AST.
    """
    env: dict[str, Any] = {}
    i2c_vars: dict[str, int] = {}  # variable name -> I2C port id
    found_i2c_devs: list[tuple[int, int]] = []
    saw_camera = False
    camera_sensor: Optional[str] = None

    # First pass: collect top-level constant assignments across files.
    trees: list[tuple[str, ast.Module]] = []
    for path, text in sources.items():
        try:
            tree = ast.parse(text, filename=path)
        except SyntaxError:
            continue
        _inline_unpacked_kwargs(tree)
        trees.append((path, tree))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                name = node.targets[0].id
                val_i = _int_const(node.value, env)
                if val_i is not None:
                    env[name] = val_i
                else:
                    val_s = _str_const(node.value, env)
                    if val_s is not None:
                        env[name] = val_s

    # Second pass: inspect calls and hardware constructors.
    for path, tree in trees:
        low_src = sources[path].lower()
        is_boot = path.endswith("boot.py")
        is_webrepl = path.endswith("webrepl_cfg.py")
        if is_webrepl:
            cfg.has_webrepl = True

        # Check for explicit CSI sensor mentions in camera code
        if "camera" in low_src or "csi" in low_src:
            for sensor in CSI_SENSORS:
                if sensor in low_src:
                    camera_sensor = sensor
                    break

        for node in ast.walk(tree):
            # Track `i2c = I2C(port, ...)` / `bus = machine.I2C(port, ...)`
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                fn = _call_name(node.value.func)
                if fn == "I2C" or fn.endswith(".I2C"):
                    port_id = _int_const(
                        node.value.args[0] if node.value.args else _kwarg(node.value, "id", "port"),
                        env,
                    )
                    if port_id is not None and port_id >= 0:
                        for tgt in node.targets:
                            if isinstance(tgt, ast.Name):
                                i2c_vars[tgt.id] = port_id

            if not isinstance(node, ast.Call):
                continue
            fn = _call_name(node.func)
            short = fn.rsplit(".", 1)[-1]
            short_low = short.lower()

            if fn == "I2C" or fn.endswith(".I2C"):
                port_id = _int_const(
                    node.args[0] if node.args else _kwarg(node, "id", "port"),
                    env,
                )
                scl_pin = _int_const(_kwarg(node, "scl"), env)
                sda_pin = _int_const(_kwarg(node, "sda"), env)
                eff_port = 0 if (port_id is None and scl_pin is not None and sda_pin is not None) else port_id
                if eff_port is not None and eff_port >= 0 and scl_pin is not None and scl_pin >= 0 and sda_pin is not None and sda_pin >= 0:
                    cfg.i2c_buses.setdefault(eff_port, (scl_pin, sda_pin))

            if (
                short_low
                in (
                    "writeto",
                    "writeto_mem",
                    "readfrom",
                    "readfrom_mem",
                    "readfrom_into",
                    "readfrom_mem_into",
                )
                and node.args
            ):
                addr = _int_const(node.args[0], env)
                if addr is not None and 0x08 <= addr <= 0x77 and addr != 0x50:
                    port = next(iter(cfg.i2c_buses)) if len(cfg.i2c_buses) == 1 else 0
                    if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                        port = i2c_vars.get(node.func.value.id, port)
                    found_i2c_devs.append((port, addr))

            # Display buses
            if short_low in ("mipidsi", "dsibus", "mipidsibus", "dpibus") or "mipidsi" in fn.lower():
                if not cfg.display_kind:
                    cfg.display_kind = "dsi"
                w = _int_const(_kwarg(node, "width", "h_res"), env)
                h = _int_const(_kwarg(node, "height", "v_res"), env)
                if w and h:
                    cfg.display_width, cfg.display_height = w, h
            elif short_low in ("rgbbus", "dotclockframebuffer", "rgbdisplay") or "dotclock" in fn.lower():
                if not cfg.display_kind:
                    cfg.display_kind = "rgb"
                w = _int_const(_kwarg(node, "width", "h_res"), env)
                h = _int_const(_kwarg(node, "height", "v_res"), env)
                if w and h:
                    cfg.display_width, cfg.display_height = w, h
            elif short_low in ("i80bus", "intel8080", "i8080"):
                if not cfg.display_kind:
                    cfg.display_kind = "i80"
            elif short_low in ("qspibus", "quadspibus"):
                if not cfg.display_kind:
                    cfg.display_kind = "qspi"
                cs = _int_const(_kwarg(node, "cs", "cs_pin"), env)
                if cs is not None and cfg.lcd_cs is None:
                    cfg.lcd_cs = cs
            elif short_low in ("spibus", "fourwire"):
                cs = _int_const(_kwarg(node, "cs", "cs_pin", "chip_select"), env)
                dc = _int_const(_kwarg(node, "dc", "dc_pin", "command"), env)
                if cs is not None:
                    if not cfg.display_kind:
                        cfg.display_kind = "spi"
                    if cfg.lcd_cs is None:
                        cfg.lcd_cs = cs
                        cfg.lcd_sck = _int_const(_kwarg(node, "sck", "clk"), env)
                        cfg.lcd_mosi = _int_const(_kwarg(node, "mosi"), env)
                    if dc is not None and cfg.lcd_dc is None:
                        cfg.lcd_dc = dc
            elif short_low == "remotedisplay":
                if not cfg.display_kind:
                    cfg.display_kind = "remote"
            elif short_low in ("fbdisplay", "busdisplay", "lvgldisplay", "display"):
                w = _int_const(_kwarg(node, "width"), env)
                h = _int_const(_kwarg(node, "height"), env)
                if w and h and not cfg.display_width:
                    cfg.display_width, cfg.display_height = w, h

            # Camera (MIPI-CSI or DVP)
            if short_low == "camera" or "cameraif" in fn.lower():
                saw_camera = True

            # SDCard(slot=N, ...) or SDCard(..., cs=PIN)
            if short_low == "sdcard":
                slot = _int_const(_kwarg(node, "slot"), env)
                cs = _int_const(_kwarg(node, "cs"), env)
                if slot is not None and cfg.sd_spec is None:
                    cfg.sd_spec = f"slot={slot}"
                elif cs is not None and cfg.sd_spec is None:
                    cfg.sd_spec = f"cs={cs}"

            # Generic I2C device address extraction: any call with addr/address/i2c_addr
            addr_node = _kwarg(node, "addr", "address", "i2c_addr", "device_address")
            if addr_node is not None:
                addr = _int_const(addr_node, env)
                if addr is not None and 0x08 <= addr <= 0x77 and addr != 0x50:
                    port = 0
                    # Try to resolve port from first positional or i2c= kwarg
                    bus_arg = _kwarg(node, "i2c", "bus", "i2c_bus") or (node.args[0] if node.args else None)
                    if isinstance(bus_arg, ast.Name) and bus_arg.id in i2c_vars:
                        port = i2c_vars[bus_arg.id]
                    elif _int_const(_kwarg(node, "i2c_port", "i2c_id"), env) is not None:
                        port = int(_int_const(_kwarg(node, "i2c_port", "i2c_id"), env) or 0)
                    found_i2c_devs.append((port, addr))
            elif short_low in _FIXED_I2C_ADDRS:
                bus_arg = _kwarg(node, "i2c", "bus") or (node.args[0] if node.args else None)
                port = i2c_vars.get(bus_arg.id, 0) if isinstance(bus_arg, ast.Name) else 0
                found_i2c_devs.extend((port, addr) for addr in _FIXED_I2C_ADDRS[short_low])

            # Wi-Fi credentials in boot.py: wlan.connect(ssid, password)
            if is_boot and short_low == "connect" and len(node.args) >= 1:
                ssid = _str_const(node.args[0], env)
                pw = _str_const(node.args[1], env) if len(node.args) >= 2 else ""
                if ssid and not cfg.wifi_ssid:
                    cfg.wifi_ssid = ssid
                    if pw is not None:
                        cfg.wifi_password = pw

    # Check secrets.py / boot.py top-level WIFI_SSID / WIFI_PASSWORD constants
    if not cfg.wifi_ssid:
        for key in ("WIFI_SSID", "SSID", "wifi_ssid"):
            if isinstance(env.get(key), str) and env[key]:
                cfg.wifi_ssid = env[key]
                break
    if cfg.wifi_password is None:
        for key in ("WIFI_PASSWORD", "WIFI_PASS", "PASSWORD", "wifi_password"):
            if isinstance(env.get(key), str):
                cfg.wifi_password = env[key]
                break

    # CSI sensor on ESP32-P4 when Camera / cameraif was found
    if saw_camera and cfg.chip == "esp32p4" and not cfg.csi_sensor:
        cfg.csi_sensor = camera_sensor or "ov5647"
        cfg.notes.append(f"camera detected in board files -> --csi-sensor {cfg.csi_sensor}")

    # Deduplicate I2C devices, omitting the CSI sensor's own SCCB address if active
    _merge_i2c_devs(found_i2c_devs, cfg)


# ---------------------------------------------------------------------------
# Binary / ELF / sibling file autodetection
# ---------------------------------------------------------------------------

def _round_up_pow2_mb(nbytes: int) -> int:
    mb = max(2, (nbytes + (1024 * 1024) - 1) // (1024 * 1024))
    p = 1
    while p < mb:
        p <<= 1
    return p * 1024 * 1024


def _parse_header_at(head: bytes, offset: int) -> tuple[str, int]:
    """Return ``(chip, flash_size_bytes)`` from an ESP image header at ``offset``."""
    if len(head) < offset + 16 or head[offset] != 0xE9:
        return "", 0
    chip_id = int.from_bytes(head[offset + 12 : offset + 14], "little")
    chip = firmware._MCU_BY_IMAGE_CHIP_ID.get(chip_id, "")
    size_code = (head[offset + 3] >> 4) & 0x0F
    flash_bytes = _FLASH_SIZE_CODE_BYTES.get(size_code, 0)
    return chip, flash_bytes


def _read_at(fw: Path, offset: int, size: int) -> bytes:
    with open(fw, "rb") as f:
        f.seek(offset)
        return f.read(size)


def _app_image_end(fw: Path, start: int, file_size: int) -> int:
    """File offset where the app image at ``start`` ends, or -1 if there is none.

    The result is past ``file_size`` when the file stops partway through the app.
    """
    head = _read_at(fw, start, 24)
    if head[:1] != b"\xe9":
        return -1
    if len(head) < 24:
        return start + 24
    pos = start + 24
    for _ in range(head[1]):
        seg = _read_at(fw, pos, 8)
        if len(seg) < 8:
            return max(pos + 8, file_size + 1)
        pos += 8 + int.from_bytes(seg[4:8], "little")
    # One checksum byte ends a 16-byte block; an appended SHA-256 may follow.
    end = start + ((pos - start) // 16 + 1) * 16
    return end + (32 if head[23] == 1 else 0)


def _check_bootable(
    fw: Path, file_size: int, image_origin: int, partitions: list[dict[str, Any]]
) -> None:
    """Reject an image that names a chip but can't boot.

    Raises:
        ValueError: If the file is an app on its own, stops short of its partition
            table or its app, or holds no app in any app partition.
    """
    if _read_at(fw, 0x20, 4) == _APP_DESC_MAGIC:
        raise ValueError(
            f"{fw.name} is an app image on its own, with no bootloader or partition table; "
            "use the full firmware image for the board"
        )
    if file_size + image_origin < _PARTITION_TABLE_END:
        raise ValueError(
            f"{fw.name} is cut short: it ends at {file_size + image_origin:#x} in flash, "
            "before the end of the partition table"
        )
    apps = [
        int(row.get("offset", 0))
        for row in partitions
        if str(row.get("type", "")).lower() in ("app", "0")
    ]
    found = False
    for offset in apps:
        start = offset - image_origin
        end = _app_image_end(fw, start, file_size) if 0 <= start < file_size else -1
        if end > file_size:
            raise ValueError(
                f"{fw.name} is cut short: its app at {offset:#x} needs {end - file_size} more bytes"
            )
        found = found or end >= 0
    if apps and not found:
        raise ValueError(
            f"{fw.name} has no app at {', '.join(hex(a) for a in apps)}, where its partition "
            "table expects one; the file may be cut short"
        )


def _app_elf_sha256(fw: Path, app_start: int) -> Optional[bytes]:
    """SHA-256 of the ELF the app at ``app_start`` was made from, or None if not recorded."""
    desc = _read_at(fw, app_start + 0x20, 176)
    if len(desc) < 176 or desc[:4] != _APP_DESC_MAGIC or not any(desc[144:]):
        return None
    return desc[144:]


def _find_sibling_elf(fw: Path, wanted_sha256: Optional[bytes]) -> Optional[Path]:
    """The ELF beside ``fw`` that it was built from, or None.

    When the app records its ELF's digest only that ELF is returned. Without
    one, a file with the firmware's own name or a build's usual name is taken.
    """
    parent = fw.parent
    named = [fw.with_suffix(".elf"), parent / "micropython.elf", parent / "firmware.elf"]
    if wanted_sha256 is None:
        return next((p for p in named if p.is_file()), None)
    others = sorted(p for p in parent.glob("*.elf") if p not in named)
    for cand in [*named, *(others if len(others) == 1 else [])]:
        if cand.is_file() and hashlib.sha256(cand.read_bytes()).digest() == wanted_sha256:
            return cand
    return None


def _is_cosim_board_json(path: Path) -> bool:
    """True for an ``esp-emu --cosim-board`` JSON file (distinct from MicroPython's board.json)."""
    try:
        data = json.loads(path.read_text("utf-8"))
    except Exception:
        return False
    return isinstance(data, dict) and isinstance(data.get("parts"), dict)


def _find_sibling_cosim_board(fw: Path) -> Optional[Path]:
    parent = fw.parent
    for cand in (
        fw.with_name(fw.stem + ".board.json"),
        fw.with_name(fw.stem + ".cosim.json"),
        parent / "cosim-board.json",
        parent / "board.json",
    ):
        if cand.is_file() and _is_cosim_board_json(cand):
            return cand
    return None


def _find_sibling_efuse(fw: Path) -> Optional[Path]:
    for cand in (fw.with_suffix(".efuse"), fw.with_name(fw.stem + ".efuse.bin")):
        if cand.is_file():
            return cand
    return None


def _scan_binary_hints(blob: bytes, cfg: DetectedConfig) -> None:
    """Scan app/ELF bytes for generic ESP-IDF / OmniPython subsystem markers."""
    if b"esp_hosted" in blob or b"H_SDIO_DRV" in blob or b"hosted_sdio" in blob:
        cfg.uses_esp_hosted = True

    if cfg.chip in PSRAM_CHIPS and cfg.psram_size is None:
        has_psram = b"esp_psram" in blob or b"spiram" in blob or b"SPIRAM" in blob
        if has_psram:
            # An image doesn't record its board's size. This is the common fit for
            # each chip; --psram-size names another.
            cfg.psram_size = {"esp32p4": "32M", "esp32s31": "16M"}.get(cfg.chip, "8M")

    if not cfg.display_kind and (
        b"esp_lcd_new_panel_dpi" in blob or b"mipidsi" in blob
    ) and cfg.chip == "esp32p4":
        cfg.display_kind = "dsi"

    if cfg.chip == "esp32p4" and not cfg.csi_sensor and b"esp_cam_ctlr_csi" in blob:
        for sensor in CSI_SENSORS:
            if sensor.encode("ascii") in blob:
                cfg.csi_sensor = sensor
                break

    if (
        cfg.console == "auto"
        and cfg.chip in ("esp32p4", "esp32s31")
        and (b"TinyUSB" in blob or b"Board CDC" in blob or b"tud_cdc_n_write" in blob)
        and (b"uart_driver_install" in blob or b"UART0" in blob or b"uart_stdout_tx" in blob)
    ):
        cfg.console = "uart0"

    if cfg.console == "auto" and cfg.chip != "esp32":
        # Both tests name text only the interpreter itself has, since a frozen
        # library in one can mention the other.
        if b"Adafruit CircuitPython " in blob:
            cfg.console = "usb-cdc" if b"usb_cdc" in blob else "usb-jtag"
        elif b"MicroPython v" in blob and b"REPL UART" not in blob:
            # machine.UART refuses to take the REPL's UART, with a message naming it,
            # only in builds that have one.
            cfg.console = "usb-cdc" if b"Board CDC" in blob else "usb-jtag"


def inspect_firmware(
    firmware_path: Path,
    *,
    chip_override: str = "",
    elf_override: Optional[Path] = None,
    working_flash: Optional[Path] = None,
) -> DetectedConfig:
    """Inspect a firmware ``.bin`` (plus optional sibling ELF/board files and LittleFS).

    Accepts both offset-0 merged flash images (with leading ``0xFF`` padding up to
    the bootloader) and raw flashable images whose bootloader starts at byte 0.

    ``working_flash`` is an offset-0 flash image already run from this firmware. Its
    LittleFS is read instead of the firmware's, so files saved there count.

    Raises:
        ValueError: If the file cannot be read, is not an ESP32 image, is cut
            short, or targets an unsupported chip.
    """
    fw = Path(firmware_path).expanduser().resolve()
    if not fw.is_file():
        raise ValueError(f"firmware file not found: {fw}")
    file_size = fw.stat().st_size
    if file_size < 16:
        raise ValueError(f"firmware image is too small ({file_size} bytes): {fw}")

    with open(fw, "rb") as f:
        head = f.read(0x3000)

    chip = ""
    header_flash_bytes = 0
    needs_padding = False
    bootloader_offset = 0

    # Case 1: bootloader header directly at byte 0
    c0, f0 = _parse_header_at(head, 0)
    if c0:
        chip = c0
        header_flash_bytes = f0
        bootloader_offset = int(firmware.esp32_flash_offset_for_family(chip), 16)
        needs_padding = bootloader_offset > 0
    else:
        # Case 2: offset-0 padded whole-flash image (0xFF before 0x1000 or 0x2000)
        for off in (0x1000, 0x2000):
            if len(head) >= off + 16 and head[:off] == b"\xff" * off:
                ci, fi = _parse_header_at(head, off)
                if ci and int(firmware.esp32_flash_offset_for_family(ci), 16) == off:
                    chip = ci
                    header_flash_bytes = fi
                    bootloader_offset = off
                    needs_padding = False
                    break

    if chip_override:
        chip = chip_override.strip().lower().replace("-", "")
        bootloader_offset = int(firmware.esp32_flash_offset_for_family(chip), 16)
        if not c0 and bootloader_offset > 0 and head[:1] == b"\xe9":
            needs_padding = True

    if not chip:
        raise ValueError(
            f"{fw.name} does not contain a recognised ESP32 bootloader header; "
            "pass --chip <CHIP> if using a custom image"
        )
    if chip not in SUPPORTED_CHIPS:
        raise ValueError(
            f"{fw.name} targets {chip}, which esp-emu does not emulate "
            f"(supported: {', '.join(sorted(SUPPORTED_CHIPS))})"
        )

    # Read partition table (located at flash 0x8000).
    image_origin = bootloader_offset if needs_padding else 0
    pt_blob = firmware.partition_table_from_image(fw, image_origin)
    partitions = firmware.parse_partition_table(pt_blob) if pt_blob else []
    _check_bootable(fw, file_size, image_origin, partitions)

    max_extent = file_size + (bootloader_offset if needs_padding else 0)
    max_part_end = 0
    vfs_offset = 0
    vfs_size = 0
    app_offset = 0
    app_size = 0
    for row in partitions:
        off = int(row.get("offset", 0))
        sz = int(row.get("size", 0))
        max_extent = max(max_extent, off + sz)
        max_part_end = max(max_part_end, off + sz)
        rtype = str(row.get("type", "")).lower()
        rsub = str(row.get("subtype", "")).lower()
        rname = str(row.get("name", "")).lower()
        if rtype in ("data", "1") and (
            rsub in ("fat", "spiffs", "littlefs", "0x81", "0x82", "0x83")
            or rname in ("vfs", "storage", "littlefs")
        ):
            vfs_offset, vfs_size = off, sz
        if rtype in ("app", "0") and app_offset == 0:
            app_offset, app_size = off, sz

    flash_size_bytes = max(header_flash_bytes, _round_up_pow2_mb(max_extent))
    if vfs_offset == 0 and max_part_end > 0 and max_part_end < flash_size_bytes:
        # MicroPython's ESP32 port uses the space after the last partition when
        # no explicit vfs row appears in the partition table.
        aligned = ((max_part_end + _LFS_BLOCK_SIZE - 1) // _LFS_BLOCK_SIZE) * _LFS_BLOCK_SIZE
        if aligned < flash_size_bytes:
            vfs_offset = aligned
            vfs_size = flash_size_bytes - aligned

    if elf_override:
        elf: Optional[Path] = elf_override.expanduser().resolve()
    else:
        in_file = app_offset >= image_origin and app_offset > 0
        elf = _find_sibling_elf(
            fw, _app_elf_sha256(fw, app_offset - image_origin) if in_file else None
        )
    cosim_board = _find_sibling_cosim_board(fw)
    efuse = _find_sibling_efuse(fw)

    cfg = DetectedConfig(
        firmware_path=str(fw),
        chip=chip,
        bootloader_offset=bootloader_offset,
        needs_padding=needs_padding,
        flash_size_bytes=flash_size_bytes,
        partitions=partitions,
        vfs_offset=vfs_offset,
        vfs_size=vfs_size,
        elf_path=str(elf) if elf and elf.is_file() else None,
        cosim_board_path=str(cosim_board) if cosim_board else None,
        efuse_path=str(efuse) if efuse else None,
    )

    if needs_padding:
        cfg.notes.append(f"raw {chip} image at byte 0; will auto-pad {hex(bootloader_offset)} bytes for esp-emu")

    # Scan app binary region (or ELF strings) for generic subsystem markers.
    if elf and elf.is_file():
        try:
            _scan_binary_hints(elf.read_bytes(), cfg)
        except OSError:
            pass
    if app_offset >= image_origin:
        file_app_off = app_offset - image_origin
        if 0 <= file_app_off < file_size:
            read_len = min(app_size or (4 * 1024 * 1024), file_size - file_app_off, 8 * 1024 * 1024)
            try:
                with open(fw, "rb") as f:
                    f.seek(file_app_off)
                    _scan_binary_hints(f.read(read_len), cfg)
            except OSError:
                pass

    # What the app could drive is a guess; what the board files drive isn't.
    display_guess, cfg.display_kind = cfg.display_kind, ""

    # Inspect LittleFS v2 VFS partition (if populated) for board_config / board_peripherals / boot.py.
    vfs_image, vfs_origin = (working_flash, 0) if working_flash else (fw, image_origin)
    if vfs_offset and vfs_size and vfs_offset >= vfs_origin:
        file_vfs_off = vfs_offset - vfs_origin
        if file_vfs_off + _LFS_BLOCK_SIZE * 2 <= vfs_image.stat().st_size:
            try:
                with open(vfs_image, "rb") as f:
                    f.seek(file_vfs_off)
                    vfs_blob = f.read(vfs_size)
                reader = LittleFSReader(vfs_blob)
                if reader.valid:
                    sources: dict[str, str] = {}
                    for candidate in (
                        "/board_config.py",
                        "/lib/board_config.py",
                        "/board_peripherals.py",
                        "/lib/board_peripherals.py",
                        "/boot.py",
                        "/webrepl_cfg.py",
                        "/secrets.py",
                        "/lib/secrets.py",
                    ):
                        raw = reader.read_file(candidate)
                        if raw is not None:
                            sources[candidate] = raw.decode("utf-8", "replace")
                            cfg.vfs_files_scanned.append(candidate)
                    if sources:
                        scan_python_sources(sources, cfg)
                    for mpy_cand in (
                        "/board_config.mpy",
                        "/lib/board_config.mpy",
                        "/board_peripherals.mpy",
                        "/lib/board_peripherals.mpy",
                    ):
                        py_equiv = mpy_cand[:-4] + ".py"
                        if py_equiv not in sources:
                            raw = reader.read_file(mpy_cand)
                            if raw is not None:
                                _scan_mpy_bytes(mpy_cand, raw, cfg)
                    settings_raw = reader.read_file("/settings.toml")
                    if settings_raw is not None:
                        _scan_settings_toml(settings_raw.decode("utf-8", "replace"), cfg)
                        cfg.vfs_files_scanned.append("/settings.toml")
            except OSError:
                pass

    cfg.display_kind = cfg.display_kind or display_guess

    # On ESP32-P4 builds with ESP-Hosted, the firmware probes SDMMC slot 1 for the
    # radio co-processor, so pin microSD to slot 0 unless the board files specify otherwise.
    if cfg.sd_spec is None and cfg.chip == "esp32p4" and cfg.uses_esp_hosted:
        cfg.sd_spec = "slot=0"

    return cfg
