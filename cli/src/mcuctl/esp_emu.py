# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""ESP32 hardware emulator lifecycle, instance registry, and ``emu://`` transport resolution.

Manages named ``esp-emu`` (native) and ``esp-emu-wasm`` + ``esp-emu-relay``
(browser/Windows) emulator instances under ``~/.mcuctl/emu/instances/<name>/``.
Source firmware ``.bin`` images are never mutated: each instance boots a padded
working copy with persistent ``--save-state`` flash/NVS unless ``--fresh`` is
passed. The native engine takes every ``esp-emu`` flag, and one you pass overrides
what was autodetected; the WebAssembly engine takes the ones in ``_WASM_FLAGS``.
"""

from __future__ import annotations

import contextlib
import datetime
import http.client
import json
import os
import random
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from . import emu_detect, emu_display, emu_fat32, emu_install

PREFIX = "emu://"
DEFAULT_INSTANCE = "default"

_SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")
# How long each helper gets to open its port. A busy computer needs most of it.
_START_TIMEOUT = 20.0
# Ports that Chromium, Firefox and WebKit all refuse to open, for a page of any site.
# esp-emu obeys commands that arrive inside an HTTP request, ones that write files on
# this computer included, so its control channel and the serial port must be out of a
# page's reach. The Fetch standard lists 4190 and 6679 too, but Chromium opens those.
_UNBROWSABLE_PORTS = (
    1719, 1720, 1723, 3659, 4045, 5060, 5061, 6566, 6665, 6666, 6667, 6668, 6669, 6697, 10080,
)  # fmt: skip
_PROCESS_KEYS = ("pid", "slavePid", "relayPid", "displayPid")
_REDACT_FLAGS = frozenset({"--wifi-password", "--wifi-fw-ap-password", "--token"})
_PSRAM_BYTES = {
    "0": 0,
    "2M": 2 * 1024 * 1024,
    "4M": 4 * 1024 * 1024,
    "8M": 8 * 1024 * 1024,
    "16M": 16 * 1024 * 1024,
    "32M": 32 * 1024 * 1024,
    "64M": 64 * 1024 * 1024,
}


# The esp-emu flags the display page knows how to apply.
_WASM_FLAGS = frozenset(
    {
        "--chip",
        "--console",
        "--csi-fps",
        "--csi-sensor",
        "--efuse",
        "--elf",
        "--i2c-dev",
        "--psram-size",
        "--sd",
        "--skip-rom",
        "--wifi-auth",
        "--wifi-password",
        "--wifi-sae-pwe",
        "--wifi-ssid",
    }
)


class EmuError(RuntimeError):
    """Could not start, inspect, resolve, or control an ESP32 emulator instance."""


def is_emu_device(device: Optional[str]) -> bool:
    """True for an ``emu://`` ESP32 hardware emulator device URI."""
    return bool(device) and str(device).strip().lower().startswith(PREFIX)


def parse_emu_name(device: str) -> str:
    """Instance name from ``emu://<name>``, or ``""`` for bare ``emu://``."""
    raw = str(device or "").strip()
    if not raw.lower().startswith(PREFIX):
        return ""
    return raw[len(PREFIX) :].strip().strip("/")


def sanitize_name(name: str) -> str:
    cleaned = _SAFE_NAME_RE.sub("-", (name or "").strip()).strip("-.")
    return cleaned or DEFAULT_INSTANCE


def instances_root() -> Path:
    return emu_install.emu_root() / "instances"


def instance_dir(name: str) -> Path:
    return instances_root() / sanitize_name(name)


def _alloc_ports(count: int) -> list[int]:
    """Allocate ``count`` guaranteed-distinct loopback TCP ports simultaneously."""
    socks: list[socket.socket] = []
    ports: list[int] = []
    try:
        for _ in range(count):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", 0))
            socks.append(s)
            ports.append(int(s.getsockname()[1]))
    finally:
        for s in socks:
            try:
                s.close()
            except OSError:
                pass
    return ports


def _alloc_port() -> int:
    return _alloc_ports(1)[0]


