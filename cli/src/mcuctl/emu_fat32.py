# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""Pure-Python FAT32 disk image builder for ``esp-emu --sd``.

Packs a host directory tree (with VFAT long filenames) or creates a blank FAT32
volume image without requiring ``mkfs.vfat`` or ``mtools``. Images are aligned
to 512 KiB boundaries and sized so FatFS always recognises them as FAT32
(>= 65,525 clusters).
"""

from __future__ import annotations

import math
import re
import struct
from pathlib import Path
from typing import Optional

SECTOR_SIZE = 512
ALIGN_BYTES = 512 * 1024
MIN_FAT32_CLUSTERS = 65525
RESERVED_SECTORS = 32
NUM_FATS = 2

_ATTR_VOLUME_ID = 0x08
_ATTR_DIRECTORY = 0x10
_ATTR_ARCHIVE = 0x20
_ATTR_LFN = 0x0F
_EOC = 0x0FFFFFFF

_SHORT_BAD = re.compile(r"[^A-Z0-9$%'\-_@~`!(){}^#&]")


def _lfn_checksum(short_11: bytes) -> int:
    s = 0
    for b in short_11:
        s = (((s & 1) << 7) + (s >> 1) + b) & 0xFF
    return s


def _needs_lfn(name: str) -> bool:
    if name in (".", ".."):
        return False
    if len(name) > 12 or name.startswith(".") or name.endswith("."):
        return True
    parts = name.split(".")
    if len(parts) > 2:
        return True
    stem = parts[0]
    ext = parts[1] if len(parts) == 2 else ""
    if not (1 <= len(stem) <= 8) or len(ext) > 3:
        return True
    if stem != stem.upper() or ext != ext.upper():
        return True
    return bool(_SHORT_BAD.search(stem) or _SHORT_BAD.search(ext))


def _make_short_name(name: str, used: set[bytes]) -> bytes:
    clean = name.lstrip(".")
    if "." in clean:
        stem_raw, ext_raw = clean.rsplit(".", 1)
    else:
        stem_raw, ext_raw = clean, ""
    stem = _SHORT_BAD.sub("", stem_raw.upper()) or "FILE"
    ext = _SHORT_BAD.sub("", ext_raw.upper())[:3]

    if not _needs_lfn(name):
        cand = stem.ljust(8)[:8].encode("ascii") + ext.ljust(3)[:3].encode("ascii")
        if cand not in used:
            used.add(cand)
            return cand

    for idx in range(1, 100000):
        tail = f"~{idx}"
        prefix = stem[: 8 - len(tail)]
        cand = (prefix + tail).ljust(8).encode("ascii") + ext.ljust(3)[:3].encode("ascii")
        if cand not in used:
            used.add(cand)
            return cand
    raise RuntimeError(f"could not generate unique 8.3 name for {name!r}")


def _encode_lfn_entries(name: str, short_11: bytes) -> bytes:
    chk = _lfn_checksum(short_11)
    u16 = name.encode("utf-16le")
    chars = [u16[i : i + 2] for i in range(0, len(u16), 2)]
    count = (len(chars) + 12) // 13
    out = bytearray()
    for seq in range(count, 0, -1):
        start = (seq - 1) * 13
        chunk = chars[start : start + 13]
        if len(chunk) < 13:
            chunk.append(b"\x00\x00")
            while len(chunk) < 13:
                chunk.append(b"\xff\xff")
        order = seq | (0x40 if seq == count else 0)
        entry = bytearray(32)
        entry[0] = order
        entry[1:11] = b"".join(chunk[0:5])
        entry[11] = _ATTR_LFN
        entry[12] = 0
        entry[13] = chk
        entry[14:26] = b"".join(chunk[5:11])
        entry[26:28] = b"\x00\x00"
        entry[28:32] = b"".join(chunk[11:13])
        out.extend(entry)
    return bytes(out)


def _dir_entry(short_11: bytes, attr: int, first_cluster: int, size: int) -> bytes:
    entry = bytearray(32)
    entry[0:11] = short_11
    entry[11] = attr
    # Fixed neutral timestamp: 2026-01-01 00:00:00
    date_val = ((2026 - 1980) << 9) | (1 << 5) | 1
    struct.pack_into("<H", entry, 16, date_val)
    struct.pack_into("<H", entry, 18, date_val)
    struct.pack_into("<H", entry, 20, (first_cluster >> 16) & 0xFFFF)
    struct.pack_into("<H", entry, 24, date_val)
    struct.pack_into("<H", entry, 26, first_cluster & 0xFFFF)
    struct.pack_into("<I", entry, 28, size)
    return bytes(entry)


def _walk_size(src_dir: Path, cluster_bytes: int) -> int:
    total = cluster_bytes  # root dir
    for p in src_dir.rglob("*"):
        if p.is_dir():
            total += cluster_bytes * 2
        elif p.is_file():
            sz = p.stat().st_size
            total += max(cluster_bytes, ((sz + cluster_bytes - 1) // cluster_bytes) * cluster_bytes)
    return total


def _choose_geometry(src_dir: Optional[Path], min_mb: int) -> tuple[int, int, int, int]:
    """Return ``(total_sectors, sectors_per_cluster, fat_sectors, cluster_count)``."""
    spc = 1
    data_bytes = _walk_size(src_dir, SECTOR_SIZE) if src_dir is not None and src_dir.is_dir() else 0
    if data_bytes > 100 * 1024 * 1024:
        spc = 8  # 4 KiB clusters for large media trees
        if src_dir is not None and src_dir.is_dir():
            data_bytes = _walk_size(src_dir, spc * SECTOR_SIZE)

    cluster_bytes = spc * SECTOR_SIZE
    min_clusters_for_data = (data_bytes // cluster_bytes) + 4096
    wanted_clusters = max(MIN_FAT32_CLUSTERS + 2048, min_clusters_for_data)
    min_bytes_from_mb = max(min_mb, 1) * 1024 * 1024
    # FAT size estimate
    fat_sectors = math.ceil(((wanted_clusters + 2) * 4) / SECTOR_SIZE)
    min_sectors = RESERVED_SECTORS + NUM_FATS * fat_sectors + wanted_clusters * spc
    total_bytes = max(min_sectors * SECTOR_SIZE, min_bytes_from_mb)
    # Round up to ALIGN_BYTES (512 KiB)
    total_bytes = ((total_bytes + ALIGN_BYTES - 1) // ALIGN_BYTES) * ALIGN_BYTES
    total_sectors = total_bytes // SECTOR_SIZE

    # Recompute exact FAT sectors for total_sectors
    for _ in range(4):
        data_sectors = total_sectors - RESERVED_SECTORS - NUM_FATS * fat_sectors
        clusters = data_sectors // spc
        new_fat = math.ceil(((clusters + 2) * 4) / SECTOR_SIZE)
        if new_fat == fat_sectors:
            break
        fat_sectors = new_fat
    data_sectors = total_sectors - RESERVED_SECTORS - NUM_FATS * fat_sectors
    clusters = data_sectors // spc
    if clusters < MIN_FAT32_CLUSTERS:
        # Bump by enough 512 KiB blocks to guarantee FAT32 cluster threshold.
        short = (MIN_FAT32_CLUSTERS + 1024 - clusters) * spc * SECTOR_SIZE
        total_bytes = ((total_bytes + short + ALIGN_BYTES - 1) // ALIGN_BYTES) * ALIGN_BYTES
        total_sectors = total_bytes // SECTOR_SIZE
        fat_sectors = math.ceil(((total_sectors // spc + 2) * 4) / SECTOR_SIZE)
        data_sectors = total_sectors - RESERVED_SECTORS - NUM_FATS * fat_sectors
        clusters = data_sectors // spc
    return total_sectors, spc, fat_sectors, clusters


def build_fat32_image(
    out_path: Path,
    src_dir: Optional[Path] = None,
    *,
    label: str = "MCUCTL_SD",
    min_mb: int = 36,
) -> dict[str, int]:
    """Create a FAT32 SD card image at ``out_path`` populated from ``src_dir``.

    Args:
        out_path: Destination image path (overwritten atomically if present).
        src_dir: Optional host directory whose files and folders are copied in.
        label: 11-character ASCII volume label.
        min_mb: Minimum volume size in MiB (at least 36 MiB for FAT32 with 512 B clusters).

    Returns:
        Summary dict with ``bytes``, ``files``, ``dirs``, and ``clusters``.
    """
    total_sectors, spc, fat_sectors, cluster_count = _choose_geometry(src_dir, min_mb)
    cluster_bytes = spc * SECTOR_SIZE
    data_start_sector = RESERVED_SECTORS + NUM_FATS * fat_sectors

    fat = [0] * (cluster_count + 2)
    fat[0] = 0x0FFFFFF8
    fat[1] = _EOC
    next_cluster = 2

    cluster_data: dict[int, bytes] = {}
    file_count = 0
    dir_count = 0

    def alloc_chain(payload: bytes) -> int:
        nonlocal next_cluster
        n_clusters = max(1, (len(payload) + cluster_bytes - 1) // cluster_bytes)
        if next_cluster + n_clusters > cluster_count + 2:
            raise RuntimeError("FAT32 image out of space while packing files")
        first = next_cluster
        for i in range(n_clusters):
            c = first + i
            fat[c] = (c + 1) if i + 1 < n_clusters else _EOC
            chunk = payload[i * cluster_bytes : (i + 1) * cluster_bytes]
            if len(chunk) < cluster_bytes:
                chunk = chunk + bytes(cluster_bytes - len(chunk))
            cluster_data[c] = chunk
        next_cluster += n_clusters
        return first

    def reserve_cluster() -> int:
        nonlocal next_cluster
        if next_cluster >= cluster_count + 2:
            raise RuntimeError("FAT32 image out of space")
        c = next_cluster
        fat[c] = _EOC
        next_cluster += 1
        return c

    def write_chain_at(first: int, payload: bytes) -> None:
        nonlocal next_cluster
        n_clusters = max(1, (len(payload) + cluster_bytes - 1) // cluster_bytes)
        chain = [first]
        for _ in range(1, n_clusters):
            c = reserve_cluster()
            fat[chain[-1]] = c
            chain.append(c)
        fat[chain[-1]] = _EOC
        for i, c in enumerate(chain):
            chunk = payload[i * cluster_bytes : (i + 1) * cluster_bytes]
            if len(chunk) < cluster_bytes:
                chunk = chunk + bytes(cluster_bytes - len(chunk))
            cluster_data[c] = chunk

    def pack_dir(folder: Optional[Path], self_cluster: int, parent_cluster: int, is_root: bool) -> None:
        nonlocal file_count, dir_count
        buf = bytearray()
        used_names: set[bytes] = set()
        if is_root:
            buf.extend(_dir_entry(vol_label, _ATTR_VOLUME_ID, 0, 0))
        else:
            buf.extend(_dir_entry(b".          ", _ATTR_DIRECTORY, self_cluster, 0))
            buf.extend(_dir_entry(b"..         ", _ATTR_DIRECTORY, parent_cluster, 0))
        if folder is not None and folder.is_dir():
            entries = sorted(folder.iterdir(), key=lambda p: p.name)
            for item in entries:
                if item.name in (".", ".."):
                    continue
                short = _make_short_name(item.name, used_names)
                if _needs_lfn(item.name):
                    buf.extend(_encode_lfn_entries(item.name, short))
                if item.is_dir():
                    dir_count += 1
                    child_cluster = reserve_cluster()
                    buf.extend(_dir_entry(short, _ATTR_DIRECTORY, child_cluster, 0))
                    pack_dir(item, child_cluster, 0 if is_root else self_cluster, is_root=False)
                elif item.is_file():
                    file_count += 1
                    raw = item.read_bytes()
                    first = alloc_chain(raw) if raw else 0
                    buf.extend(_dir_entry(short, _ATTR_ARCHIVE, first, len(raw)))
        write_chain_at(self_cluster, bytes(buf))

    vol_label = (label.upper()[:11]).ljust(11).encode("ascii", "replace")
    root_cluster = reserve_cluster()
    assert root_cluster == 2
    pack_dir(src_dir, root_cluster, 0, is_root=True)

    # Boot sector (BPB)
    bpb = bytearray(SECTOR_SIZE)
    bpb[0:3] = b"\xeb\x58\x90"
    bpb[3:11] = b"MSWIN4.1"
    struct.pack_into("<H", bpb, 11, SECTOR_SIZE)
    bpb[13] = spc
    struct.pack_into("<H", bpb, 14, RESERVED_SECTORS)
    bpb[16] = NUM_FATS
    struct.pack_into("<H", bpb, 17, 0)  # root entry count (0 for FAT32)
    struct.pack_into("<H", bpb, 19, 0)  # total sectors 16
    bpb[21] = 0xF8  # media
    struct.pack_into("<H", bpb, 22, 0)  # FAT size 16
    struct.pack_into("<H", bpb, 24, 63)  # sectors per track
    struct.pack_into("<H", bpb, 26, 255)  # heads
    struct.pack_into("<I", bpb, 28, 0)  # hidden sectors
    struct.pack_into("<I", bpb, 32, total_sectors)
    struct.pack_into("<I", bpb, 36, fat_sectors)
    struct.pack_into("<H", bpb, 40, 0)  # ext flags
    struct.pack_into("<H", bpb, 42, 0)  # fs version
    struct.pack_into("<I", bpb, 44, root_cluster)
    struct.pack_into("<H", bpb, 48, 1)  # FSInfo sector
    struct.pack_into("<H", bpb, 50, 6)  # backup boot sector
    bpb[64] = 0x80  # drive number
    bpb[66] = 0x29  # extended boot signature
    struct.pack_into("<I", bpb, 67, 0x4D435531)  # volume ID
    bpb[71:82] = vol_label
    bpb[82:90] = b"FAT32   "
    bpb[510:512] = b"\x55\xaa"

    # FSInfo sector
    fsinfo = bytearray(SECTOR_SIZE)
    struct.pack_into("<I", fsinfo, 0, 0x41615252)
    struct.pack_into("<I", fsinfo, 484, 0x61417272)
    free_clusters = max(0, (cluster_count + 2) - next_cluster)
    struct.pack_into("<I", fsinfo, 488, free_clusters)
    struct.pack_into("<I", fsinfo, 492, next_cluster)
    struct.pack_into("<I", fsinfo, 508, 0xAA550000)

    # Encode FAT table bytes
    fat_bytes = bytearray(fat_sectors * SECTOR_SIZE)
    for idx, val in enumerate(fat):
        struct.pack_into("<I", fat_bytes, idx * 4, val)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(out_path.name + ".tmp")
    total_bytes = total_sectors * SECTOR_SIZE
    with open(tmp_path, "wb") as f:
        f.truncate(total_bytes)
        f.seek(0)
        f.write(bpb)
        f.seek(SECTOR_SIZE)
        f.write(fsinfo)
        f.seek(6 * SECTOR_SIZE)
        f.write(bpb)
        f.seek(7 * SECTOR_SIZE)
        f.write(fsinfo)
        for fat_idx in range(NUM_FATS):
            f.seek((RESERVED_SECTORS + fat_idx * fat_sectors) * SECTOR_SIZE)
            f.write(fat_bytes)
        for c, data in sorted(cluster_data.items()):
            sector = data_start_sector + (c - 2) * spc
            f.seek(sector * SECTOR_SIZE)
            f.write(data)
    tmp_path.replace(out_path)
    return {
        "bytes": total_bytes,
        "files": file_count,
        "dirs": dir_count,
        "clusters": cluster_count,
    }