def _alloc_unbrowsable_ports(count: int) -> list[int]:
    """Find ``count`` free ports that no web page can reach; call it under `_file_lock`."""
    free: list[int] = []
    for port in random.sample(_UNBROWSABLE_PORTS, len(_UNBROWSABLE_PORTS)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if os.name != "nt":  # there it would share a port that is in use
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
        free.append(port)
        if len(free) == count:
            return free
    raise EmuError(
        f"every port an emulator's console may use is taken "
        f"({', '.join(map(str, _UNBROWSABLE_PORTS))}); stop an emulator with `mcuctl emu stop`"
    )


@contextlib.contextmanager
def _file_lock(path: Path, *, wait: bool) -> Iterator[int]:
    """Lock ``path``, giving its file descriptor; ``BlockingIOError`` if it is held.

    Outside Windows, a process given the descriptor keeps the lock until it ends too.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError as e:
                    if not wait:
                        raise BlockingIOError(f"{path} is locked") from e
                    time.sleep(0.1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def _own_instance(inst_name: str) -> Iterator[int]:
    """Take an instance's saved flash for one emulator, or say that another has it."""
    inst_path = instance_dir(inst_name)
    busy = EmuError(
        f"emulator instance {inst_name!r} is already running; "
        "stop it first or choose another --name"
    )
    with contextlib.ExitStack() as stack:
        try:
            fd = stack.enter_context(_file_lock(inst_path / "lock", wait=False))
        except BlockingIOError:
            raise busy from None
        existing = _read_state(inst_path / "state.json")
        if existing and _is_instance_running(existing):
            raise busy
        if existing:
            _terminate_instance(existing)
        yield fd


def _wait_tcp(port: int, timeout: float = 8.0, proc: Optional[subprocess.Popen] = None) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def _extract_flags(args: list[str]) -> set[str]:
    """Return every ``--flag`` name present in ``args`` (handling ``--flag=val``)."""
    found: set[str] = set()
    for token in args:
        if token.startswith("--"):
            found.add(token.split("=", 1)[0])
        elif token.startswith("-") and len(token) == 2:
            found.add(token)
    return found


def _flag_value(args: list[str], flag: str) -> Optional[str]:
    for i, tok in enumerate(args):
        if tok == flag and i + 1 < len(args):
            return args[i + 1]
        if tok.startswith(flag + "="):
            return tok.split("=", 1)[1]
    return None


def _flag_values(args: list[str], flag: str) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == flag and i + 1 < len(args):
            out.append(args[i + 1])
            i += 2
            continue
        if tok.startswith(flag + "="):
            out.append(tok.split("=", 1)[1])
        i += 1
    return out


def _redact_argv(argv: list[str]) -> list[str]:
    out: list[str] = []
    redact_next = False
    for tok in argv:
        if redact_next:
            out.append("***")
            redact_next = False
            continue
        matched_eq = False
        for f in _REDACT_FLAGS:
            if tok == f:
                out.append(tok)
                redact_next = True
                matched_eq = True
                break
            if tok.startswith(f + "="):
                out.append(f"{f}=***")
                matched_eq = True
                break
        if not matched_eq:
            out.append(tok)
    return out


def _read_state(path: Path) -> Optional[dict[str, Any]]:
    try:
        data = json.loads(path.read_text("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _write_state(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".state-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _is_ours(st: dict[str, Any], key: str) -> bool:
    """True while the process recorded under ``key`` is still the one mcuctl started.

    A saved state outlives a crash or a reboot, and by then its PIDs can belong to
    other programs, so each one is kept with the time its process started.
    """
    started = str((st.get("processStarts") or {}).get(key) or "")
    return bool(started) and emu_display.process_start(int(st.get(key) or 0)) == started


def _is_instance_running(st: dict[str, Any]) -> bool:
    return _is_ours(st, "displayPid" if st.get("engine") == "wasm" else "pid")


def _terminate_instance(st: dict[str, Any]) -> None:
    """Stop every process of an instance that is still one mcuctl started."""
    # esp-emu goes first, with SIGTERM, so --save-state writes flash and NVS.
    for key in _PROCESS_KEYS:
        if _is_ours(st, key):
            _terminate_pid(int(st[key]))


def list_instances(*, include_stopped: bool = False) -> list[dict[str, Any]]:
    """Return running (and optionally stopped) ESP32 emulator instances."""
    root = instances_root()
    if not root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for entry in sorted(root.iterdir()):
        st_path = entry / "state.json"
        st = _read_state(st_path)
        if not st:
            continue
        alive = _is_instance_running(st)
        st["running"] = alive
        if alive or include_stopped:
            out.append(st)
    return out


def get_instance(name: str = "") -> Optional[dict[str, Any]]:
    """Find a running instance by name, or the default / sole running instance when empty."""
    running = list_instances(include_stopped=False)
    if not running:
        return None
    wanted = sanitize_name(name) if name else ""
    if wanted:
        for inst in running:
            if inst.get("name") == wanted:
                return inst
        return None
    for inst in running:
        if inst.get("name") == DEFAULT_INSTANCE:
            return inst
    if len(running) == 1:
        return running[0]
    names = ", ".join(str(i.get("name")) for i in running)
    raise EmuError(f"multiple emulator instances are running ({names}); specify emu://<name>")


def resolve_emu_device(device: str) -> str:
    """Resolve ``emu://[name]`` to its loopback ``socket://127.0.0.1:<port>`` URL."""
    name = parse_emu_name(device)
    inst = get_instance(name)
    if inst is None:
        label = f"emu://{name}" if name else "emu://"
        raise EmuError(
            f"{label} is not running. Start one with `mcuctl emu start <firmware.bin>`."
        )
    uart_port = int(inst.get("uartPort") or 0)
    if not uart_port:
        raise EmuError(f"emu://{inst['name']} has no UART TCP port (started without --uart-tcp)")
    return f"socket://127.0.0.1:{uart_port}"


def instance_for_device(device: Optional[str]) -> Optional[dict[str, Any]]:
    """Return the running instance matching an ``emu://`` or ``socket://127.0.0.1:PORT`` device."""
    if not device:
        return None
    dev = device.strip()
    if is_emu_device(dev):
        try:
            return get_instance(parse_emu_name(dev))
        except EmuError:
            return None
    m = re.match(r"^socket://(?:127\.0\.0\.1|localhost):(\d+)$", dev, re.IGNORECASE)
    if m:
        port = int(m.group(1))
        for inst in list_instances(include_stopped=False):
            if int(inst.get("uartPort") or 0) == port:
                return inst
    return None


def port_entries() -> list[dict[str, Any]]:
    """Running ESP32 emulators shaped as ``list_ports`` rows."""
    rows: list[dict[str, Any]] = []
    for inst in list_instances(include_stopped=False):
        name = str(inst.get("name") or DEFAULT_INSTANCE)
        chip = str(inst.get("chip") or "esp32")
        engine = str(inst.get("engine") or "native")
        fw_name = Path(str(inst.get("firmware") or "")).name
        desc = f"ESP32 Emulator ({chip}, {engine}"
        if fw_name:
            desc += f", {fw_name}"
        desc += ")"
        rows.append(
            {
                "device": f"{PREFIX}{name}",
                "serial_number": None,
                "vid": None,
                "pid": None,
                "manufacturer": "Espressif",
                "product": f"esp-emu ({chip})",
                "description": desc,
                "interface": None,
                "hwid": None,
                "repl": True,
                "role": "repl",
                "emu": {
                    "name": name,
                    "chip": chip,
                    "engine": engine,
                    "uartPort": inst.get("uartPort"),
                    "httpPort": inst.get("httpPort"),
                    "webreplPort": inst.get("webreplPort"),
                    "displayUrl": inst.get("displayUrl"),
                },
            }
        )
    return rows


# ---------------------------------------------------------------------------
# Non-mutating working flash image preparation
# ---------------------------------------------------------------------------

def prepare_flash_image(
    source_bin: Path,
    dest_flash: Path,
    *,
    bootloader_offset: int,
    needs_padding: bool,
    flash_size_bytes: int,
    fresh: bool = False,
) -> dict[str, Any]:
    """Prepare a working offset-0 flash image at ``dest_flash`` without modifying ``source_bin``.

    When ``dest_flash`` already exists for the exact same source file and
    ``fresh`` is False, the existing working copy is reused so flash and NVS
    changes saved by ``--save-state`` persist across restarts.
    """
    src = source_bin.expanduser().resolve()
    st = src.stat()
    fingerprint = {
        "source": str(src),
        "size": st.st_size,
        "mtimeNs": st.st_mtime_ns,
        "bootloaderOffset": bootloader_offset,
        "needsPadding": needs_padding,
        "flashSizeBytes": flash_size_bytes,
    }
    meta_path = dest_flash.with_suffix(".meta.json")
    if not fresh and dest_flash.is_file() and meta_path.is_file():
        old = _read_state(meta_path)
        if old == fingerprint:
            return {"reused": True, "path": str(dest_flash), "size": dest_flash.stat().st_size}

    dest_flash.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest_flash.with_name(dest_flash.name + ".tmp")
    pad_prefix = bootloader_offset if needs_padding else 0
    total_size = max(flash_size_bytes, pad_prefix + st.st_size)

    with open(tmp, "wb") as out:
        if pad_prefix:
            out.write(b"\xff" * pad_prefix)
        with open(src, "rb") as inp:
            shutil.copyfileobj(inp, out, 1024 * 1024)
        written = pad_prefix + st.st_size
        remaining = total_size - written
        chunk = b"\xff" * (1024 * 1024)
        while remaining > 0:
            n = min(remaining, len(chunk))
            out.write(chunk if n == len(chunk) else chunk[:n])
            remaining -= n
    os.replace(tmp, dest_flash)
    _write_state(meta_path, fingerprint)
    return {"reused": False, "path": str(dest_flash), "size": total_size}


# ---------------------------------------------------------------------------
# Command-line assembly (all esp-emu flags exposed; explicit flags always win)
# ---------------------------------------------------------------------------

def _strip_wasm_i2c_pin_opts(spec: str) -> str:
    """Drop optional ``scl=N`` / ``sda=N`` suffixes when invoking native ``esp-emu``."""
    parts = [p for p in spec.split(",") if not (p.startswith("scl=") or p.startswith("sda="))]
    return ",".join(parts) if parts else spec


def build_native_argv(
    exe: Path,
    detected: emu_detect.DetectedConfig,
    flash_path: Path,
    *,
    uart_port: int = 0,
    control_port: int = 0,
    cosim_port: int = 0,
    http_port: int = 0,
    webrepl_port: int = 0,
    sd_image: Optional[Path] = None,
    save_state: bool = True,
    hosted_sock: Optional[Path] = None,
    extra_args: Optional[list[str]] = None,
) -> list[str]:
    """Build an ``esp-emu`` command line combining autodetected defaults and ``extra_args``.

    Any flag explicitly provided in ``extra_args`` takes precedence over the
    corresponding autodetected default.
    """
    extra = list(extra_args or [])
    user_flags = _extract_flags(extra)

    argv = [str(exe)]
    if "--chip" not in user_flags:
        argv += ["--chip", detected.chip]
    if "--firmware" not in user_flags:
        argv += ["--firmware", str(flash_path)]
    if save_state and "--save-state" not in user_flags:
        argv.append("--save-state")

    # Scripted --exit-on / --inject rely on stdout/stdin UART0 unless user explicitly sets --uart-tcp.
    scripted_stdio = bool(user_flags & {"--exit-on", "--inject", "--inject-on"})
    if uart_port and "--uart-tcp" not in user_flags and not scripted_stdio:
        argv += ["--uart-tcp", f"127.0.0.1:{uart_port}"]
    if control_port and "--control-tcp" not in user_flags:
        argv += ["--control-tcp", f"127.0.0.1:{control_port}"]
    if cosim_port and "--cosim-tcp" not in user_flags:
        argv += ["--cosim-tcp", f"127.0.0.1:{cosim_port}"]

    if "--elf" not in user_flags and detected.elf_path:
        argv += ["--elf", detected.elf_path]
    if "--psram-size" not in user_flags and detected.psram_size and detected.chip in emu_detect.PSRAM_CHIPS:
        argv += ["--psram-size", detected.psram_size]
    if "--cosim-board" not in user_flags and detected.cosim_board_path:
        argv += ["--cosim-board", detected.cosim_board_path]
    if "--efuse" not in user_flags and detected.efuse_path:
        argv += ["--efuse", detected.efuse_path]
    if "--console" not in user_flags and detected.console and detected.console != "auto":
        argv += ["--console", detected.console]
    if "--csi-sensor" not in user_flags and detected.csi_sensor and detected.chip == "esp32p4":
        argv += ["--csi-sensor", detected.csi_sensor]
    if "--i2c-dev" not in user_flags:
        for spec in detected.i2c_devs:
            argv += ["--i2c-dev", _strip_wasm_i2c_pin_opts(spec)]
    if "--sd" not in user_flags and sd_image is not None:
        sd_arg = str(sd_image)
        if detected.sd_spec:
            sd_arg += f",{detected.sd_spec}"
        argv += ["--sd", sd_arg]

    # Networking: if hosted_sock is set on P4, networking lives on the slave instead.
    if hosted_sock is not None:
        if "--hosted" not in user_flags:
            argv += ["--hosted", f"bridge:host:{hosted_sock}"]
    elif "--net" not in user_flags and "--strap-mode" not in user_flags:
        net_parts = ["user", "net=10.0.2.0/24"]
        if http_port:
            net_parts.append(f"hostfwd=tcp:127.0.0.1:{http_port}-:80")
        if webrepl_port:
            net_parts.append(f"hostfwd=tcp:127.0.0.1:{webrepl_port}-:8266")
        argv += ["--net", ",".join(net_parts)]

    if hosted_sock is None:
        if "--wifi-ssid" not in user_flags and detected.wifi_ssid:
            argv += ["--wifi-ssid", detected.wifi_ssid]
        if "--wifi-password" not in user_flags and detected.wifi_password is not None:
            argv += ["--wifi-password", detected.wifi_password]

    argv.extend(extra)
    return argv


def _build_slave_argv(
    exe: Path,
    slave_detected: emu_detect.DetectedConfig,
    slave_flash: Path,
    hosted_sock: Path,
    *,
    http_port: int,
    webrepl_port: int,
    wifi_ssid: Optional[str],
    wifi_password: Optional[str],
) -> list[str]:
    net_parts = ["user", "net=10.0.2.0/24"]
    if http_port:
        net_parts.append(f"hostfwd=tcp:127.0.0.1:{http_port}-:80")
    if webrepl_port:
        net_parts.append(f"hostfwd=tcp:127.0.0.1:{webrepl_port}-:8266")
    argv = [
        str(exe),
        "--chip",
        slave_detected.chip,
        "--firmware",
        str(slave_flash),
        "--hosted",
        f"bridge:slave:{hosted_sock}",
        "--net",
        ",".join(net_parts),
    ]
    if slave_detected.elf_path:
        argv += ["--elf", slave_detected.elf_path]
    if wifi_ssid:
        argv += ["--wifi-ssid", wifi_ssid]
    if wifi_password is not None:
        argv += ["--wifi-password", wifi_password]
    return argv


def _uses_usb_console(detected: emu_detect.DetectedConfig, extra_args: list[str]) -> bool:
    """True when the console is one ``--uart-tcp`` can't carry, so stdin and stdout must."""
    if _extract_flags(extra_args) & {"--uart-tcp", "--exit-on", "--inject", "--inject-on"}:
        return False
    return (_flag_value(extra_args, "--console") or detected.console) in ("usb-jtag", "usb-cdc")


def _make_console_fifos(inst_path: Path) -> tuple[Path, Path]:
    """Create fresh FIFOs for an emulator's stdin and stdout."""
    if not hasattr(os, "mkfifo"):
        raise EmuError(
            "this firmware's console is on USB, which needs FIFOs this system doesn't have; "
            "use `mcuctl emu run` to open it in this terminal"
        )
    fifos = (inst_path / "console.in", inst_path / "console.out")
    for fifo in fifos:
        fifo.unlink(missing_ok=True)
        os.mkfifo(fifo, 0o600)
    return fifos


def _spawn_detached(
    argv: list[str],
    log_path: Path,
    env: Optional[dict[str, str]] = None,
    fifos: Optional[tuple[Path, Path]] = None,
    lock_fd: Optional[int] = None,
) -> subprocess.Popen:
    """Start ``argv`` in its own session, logging to ``log_path``.

    It holds the lock of ``lock_fd``, from `_file_lock`, for as long as it runs.

    With ``fifos`` the process reads its stdin from the first and writes its stdout
    to the second; only stderr goes to the log.
    """
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log_fh:
        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": log_fh,
            "stderr": subprocess.STDOUT,
            "env": env,
        }
        if os.name == "nt":
            kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            )
        else:
            kwargs["start_new_session"] = True
            if lock_fd is not None:
                kwargs["pass_fds"] = (lock_fd,)
        if fifos is None:
            return subprocess.Popen(argv, **kwargs)
        # Opened for both directions, so the open doesn't wait for the other end.
        fds = [os.open(fifo, os.O_RDWR) for fifo in fifos]
        try:
            kwargs.update(stdin=fds[0], stdout=fds[1], stderr=log_fh)
            return subprocess.Popen(argv, **kwargs)
        finally:
            for fd in fds:
                os.close(fd)


def _terminate_pid(pid: int, grace: float = 5.0) -> None:
    started = emu_display.process_start(pid)
    if not started:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=10,
            )
            return
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if emu_display.process_start(pid) != started:
            return
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def _sd_image(spec: str) -> tuple[Path, str]:
    """Split an ``--sd FILE[,options]`` value, making sure the file is there."""
    name, _, options = spec.partition(",")
    path = Path(name).expanduser().resolve()
    if not path.is_file():
        raise EmuError(f"--sd: no such file: {path}")
    return path, options


def _check_wasm_options(
    extra: list[str], *, hosted_slave: Optional[Path], auto_mirror: bool
) -> None:
    """Refuse what the WebAssembly engine can't do, rather than start without it."""
    refused = sorted(_extract_flags(extra) - _WASM_FLAGS)
    if hosted_slave is not None:
        refused.append("--hosted-slave")
    if auto_mirror:
        refused.append("--mirror")
    if refused:
        raise EmuError(
            f"the WebAssembly engine, which runs on Windows and Intel Macs, doesn't take "
            f"{', '.join(refused)}; it takes {', '.join(sorted(_WASM_FLAGS))}"
        )
    psram = _flag_value(extra, "--psram-size")
    if psram is not None and psram.upper() not in _PSRAM_BYTES:
        raise EmuError(f"--psram-size {psram}: expected one of {', '.join(_PSRAM_BYTES)}")
    fps = _flag_value(extra, "--csi-fps")
    if fps is not None and not (fps.isdigit() and 1 <= int(fps) <= 240):
        raise EmuError(f"--csi-fps {fps}: expected a whole number from 1 to 240")
    sd = _flag_value(extra, "--sd")
    if sd is not None:
        _sd_image(sd)
    efuse = _flag_value(extra, "--efuse")
    if efuse is not None and not Path(efuse).expanduser().is_file():
        raise EmuError(f"--efuse: no such file: {efuse}")


def _start_error(what: str, proc: subprocess.Popen, log_path: Path) -> EmuError:
    """Say how ``what`` failed to start, with the end of its log."""
    code = proc.poll()
    how = "didn't start in time" if code is None else f"exited with code {code}"
    tail = log_path.read_text("utf-8", "replace")[-1200:] if log_path.is_file() else ""
    return EmuError(f"{what} {how}:\n{tail}".rstrip(":\n"))


def _user_port(extra: list[str], flag: str) -> int:
    """The port in a ``HOST:PORT`` the caller gave ``flag``, or 0."""
    port = (_flag_value(extra, flag) or "").rpartition(":")[2]
    return int(port) if port.isdigit() else 0


def _start_hosted_slave(
    emu_exe: Path,
    hosted_slave: Path,
    detected: emu_detect.DetectedConfig,
    hosted_sock: Path,
    *,
    fresh: bool,
    http_port: int,
    webrepl_port: int,
    extra: list[str],
) -> subprocess.Popen:
    """Start an ESP32-P4's Wi-Fi co-processor and wait for its socket at ``hosted_sock``."""
    if detected.chip != "esp32p4":
        raise EmuError("--hosted-slave is only supported with an ESP32-P4 host firmware")
    if os.name == "nt":
        raise EmuError("--hosted-slave requires Unix domain sockets")
    slave_det = emu_detect.inspect_firmware(hosted_slave)
    if slave_det.chip not in ("esp32c5", "esp32c6"):
        raise EmuError(f"--hosted-slave must be esp32c5 or esp32c6 firmware (got {slave_det.chip})")
    slave_flash = hosted_sock.with_name("slave-flash.bin")
    prepare_flash_image(
        Path(slave_det.firmware_path),
        slave_flash,
        bootloader_offset=slave_det.bootloader_offset,
        needs_padding=slave_det.needs_padding,
        flash_size_bytes=slave_det.flash_size_bytes,
        fresh=fresh,
    )
    hosted_sock.unlink(missing_ok=True)
    argv = _build_slave_argv(
        emu_exe,
        slave_det,
        slave_flash,
        hosted_sock,
        http_port=http_port,
        webrepl_port=webrepl_port,
        wifi_ssid=_flag_value(extra, "--wifi-ssid") or detected.wifi_ssid,
        wifi_password=_flag_value(extra, "--wifi-password")
        if "--wifi-password" in _extract_flags(extra)
        else detected.wifi_password,
    )
    log_path = hosted_sock.with_name("slave.log")
    proc = _spawn_detached(argv, log_path)
    try:
        deadline = time.monotonic() + _START_TIMEOUT
        while not hosted_sock.exists():
            if proc.poll() is not None or time.monotonic() > deadline:
                raise _start_error("the --hosted-slave emulator", proc, log_path)
            time.sleep(0.1)
    except BaseException:
        _terminate_pid(proc.pid)
        raise
    return proc


def _own_python_for_helper() -> str:
    return sys.executable


def _helper_env() -> dict[str, str]:
    env = dict(os.environ)
    src_root = str(Path(__file__).resolve().parents[1])
    existing = env.get("PYTHONPATH", "")
    if src_root not in existing.split(os.pathsep):
        env["PYTHONPATH"] = f"{src_root}{os.pathsep}{existing}" if existing else src_root
    return env


# ---------------------------------------------------------------------------
# Public lifecycle API
# ---------------------------------------------------------------------------

def start_instance(firmware_path: Path, **options: Any) -> dict[str, Any]:
    """Start a managed background ESP32 emulator instance and its display server.

    Takes the options of `_start_instance`. A start that fails stops every
    process it had already started.
    """
    started: dict[str, subprocess.Popen] = {}
    name = sanitize_name(str(options.pop("name", DEFAULT_INSTANCE)))
    with _own_instance(name) as lock_fd:
        try:
            return _start_instance(firmware_path, started, name=name, lock_fd=lock_fd, **options)
        except BaseException:
            for proc in started.values():
                _terminate_pid(proc.pid)
            raise


def _start_instance(
    firmware_path: Path,
    started: dict[str, subprocess.Popen],
    *,
    name: str,
    lock_fd: int,
    engine: str = "auto",
    fresh: bool = False,
    ephemeral: bool = False,
    sd_dir: Optional[Path] = None,
    hosted_slave: Optional[Path] = None,
    auto_mirror: bool = False,
    extra_args: Optional[list[str]] = None,
    on_log: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """Start an instance, adding each process to ``started`` under its state key.

    Automatically downloads missing ``esp-emu`` / ``esp-emu-relay`` / WASM /
    virtual parts before launching. Never mutates ``firmware_path``.
    """
    log = on_log or (lambda _m: None)
    inst_name = name
    inst_path = instance_dir(inst_name)
    state_file = inst_path / "state.json"

    extra = list(extra_args or [])
    chip_override = _flag_value(extra, "--chip") or ""
    elf_override_s = _flag_value(extra, "--elf")
    elf_override = Path(elf_override_s) if elf_override_s else None

    detected = emu_detect.inspect_firmware(
        firmware_path, chip_override=chip_override, elf_override=elf_override
    )

    chosen_engine = engine.strip().lower() if engine else "auto"
    if chosen_engine == "auto":
        chosen_engine = "native" if emu_install.native_emu_supported() else "wasm"
    if chosen_engine == "native" and not emu_install.native_emu_supported():
        raise EmuError(
            "there is no native esp-emu for this computer (it runs on Linux and Apple Silicon); "
            "leave --engine out to use the WebAssembly one"
        )
    if chosen_engine not in ("native", "wasm"):
        raise EmuError(f"unknown engine {engine!r} (expected auto, native, or wasm)")

    user_flags = _extract_flags(extra)
    raw_sd = _flag_value(extra, "--sd")
    csi_fps = _flag_value(extra, "--csi-fps")
    if chosen_engine == "wasm":
        _check_wasm_options(extra, hosted_slave=hosted_slave, auto_mirror=auto_mirror)

    # Ensure required assets are installed (zero manual setup).
    if chosen_engine == "native":
        emu_install.ensure_installed(["esp-emu", "examples"], on_log=log)
        emu_exe = emu_install.find_esp_emu()
        if emu_exe is None:
            raise EmuError("esp-emu binary not found after install")
    else:
        emu_install.ensure_installed(["wasm", "relay", "examples"], on_log=log)
        wasm_www = emu_install.find_wasm_www()
        relay_exe = emu_install.find_esp_emu_relay()
        if wasm_www is None:
            raise EmuError("esp-emu WASM bundle not found after install")
        if relay_exe is None:
            raise EmuError("esp-emu-relay binary not found after install")

    inst_path.mkdir(parents=True, exist_ok=True)
    flash_bin = inst_path / "flash.bin"
    flash_info = prepare_flash_image(
        Path(detected.firmware_path),
        flash_bin,
        bootloader_offset=detected.bootloader_offset,
        needs_padding=detected.needs_padding,
        flash_size_bytes=detected.flash_size_bytes,
        fresh=fresh or ephemeral,
    )
    if flash_info["reused"]:
        # A board_config saved on an earlier run is only in the working copy.
        detected = emu_detect.inspect_firmware(
            firmware_path,
            chip_override=chip_override,
            elf_override=elf_override,
            working_flash=flash_bin,
        )

    sd_img: Optional[Path] = None
    if sd_dir is not None:
        sd_src = Path(sd_dir).expanduser().resolve()
        if sd_src.is_file():
            sd_img = sd_src
        elif sd_src.is_dir():
            sd_img = inst_path / "sd.img"
            log(f"packing FAT32 SD card image from {sd_src}...")
            emu_fat32.build_fat32_image(sd_img, sd_src)
        else:
            raise EmuError(f"--sd-dir path does not exist: {sd_src}")

    # Two starts at once mustn't pick the same ports: hold the lock until they listen.
    with _file_lock(instances_root() / "ports.lock", wait=True):
        if chosen_engine == "native":
            http_port, webrepl_port, display_port, cosim_port = _alloc_ports(4)
            uart_port, control_port = _alloc_unbrowsable_ports(2)
            relay_port = 0
        else:
            http_port, webrepl_port, display_port, relay_port = _alloc_ports(4)
            (uart_port,) = _alloc_unbrowsable_ports(1)
            control_port = 0
            cosim_port = 0
        hosted_sock: Optional[Path] = None
        redacted_argv: list[str] = []

        if chosen_engine == "native":
            assert emu_exe is not None
            # A port the caller chose wins, and it is the one to talk to.
            uart_port = _user_port(extra, "--uart-tcp") or uart_port
            control_port = _user_port(extra, "--control-tcp") or control_port
            cosim_port = _user_port(extra, "--cosim-tcp") or cosim_port
            if hosted_slave is not None:
                hosted_sock = inst_path / "hosted.sock"
                started["slavePid"] = _start_hosted_slave(
                    emu_exe,
                    hosted_slave,
                    detected,
                    hosted_sock,
                    fresh=fresh or ephemeral,
                    http_port=http_port,
                    webrepl_port=webrepl_port,
                    extra=extra,
                )

            usb_console = _uses_usb_console(detected, extra)
            fifos = _make_console_fifos(inst_path) if usb_console else None
            argv = build_native_argv(
                emu_exe,
                detected,
                flash_bin,
                uart_port=0 if usb_console else uart_port,
                control_port=control_port,
                cosim_port=cosim_port,
                http_port=http_port,
                webrepl_port=webrepl_port,
                sd_image=sd_img,
                save_state=not ephemeral,
                hosted_sock=hosted_sock,
                extra_args=extra,
            )
            redacted_argv = _redact_argv(argv)
            console_log = inst_path / "console.log"
            proc = started["pid"] = _spawn_detached(argv, console_log, fifos=fifos, lock_fd=lock_fd)
            if not _wait_tcp(control_port, timeout=_START_TIMEOUT, proc=proc):
                raise _start_error("esp-emu", proc, console_log)

            display_cfg = {
                "name": inst_name,
                "chip": detected.chip,
                "engine": "native",
                "displayPort": display_port,
                "uartPort": uart_port,
                "controlPort": control_port,
                "cosimPort": cosim_port,
                "httpPort": http_port,
                "webreplPort": webrepl_port,
                "displayKind": detected.display_kind,
                "lcdCs": detected.lcd_cs,
                "lcdDc": detected.lcd_dc,
                "lcdSck": detected.lcd_sck,
                "lcdMosi": detected.lcd_mosi,
                "flashPath": str(flash_bin),
                "elfPath": detected.elf_path,
                "sdPath": str(sd_img) if sd_img else None,
                "stdinFifo": str(fifos[0]) if fifos else None,
                "stdoutFifo": str(fifos[1]) if fifos else None,
                "consoleLog": str(console_log) if fifos else None,
                "watchPid": proc.pid,
            }
        else:
            relay_token = secrets.token_urlsafe(24)
            relay_argv = [
                str(relay_exe),
                "--bind",
                "127.0.0.1",
                "--port",
                str(relay_port),
                "--token",
                relay_token,
                "--allow-private",
                "--forward",
                f"{http_port}:80",
                "--forward",
                f"{webrepl_port}:8266",
            ]
            relay_log = inst_path / "relay.log"
            relay_proc = started["relayPid"] = _spawn_detached(relay_argv, relay_log)
            if not _wait_tcp(relay_port, timeout=_START_TIMEOUT, proc=relay_proc):
                raise _start_error("esp-emu-relay", relay_proc, relay_log)
            redacted_argv = _redact_argv(relay_argv)

            psram_str = _flag_value(extra, "--psram-size") or detected.psram_size or ""
            sd_opts = detected.sd_spec or ""
            if sd_img is None and raw_sd:
                sd_img, sd_opts = _sd_image(raw_sd)
            efuse_override = _flag_value(extra, "--efuse")
            efuse_path = (
                str(Path(efuse_override).expanduser().resolve()) if efuse_override else detected.efuse_path
            )
            i2c_devs = list(detected.i2c_devs)
            for spec in _flag_values(extra, "--i2c-dev"):
                if spec not in i2c_devs:
                    i2c_devs.append(spec)

            wasm_cfg: dict[str, Any] = {
                "relayUrl": f"ws://127.0.0.1:{relay_port}/?token={relay_token}",
                "psramBytes": _PSRAM_BYTES[psram_str.upper()] if psram_str else 0,
                "csiSensor": _flag_value(extra, "--csi-sensor") or detected.csi_sensor,
                "csiFps": int(csi_fps) if csi_fps else None,
                "console": _flag_value(extra, "--console") or detected.console,
                "hasElf": bool(detected.elf_path),
                "hasEfuse": bool(efuse_path),
                "skipRom": "--skip-rom" in user_flags,
                "ephemeral": bool(ephemeral),
                "i2cDevs": i2c_devs,
                "i2cBuses": {
                    str(k): {"scl": v[0], "sda": v[1]} for k, v in sorted(detected.i2c_buses.items())
                },
                "sdUrl": "/api/sd.img" if sd_img else None,
                "sdOptions": sd_opts,
                "wifiSsid": _flag_value(extra, "--wifi-ssid") or detected.wifi_ssid,
                "wifiPassword": _flag_value(extra, "--wifi-password")
                if "--wifi-password" in user_flags
                else detected.wifi_password,
                "wifiAuth": _flag_value(extra, "--wifi-auth"),
                "wifiSaePwe": _flag_value(extra, "--wifi-sae-pwe"),
            }
            display_cfg = {
                "name": inst_name,
                "chip": detected.chip,
                "engine": "wasm",
                "displayPort": display_port,
                "uartPort": uart_port,
                "controlPort": 0,
                "cosimPort": 0,
                "httpPort": http_port,
                "webreplPort": webrepl_port,
                "displayKind": detected.display_kind,
                "lcdCs": detected.lcd_cs,
                "lcdDc": detected.lcd_dc,
                "lcdSck": detected.lcd_sck,
                "lcdMosi": detected.lcd_mosi,
                "flashPath": str(flash_bin),
                "elfPath": detected.elf_path,
                "efusePath": efuse_path,
                "sdPath": str(sd_img) if sd_img else None,
                "wasmWww": str(wasm_www),
                "wasmConfig": wasm_cfg,
                "watchPid": relay_proc.pid,
            }

        # Start detached display helper server
        disp_cfg_path = inst_path / "display.json"
        _write_state(disp_cfg_path, display_cfg)
        disp_log = inst_path / "display.log"
        disp_proc = started["displayPid"] = _spawn_detached(
            [_own_python_for_helper(), "-m", "mcuctl.emu_display", str(disp_cfg_path)],
            disp_log,
            env=_helper_env(),
            lock_fd=lock_fd if chosen_engine == "wasm" else None,
        )
        if not _wait_tcp(display_port, timeout=_START_TIMEOUT, proc=disp_proc):
            raise _start_error("the display server", disp_proc, disp_log)

    state: dict[str, Any] = {
        "name": inst_name,
        "device": f"{PREFIX}{inst_name}",
        "socketUrl": f"socket://127.0.0.1:{uart_port}",
        "chip": detected.chip,
        "engine": chosen_engine,
        "firmware": detected.firmware_path,
        "flashPath": str(flash_bin),
        "flashReused": flash_info["reused"],
        "elf": detected.elf_path,
        **{key: started[key].pid if key in started else 0 for key in _PROCESS_KEYS},
        "processStarts": {key: emu_display.process_start(p.pid) for key, p in started.items()},
        "uartPort": uart_port,
        "controlPort": control_port,
        "cosimPort": cosim_port,
        "httpPort": http_port,
        "webreplPort": webrepl_port,
        "displayPort": display_port,
        "relayPort": relay_port,
        "displayUrl": f"http://127.0.0.1:{display_port}/",
        "httpUrl": f"http://127.0.0.1:{http_port}/",
        "webreplUrl": f"ws://127.0.0.1:{webrepl_port}",
        "logPath": str(inst_path / "console.log"),
        "started": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "argv": redacted_argv,
        "detected": detected.to_public_dict(),
        "running": True,
    }
    _write_state(state_file, state)

    if auto_mirror and chosen_engine == "native":
        time.sleep(2.0)
        state["mirror"] = emu_display.trigger_remote_mirror(uart_port)

    return state


def stop_instance(name: str = "", *, stop_all: bool = False) -> dict[str, Any]:
    """Stop one running emulator instance (or all when ``stop_all=True``)."""
    stopped: list[str] = []
    unsaved: list[str] = []
    if stop_all:
        targets = list_instances(include_stopped=False)
    else:
        inst = get_instance(name)
        targets = [inst] if inst is not None else []
        if not targets:
            # Also check if a stopped state exists so error is informative
            left = _read_state(instance_dir(sanitize_name(name or DEFAULT_INSTANCE)) / "state.json")
            if left:
                _terminate_instance(left)
            label = f"emu://{sanitize_name(name)}" if name else "emu://"
            return {"ok": True, "stopped": [], "note": f"{label} was not running"}

    for inst in targets:
        inst_name = str(inst.get("name") or DEFAULT_INSTANCE)
        disp_port = int(inst.get("displayPort") or 0)
        if inst.get("engine") == "wasm" and disp_port:
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{disp_port}/api/flush-flash",
                    data=b"{}",
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=6.0):
                    pass
            except (OSError, http.client.HTTPException):
                unsaved.append(inst_name)
        _terminate_instance(inst)
        inst["running"] = False
        inst["processStarts"] = {}
        for key in _PROCESS_KEYS:
            inst[key] = 0
        st_path = instance_dir(inst_name) / "state.json"
        if st_path.parent.is_dir():
            _write_state(st_path, inst)
        stopped.append(inst_name)
    res: dict[str, Any] = {"ok": True, "stopped": stopped}
    if unsaved:
        res["note"] = (
            f"the display page didn't answer, so the last files written may be lost: {', '.join(unsaved)}"
        )
    return res


def control_instance(command: str, name: str = "") -> dict[str, Any]:
    """Send one command over ``--control-tcp`` to a running instance."""
    inst = get_instance(name)
    if inst is None:
        raise EmuError(f"emulator {name or DEFAULT_INSTANCE!r} is not running")
    ctrl_port = int(inst.get("controlPort") or 0)
    if not ctrl_port:
        raise EmuError(f"emu://{inst['name']} does not expose a control channel ({inst.get('engine')} engine)")
    reply = emu_display.send_control(ctrl_port, command)
    return {"ok": not reply.startswith("err"), "name": inst["name"], "command": command, "reply": reply}


def _control_ok(inst: dict[str, Any], command: str, timeout: float = 30.0) -> None:
    try:
        reply = emu_display.send_control(int(inst["controlPort"]), command, timeout=timeout)
    except OSError as e:
        raise EmuError(f"emu://{inst['name']} didn't answer `{command}`: {e}") from e
    if not reply.startswith("ok"):
        raise EmuError(f"emu://{inst['name']} refused `{command}`: {reply or 'no reply'}")


def _display_post(inst: dict[str, Any], path: str, data: bytes = b"{}", timeout: float = 30.0) -> None:
    req = urllib.request.Request(
        f"http://127.0.0.1:{int(inst['displayPort'])}{path}", data=data, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            pass
    except urllib.error.HTTPError as e:
        raise EmuError(f"emu://{inst['name']}: {e.read().decode('utf-8', 'replace')}") from e
    except OSError as e:
        raise EmuError(f"emu://{inst['name']}'s display server didn't answer: {e}") from e


def _running_instance(device: str) -> dict[str, Any]:
    resolve_emu_device(device)  # says why when there is none
    inst = instance_for_device(device)
    assert inst is not None
    return inst


def _region_dir() -> tempfile.TemporaryDirectory:
    """A folder whose path has no spaces: esp-emu ends a file name at the first one."""
    space = any(c.isspace() for c in tempfile.gettempdir())
    return tempfile.TemporaryDirectory(prefix="mcuctl-emu-", dir="/tmp" if space else None)


def write_flash(device: str, offset: int, image: Path, *, erase: bool = False) -> None:
    """Write ``image`` into a running emulator's flash at ``offset`` and boot it."""
    inst = _running_instance(device)
    if inst.get("engine") == "wasm":
        query = f"offset={offset}{'&erase=1' if erase else ''}"
        _display_post(inst, f"/api/write-flash?{query}", image.read_bytes())
        return
    with _region_dir() as tmp:
        link = Path(tmp) / "image.bin"
        link.symlink_to(image.resolve(strict=True))
        if erase:
            _control_ok(inst, "erase-flash")
        _control_ok(inst, f"write-region {offset:#x} {link}")
    _control_ok(inst, "reset")


def read_flash(device: str, offset: int, length: int) -> bytes:
    """Read ``length`` bytes of a running emulator's flash."""
    inst = _running_instance(device)
    if inst.get("engine") == "wasm":
        _display_post(inst, "/api/flush-flash")
        with open(str(inst["flashPath"]), "rb") as fh:
            fh.seek(offset)
            data = fh.read(length)
    else:
        with _region_dir() as tmp:
            out = Path(tmp) / "region.bin"
            _control_ok(inst, f"read-region {offset:#x} {length:#x} {out}")
            data = out.read_bytes()
    if len(data) != length:
        raise EmuError(f"emu://{inst['name']} returned {len(data)} of {length} flash bytes")
    return data


def hard_reset_device(device: Optional[str]) -> Optional[dict[str, Any]]:
    """Hard-reset a running emulator via ``--control-tcp`` or the WASM display server."""
    inst = instance_for_device(device)
    if inst is None:
        return None
    ctrl_port = int(inst.get("controlPort") or 0)
    if ctrl_port:
        reply = emu_display.send_control(ctrl_port, "reset")
        return {"ok": not reply.startswith("err"), "name": inst["name"], "reply": reply}
    disp_port = int(inst.get("displayPort") or 0)
    if disp_port and inst.get("engine") == "wasm":
        req = urllib.request.Request(
            f"http://127.0.0.1:{disp_port}/api/reset",
            data=b"{}",
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return {"ok": bool(data.get("ok")), "name": inst["name"], "reply": str(data.get("reply") or "reset")}
    return None


def wait_until_booted(inst: dict[str, Any], timeout: float = 25.0) -> None:
    """Wait for a WASM instance to boot; ``EmuError`` when no display page runs it.

    The native engine is booted by the time ``start_instance`` returns.
    """
    port = int(inst.get("displayPort") or 0)
    if inst.get("engine") != "wasm" or not port:
        return
    url = f"http://127.0.0.1:{port}/api/wait-ready?timeout={timeout:g}"
    try:
        with urllib.request.urlopen(url, timeout=timeout + 2.0) as resp:
            res = json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError):
        return  # connecting to the serial port says what is wrong
    if res.get("ready") or res.get("page", True):
        return
    raise EmuError(
        f"emu://{inst.get('name')} runs inside its display page, and that page isn't open. "
        f"Open {inst.get('displayUrl')} in a browser and try again."
    )


def capture_screenshot(out_path: Path, name: str = "", timeout: float = 10.0) -> dict[str, Any]:
    """Save the emulator's current display frame as a PNG file at ``out_path``."""
    inst = get_instance(name)
    if inst is None:
        raise EmuError(f"emulator {name or DEFAULT_INSTANCE!r} is not running")
    disp_port = int(inst.get("displayPort") or 0)
    if not disp_port:
        raise EmuError(f"emu://{inst['name']} has no display server")

    out = Path(out_path).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    # First check hardware capture frame (/api/frame.png)
    deadline = time.monotonic() + min(timeout, 3.0)
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{disp_port}/api/frame.png", timeout=2.0) as resp:
                if resp.status == 200:
                    data = resp.read()
                    if data.startswith(b"\x89PNG"):
                        out.write_bytes(data)
                        return {"ok": True, "path": str(out), "source": "hardware", "bytes": len(data)}
        except Exception:
            pass
        time.sleep(0.2)

    # Fallback: read the live framebuffer via MicroPython if HTTP RemoteDisplay or FBDisplay is running
    uart_port = int(inst.get("uartPort") or 0)
    reason = "no serial port to read it through"
    if uart_port:
        res = _capture_micropython_fb_png(uart_port, out)
        if res.get("ok"):
            return res
        lines = str(res.get("error") or "").strip().splitlines()
        reason = lines[-1] if lines else "no reason given"

    panel = ((inst.get("detected") or {}).get("display") or {}).get("kind")
    if inst.get("engine") == "wasm" and panel in ("spi", "qspi"):
        raise EmuError(
            f"no picture from emu://{inst['name']}: the WebAssembly engine, which runs on Windows "
            "and Intel Macs, shows MIPI-DSI panels, not SPI ones"
        )
    raise EmuError(
        f"no display frame available from emu://{inst['name']} yet "
        f"(ensure the firmware has initialized a DSI/SPI LCD or FBDisplay): {reason}"
    )


def _capture_micropython_fb_png(uart_port: int, out_path: Path) -> dict[str, Any]:
    """Grab raw RGB565 pixels from an active OmniPython ``board_config.display_drv`` over UART."""
    import base64

    from . import rawpaste

    tr = None
    try:
        tr = rawpaste.open_serial_transport(
            f"socket://127.0.0.1:{uart_port}", 115200, paced=lambda: False, lines_low=False
        )
        # The WebAssembly engine's serial port stalls partway through a raw paste.
        tr.use_raw_paste = False
        tr.enter_raw_repl(soft_reset=False, timeout_overall=8)
        code = (
            "import binascii, board_config\n"
            "_d = getattr(board_config, 'display_drv', None)\n"
            "if _d is None:\n"
            "    raise RuntimeError('no display_drv')\n"
            "_w, _h = _d.width, _d.height\n"
            "_buf = None\n"
            "for _attr in ('_pixel_bytes', 'buffer', '_buffer', '_raw_buffer'):\n"
            "    _cand = getattr(_d, _attr, None)\n"
            "    if _cand is not None:\n"
            "        _buf = _cand\n"
            "        break\n"
            "if _buf is None:\n"
            "    raise RuntimeError('display_drv has no framebuffer')\n"
            "_mv = memoryview(_buf)\n"
            "if len(_mv) == _w * _h:\n"
            "    _mv = _mv.cast('B')\n"
            "_rb = _w * 2\n"
            "print('FB', _w, _h, 'rows')\n"
            "_prev = None\n"
            "_same = 0\n"
            "for _y in range(_h):\n"
            "    _off = _y * _rb\n"
            "    _row = bytes(_mv[_off:_off + _rb])\n"
            "    if _row == _prev:\n"
            "        _same += 1\n"
            "        continue\n"
            "    if _same:\n"
            "        print('S', _same)\n"
            "        _same = 0\n"
            "    _prev = _row\n"
            "    _px = _row[:2]\n"
            "    if _row == _px * _w:\n"
            "        print('F', binascii.hexlify(_px).decode())\n"
            "    else:\n"
            "        print('R', binascii.b2a_base64(_row).decode().strip())\n"
            "if _same:\n"
            "    print('S', _same)\n"
            "print('END_FB')\n"
        )
        raw_out = tr.exec(code)
        tr.exit_raw_repl()
        text = raw_out.decode("utf-8", "replace") if isinstance(raw_out, (bytes, bytearray)) else str(raw_out)
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        w = h = 0
        rows: list[bytes] = []
        reading = False

        for ln in lines:
            if ln.startswith("FB "):
                parts = ln.split()
                w, h = int(parts[1]), int(parts[2])
                reading = True
            elif ln == "END_FB":
                break
            elif reading:
                if ln.startswith("F "):
                    px = bytes.fromhex(ln[2:].strip())
                    rows.append(px * w)
                elif ln.startswith("S "):
                    cnt = int(ln[2:].strip())
                    if rows:
                        rows.extend([rows[-1]] * cnt)
                elif ln.startswith("R "):
                    rows.append(base64.b64decode(ln[2:].strip()))
        if w > 0 and h > 0 and rows:
            fb_bytes = b"".join(rows[:h])
            expected = w * h * 2
            if len(fb_bytes) < expected:
                fb_bytes += b"\x00" * (expected - len(fb_bytes))
            rgb = emu_display._rgb565le_to_rgb888(fb_bytes[:expected])
            png = emu_display.encode_png_rgb(w, h, rgb)
            out_path.write_bytes(png)
            return {"ok": True, "path": str(out_path), "source": "framebuffer", "width": w, "height": h, "bytes": len(png)}
        return {"ok": False, "error": "no framebuffer rows returned"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        if tr is not None:
            try:
                tr.close()
            except Exception:
                pass


def resolve_firmware_for_rpc(params: dict[str, Any]) -> Path:
    """Resolve a firmware ``.bin`` path from an RPC payload (local path or catalog download)."""
    fw_path = str(params.get("firmware") or "").strip()
    if fw_path:
        return Path(fw_path).expanduser().resolve()
    dl = params.get("download")
    if isinstance(dl, dict):
        from . import firmware_download

        url = str(dl.get("url") or "").strip()
        if url:
            path = firmware_download.download_file(url, name=str(dl.get("name") or ""))
            return path.resolve()
        board = str(dl.get("board") or "").strip()
        if not board:
            raise EmuError("download descriptor requires 'board' or 'url'")
        res = firmware_download.download_board(
            board,
            version=str(dl.get("version") or "") or None,
            preview=bool(dl.get("preview", False)),
            mp_variant=str(dl.get("variant") or ""),
            source=str(dl.get("source") or "omnipython"),
        )
        art = str(res.get("artifact") or "")
        if not art:
            raise EmuError("firmware download returned no artifact path")
        return Path(art).resolve()
    raise EmuError("emu_start requires a firmware path or download descriptor")


def handle_rpc(method: str, params: dict[str, Any]) -> Any:
    """Shared RPC handler for ``emu_*`` methods across sidecar, PWA, and Desktop."""
    if method == "emu_status":
        return {
            **emu_install.status(),
            "instances": list_instances(include_stopped=True),
        }
    if method == "emu_install":
        return emu_install.ensure_installed(
            params.get("components"),
            version=str(params.get("version") or ""),
            relay_version=str(params.get("relay_version") or ""),
            force=bool(params.get("force", False)),
            include_wasm=bool(params.get("include_wasm", False)),
        )
    if method == "emu_inspect":
        return emu_detect.inspect_firmware(
            Path(str(params["firmware"])),
            chip_override=str(params.get("chip") or ""),
            elf_override=Path(str(params["elf"])) if params.get("elf") else None,
        ).to_public_dict()
    if method == "emu_list":
        return {"instances": list_instances(include_stopped=bool(params.get("all", False)))}
    if method == "emu_start":
        fw = resolve_firmware_for_rpc(params)
        return start_instance(
            fw,
            name=str(params.get("name") or DEFAULT_INSTANCE),
            engine=str(params.get("engine") or "auto"),
            fresh=bool(params.get("fresh", False)),
            ephemeral=bool(params.get("ephemeral", False)),
            sd_dir=Path(str(params["sd_dir"])) if params.get("sd_dir") else None,
            hosted_slave=Path(str(params["hosted_slave"])) if params.get("hosted_slave") else None,
            auto_mirror=bool(params.get("mirror", False)),
            extra_args=[str(a) for a in (params.get("extra_args") or [])],
        )
    if method == "emu_stop":
        return stop_instance(str(params.get("name") or ""), stop_all=bool(params.get("all", False)))
    if method == "emu_control":
        return control_instance(str(params["command"]), str(params.get("name") or ""))
    if method == "emu_screen":
        return capture_screenshot(Path(str(params["out"])), str(params.get("name") or ""))
    if method == "emu_mirror":
        inst = get_instance(str(params.get("name") or ""))
        if inst is None:
            raise EmuError("no running emulator instance found")
        return emu_display.trigger_remote_mirror(int(inst.get("uartPort") or 0))
    raise KeyError(method)


def run_foreground(
    firmware_path: Path,
    *,
    name: str = DEFAULT_INSTANCE,
    fresh: bool = False,
    ephemeral: bool = False,
    sd_dir: Optional[Path] = None,
    hosted_slave: Optional[Path] = None,
    extra_args: Optional[list[str]] = None,
    on_log: Optional[Callable[[str], None]] = None,
) -> int:
    """Run native ``esp-emu`` attached to the terminal (returns its exit code)."""
    log = on_log or (lambda m: print(f"mcuctl emu: {m}", file=sys.stderr))
    if not emu_install.native_emu_supported():
        raise EmuError(
            "foreground `mcuctl emu run` requires native esp-emu (Linux / macOS arm64); "
            "on Windows use `mcuctl emu start` which runs esp-emu-wasm + esp-emu-relay"
        )
    emu_install.ensure_installed(["esp-emu", "examples"], on_log=log)
    emu_exe = emu_install.find_esp_emu()
    assert emu_exe is not None

    extra = list(extra_args or [])
    chip_override = _flag_value(extra, "--chip") or ""
    elf_override_s = _flag_value(extra, "--elf")
    elf_override = Path(elf_override_s) if elf_override_s else None
    detected = emu_detect.inspect_firmware(
        firmware_path,
        chip_override=chip_override,
        elf_override=elf_override,
    )

    inst_name = sanitize_name(name)
    inst_path = instance_dir(inst_name)
    with _own_instance(inst_name) as lock_fd:
        flash_bin = inst_path / "flash.bin"
        flash_info = prepare_flash_image(
            Path(detected.firmware_path),
            flash_bin,
            bootloader_offset=detected.bootloader_offset,
            needs_padding=detected.needs_padding,
            flash_size_bytes=detected.flash_size_bytes,
            fresh=fresh or ephemeral,
        )
        if flash_info["reused"]:
            # A board_config saved on an earlier run is only in the working copy.
            detected = emu_detect.inspect_firmware(
                firmware_path,
                chip_override=chip_override,
                elf_override=elf_override,
                working_flash=flash_bin,
            )

        sd_img: Optional[Path] = None
        if sd_dir is not None:
            sd_src = Path(sd_dir).expanduser().resolve()
            if sd_src.is_file():
                sd_img = sd_src
            elif sd_src.is_dir():
                sd_img = inst_path / "sd.img"
                emu_fat32.build_fat32_image(sd_img, sd_src)
            else:
                raise EmuError(f"--sd-dir path does not exist: {sd_src}")

        slave_proc: Optional[subprocess.Popen] = None
        hosted_sock: Optional[Path] = None
        if hosted_slave is not None:
            hosted_sock = inst_path / "hosted.sock"
            slave_proc = _start_hosted_slave(
                emu_exe,
                hosted_slave,
                detected,
                hosted_sock,
                fresh=fresh or ephemeral,
                http_port=0,
                webrepl_port=0,
                extra=extra,
            )

        argv = build_native_argv(
            emu_exe,
            detected,
            flash_bin,
            uart_port=0,
            control_port=0,
            cosim_port=0,
            http_port=0,
            webrepl_port=0,
            sd_image=sd_img,
            save_state=not ephemeral,
            hosted_sock=hosted_sock,
            extra_args=extra,
        )
        try:
            proc = subprocess.run(argv, pass_fds=(lock_fd,))
            return proc.returncode
        finally:
            if slave_proc is not None:
                _terminate_pid(slave_proc.pid)
