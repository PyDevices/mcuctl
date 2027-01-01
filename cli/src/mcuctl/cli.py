#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""
mcuctl CLI — agent-friendly front-end to the mcuctl sidecar / extension RPC.

Prefer the Cursor extension's Unix socket (~/.mcuctl/rpc.sock) so CLI and UI
share one serial session. If the socket is missing, spawn mcuctl.sidecar directly
(standalone; requires --device for board ops).

Examples:
  mcuctl status
  mcuctl ports
  mcuctl connect COM4
  mcuctl ls /
  mcuctl put ./main.py /main.py
  mcuctl get /main.py ./main.py
  mcuctl eval '1+1'
  mcuctl exec 'print(42)'
  mcuctl interrupt
  mcuctl soft-reset     # MP: skip main.py
  mcuctl soft-reboot    # Ctrl-D; runs main.py / code.py
  mcuctl run script.py  # default --no-follow (UI-safe)
  mcuctl debug-tee COM50
  mcuctl monitor COM4 --seconds 60 --log-path /tmp/con.log  # capture console (panic/stderr)
  mcuctl hard-reset -d COM4 --monitor 15            # reset, then capture the boot
  mcuctl watch          # tail activity log
"""

from __future__ import annotations

import argparse
import base64
import glob
import json
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from . import (
    __version__,
    ble,
    boards,
    config,
    convert_secrets,
    hold,
    package_search,
    webrepl,
    wifiboard,
)
from .firmware_download import (
    DOWNLOAD_BOARD_HELP,
    DOWNLOAD_VERSION_HELP,
    FLASH_ERASE_HELP,
    FLASH_PORT_ERROR,
    FLASH_PORT_HELP,
    NIGHTLY_HELP,
    infer_flash_port,
)


def _linux_home() -> Path:
    """Prefer the WSL/Linux home even if this script is run under Windows Python."""
    # If we're Windows Python launched from WSL, USERPROFILE is Windows; agents use Linux paths.
    wsl = os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP")
    linux_home = os.environ.get("HOME")
    if linux_home and (wsl or sys.platform.startswith("linux")):
        return Path(linux_home)
    # When python.exe runs with HOME unset to Linux, try /home/<user>
    if sys.platform == "win32":
        for cand in (
            os.environ.get("HOME"),
            "/home/" + os.environ.get("USER", ""),
            "/home/" + os.environ.get("USERNAME", "").lower(),
        ):
            if cand and cand.startswith("/home/") and Path(cand).is_dir():
                return Path(cand)
    return Path.home()


HOME_MCUCTL = _linux_home() / ".mcuctl"
# Also check Windows-side mirror when needed
WIN_MCUCTL = Path.home() / ".mcuctl"
ACTIVITY_LOG = HOME_MCUCTL / "activity.log"
REPL_LOG = HOME_MCUCTL / "repl.log"


def _parse_rpc_addr(text: str) -> Optional[tuple[str, int]]:
    text = (text or "").strip()
    if not text:
        return None
    # "127.0.0.1:7429" or legacy socket path
    if ":" in text and not text.startswith("/"):
        host, _, port_s = text.rpartition(":")
        try:
            return host.strip() or "127.0.0.1", int(port_s)
        except ValueError:
            return None
    return None


def _read_workspace_rpc_registry(path: Path) -> dict[str, dict[str, Any]]:
    """Parse one registry file.

    Values are the current ``{"addr", "editor", "pid", "updatedAt"}`` object
    shape (mcuctl#21 — enough to tell two editors sharing a workspace root
    apart) or a legacy bare ``"host:port"`` string from an older extension
    build, normalized to ``{"addr": ...}`` either way.
    """
    try:
        if not path.is_file():
            return {}
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for k, v in raw.items():
            if not isinstance(k, str):
                continue
            if isinstance(v, str) and v.strip():
                out[k] = {"addr": v.strip()}
            elif isinstance(v, dict) and isinstance(v.get("addr"), str) and v["addr"].strip():
                entry: dict[str, Any] = {"addr": v["addr"].strip()}
                for field, want in (("editor", str), ("pid", int), ("updatedAt", str)):
                    if isinstance(v.get(field), want):
                        entry[field] = v[field]
                out[k] = entry
        return out
    except Exception:
        return {}


def _workspace_rpc_from_registry(start: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """Match cwd/parents against ``~/.mcuctl/workspace-rpc.json`` (no repo litter).

    Returns the matched entry (at least ``addr``, plus ``editor``/``pid``/
    ``updatedAt`` when the extension that wrote it reported them), or None.
    """
    registries = [
        HOME_MCUCTL / "workspace-rpc.json",
        WIN_MCUCTL / "workspace-rpc.json",
    ]
    merged: dict[str, dict[str, Any]] = {}
    for reg_path in registries:
        merged.update(_read_workspace_rpc_registry(reg_path))
    if not merged:
        return None
    # Normalize keys once for prefix matching.
    norm: dict[str, dict[str, Any]] = {}
    for k, v in merged.items():
        try:
            norm[str(Path(k).resolve())] = v
        except Exception:
            norm[k] = v
    cur = (start or Path.cwd()).resolve()
    seen: set[Path] = set()
    for _ in range(48):
        if cur in seen:
            break
        seen.add(cur)
        entry = norm.get(str(cur))
        if entry:
            return entry
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


# Subprocesses run the package, not a sibling script file. A private sidecar
# is started through own_module_argv, so it runs this copy of mcuctl.
SIDECAR = ["-m", "mcuctl.sidecar"]
FIRMWARE_ENGINE = ["-m", "mcuctl.firmware"]


def _die(msg: str, code: int = 1) -> None:
    print(msg, file=sys.stderr)
    raise SystemExit(code)


def find_rpc_entry() -> Optional[dict[str, Any]]:
    """Full registry entry for the live extension RPC, if any.

    Same preference order as `find_rpc_addr`, but keeps whatever
    diagnostic fields (``editor``, ``pid``, ``updatedAt``) came with it —
    `find_rpc_addr` throws those away, which is fine for connecting but not
    for telling a caller *whose* session they resolved to (mcuctl#21).
    """
    env = (os.environ.get("MCUCTL_RPC") or "").strip()
    if env:
        parsed = _parse_rpc_addr(env)
        if parsed:
            return {"addr": f"{parsed[0]}:{parsed[1]}", "source": "MCUCTL_RPC"}

    return _workspace_rpc_from_registry()


def find_rpc_addr() -> Optional[tuple[str, int]]:
    """Return (host, port) for the extension AgentRpcServer, if running.

    The listener binds an ephemeral port only while a board is connected in
    some window, so there is no fixed port to fall back to and no home-wide
    "last writer" file that could mean anything once more than one window can
    be connected at once. If neither of these name a live session, the caller
    falls back to spawning its own private sidecar.

    Preference order:

    1. ``MCUCTL_RPC`` env (``127.0.0.1:PORT``)
    2. ``~/.mcuctl/workspace-rpc.json`` match for cwd/parents (per-window, no repo litter)
    """
    entry = find_rpc_entry()
    if not entry:
        return None
    return _parse_rpc_addr(entry.get("addr", ""))


class RpcError(RuntimeError):
    """An ``{"type": "error"}`` reply from the sidecar or extension RPC.

    ``partial_output`` is what the board printed before a ``run --follow``
    timed out (mcuctl#25); None for every other error. ``data`` is the session's
    own traceback, which shows the call that raised.
    """

    def __init__(
        self, message: str, partial_output: Optional[str] = None, data: Optional[str] = None
    ) -> None:
        super().__init__(message)
        self.partial_output = partial_output
        self.data = data


def _rpc_error(msg: dict, default: str) -> RpcError:
    return RpcError(msg.get("error") or default, msg.get("partialOutput"), msg.get("data"))


_TEE_NOTIFIES = ("debug_tee_data", "debug_tee_error", "debug_tee_open", "debug_tee_lost")


def _tee_reset_clock(
    method: str, deadline: Optional[float], duration: Optional[float]
) -> tuple[Optional[float], bool]:
    """A waiting capture's clock: (new deadline, stop now?).

    It runs for ``duration`` from the last time the port opened, stands still
    while the port is gone (the sidecar bounds that wait itself), and stops
    when the sidecar gives up on the port.
    """
    if method == "debug_tee_open" and duration is not None:
        return time.time() + duration, False
    if method == "debug_tee_lost":
        return None, False
    if method == "debug_tee_error":
        return deadline, True
    return deadline, False


class RpcClient:
    def call(
        self,
        method: str,
        params: Optional[dict] = None,
        on_notify: Optional[Callable[[str, dict], None]] = None,
    ) -> Any:
        """Ask the session for ``method`` and return its result.

        ``on_notify`` gets each note the session sends while it works, such as
        an install's progress, where the session passes them on.
        """
        raise NotImplementedError

    def stream_repl(
        self, on_notify: Callable[[str, dict], None], duration: Optional[float] = None
    ) -> None:
        """Non-interrupting live tail of the board's own stdout (mcuctl#10).

        Never enters raw REPL, so a running script keeps running — this is
        not a way to read an arbitrary board file, only what the board
        itself prints. With ``duration`` omitted, blocks until the connection
        ends or the caller raises (e.g. KeyboardInterrupt on Ctrl-C, which
        stops *watching*, not the board — no bytes are ever sent to it).
        With ``duration`` set, returns after that many seconds (a bounded
        capture, for a caller that needs the call to return).
        """
        raise NotImplementedError

    def stream_debug_tee(
        self,
        device: str,
        baud: int,
        log_path: Optional[str],
        on_notify: Callable[[str, dict], None],
        duration: Optional[float] = None,
        wait: Optional[float] = None,
        dtr: bool = False,
    ) -> None:
        """Read-only console capture on a second COM, held open for a duration.

        With ``wait``, the sidecar waits up to that long for the port to
        (re)appear, and ``duration`` counts from the last time it opened
        (each ``debug_tee_open`` notify; ``hard-reset --monitor``, mcuctl#60).

        Unlike `call` + ``debug_tee_start`` (which stops the moment the
        CLI returns and closes the private sidecar, so the tee died with it),
        this keeps the session alive so the sidecar's tee loop keeps
        writing ``log_path`` and emitting ``debug_tee_data`` the whole time.
        Never enters raw REPL and never toggles DTR/RTS, so a board autostarted
        from ``main.py`` keeps running and its panic backtrace / ``stderr`` is
        captured. Returns after ``duration`` seconds (or on KeyboardInterrupt).
        """
        raise NotImplementedError

    def close(self) -> None:
        pass


class TcpClient(RpcClient):
    #: How long a call may go without a byte from the session, in seconds.
    #: ``None`` waits for the reply however long it takes; ``run --follow
    #: --timeout`` uses that, since the sidecar's own limit bounds the call.
    call_timeout: Optional[float] = 120

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self._id = 0

    def call(
        self,
        method: str,
        params: Optional[dict] = None,
        on_notify: Optional[Callable[[str, dict], None]] = None,
    ) -> Any:
        self._id += 1
        req = {"id": self._id, "method": method, "params": params or {}}
        if method == "omip_install" and on_notify is not None:
            return self._call_omip(req, on_notify)
        with socket.create_connection((self.host, self.port), timeout=self.call_timeout) as s:
            s.sendall((json.dumps(req) + "\n").encode("utf-8"))
            buf = b""
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
                if b"\n" in buf:
                    break
        line = buf.split(b"\n", 1)[0].decode("utf-8", "replace")
        if not line.strip():
            # A bare json.JSONDecodeError here ("Expecting value: line 1
            # column 1") reads as a parser bug; it's actually the extension's
            # RPC connection closing without a reply (dead session, wedged
            # port) — say that instead (mcuctl#15).
            raise RuntimeError(
                f"no response from mcuctl RPC session at {self.host}:{self.port} "
                "(connection closed before a reply arrived)"
            )
        msg = json.loads(line)
        if msg.get("type") == "error":
            raise _rpc_error(msg, "rpc error")
        return msg.get("result")

    def _call_omip(self, req: dict, on_notify: Callable[[str, dict], None]) -> Any:
        token = uuid.uuid4().hex
        request_id = req["id"]
        req["_omip_wait"] = token
        sent = False
        for recovering in (False, True):
            acknowledged = False
            try:
                with socket.create_connection((self.host, self.port), timeout=self.call_timeout) as s:
                    sent = True  # A failed send may still have delivered the request.
                    s.sendall((json.dumps(req) + "\n").encode("utf-8"))
                    buf = b""
                    while True:
                        chunk = s.recv(65536)
                        if not chunk:
                            raise EOFError("connection closed before the install result arrived")
                        buf += chunk
                        while b"\n" in buf:
                            line, buf = buf.split(b"\n", 1)
                            if not line.strip():
                                continue
                            msg = json.loads(line)
                            if msg.get("id") != request_id:
                                continue
                            kind = msg.get("type")
                            if kind == "notify":
                                method = msg.get("method")
                                if method == "_omip_wait":
                                    acknowledged = True
                                if acknowledged:
                                    on_notify(method, msg.get("params") or {})
                            elif kind in ("result", "error"):
                                if recovering and not acknowledged:
                                    raise EOFError("the session could not recover the install result")
                                if kind == "error":
                                    raise _rpc_error(msg, "rpc error")
                                return msg.get("result")
            except (OSError, EOFError, json.JSONDecodeError) as exc:
                if not sent:
                    raise
                if acknowledged and not recovering:
                    on_notify("_omip_reconnecting", {})
                    # A request without an install method can only retrieve a result.
                    req = {"id": request_id, "_omip_wait": token}
                    continue
                raise RuntimeError(
                    f"Lost the omip install result ({exc}). The install may still be running. "
                    "Check the installed files and package records before retrying."
                ) from exc

    def stream_repl(
        self, on_notify: Callable[[str, dict], None], duration: Optional[float] = None
    ) -> None:
        self._id += 1
        req = {"id": self._id, "method": "repl_stream", "params": {}}
        deadline = time.time() + duration if duration is not None else None
        with socket.create_connection((self.host, self.port), timeout=None) as s:
            s.sendall((json.dumps(req) + "\n").encode("utf-8"))
            buf = b""
            while True:
                if deadline is not None:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        return
                    s.settimeout(remaining)
                try:
                    chunk = s.recv(65536)
                except socket.timeout:
                    return
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    text = line.decode("utf-8", "replace").strip()
                    if not text:
                        continue
                    msg = json.loads(text)
                    if msg.get("type") == "error":
                        raise RuntimeError(msg.get("error") or "rpc error")
                    if msg.get("type") == "notify" and msg.get("method") in (
                        "repl_data",
                        "repl_error",
                    ):
                        on_notify(msg["method"], msg.get("params") or {})

    def stream_debug_tee(
        self,
        device: str,
        baud: int,
        log_path: Optional[str],
        on_notify: Callable[[str, dict], None],
        duration: Optional[float] = None,
        wait: Optional[float] = None,
        dtr: bool = False,
    ) -> None:
        self._id += 1
        start_id = self._id
        params: dict[str, Any] = {"device": device, "baud": baud, "log_path": log_path}
        if wait:
            params["wait"] = wait
        if dtr:
            params["dtr"] = True
        req = {"id": start_id, "method": "debug_tee_start", "params": params}
        # With wait, the clock starts at each debug_tee_open notify.
        deadline = (
            time.time() + duration if duration is not None and not wait else None
        )
        try:
            with socket.create_connection((self.host, self.port), timeout=None) as s:
                s.sendall((json.dumps(req) + "\n").encode("utf-8"))
                buf = b""
                while True:
                    if deadline is not None:
                        remaining = deadline - time.time()
                        if remaining <= 0:
                            return
                        s.settimeout(remaining)
                    else:
                        # The clock can stop (debug_tee_lost): so must the timeout.
                        s.settimeout(None)
                    try:
                        chunk = s.recv(65536)
                    except socket.timeout:
                        return
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        text = line.decode("utf-8", "replace").strip()
                        if not text:
                            continue
                        msg = json.loads(text)
                        if msg.get("type") == "error":
                            raise RuntimeError(msg.get("error") or "rpc error")
                        if msg.get("type") == "notify" and msg.get("method") in _TEE_NOTIFIES:
                            on_notify(msg["method"], msg.get("params") or {})
                            if wait:
                                deadline, done = _tee_reset_clock(
                                    msg["method"], deadline, duration
                                )
                                if done:
                                    return
        finally:
            # The tee lives in the shared session, not in this socket: closing
            # the stream leaves it reading the COM forever, so the next
            # connect finds the port busy and the log keeps growing. The
            # subprocess client stops it on its own pipe; here a fresh call()
            # is enough, and a dead session is not worth raising over.
            try:
                self.call("debug_tee_stop")
            except Exception:
                pass


def _is_windows_python(python: str) -> bool:
    p = python.lower()
    return p.endswith(".exe") or "/mnt/c/" in p or bool(re.match(r"^[a-z]:\\", p))


# Env vars a Windows child spawned from WSL silently does not receive unless
# named in WSLENV — MICROPYPATH is the reported case (mcuctl#12): a Windows
# Windows python.exe spawned from WSL only sees env vars listed in WSLENV.
# /l = one path, /p = path list (PYTHONPATH). Without PYTHONPATH, a checkout
# CLI would spawn the pip-installed sidecar and ignore local edits.
_WSLENV_FORWARD = (
    ("MICROPYPATH", "l"),
    ("PYTHONPATH", "p"),
    # ble:// test switches (see ble.py); plain values.
    (ble.PLANT_ENV, ""),
    (ble.FILES_ENV, ""),
)


#: Where WSL keeps its interop sockets: one ``<pid>_interop`` per session
#: that opened one. Which of them is live varies, and none is always live
#: (mcuctl#28, mcuctl#427).
_WSL_INTEROP_DIR = "/run/WSL"
#: How long a sidecar gets to say ``ready``.
_SIDECAR_READY_SECONDS = 20.0
#: How long a launch that fails on interop keeps trying, and how long it waits
#: after a round through every socket. A drop lasts 30 to 90 seconds.
_INTEROP_RETRY_SECONDS = 60.0
_INTEROP_PAUSE_SECONDS = 2.0


def _interop_sockets(current: Optional[str] = None) -> list[str]:
    """Every interop socket in ``_WSL_INTEROP_DIR``, the shell's own first."""
    found = sorted(glob.glob(os.path.join(_WSL_INTEROP_DIR, "*_interop")))
    if current and current in found:
        found.remove(current)
        found.insert(0, current)
    return found


def _live_wsl_interop() -> Optional[str]:
    """A usable ``WSL_INTEROP`` value, or None to leave the environment alone.

    A long-lived shell can hold a ``WSL_INTEROP`` path whose owner is gone. The
    socket file is still named in the environment and every ``.exe`` launch
    then times out on ``accept4`` with errno 110, which surfaces as a sidecar
    that dies before ``ready``. When the inherited one has vanished, point at
    one that is still there.
    """
    current = os.environ.get("WSL_INTEROP")
    if not current or os.path.exists(current):
        return None
    sockets = _interop_sockets()
    return sockets[0] if sockets else None


def _interop_failure(stderr: str) -> bool:
    return ("UtilAcceptVsock" in stderr or "accept4 failed" in stderr
            or ("UtilConnectUnix" in stderr and "connect failed" in stderr))


class _InteropRetry:
    """Re-launches a Windows program from WSL while interop is down.

    After a launch fails on interop, ``next_env`` hands out the environment for
    the next try: each socket in ``/run/WSL`` in turn, a pause after every
    round, until ``_INTEROP_RETRY_SECONDS`` have passed. It returns None, so the
    caller gives up, for a failure that isn't interop, for a Linux interpreter
    and off WSL.
    """

    def __init__(self, python: str, env: Optional[dict]) -> None:
        self.python = python
        self.base = dict(env if env is not None else os.environ)
        own = self.base.get("WSL_INTEROP")
        self.sockets = _interop_sockets(own)
        # The launch that just failed used the shell's own socket, if it is there.
        self.position = 0 if own and self.sockets and self.sockets[0] == own else -1
        self.started: Optional[float] = None

    def next_env(self, stderr: str, sleep: Optional[Callable[[float], Any]] = None) -> Optional[dict]:
        if (not _is_windows_python(self.python)
                or not (self.base.get("WSL_DISTRO_NAME") or self.base.get("WSL_INTEROP"))
                or not _interop_failure(stderr)):
            return None
        now = time.monotonic()
        if self.started is None:
            self.started = now
        if now - self.started >= _INTEROP_RETRY_SECONDS:
            return None
        self.position += 1
        if self.position >= len(self.sockets):
            (sleep or time.sleep)(_INTEROP_PAUSE_SECONDS)
            self.position = 0
        env = dict(self.base)
        if self.sockets:
            env["WSL_INTEROP"] = self.sockets[self.position]
        return env

    def gave_up_message(self, stderr: str) -> str:
        """The error for a launch ``next_env`` has stopped retrying."""
        retried = 0.0 if self.started is None else time.monotonic() - self.started
        return _sidecar_died_message(stderr, retried)


def _sidecar_died_message(stderr: str, retried: float = 0.0) -> str:
    """What to tell the user when the sidecar dies before ``ready``.

    The generic message, plus the port hint further down, sent a bench session
    hunting a serial fault for an hour when the board and the port were both
    fine: a stale ``WSL_INTEROP`` socket makes every Windows ``.exe`` launch
    time out on ``accept4`` (mcuctl#28). If the sidecar's stderr says so, say so.
    """
    text = stderr or ""
    if _interop_failure(text):
        tried = (f"mcuctl retried for {retried:.0f} s across the sockets in {_WSL_INTEROP_DIR}. "
                 if retried else "")
        return (
            "the Windows-python sidecar could not be launched over WSL interop "
            "-- WSL interop is down. This is not the serial port, and not "
            "the board.\n"
            f"  {tried}Wait until `cmd.exe /c ver` answers, then re-run. "
            "If it never does: wsl --shutdown.\n"
            f"  sidecar stderr: {text.strip()}"
        )
    return f"sidecar exited early: {text}"


def _wslenv_forwarded_env(python: str) -> Optional[dict]:
    """Env for spawning ``python``, with WSLENV augmented if it's a Windows
    binary launched from WSL. Returns None when nothing needs to change, so
    the caller can pass it straight to ``env=`` (None means "inherit")."""
    wsl = os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP")
    if not wsl or not _is_windows_python(python):
        return None
    interop = _live_wsl_interop()
    to_forward = [(v, flag) for v, flag in _WSLENV_FORWARD if os.environ.get(v) is not None]
    existing = [e.strip() for e in os.environ.get("WSLENV", "").split(":") if e.strip()]
    already = {e.split("/")[0] for e in existing}
    additions = [f"{v}/{flag}" if flag else v for v, flag in to_forward if v not in already]
    if not additions and interop is None:
        return None
    env = dict(os.environ)
    if interop is not None:
        env["WSL_INTEROP"] = interop
    if additions:
        env["WSLENV"] = ":".join(existing + additions)
    return env


def _wsl_path_for_windows_sidecar(path: str) -> str:
    """Translate a POSIX path to one a Windows-side sidecar can open.

    debug-tee's sidecar always runs under Windows python on WSL (same
    resolution as connect, for COM access), so a POSIX ``--log-path`` like
    ``/tmp/tee.log`` was silently interpreted by ``pathlib`` as a relative
    Windows path (``\\tmp\\tee.log``) — no file ever appeared where the
    caller expected it (mcuctl#13).
    """
    wsl = os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP")
    if not wsl or not path.startswith("/"):
        return path
    try:
        win = subprocess.run(
            ["wslpath", "-w", path], capture_output=True, text=True, timeout=3
        )
        out = win.stdout.strip()
        if win.returncode == 0 and out:
            return out
    except Exception:
        pass
    distro = os.environ.get("WSL_DISTRO_NAME") or "Ubuntu"
    return f"\\\\wsl.localhost\\{distro}" + path.replace("/", "\\")


# Run one mcuctl module as __main__, with the mcuctl package loaded from the
# directory after it rather than from wherever the interpreter finds one.
# The arguments are ``-m <module> <dir>``, so the command line still reads
# ``-m mcuctl.sidecar`` to anything that looks for the process by name.
_OWN_PACKAGE_BOOTSTRAP = (
    "import importlib.util, os, runpy, sys\n"
    "m, d = sys.argv[2], sys.argv[3]\n"
    "del sys.argv[1:4]\n"
    "s = importlib.util.spec_from_file_location("
    "'mcuctl', os.path.join(d, '__init__.py'), submodule_search_locations=[d])\n"
    "p = importlib.util.module_from_spec(s)\n"
    "sys.modules['mcuctl'] = p\n"
    "s.loader.exec_module(p)\n"
    "runpy.run_module(m, run_name='__main__', alter_sys=True)\n"
)


def own_module_argv(python: str, module: str) -> list[str]:
    """``python -m module``, but running this copy of mcuctl.

    The sidecar often runs under another interpreter than the CLI: on WSL it
    is Windows Python, for the COM ports. ``-m`` there imports whatever mcuctl
    that interpreter has installed, which can be an older release with other
    rules for which CIRCUITPY drive a write goes to (mcuctl#171). Loading the
    package from this one's own directory makes the sidecar the same code as
    the command that started it.
    """
    pkg = Path(__file__).resolve().parent
    if not (pkg / "__init__.py").is_file():
        return [python, "-m", module]
    where = str(pkg)
    if _is_windows_python(python):
        where = _wsl_path_for_windows_sidecar(where)
    return [python, "-c", _OWN_PACKAGE_BOOTSTRAP, "-m", module, where]


def _sidecar_message(line: str) -> Optional[dict]:
    """One line of the sidecar's stdout as a message, or None if it isn't one.

    The sidecar speaks one JSON object per line, but a line that isn't JSON
    (a library printing to stdout) used to end the command with a bare
    "Expecting value: line 1 column 1" and hide what the line said (mcuctl#98).
    Show it on stderr and carry on.
    """
    try:
        msg = json.loads(line)
    except ValueError:
        msg = None
    if isinstance(msg, dict):
        return msg
    text = line.rstrip("\r\n")
    if text.strip():
        print(f"mcuctl: sidecar printed: {text}", file=sys.stderr, flush=True)
    return None


class SidecarClient(RpcClient):
    """One-shot sidecar process; connect yourself before board ops."""

    def __init__(self, python: str) -> None:
        self.python = python
        self._id = 0
        self._reader_active = False
        env = _wslenv_forwarded_env(python)
        retry = _InteropRetry(python, env)
        initial_error = ""
        while True:
            self.proc = subprocess.Popen(
                own_module_argv(python, "mcuctl.sidecar"),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=env,
            )
            self._stderr_lines: list[str] = []
            self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
            self._stderr_thread.start()
            assert self.proc.stdout
            # readline() blocks, so a launch that hangs silent would outlast
            # the deadline below: on WSL the timer kills it, which ends the read.
            hung = threading.Event()
            watchdog = None
            if _is_windows_python(python) and (os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP")):
                watchdog = threading.Timer(_SIDECAR_READY_SECONDS, lambda p=self.proc, h=hung: (h.set(), p.kill()))
                watchdog.daemon = True
                watchdog.start()
            try:
                if self._wait_ready(hung):
                    return
            finally:
                if watchdog is not None:
                    watchdog.cancel()
            stderr = self._stderr_text()
            retry_env = retry.next_env(stderr)
            if retry_env is None:
                _die(retry.gave_up_message(initial_error + "\n" + stderr if initial_error else stderr))
            initial_error = stderr
            for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                if stream:
                    stream.close()
            self.proc.wait()
            env = retry_env

    def _wait_ready(self, hung: threading.Event) -> bool:
        """True once the sidecar says ``ready``; False if it exited first."""
        assert self.proc.stdout
        deadline = time.time() + _SIDECAR_READY_SECONDS
        while time.time() < deadline:
            line = self.proc.stdout.readline()
            if not line:
                if hung.is_set():
                    _die("sidecar ready timeout")
                return False
            msg = _sidecar_message(line)
            if msg is not None and msg.get("type") == "notify" and msg.get("method") == "ready":
                return True
        _die("sidecar ready timeout")

    def _drain_stderr(self) -> None:
        stream = self.proc.stderr
        if stream is None:
            return
        for line in stream:
            self._stderr_lines.append(line)
            text = line.rstrip("\r\n")
            if text.strip():
                print(f"mcuctl: sidecar: {text}", file=sys.stderr, flush=True)

    def _stderr_text(self) -> str:
        """Everything the sidecar wrote to stderr, once it has exited."""
        thread = getattr(self, "_stderr_thread", None)
        if thread is None:  # not draining (a client built without __init__)
            stream = getattr(self.proc, "stderr", None)
            return stream.read() if stream else ""
        thread.join(timeout=2)
        return "".join(self._stderr_lines)

    def call(
        self,
        method: str,
        params: Optional[dict] = None,
        on_notify: Optional[Callable[[str, dict], None]] = None,
    ) -> Any:
        assert self.proc.stdin and self.proc.stdout
        self._id += 1
        self.proc.stdin.write(json.dumps({"id": self._id, "method": method, "params": params or {}}) + "\n")
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError(f"sidecar closed: {self._stderr_text()}")
            msg = _sidecar_message(line)
            if msg is None:
                continue
            if msg.get("type") == "notify":
                if on_notify is not None:
                    on_notify(str(msg.get("method") or ""), msg.get("params") or {})
                continue
            if msg.get("id") != self._id:
                continue
            if msg.get("type") == "error":
                raise _rpc_error(msg, "sidecar error")
            return msg.get("result")

    def stream_repl(
        self, on_notify: Callable[[str, dict], None], duration: Optional[float] = None
    ) -> None:
        assert self.proc.stdin and self.proc.stdout
        self._id += 1
        self.proc.stdin.write(
            json.dumps({"id": self._id, "method": "repl_start", "params": {}}) + "\n"
        )
        self.proc.stdin.flush()

        # A plain readline() loop can't be bounded by a wall-clock duration,
        # so read on a daemon thread and poll a queue with a timeout instead.
        # The thread outlives an expired duration (it dies with the sidecar
        # process on close()), which is fine for a one-shot bounded capture.
        lines: "queue.Queue[Optional[str]]" = queue.Queue()

        def reader() -> None:
            while True:
                line = self.proc.stdout.readline()
                lines.put(line or None)
                if not line:
                    return

        threading.Thread(target=reader, daemon=True).start()
        # The daemon reader owns stdout from here on; close() must not issue a
        # graceful disconnect RPC (it would deadlock fighting for the pipe).
        self._reader_active = True
        deadline = time.time() + duration if duration is not None else None
        while True:
            remaining = (deadline - time.time()) if deadline is not None else None
            try:
                line = lines.get(timeout=max(0.0, remaining) if remaining is not None else None)
            except queue.Empty:
                return
            if not line:
                raise RuntimeError(f"sidecar closed: {self._stderr_text()}")
            msg = _sidecar_message(line)
            if msg is None:
                continue
            if msg.get("type") == "notify" and msg.get("method") in (
                "repl_data",
                "repl_error",
            ):
                on_notify(msg["method"], msg.get("params") or {})
                continue
            if msg.get("id") == self._id and msg.get("type") == "error":
                raise RuntimeError(msg.get("error") or "sidecar error")

    def stream_debug_tee(
        self,
        device: str,
        baud: int,
        log_path: Optional[str],
        on_notify: Callable[[str, dict], None],
        duration: Optional[float] = None,
        wait: Optional[float] = None,
        dtr: bool = False,
    ) -> None:
        assert self.proc.stdin and self.proc.stdout
        self._id += 1
        start_id = self._id
        params: dict[str, Any] = {"device": device, "baud": baud, "log_path": log_path}
        if wait:
            params["wait"] = wait
        if dtr:
            params["dtr"] = True
        self.proc.stdin.write(
            json.dumps({"id": start_id, "method": "debug_tee_start", "params": params})
            + "\n"
        )
        self.proc.stdin.flush()

        # Read on a daemon thread so a wall-clock duration can bound the
        # capture (a plain readline() can't). The sidecar's tee loop writes
        # log_path itself; draining here keeps its stdout pipe from filling
        # and stalling that loop.
        lines: "queue.Queue[Optional[str]]" = queue.Queue()

        def reader() -> None:
            while True:
                line = self.proc.stdout.readline()
                lines.put(line or None)
                if not line:
                    return

        threading.Thread(target=reader, daemon=True).start()
        # The daemon reader owns stdout for the rest of this process, so a
        # later close()/self.call() would deadlock fighting it for the pipe.
        # Mark the session streaming so close() just terminates the proc.
        self._reader_active = True
        # With wait, the clock starts at each debug_tee_open notify.
        deadline = (
            time.time() + duration if duration is not None and not wait else None
        )
        try:
            while True:
                remaining = (deadline - time.time()) if deadline is not None else None
                if remaining is not None and remaining <= 0:
                    return
                try:
                    line = lines.get(
                        timeout=max(0.0, remaining) if remaining is not None else None
                    )
                except queue.Empty:
                    return
                if not line:
                    raise RuntimeError(f"sidecar closed: {self._stderr_text()}")
                msg = _sidecar_message(line)
                if msg is None:
                    continue
                if msg.get("type") == "notify" and msg.get("method") in _TEE_NOTIFIES:
                    on_notify(msg["method"], msg.get("params") or {})
                    if wait:
                        deadline, done = _tee_reset_clock(msg["method"], deadline, duration)
                        if done:
                            return
                    continue
                if msg.get("id") == start_id and msg.get("type") == "error":
                    raise RuntimeError(msg.get("error") or "sidecar error")
        finally:
            # The reader thread still owns stdout, so don't use self.call()
            # here (it would race for the pipe). Fire-and-forget the stop so
            # the sidecar releases the COM port; the reader drains the reply.
            self._id += 1
            try:
                self.proc.stdin.write(
                    json.dumps({"id": self._id, "method": "debug_tee_stop", "params": {}})
                    + "\n"
                )
                self.proc.stdin.flush()
                time.sleep(0.3)
            except Exception:
                pass

    def close(self) -> None:
        # A streaming capture (stream_repl/stream_debug_tee) left a daemon
        # reader owning stdout; a graceful disconnect RPC would deadlock
        # fighting it for the pipe, so skip straight to terminating the proc.
        if not getattr(self, "_reader_active", False):
            try:
                self.call("disconnect")
            except Exception:
                pass
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except Exception:
                self.proc.kill()


_PROBE = "import mpremote, serial; print('ok')"


def _probe_python(cand: str, timeout: float) -> Optional[str]:
    """None when ``cand`` can run the sidecar, else why it can't."""
    retry = _InteropRetry(cand, None)
    env: Optional[dict] = None
    try:
        while True:
            r = subprocess.run(
                [cand, "-c", _PROBE],
                capture_output=True,
                # WSL interop hands python.exe our stdin, and it would eat a
                # confirmation meant for us (mcuctl wifi enable).
                stdin=subprocess.DEVNULL,
                timeout=timeout,
                env=env,
            )
            if r.returncode == 0:
                return None
            env = retry.next_env((r.stderr or b"").decode("utf-8", "replace"))
            if env is None:
                break
    except FileNotFoundError:
        return "not found"
    except subprocess.TimeoutExpired:
        return f"no answer in {timeout:g} s"
    except Exception as e:
        return str(e) or type(e).__name__
    lines = (r.stderr or b"").decode("utf-8", "replace").strip().splitlines()
    return lines[-1] if lines else f"exit status {r.returncode}"


# The -d device of the command being run, so get_client() can pick the
# interpreter without every command passing it down.
_device_hint: Optional[str] = None


def _is_linux_device(device: Optional[str]) -> bool:
    if not device:
        return False
    dev = str(device).strip()
    low = dev.lower()
    return dev.startswith("/dev/") or low.startswith(("socket://", "rfc2217://", "emu://"))


def resolve_python(device: Optional[str] = None) -> str:
    """The interpreter the sidecar runs in: one that has mpremote and pyserial.

    On WSL that's a Windows Python, since only Windows can open COM ports; a
    ``/dev/...`` device is a Linux port, so it gets the Linux interpreter.
    Elsewhere it's the interpreter running mcuctl, so the sidecar gets the
    mpremote mcuctl was installed with rather than whatever ``python.exe`` is
    first on PATH.
    """
    env = os.environ.get("MCUCTL_PYTHON")
    if env:
        return env
    configured = config.resolve("pythonPath")
    if configured:
        return configured
    windows = [str(Path.home() / "bin" / "python.exe"), "python.exe"]
    own = [
        sys.executable,
        str(Path(__file__).resolve().parents[3] / ".venv" / "bin" / "python"),
        "python3",
        "python",
    ]
    wsl = bool(os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"))
    if device is None:
        device = _device_hint
    groups = [windows, own] if wsl and not _is_linux_device(device) else [own, windows]
    tried: list[str] = []
    seen: set[str] = set()
    for group in groups:
        slow = []
        for cand in group:
            if not cand or cand in seen:
                continue
            seen.add(cand)
            why = _probe_python(cand, 15)
            if why is None:
                break
            tried.append(f"{cand}: {why}")
            if why.startswith("no answer"):
                slow.append(cand)
        else:
            # A Windows Python started from WSL can stall while the machine
            # is busy: give one that didn't answer a longer try before
            # settling for the next group.
            cand = next((c for c in slow if _probe_python(c, 45) is None), "")
            if not cand:
                continue
        if wsl and group is own and not _is_linux_device(device):
            print(
                "mcuctl: no Windows Python with mpremote and pyserial answered ("
                + "; ".join(tried)
                + f"), so COM ports can't be opened; using {cand}.",
                file=sys.stderr,
            )
        return cand
    raise SystemExit(
        "mcuctl: no Python with mpremote and pyserial found to run the sidecar ("
        + "; ".join(tried)
        + "). Install them in one (python -m pip install mpremote pyserial), "
        "or name it with MCUCTL_PYTHON or the pythonPath setting."
    )


def get_client(prefer_rpc: bool = True) -> tuple[RpcClient, str]:
    if prefer_rpc:
        addr = find_rpc_addr()
        if addr:
            host, port = addr
            client = TcpClient(host, port)
            try:
                # A surviving extension RPC listener can outlive its Python
                # sidecar after an editor/WSL restart.  Probe the sidecar, not
                # merely the TCP socket, before committing this command to RPC.
                client.call("ping")
                return client, f"tcp:{host}:{port}"
            except Exception:
                # Standalone mode is the documented recovery path when the
                # extension session is unavailable.  Board operations still
                # require --device so this does not guess a serial target.
                pass
    return SidecarClient(resolve_python()), "sidecar"


def out(obj: Any) -> None:
    if isinstance(obj, (dict, list)):
        print(json.dumps(obj, indent=2, ensure_ascii=False))
    else:
        print(obj)


#: Without the editor extension, every command runs its own sidecar, which
#: lets go of the board when the command returns.
NOT_CONNECTED_HINT = (
    "each mcuctl command without the editor extension opens its own "
    "connection and closes it when it returns, so `connect` doesn't carry "
    "over to the next command. Pass the board to each command with "
    "`-d DEVICE`, or keep one connection open with `mcuctl hold start -d "
    "DEVICE` and use `mcuctl hold ask`/`exec`."
)


def _hint_for(msg: str) -> Optional[str]:
    """Best-effort actionable next step for a bare exception message.

    Errors that already carry a checklist (e.g. sidecar's "could not take
    control...  Your options: ...") are left alone — anything more would just
    repeat them.
    """
    low = msg.lower()
    if low.startswith("lost the omip install result"):
        return None
    if low == "not connected":
        return NOT_CONNECTED_HINT
    if "no response from mcuctl rpc session" in low:
        return (
            "the extension's RPC session did not reply — the sidecar or "
            "serial port may be dead or busy. Try `mcuctl status`, then "
            "`connect`/`resume`."
        )
    if "expecting value" in low or "extra data" in low:
        return (
            "no valid response from the RPC session — the sidecar or serial "
            "port may be dead or busy. Try `mcuctl status`, then `connect`/`resume`."
        )
    if "connection refused" in low or "connection reset" in low or "broken pipe" in low:
        return (
            "could not reach the extension RPC session. Try `mcuctl status`, "
            "or run again without one active to spawn a private sidecar."
        )
    if re.search(r"\berrno 28\b", low) or "no space left on device" in low:
        return "filesystem full — free space on the board or host and retry."
    if re.search(r"\berrno 2\b", low) or "no such file" in low:
        return "path not found — check it exists (on the board or host) and is spelled correctly."
    return None


def _emit_error_envelope(exc: BaseException) -> None:
    """Structured {"ok": false, "error", "hint"} on stdout, matching the JSON
    shape a successful command's `out()` would have produced (mcuctl#15).
    A timed-out ``run --follow`` adds "partialOutput": what the board printed
    before it stopped, on the stream the output would have gone to (mcuctl#25).
    A board error adds "traceback": the board only says ``<stdin>``, so this is
    where the failing call shows (mcuctl#404)."""
    # Never an empty "error": say at least what kind of failure it was (mcuctl#316).
    msg = str(exc).strip() or f"{type(exc).__name__} with no message"
    envelope: dict[str, Any] = {"ok": False, "error": msg}
    hint = _hint_for(msg)
    if hint:
        envelope["hint"] = hint
    partial = getattr(exc, "partial_output", None)
    if partial is not None:
        envelope["partialOutput"] = partial
    data = getattr(exc, "data", None)
    if data and "Traceback (most recent call last)" in msg:
        envelope["traceback"] = data
    print(json.dumps(envelope, indent=2, ensure_ascii=False))


def cmd_status(_: argparse.Namespace) -> None:
    entry = find_rpc_entry()
    addr = _parse_rpc_addr(entry.get("addr", "")) if entry else None
    info: dict[str, Any] = {
        "rpc": f"{addr[0]}:{addr[1]}" if addr else None,
        "rpc_preference": "MCUCTL_RPC > ~/.mcuctl/workspace-rpc.json (cwd match) > spawn a private sidecar",
        "workspace_rpc_registry": str(HOME_MCUCTL / "workspace-rpc.json"),
        "activity_log": str(ACTIVITY_LOG),
        "repl_log": str(REPL_LOG),
        "extension_running": bool(addr),
    }
    # editor/pid/updatedAt, when the extension that registered this address
    # reported them -- lets two editors sharing a workspace root be told
    # apart instead of "a session exists" with no way to tell whose (mcuctl#21).
    if entry:
        for field in ("editor", "pid", "updatedAt"):
            if field in entry:
                info[field] = entry[field]
    if addr:
        try:
            client: RpcClient = TcpClient(*addr)
            info["session"] = client.call("agent_status")
        except Exception as e:
            info["session_error"] = str(e)
    out(info)


def cmd_ports(_: argparse.Namespace) -> None:
    from . import esp_emu

    client, _ = get_client()
    try:
        ports = client.call("list_ports")
    finally:
        client.close()
    combined = ports + _linux_ports(ports)
    have = {p.get("device") for p in combined}
    extra_emu = [p for p in esp_emu.port_entries() if p["device"] not in have]
    out(extra_emu + combined)


def _linux_ports(listed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Under WSL the sidecar is Windows Python and sees only COM ports; ask a
    Linux one for the /dev ports (a board attached with usbipd)."""
    if not (os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP")):
        return []
    try:
        python = resolve_python("/dev/")
        if python == resolve_python("COM1"):
            return []
        client = SidecarClient(python)
        try:
            found = client.call("list_ports")
        finally:
            client.close()
    except BaseException as e:  # a missing Linux pyserial must not break `ports`
        if isinstance(e, KeyboardInterrupt):
            raise
        return []
    have = {p.get("device") for p in listed}
    return [p for p in found if str(p.get("device", "")).startswith("/dev/") and p.get("device") not in have]


def connect_params(device: str, baud: int) -> dict[str, Any]:
    """``connect`` RPC params. A ws:// device carries the WebREPL password,
    resolved here so it comes from this user's environment or config file
    (a Windows sidecar spawned from WSL sees neither)."""
    params: dict[str, Any] = {"device": device, "baud": baud}
    if ble.is_ble_device(device):
        # ~/.mcuctl/webrepl-passwords.json under ble:<name>, else
        # MCUCTL_BLE_PASSWORD / blePassword, else the WebREPL one.
        password = boards.get_password(device)
        if password:
            params["password"] = password
        return params
    if webrepl.is_network_device(device):
        # This board's own password (~/.mcuctl/webrepl-passwords.json), else
        # MCUCTL_WEBREPL_PASSWORD / webreplPassword.
        password = boards.get_password(device)
        if password:
            params["password"] = password
        if boards.uid_for_device(device):
            params["known"] = True
    return params


def connect_device(client: RpcClient, device: str, baud: int) -> Any:
    """``connect``, then remember the board if its Wi-Fi is up."""
    params = connect_params(device, baud)
    res = client.call("connect", params)
    boards.record_connect(device, res, params.get("password"))
    if isinstance(res, dict) and res.get("boot_warning"):
        print(f"mcuctl: {res['boot_warning']}", file=sys.stderr)
    return res


def cmd_connect(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        res = connect_device(client, ns.device, ns.baud)
        print(f"connected via {mode}: {res}", file=sys.stderr)
        if mode.startswith("sidecar") and isinstance(res, dict):
            res["note"] = "this connection closes when connect returns; " + NOT_CONNECTED_HINT
        out(res)
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_disconnect(_: argparse.Namespace) -> None:
    client, _ = get_client()
    try:
        out(client.call("disconnect"))
    finally:
        client.close()


def cmd_resume(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        params: dict[str, Any] = {}
        if ns.baud:
            params["baud"] = ns.baud
        out(client.call("resume", params))
    finally:
        if mode.startswith("sidecar"):
            client.close()


def ensure_device(client: RpcClient, device: Optional[str], baud: int) -> None:
    if not device:
        return
    connect_device(client, device, baud)


def cmd_ls(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        entries = client.call("fs_listdir", {"path": ns.path})
        if ns.json:
            out(entries)
            return
        for e in entries or []:
            kind = "d" if e.get("isDir") else "-"
            print(f"{kind} {e.get('size', 0):8}  {e.get('name')}")
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_tree(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        out(client.call("fs_tree", {"path": ns.path}))
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_put(ns: argparse.Namespace) -> None:
    local = Path(ns.local)
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        dest = ns.remote
        mpy = bool(getattr(ns, "mpy", False))
        verify = bool(getattr(ns, "verify", True))
        if getattr(ns, "recursive", False) or local.is_dir():
            out(
                client.call(
                    "fs_cp",
                    {
                        # resolve() drops a trailing slash; keep it, it means
                        # "the contents of this folder" (rsync-style).
                        "src": str(local.resolve())
                        + (os.sep if ns.local.endswith(("/", os.sep)) and local.is_dir() else ""),
                        "dest": ":" + dest if not dest.startswith(":") else dest,
                        "verify": verify,
                        "mpy": mpy,
                    },
                )
            )
            return
        data = local.read_bytes()
        if mpy:
            # The board may compile to a different remote path (.py -> .mpy); the
            # source bytes on the CLI side aren't what ends up on the board, so
            # verification has to happen sidecar-side against the compiled output.
            # The local name decides whether to compile, so a .mpy remote name
            # gets bytecode too.
            res = client.call(
                "fs_write",
                {
                    "path": dest,
                    "data_b64": base64.b64encode(data).decode("ascii"),
                    "mpy": True,
                    "verify": verify,
                    "src_name": local.name,
                },
            )
            if not res.get("compiled") and str(res.get("path", dest)).endswith(".mpy") and not data.startswith(
                (b"M", b"C")
            ):
                # A session from an older mcuctl ignores src_name and writes the
                # source as it is; take it off again rather than leave a .mpy
                # the board can't import.
                client.call("fs_rm", {"path": res.get("path", dest)})
                raise SystemExit(
                    f"put --mpy: the session holding the board is from an older mcuctl and "
                    f"didn't compile {local.name}, so {res.get('path', dest)} was removed again. "
                    "Close that session and try again"
                )
            out(res)
            return
        if dest.endswith(".mpy") and not data.startswith((b"M", b"C")):
            raise SystemExit(
                f"put: {local.name} isn't compiled bytecode, so it can't go to {dest}. "
                "Add --mpy to compile it, or give the board a .py name"
            )
        # The session checks the hash before the new file replaces the old
        # one; a CIRCUITPY drive write or an older session returns no
        # "verified", and the file is hashed after it landed instead.
        res = client.call(
            "fs_write",
            {"path": dest, "data_b64": base64.b64encode(data).decode("ascii"), "verify": verify},
        )
        if verify and "verified" not in res:
            import hashlib

            expect = hashlib.sha256(data).hexdigest()
            got = client.call("fs_hash", {"path": dest, "algo": "sha256"})["hash"]
            if got != expect:
                raise SystemExit(f"hash mismatch: expected {expect}, got {got}")
            res = {**res, "verified": got}
        out(res)
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_get(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        remote = ns.remote
        if getattr(ns, "recursive", False):
            out(
                client.call(
                    "fs_cp",
                    {
                        "src": ":" + remote if not remote.startswith(":") else remote,
                        "dest": str(Path(ns.local).resolve()),
                        "verify": bool(getattr(ns, "verify", True)),
                    },
                )
            )
            return
        res = client.call("fs_read", {"path": remote})
        raw = base64.b64decode(res["data_b64"])
        Path(ns.local).write_bytes(raw)
        if getattr(ns, "verify", True):
            import hashlib

            expect = client.call("fs_hash", {"path": remote, "algo": "sha256"})["hash"]
            got = hashlib.sha256(raw).hexdigest()
            if got != expect:
                raise SystemExit(f"hash mismatch: expected {expect}, got {got}")
        print(f"wrote {len(raw)} bytes → {ns.local}", file=sys.stderr)
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_cp(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        out(
            client.call(
                "fs_cp",
                {
                    "src": ns.src,
                    "dest": ns.dest,
                    "verify": bool(ns.verify),
                    "mpy": bool(getattr(ns, "mpy", False)),
                },
            )
        )
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_hash(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        out(client.call("fs_hash", {"path": ns.path, "algo": ns.algo}))
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_edit(ns: argparse.Namespace) -> None:
    import os
    import tempfile

    editor = os.environ.get("EDITOR")
    if not editor:
        raise SystemExit("edit: $EDITOR not set")
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        path = ns.path
        client.call("fs_touch", {"path": path})
        res = client.call("edit_pull", {"path": path})
        raw = base64.b64decode(res["data_b64"])
        fd, tmp = tempfile.mkstemp(suffix="-" + Path(path).name)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
            rc = os.system(f'{editor} "{tmp}"')
            if rc != 0:
                raise SystemExit(f"editor exited {rc}")
            data = Path(tmp).read_bytes()
            out(
                client.call(
                    "edit_push",
                    {"path": path, "data_b64": base64.b64encode(data).decode("ascii")},
                )
            )
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_romfs(ns: argparse.Namespace) -> None:
    if ns.romfs_cmd == "deploy" and ns.from_release is None and (ns.preview or ns.force):
        raise ValueError("--preview and --force require --from-release")
    client, mode = get_client()
    try:
        if ns.romfs_cmd == "build":
            # build is host-only; still needs a client for method dispatch
            out(
                client.call(
                    "romfs_build",
                    {"path": ns.path, "output": ns.output, "mpy": not ns.no_mpy},
                )
            )
            return
        ensure_device(client, ns.device, ns.baud)
        if ns.romfs_cmd == "query":
            out(client.call("romfs_query"))
        elif ns.romfs_cmd == "deploy":
            # Erasing and writing a few megabytes over Wi-Fi outlasts the call timeout.
            if isinstance(client, TcpClient):
                client.call_timeout = None
            params = {"path": ns.path, "partition": ns.partition, "mpy": not ns.no_mpy}
            if ns.from_release is not None:
                params.update(from_release=ns.from_release, preview=ns.preview, force=ns.force)
            out(client.call("romfs_deploy", params))
        else:
            raise SystemExit(f"unknown romfs command: {ns.romfs_cmd}")
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_mkdir(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        out(client.call("fs_mkdir", {"path": ns.path}))
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_rm(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        method = "fs_rm_rf" if ns.recursive else "fs_rm"
        out(client.call(method, {"path": ns.path}))
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_touch(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        out(client.call("fs_touch", {"path": ns.path}))
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_rename(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        out(client.call("fs_rename", {"src": ns.src, "dest": ns.dest}))
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_eval(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        out(client.call("eval", {"expr": ns.expr}))
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_exec(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        follow = not bool(getattr(ns, "no_follow", False))
        params: dict[str, Any] = {"code": ns.code, "follow": follow}
        timeout = getattr(ns, "timeout", None)
        if timeout is not None:
            if not follow:
                raise ValueError("--timeout doesn't apply with --no-follow: exec returns as soon as the code starts")
            params["timeout"] = timeout
            if isinstance(client, TcpClient):
                client.call_timeout = None
        out(client.call("exec", params))
    finally:
        if mode.startswith("sidecar"):
            client.close()


def _wait_and_reconnect(
    client: RpcClient, device: str, baud: int, *, attempts: int = 20, delay: float = 1.0
) -> None:
    """Poll for ``device`` to come back after a reset, then reconnect.

    Stale module state from a previous run (armed timers, a re-imported
    board_config) makes an otherwise-fine board look broken a couple of
    iterations in — this is what --reboot-first is for (mcuctl#11).
    """
    last_err: Optional[Exception] = None
    for _ in range(max(1, attempts)):
        time.sleep(delay)
        try:
            if not (webrepl.is_network_device(device) or ble.is_ble_device(device)):
                ports = client.call("list_ports")
                if not any((p or {}).get("device") == device for p in ports or []):
                    continue
            connect_device(client, device, baud)
            return
        except Exception as e:
            last_err = e
    raise RuntimeError(f"could not reconnect to {device} after reboot: {last_err}")


def run_probe(
    client: "RpcClient",
    *,
    device: Optional[str],
    baud: int,
    file: str,
    reboot_first: bool = False,
    capture: Optional[str] = None,
    wait: float = 0.0,
) -> dict[str, Any]:
    """run -> wait -> capture in one shot: the agent loop for anything that
    outlives a raw-REPL session (mcuctl#11), behind ``mcuctl probe``."""
    ensure_device(client, device, baud)

    if reboot_first:
        if not device:
            raise RuntimeError("probe --reboot-first requires --device to reconnect to")
        client.call("hard_reset")
        _wait_and_reconnect(client, device, baud)

    source = Path(file).read_text(encoding="utf-8")
    client.call("run_script", {"source": source, "follow": False})

    if wait:
        time.sleep(wait)

    result: dict[str, Any] = {"ok": True, "script": file}
    if capture:
        try:
            res = client.call("fs_read", {"path": capture})
            raw = base64.b64decode(res["data_b64"])
            result["capture"] = {
                "path": capture,
                "size": len(raw),
                "text": raw.decode("utf-8", "replace"),
            }
        except Exception as e:
            result["ok"] = False
            result["capture_error"] = str(e)
    return result


def cmd_probe(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        out(
            run_probe(
                client,
                device=ns.device,
                baud=ns.baud,
                file=ns.file,
                reboot_first=ns.reboot_first,
                capture=ns.capture,
                wait=ns.wait,
            )
        )
    finally:
        if mode.startswith("sidecar"):
            client.close()


def _follow_timeout_arg(text: str) -> float:
    """``run --timeout``: seconds, 0 or more."""
    try:
        secs = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number of seconds: {text!r}") from None
    if secs < 0 or secs != secs:
        raise argparse.ArgumentTypeError("must be 0 (wait until the script ends) or more seconds")
    return secs


def cmd_run(ns: argparse.Namespace) -> None:
    if getattr(ns, "timeout", None) is not None and not getattr(ns, "follow", False):
        raise ValueError(
            "--timeout only applies with --follow: without it, run returns as soon "
            "as the script starts"
        )
    source = Path(ns.file).read_text(encoding="utf-8")
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        # Default no-follow so UI apps do not wedge the COM handle (mcuctl#3).
        follow = bool(getattr(ns, "follow", False))
        params: dict[str, Any] = {"source": source, "follow": follow}
        timeout = getattr(ns, "timeout", None)
        if timeout is not None:
            params["timeout"] = timeout
            if isinstance(client, TcpClient):
                client.call_timeout = None
        out(client.call("run_script", params))
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_interrupt(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        out(client.call("interrupt"))
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_soft_reset(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        out(client.call("soft_reset"))
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_soft_reboot(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        out(client.call("soft_reboot"))
    finally:
        if mode.startswith("sidecar"):
            client.close()


# How long hard-reset --monitor waits for the port to come back. A native-USB
# board drops off the bus and re-enumerates in a few seconds; a USB-UART
# bridge never goes away.
RESET_MONITOR_WAIT = 20.0


def cmd_hard_reset(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        result = client.call("hard_reset")
        if ns.monitor is None:
            out(result)
            return
        device = (result or {}).get("device") or ns.device
        if not device:
            raise RuntimeError("hard-reset --monitor needs -d/--device")
        print(json.dumps(result), file=sys.stderr)
        _monitor_stream(
            client,
            device,
            ns.baud,
            ns.log_path,
            float(ns.monitor),
            wait=RESET_MONITOR_WAIT,
            dtr=bool((result or {}).get("console_dtr")),
        )
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_debug_tee(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        if ns.stop:
            out(client.call("debug_tee_stop"))
            return
        if not ns.device_tee:
            raise SystemExit("debug-tee requires a device (e.g. COM50) or --stop")
        log_path = _wsl_path_for_windows_sidecar(ns.log_path) if ns.log_path else ns.log_path
        out(
            client.call(
                "debug_tee_start",
                {
                    "device": ns.device_tee,
                    "baud": ns.baud,
                    "log_path": log_path,
                },
            )
        )
    finally:
        client.close()


def cmd_monitor(ns: argparse.Namespace) -> None:
    """Read-only console capture on a COM port, held open for a duration.

    This is the capture that ``debug-tee`` could not do from the CLI: the
    one-shot ``debug-tee`` returned immediately and the private sidecar (and
    its tee) died with the command, so the log stayed empty. ``monitor`` keeps
    the session alive for ``--seconds`` (or until Ctrl-C), streaming bytes to
    stdout and appending them to ``--log-path``. It never enters raw REPL and
    never toggles DTR/RTS, so a board autostarted from ``main.py`` keeps
    running and its ``stderr`` / panic backtrace is captured.

    Point it at the ESP console UART (the same COM as the REPL when the board
    is *not* under mcuctl control, e.g. running main.py) or the native USB CDC
    debug port — whichever carries the firmware's console output.
    """
    client, mode = get_client()
    try:
        _monitor_stream(
            client,
            ns.device_mon,
            ns.baud,
            ns.log_path,
            float(ns.seconds) if ns.seconds else None,
        )
    finally:
        client.close()


def _monitor_stream(
    client: RpcClient,
    device: str,
    baud: int,
    log_path: Optional[str],
    duration: Optional[float],
    *,
    wait: Optional[float] = None,
    dtr: bool = False,
) -> None:
    """Stream ``device``'s console read-only to stdout (and ``log_path``).

    Shared by ``monitor`` and ``hard-reset --monitor``; ``wait`` is how long
    the sidecar waits for a port that is re-enumerating, and ``duration``
    then counts from when it opened.
    """
    log_path = _wsl_path_for_windows_sidecar(log_path) if log_path else log_path
    print(
        "monitoring %s @ %d baud (read-only, %s%s) ..."
        % (
            device,
            baud,
            ("%gs" % duration) if duration else "Ctrl-C to stop",
            (", waiting up to %gs for the port" % wait) if wait else "",
        ),
        file=sys.stderr,
    )

    def on_notify(method: str, params: dict) -> None:
        if method == "debug_tee_data":
            b64 = params.get("data_b64")
            if b64:
                sys.stdout.buffer.write(base64.b64decode(b64))
                sys.stdout.buffer.flush()
        elif method == "debug_tee_error":
            print(f"[debug_tee_error] {params.get('message')}", file=sys.stderr)
        elif method == "debug_tee_open":
            print(
                "[%s open after %ss]" % (params.get("device"), params.get("after_s")),
                file=sys.stderr,
            )
        elif method == "debug_tee_lost":
            print(
                "[%s went away; waiting for it]" % params.get("device"), file=sys.stderr
            )

    try:
        if wait:
            client.stream_debug_tee(
                device, baud, log_path, on_notify, duration, wait=wait, dtr=dtr
            )
        else:
            client.stream_debug_tee(device, baud, log_path, on_notify, duration)
    except KeyboardInterrupt:
        pass


def cmd_bootloader(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        out(client.call("bootloader"))
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_usb_restart(ns: argparse.Namespace) -> None:
    """Re-enumerate a board's USB node: an ESP32 wedged by `bootloader`, or any
    USB-serial port that answers "Incorrect function" (mcuctl#31). Any device that
    presents a serial port, a failed enumeration or a known board maker's
    bootloader counts as a board; hubs, disks, cameras and the rest are refused.

    No board connection and no elevation: this drives the SYSTEM scheduled task
    that does the privileged part. --status first, always -- the task on a given
    machine may not be the one this repo ships.
    """
    from . import espusb

    if ns.list:
        out({"devices": espusb.usb_devices(include_refused=ns.all)})
        return
    if ns.status or not ns.instance:
        state = espusb.task_state()
        if state["usable"] and not espusb.rule_installed():
            state["usable"] = False
            state["reason"] = (
                "the task is installed but the board rule beside it is not, so every request exits 1. "
                "Run tools/windows/install-restart-esp-usb-task.ps1 again from an administrator PowerShell."
            )
        out(state)
        if not state["usable"]:
            raise SystemExit(1)
        return
    result = espusb.restart_device(ns.instance)
    out(result)
    if not result.get("ok"):
        # The task's own exit code, which is the whole report: 4 no such device,
        # 5 the restart failed, 6 it came back not OK. Printing `"ok": false` and
        # exiting 0 is the same defect this command exists to fix -- a caller
        # that branches on the exit code would go on to wait for a COM port
        # (mcuctl#34).
        raise SystemExit(1)


def cmd_rtc(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        if ns.set:
            out(client.call("rtc_set"))
        else:
            out(client.call("rtc_get"))
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_df(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        out(client.call("df"))
    finally:
        if mode.startswith("sidecar"):
            client.close()


from .debris import DEFAULT_CLEAN_PATTERNS  # noqa: E402  (kept importable from here)
from .debris import find_debris as _find_debris  # noqa: E402


def cmd_clean(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        patterns = ns.pattern or list(DEFAULT_CLEAN_PATTERNS)
        tree = client.call("fs_tree", {"path": ns.path})
        matched: list[dict] = []
        _find_debris(tree, patterns, matched)
        if ns.dry_run:
            out(
                {
                    "dry_run": True,
                    "path": ns.path,
                    "patterns": patterns,
                    "matched": [{"path": m["path"], "isDir": m["isDir"]} for m in matched],
                }
            )
            return
        removed: list[str] = []
        errors: list[dict] = []
        for m in matched:
            try:
                client.call("fs_rm_rf" if m["isDir"] else "fs_rm", {"path": m["path"]})
                removed.append(m["path"])
            except Exception as e:
                errors.append({"path": m["path"], "error": str(e)})
        out({"dry_run": False, "path": ns.path, "patterns": patterns, "removed": removed, "errors": errors})
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_mip(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        params: dict[str, Any] = {
            "packages": ns.packages,
            "target": ns.target,
            "mpy": not ns.no_mpy,
        }
        if getattr(ns, "index", None):
            params["index"] = ns.index
        out(client.call("mip_install", params))
    finally:
        if mode.startswith("sidecar"):
            client.close()


class _OmipProgress:
    """Prints an install's progress to stderr as it happens.

    Over serial a file takes a second or two to check and as long to copy, so
    a few packages and their dependencies run for minutes. Without these
    lines that looks the same as a board that stopped answering.
    """

    def __init__(self) -> None:
        self.writing: set[str] = set()

    def __call__(self, method: str, params: dict) -> None:
        if method == "_omip_wait":
            self._say("Waiting for the install result...")
        elif method == "_omip_reconnecting":
            self._say("Reconnecting to wait for the install result...")
        elif method == "mip_progress" and params.get("phase") == "start":
            self._say(f"looking up {params.get('package')} and what it needs")
        elif method == "omip_log" and params.get("line"):
            self._say(str(params["line"]))
        elif method == "transfer_progress" and params.get("path") not in self.writing:
            self.writing.add(params.get("path"))
            self._say(f"Writing: {params.get('path')}")

    @staticmethod
    def _say(text: str) -> None:
        print(f"mcuctl omip: {text}", file=sys.stderr, flush=True)


def cmd_omip(ns: argparse.Namespace) -> None:
    if not ns.packages and not ns.self_file:
        raise SystemExit("mcuctl omip: name a package, or pass --self to put omip.py on the board")
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        params: dict[str, Any] = {
            "packages": ns.packages,
            "target": ns.target,
            "mpy": not ns.no_mpy,
            "omip_file": ns.self_file,
        }
        if ns.index:
            params["index"] = ns.index
        if ns.force:
            params["force"] = True
        result = client.call("omip_install", params, on_notify=_OmipProgress())
        out(result)
        skipped = result.get("skipped") if isinstance(result, dict) else None
        if skipped:
            # The packages asked for aren't all there: a script must not go on as if they were.
            print(f"mcuctl omip: not installed, for want of space: {', '.join(skipped)}", file=sys.stderr)
            raise SystemExit(1)
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_circup(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        params: dict[str, Any] = {
            "packages": ns.packages,
            "target": ns.target or "/lib",
            "py": bool(ns.py),
            "prefer_web": not bool(ns.no_web),
        }
        if ns.host:
            params["host"] = ns.host
        if ns.password:
            params["password"] = ns.password
        out(client.call("circup_install", params))
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_search(ns: argparse.Namespace) -> None:
    """Search the package indexes on the host; no board and no sidecar needed."""
    res = package_search.search(
        ns.words,
        sources=ns.source or None,
        interpreter=ns.interpreter,
        limit=ns.limit,
        refresh=bool(ns.refresh),
    )
    if ns.text:
        print(package_search.format_text(res))
    else:
        out(res)


def cmd_mount(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        out(client.call("mount", {"path": ns.path, "unsafe_links": ns.unsafe_links}))
    finally:
        if mode.startswith("sidecar"):
            client.close()


def _wifi_password(ns: argparse.Namespace, prompt: str) -> str:
    """The password for enable: --password, else asked for without echo."""
    import getpass

    password = getattr(ns, "password", None)
    if not password:
        password = getpass.getpass(prompt)
    try:
        return wifiboard.check_new_password(password)
    except ValueError as e:
        raise SystemExit(f"mcuctl: {e}") from None


def _confirm(question: str) -> bool:
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def cmd_wifi_boards(ns: argparse.Namespace) -> None:
    rows = boards.listing()
    if ns.json:
        out(rows)
        return
    if not rows:
        print(
            "No boards remembered yet. Connect to one over serial while its Wi-Fi is up "
            "and mcuctl records its address."
        )
        return
    for r in rows:
        pw = "password saved" if r["hasPassword"] else "no password saved"
        print(f"{r['name']:<20} {r['device']:<24} {r['uid']}  ({pw}, seen {r['seen']})")


def cmd_wifi_find(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        res = client.call("mdns_resolve", {"name": ns.name, "timeout": ns.timeout})
    finally:
        if mode.startswith("sidecar"):
            client.close()
    if ns.json:
        out(res)
    elif res.get("ip"):
        print(f"{res['name']} is at ws://{res['ip']} (found via {res['via']})")
    else:
        raise SystemExit(
            f"mcuctl: nobody answered for {res['name']}. mDNS is best effort: from WSL "
            "it works only through the Windows sidecar, and some networks block it."
        )


def cmd_wifi_scan(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        res = client.call("ssdp_scan", {"timeout": ns.timeout})
    finally:
        if mode.startswith("sidecar"):
            client.close()
    if ns.json:
        out(res)
        return
    found = res.get("boards") or []
    if not found:
        raise SystemExit(
            "mcuctl: no board answered. A board in Home lists itself when Settings' "
            "Network folder switch is on and its WebREPL runs. From WSL it works only "
            "through the Windows sidecar, and some networks block multicast."
        )
    for b in found:
        print(f"{b['name']:<24} {b['device']}")


def cmd_wifi_password(ns: argparse.Namespace) -> None:
    import getpass

    target = ns.board
    for row in boards.listing():
        if target in (row["name"], row["uid"]):
            target = row["uid"]
            break
    if ns.forget:
        print("forgotten" if boards.forget_password(target) else "no password was saved")
        return
    kind = "BLE REPL" if ble.is_ble_device(target) else "WebREPL"
    password = ns.password or getpass.getpass(f"{kind} password for {ns.board}: ")
    try:
        key = boards.set_password(target, password)
    except (webrepl.WebReplAuthError, ble.BleAuthError) as e:
        raise SystemExit(f"mcuctl: {e}") from None
    print(f"saved for {key} in {boards._passwords_path()} (plaintext, mode 0600)")


def cmd_wifi_status(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        res = client.call("wifi_status")
        device = ns.device or ""
        boards.record_connect(device, res)
        out(res)
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_convert_secrets(ns: argparse.Namespace) -> None:
    """Write a settings.toml from a secrets.py. Runs here; no board involved.

    Prints key names, a count and the output path, never a value.
    """
    source = Path(ns.file)
    try:
        done = convert_secrets.convert_file(source, Path(ns.output) if ns.output else None)
    except convert_secrets.ConvertError as e:
        raise SystemExit(f"mcuctl: {e}") from None
    except Exception as e:
        # Not the exception's text: it could carry a line of the file.
        raise SystemExit(f"mcuctl: couldn't convert {source} ({type(e).__name__})") from None
    if done.added:
        print(f"Wrote {len(done.added)} key(s) to {done.path}: {', '.join(done.added)}")
    if done.same:
        print(f"Already in {done.path} with the same value: {', '.join(done.same)}")
    if not done.added:
        print(f"Nothing to add to {done.path}.")
    if done.skipped:
        print(
            f"Wi-Fi access reads settings.toml, and {source.name} is being retired. Copy the new file to the board "
            f"with mcuctl put. Keep {source.name} until you've dealt with the entries listed below."
        )
    else:
        print(
            f"Wi-Fi access reads settings.toml, and {source.name} is being retired. Copy the new file to the board "
            f"with mcuctl put; once the board has joined, you can delete {source.name} (mcuctl doesn't)."
        )
    if done.skipped:
        print("Not carried over (settings.toml holds strings and whole numbers):", file=sys.stderr)
        for name, why in done.skipped:
            print(f"  {name}: {why}", file=sys.stderr)
        raise SystemExit(
            f"mcuctl: {len(done.skipped)} entr{'y' if len(done.skipped) == 1 else 'ies'} "
            "couldn't be carried over; the rest was written."
        )


def cmd_wifi_access(ns: argparse.Namespace) -> None:
    """Enable/Disable Wi-Fi access: show the change to the board's files, ask, then write it."""
    action = ns.wifi_cmd
    client, mode = get_client()
    try:
        res = None
        if ns.device:
            res = connect_device(client, ns.device, ns.baud)
        password = None
        if action == "enable":
            password = getattr(ns, "password", None)
        plan = client.call("wifi_access_plan", {"action": action, "password": password})
        if plan.get("needs_password"):
            # The board has no WebREPL password file to keep, so one is needed.
            password = _wifi_password(ns, "Password for the board's remote access (4-9 characters): ")
            plan = client.call("wifi_access_plan", {"action": action, "password": password})
        if plan.get("problems"):
            raise SystemExit("mcuctl: " + " ".join(plan["problems"]))
        print(plan["diff"], end="")
        keeps_cfg = plan.get("keeps_webrepl_cfg")
        if keeps_cfg:
            print("Using your existing WebREPL config. To save its password, run mcuctl wifi password BOARD.")
        elif action == "enable":
            print("(passwords and the Wi-Fi name are hidden here; the board gets the real ones)")
        files = " and ".join(plan.get("paths") or [plan["path"]])
        if not ns.yes and not _confirm(f"Write this change to {files} on the board?"):
            raise SystemExit("mcuctl: nothing written")
        params = {
            "action": action,
            "password": password,
            "expect_sha256": plan.get("sha256"),
            "now": bool(ns.now),
        }
        if plan.get("needs_credentials"):
            # The computer has the CircuitPython drive mounted, so the board can't write
            # settings.toml itself: the Wi-Fi login comes from you.
            import getpass

            print(
                "The board's USB drive is mounted on this computer, so the board can't write "
                "settings.toml itself. Type the Wi-Fi login to put in it (nothing is printed or logged)."
            )
            ssid = getattr(ns, "ssid", None) or input("Wi-Fi name: ")
            params["credentials"] = {"ssid": ssid, "password": getpass.getpass("Wi-Fi password: ")}
        done = client.call("wifi_access_apply", params)
        board = done.get("board") or (res or {}).get("board") or {}
        if action == "enable" and password and not keeps_cfg and board.get("uid"):
            boards.set_password(board["uid"], password)
            boards.record_connect(ns.device or "", {"board": board})
        elif (
            action == "disable" and board.get("uid")
            and any(path.endswith(("/webrepl_cfg.py", "/settings.toml")) for path in plan["paths"])
            and boards.forget_password(board["uid"])
        ):
            # The password mcuctl saved at enable is no longer the board's.
            print("(forgot the saved WebREPL password for this board)", file=sys.stderr)
        out(done)
    finally:
        if mode.startswith("sidecar"):
            client.close()


# --- hold: one REPL kept open across commands ------------------------------


def _hold_out(ns: argparse.Namespace, res: dict[str, Any], text_key: str = "output") -> None:
    """JSON by default; --text prints just the answer. Not ok exits 2."""
    if getattr(ns, "text", False):
        if res.get("marked") is not None:
            print("\n".join(res["marked"]))
        else:
            print(res.get(text_key, ""), end="" if str(res.get(text_key, "")).endswith("\n") else "\n")
        if not res.get("ok", True):
            print(res.get("error", ""), file=sys.stderr)
    else:
        out(res)
    if not res.get("ok", True):
        raise SystemExit(2)


def _hold_code(ns: argparse.Namespace) -> str:
    if getattr(ns, "file", None):
        return Path(ns.file).read_text(encoding="utf-8")
    if ns.code is None:
        _die("give the code, or --file PATH")
    return ns.code


def cmd_hold_start(ns: argparse.Namespace) -> None:
    env: dict[str, str] = {}
    for item in ns.env or []:
        k, sep, v = item.partition("=")
        if not sep:
            _die(f"--env wants NAME=VALUE, got {item!r}")
        env[k] = v
    password = None
    if ns.device and webrepl.is_network_device(ns.device):
        password = boards.get_password(ns.device) or config.resolve("webreplPassword") or None
    out(
        hold.start(
            device=ns.device,
            spawn=ns.spawn,
            cwd=ns.cwd,
            env=env,
            name=ns.name,
            baud=ns.baud,
            password=password,
        )
    )


def cmd_hold_send(ns: argparse.Namespace) -> None:
    key = hold.resolve_key(ns.device)
    if ns.ctrl:
        data = bytes([ord(ns.ctrl.upper()) - 64])
    else:
        data = (ns.text_in or "").encode("utf-8") + (b"" if ns.no_enter else b"\r")
    out({"ok": True, "key": key, "sent": len(data), "offset": hold.write(key, data)})


def cmd_hold_ask(ns: argparse.Namespace) -> None:
    key = hold.resolve_key(ns.device)
    _hold_out(ns, hold.ask(key, _hold_code(ns), timeout=ns.timeout, marker=ns.marker))


def cmd_hold_exec(ns: argparse.Namespace) -> None:
    key = hold.resolve_key(ns.device)
    _hold_out(ns, hold.raw_exec(key, _hold_code(ns), timeout=ns.timeout))


def cmd_hold_read(ns: argparse.Namespace) -> None:
    key = hold.resolve_key(ns.device)
    _hold_out(ns, hold.read(key, since=ns.since, wait=ns.wait, until=ns.until), text_key="text")


def cmd_hold_interrupt(ns: argparse.Namespace) -> None:
    key = hold.resolve_key(ns.device)
    _hold_out(ns, hold.interrupt(key, timeout=ns.timeout))


def cmd_hold_stop(ns: argparse.Namespace) -> None:
    out(hold.stop(hold.resolve_key(ns.device)))


def cmd_hold_status(ns: argparse.Namespace) -> None:
    out(hold.status(hold.resolve_key(ns.device) if ns.device else None))


def cmd_umount(ns: argparse.Namespace) -> None:
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        out(client.call("umount"))
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_rpc(ns: argparse.Namespace) -> None:
    """Raw JSON-RPC: mcuctl rpc METHOD [JSON_PARAMS]"""
    params = json.loads(ns.params) if ns.params else {}
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        out(client.call(ns.method, params))
    finally:
        if mode.startswith("sidecar"):
            client.close()


def resolve_build_python() -> str:
    """The python that runs the firmware engine + make.

    The one running this CLI first: it is native wherever the CLI is (Linux on
    WSL), and it is the one mcuctl is installed in. A bare ``python3`` from PATH
    is usually the system's, which has no mcuctl in a venv or pipx install, so
    every ``firmware`` command died with "No module named mcuctl.firmware".
    """
    env = os.environ.get("MCUCTL_BUILD_PYTHON")
    if env:
        return env
    if sys.executable:
        return sys.executable
    import shutil

    for cand in ("python3", "python"):
        p = shutil.which(cand)
        if p:
            return p
    return "python3"


def _engine_argv(cmd: str, extra: list[str]) -> list[str]:
    return [resolve_build_python(), *FIRMWARE_ENGINE, cmd, *extra]


def _engine_json(cmd: str, extra: list[str]) -> Any:
    r = subprocess.run(_engine_argv(cmd, extra), capture_output=True, text=True)
    if r.returncode != 0 and not r.stdout.strip():
        _die(r.stderr.strip() or f"engine {cmd} failed")
    try:
        return json.loads(r.stdout)
    except Exception:
        _die(r.stderr.strip() or r.stdout.strip() or f"engine {cmd}: bad output")


def _engine_stream(cmd: str, extra: list[str]) -> dict:
    """Run a streaming engine command; log lines -> stderr, return final result."""
    proc = subprocess.Popen(
        _engine_argv(cmd, extra),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    result: dict = {}
    assert proc.stdout
    for line in proc.stdout:
        line = line.rstrip("\n")
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            print(line, file=sys.stderr)
            continue
        if msg.get("type") == "log":
            print(msg.get("line", ""), file=sys.stderr)
        elif msg.get("type") == "result":
            result = msg
    proc.wait()
    return result or {"ok": proc.returncode == 0, "returncode": proc.returncode}


def _workspace_hints() -> str:
    """The current directory and its parents: where a firmware build looks
    for an omnipython-builds checkout (or a micropython/ tree)."""
    cwd = Path.cwd().resolve()
    return os.pathsep.join(str(path) for path in (cwd, *cwd.parents))


def _resolve_mp(ns: argparse.Namespace) -> Optional[str]:
    if getattr(ns, "mp", None):
        return ns.mp
    info = _engine_json("discover", ["--workspace", _workspace_hints()])
    return info.get("micropython")


def _discovery_args(ns: argparse.Namespace) -> list[str]:
    """Where the engine looks for the checkout, and which interpreter's lists."""
    extra = ["--workspace", _workspace_hints()]
    if getattr(ns, "mp", None):
        extra += ["--mp", ns.mp]
    if getattr(ns, "build_system", None):
        extra += ["--build-system", ns.build_system]
    if getattr(ns, "interpreter", None):
        extra += ["--interpreter", ns.interpreter]
    return extra


def _sel_args(ns: argparse.Namespace) -> list[str]:
    args = _discovery_args(ns)
    for flag, attr in (("--port", "port"), ("--board", "board"), ("--variant", "variant"),
                       ("--out-dir", "out_dir")):
        if getattr(ns, attr, None):
            args += [flag, getattr(ns, attr)]
    return args


def build_args(ns: argparse.Namespace) -> list[str]:
    """Engine arguments for ``firmware build``: the target, then build_mp.py's options."""
    extra = _sel_args(ns)
    if getattr(ns, "modules", None):
        extra += ["--modules", ns.modules]
    if getattr(ns, "flash", None):
        extra += ["--flash", ns.flash]
    if getattr(ns, "no_autosize", False):
        extra.append("--no-autosize")
    if getattr(ns, "jobs", None):
        extra += ["--jobs", str(ns.jobs)]
    for a in getattr(ns, "make_arg", None) or []:
        extra.append(f"--make-arg={a}")
    if getattr(ns, "preset", None):
        extra += ["--preset", ns.preset]
    if getattr(ns, "clean", False):
        extra.append("--clean")
    return extra


def format_modules(info: dict) -> str:
    """The modules build_mp.py offers, as text: what --modules accepts."""
    if info.get("error"):
        return info["error"]
    lines = ["Modules (pass names to --modules, comma-separated):"]
    mods = info.get("modules") or []
    if not mods:
        lines.append("  none found")
    width = max([len(m["name"]) for m in mods] + [8])
    for m in mods:
        if m["name"] == "all":
            lines.append(f"  {'all':<{width}}  every module but the opt-in ones")
            continue
        kind = "C" if m.get("hasC") else "Python"
        notes = [n for n, on in (("opt-in", m.get("optIn")),
                                 ("fetched on first build", not m.get("present", True))) if on]
        tail = f"  ({', '.join(notes)})" if notes else ""
        lines.append(f"  {m['name']:<{width}}  {kind:<6}{tail}".rstrip())
    lines.append("")
    lines.append("A full path also works, for a module outside "
                 + ((info.get("roots") or ["modules/"])[0]) + ".")
    if info.get("buildSystem"):
        lines.append(f"Built by {Path(info['buildSystem']) / 'build_mp.py'}")
    return "\n".join(lines)


def format_tree(tree: dict, port: str, board: str, variant: str, interpreter: str = "") -> Optional[str]:
    """Ports, then a port's boards or variants. None once a target is chosen."""
    if tree.get("error"):
        return tree["error"]
    ports = tree.get("ports") or []
    interp = f" --interpreter {interpreter}" if interpreter and interpreter != "micropython" else ""
    if not port:
        where = tree.get("circuitpython") or tree.get("micropython") or tree.get("buildSystem")
        lines = [f"Ports in {where}:"]
        width = max([len(p["port"]) for p in ports] + [4])
        for p in ports:
            how = f"flash: {p['flasher']}" if p.get("flashable") else "build-only"
            lines.append(f"  {p['port']:<{width}}  {p['kind']:<8}  {how}")
        lines.append("")
        lines.append(f"Next: mcuctl firmware list{interp} --port PORT")
        return "\n".join(lines)
    node = next((p for p in ports if p["port"] == port), None)
    if node is None:
        return f"No port named {port}."
    if node["kind"] == "boards" and not board:
        lines = [f"{port} boards:"]
        width = max([len(b["board"]) for b in node["boards"]] + [5])
        for b in node["boards"]:
            vs = f"variants: {', '.join(b['variants'])}" if b.get("variants") else ""
            lines.append(f"  {b['board']:<{width}}  {vs}".rstrip())
        lines.append("")
        lines.append(f"Next: mcuctl firmware list{interp} --port {port} --board BOARD")
        return "\n".join(lines)
    if node["kind"] == "variants" and not variant:
        lines = [f"{port} variants (optional; leave out --variant for the port's default):"]
        for v in node["variants"]:
            lines.append(f"  {v}")
        lines.append("")
        lines.append(f"Next: mcuctl firmware list{interp} --port {port} --variant VARIANT")
        return "\n".join(lines)
    return None


# MicroPython's own USB CDC on a native-USB ESP32 (TinyUSB, Espressif's VID),
# and the ports the ROM shows in download mode: USB-Serial/JTAG on the S3 and
# later chips, USB-OTG on the S2. The CDC ignores DTR and RTS, so esptool's
# reset can't reach the ROM through it.
_ESP_TINYUSB_CDC = (0x303A, 0x4001)
_ESP_ROM_PORTS = {(0x303A, 0x1001), (0x303A, 0x0002)}
_ROM_PORT_WAIT_S = 20.0


def _usb_id(port: dict) -> tuple[Any, Any]:
    return port.get("vid"), port.get("pid")


def _chip_mac(serial: Any) -> str:
    """The MAC in a USB serial number, as 12 hex digits ("" when there is none).

    MicroPython's CDC reports it as ``C04E3003F6300000`` and the ROM as
    ``C0:4E:30:03:F6:30``; both start with the chip's MAC.
    """
    digits = re.sub(r"[^0-9A-Fa-f]", "", str(serial or "")).upper()
    return digits[:12] if len(digits) >= 12 else ""


def _wants_rom_port(ns: argparse.Namespace) -> bool:
    """True when this flash should first send the board to its ROM loader."""
    if getattr(ns, "port", "") != "esp32" or getattr(ns, "uf2", False):
        return False
    if (getattr(ns, "before", "") or "") == "no-reset":
        return False  # the caller says the board is already in its ROM
    device = ns.device or ""
    return "://" not in device


def _find_rom_port(ports: list[dict], mac: str, before: set[str]) -> Optional[str]:
    """The ROM download port for the chip with ``mac``.

    A port whose serial number carries no MAC (the S2's ROM) can only be
    told by being new.
    """
    for p in ports:
        if _usb_id(p) not in _ESP_ROM_PORTS:
            continue
        rom_mac = _chip_mac(p.get("serial_number"))
        if mac and rom_mac == mac:
            return p["device"]
        if not (mac and rom_mac) and p["device"] not in before:
            return p["device"]
    return None


def _enter_esp_rom(device: str, baud: int) -> str:
    """Return the port to flash: ``device``, or the ROM port it reboots onto.

    A board on a UART bridge, or already in its ROM, flashes where it is. One
    running MicroPython on its native USB is sent to its bootloader the way
    ``mcuctl bootloader`` does it, and then flashed on the ROM's own port,
    picked by the MAC in its USB serial number.
    """
    client, mode = get_client()
    try:
        ports = client.call("list_ports") or []
        cur = next((p for p in ports if p.get("device") == device), None)
        if cur is None or _usb_id(cur) != _ESP_TINYUSB_CDC:
            return device
        mac = _chip_mac(cur.get("serial_number"))
        before = {p.get("device") for p in ports}
        print(
            f"[mcuctl] {device} is MicroPython's native USB, which esptool can't "
            "reset: sending the board to its bootloader",
            file=sys.stderr,
        )
        ensure_device(client, device, baud)
        res = client.call("bootloader")
        if not res.get("ok"):
            _die(
                f"could not send {device} to its bootloader: {res.get('error')}. "
                "Hold BOOT while tapping RESET, then flash the port it comes back on."
            )
        deadline = time.monotonic() + _ROM_PORT_WAIT_S
        while time.monotonic() < deadline:
            time.sleep(0.7)
            rom = _find_rom_port(client.call("list_ports") or [], mac, before)
            if rom:
                print(f"[mcuctl] flashing on the ROM download port {rom}", file=sys.stderr)
                return rom
        _die(
            f"{device} went to its bootloader, but no ROM download port "
            f"appeared within {_ROM_PORT_WAIT_S:.0f} s. Hold BOOT "
            "while tapping RESET, then flash the port it comes back on."
        )
    finally:
        if mode.startswith("sidecar"):
            client.close()
    return device  # not reached: _die raises


def cmd_emu(ns: argparse.Namespace) -> None:
    """Manage ESP32 hardware emulator instances (``esp-emu`` + ``esp-emu-relay``)."""
    import webbrowser

    from . import emu_detect, emu_install, esp_emu

    sub = getattr(ns, "emu_cmd", "")
    extra = list(getattr(ns, "emu_extra", None) or [])
    if extra and extra[0] == "--":
        extra = extra[1:]

    if sub == "install":
        res = emu_install.ensure_installed(
            version=ns.version,
            relay_version=ns.relay_version,
            force=ns.force,
            include_wasm=ns.wasm,
            on_log=lambda m: print(f"mcuctl emu: {m}", file=sys.stderr),
        )
        out(res)
        return
    if sub == "status":
        out({**emu_install.status(), "instances": esp_emu.list_instances(include_stopped=True)})
        return
    if sub == "list":
        out({"instances": esp_emu.list_instances(include_stopped=ns.all)})
        return
    if sub == "inspect":
        det = emu_detect.inspect_firmware(
            Path(ns.firmware),
            chip_override=ns.chip,
            elf_override=Path(ns.elf) if ns.elf else None,
        )
        out(det.to_public_dict())
        return
    if sub == "help":
        exe = emu_install.find_esp_emu()
        if exe is None and emu_install.native_emu_supported():
            emu_install.ensure_installed(
                ["esp-emu"], on_log=lambda m: print(f"mcuctl emu: {m}", file=sys.stderr)
            )
            exe = emu_install.find_esp_emu()
        if exe is None:
            print(
                "Native esp-emu is not published for this platform; mcuctl uses esp-emu-wasm + esp-emu-relay.\n"
                "See https://github.com/espressif/esp-emulator/blob/main/docs/guides/CLI.md for options."
            )
            return
        r = subprocess.run([str(exe), "--help"])
        raise SystemExit(r.returncode)
    if sub == "start":
        st = esp_emu.start_instance(
            Path(ns.firmware),
            name=ns.name,
            engine=ns.engine,
            fresh=ns.fresh,
            ephemeral=ns.ephemeral,
            sd_dir=Path(ns.sd_dir) if ns.sd_dir else None,
            hosted_slave=Path(ns.hosted_slave) if ns.hosted_slave else None,
            auto_mirror=ns.mirror,
            extra_args=extra,
            on_log=lambda m: print(f"mcuctl emu: {m}", file=sys.stderr),
        )
        open_display = getattr(ns, "open_display", None)
        url = str(st.get("displayUrl") or "")
        # The WASM engine runs inside the display page: no page, no emulator.
        needs_page = st.get("engine") == "wasm"
        if url and (needs_page if open_display is None else open_display):
            needs_page = not webbrowser.open(url) and needs_page
        if url and needs_page:
            print(
                f"mcuctl emu: open {url} in a browser to run the emulator; it stops when the page closes",
                file=sys.stderr,
            )
        out(st)
        return
    if sub == "run":
        rc = esp_emu.run_foreground(
            Path(ns.firmware),
            name=ns.name,
            fresh=ns.fresh,
            ephemeral=ns.ephemeral,
            sd_dir=Path(ns.sd_dir) if ns.sd_dir else None,
            hosted_slave=Path(ns.hosted_slave) if ns.hosted_slave else None,
            extra_args=extra,
            on_log=lambda m: print(f"mcuctl emu: {m}", file=sys.stderr),
        )
        raise SystemExit(rc)
    if sub == "stop":
        out(esp_emu.stop_instance(ns.name, stop_all=ns.all))
        return
    if sub == "control":
        cmd_tokens = list(ns.command or []) + extra
        if not cmd_tokens:
            _die("emu control needs a command (e.g. `mcuctl emu control reset`)")
        out(esp_emu.control_instance(" ".join(cmd_tokens), name=ns.name))
        return
    if sub == "screen":
        out(esp_emu.capture_screenshot(Path(ns.out), name=ns.name))
        return
    _die(f"unknown emu subcommand: {sub!r}")


def cmd_firmware(ns: argparse.Namespace) -> None:
    sub = ns.fw_cmd
    if sub == "list":
        tree = _engine_json("tree", _discovery_args(ns))
        if getattr(ns, "json", False):
            out(tree)
            return
        interpreter = getattr(ns, "interpreter", None) or ""
        text = format_tree(tree, ns.port or "", ns.board or "", ns.variant or "", interpreter)
        if text is None:
            target = " ".join(
                f"--{k} {v}" for k, v in (("interpreter", interpreter if interpreter != "micropython" else ""),
                                          ("port", ns.port), ("board", ns.board),
                                          ("variant", ns.variant)) if v
            )
            flash = " --flash 16MB" if ns.port == "esp32" else ""
            text = (
                format_modules(_engine_json("modules", _discovery_args(ns)))
                + f"\n\nBuild: mcuctl firmware build {target}{flash} --modules A,B"
            )
            if flash and tree.get("flashSizes"):
                text += f"\n(--flash takes {', '.join(tree['flashSizes'])}; leave it out to keep the board's own)"
        print(text)
        if tree.get("error"):
            raise SystemExit(1)
        return
    if sub == "discover":
        out(_engine_json("discover", _discovery_args(ns)))
        return
    if sub in ("modules", "cmods"):
        info = _engine_json("modules", _discovery_args(ns))
        if sub == "cmods" or getattr(ns, "json", False):
            out(info)
        else:
            print(format_modules(info))
        if info.get("error"):
            raise SystemExit(1)
        return
    if sub == "artifact":
        out(_engine_json("artifact", _sel_args(ns)))
        return
    if sub == "ptable":
        extra = [ns.image]
        if getattr(ns, "compare", ""):
            extra += ["--compare", ns.compare]
        if getattr(ns, "device", ""):
            extra += ["--device", ns.device]
        if getattr(ns, "offset", ""):
            extra += ["--offset", ns.offset]
        out(_engine_json("ptable", extra))
        return
    if sub == "build":
        if not getattr(ns, "port", None):
            _die("firmware build needs --port (mcuctl firmware list shows the ports)")
        res = _engine_stream("build", build_args(ns))
        out(res)
        if not res.get("ok"):
            raise SystemExit(1)
        return
    if sub == "clean":
        res = _engine_stream("clean", _sel_args(ns))
        out(res)
        return
    if sub == "flash":
        if not ns.port:
            ns.port = infer_flash_port(ns.artifact)
            if not ns.port:
                _die(FLASH_PORT_ERROR, code=2)
            if ns.artifact.lower().endswith(".uf2"):
                ns.uf2 = True
        extra = _sel_args(ns)
        if ns.device:
            extra += ["--device", ns.device]
        if getattr(ns, "artifact", None):
            extra += ["--artifact", ns.artifact]
        if getattr(ns, "family", None):
            extra += ["--family", ns.family]
        if getattr(ns, "offset", None):
            extra += ["--offset", ns.offset]
        if getattr(ns, "erase", False):
            extra.append("--erase")
        if getattr(ns, "uf2", False):
            extra.append("--uf2")
        if getattr(ns, "uf2_timeout", 0):
            extra += ["--uf2-timeout", str(ns.uf2_timeout)]
        for name in ("before", "after"):
            if getattr(ns, name, ""):
                extra += [f"--{name}", getattr(ns, name)]
        if ns.device and _wants_rom_port(ns):
            rom = _enter_esp_rom(ns.device, ns.baud)
            extra[extra.index("--device") + 1] = rom
        res = _engine_stream("flash", extra)
        out(res)
        if not res.get("ok"):
            raise SystemExit(1)
        return
    if sub == "download-tree":
        extra = []
        if getattr(ns, "force", False):
            extra.append("--force")
        extra += ["--source", getattr(ns, "source", "omnipython")]
        if getattr(ns, "interpreter", ""):
            extra += ["--interpreter", ns.interpreter]
        out(_engine_json("download-tree", extra))
        return
    if sub == "download-list":
        extra = ["--board", ns.board]
        if getattr(ns, "variant", None):
            extra += ["--variant", ns.variant]
        if getattr(ns, "preview", False):
            extra.append("--preview")
        if getattr(ns, "force", False):
            extra.append("--force")
        extra += ["--source", getattr(ns, "source", "omnipython")]
        if getattr(ns, "interpreter", ""):
            extra += ["--interpreter", ns.interpreter]
        out(_engine_json("download-list", extra))
        return
    if sub == "download":
        extra = ["--board", ns.board]
        if getattr(ns, "variant", None):
            extra += ["--variant", ns.variant]
        if getattr(ns, "version", None):
            extra += ["--version", ns.version]
        if getattr(ns, "preview", False):
            extra.append("--preview")
        if getattr(ns, "nightly", False):
            extra.append("--nightly")
        if getattr(ns, "uf2", False):
            extra.append("--uf2")
        if getattr(ns, "force", False):
            extra.append("--force")
        extra += ["--source", getattr(ns, "source", "omnipython")]
        if getattr(ns, "interpreter", ""):
            extra += ["--interpreter", ns.interpreter]
        res = _engine_stream("download", extra)
        out(res)
        if not res.get("ok"):
            raise SystemExit(1)
        return
    if sub == "detect":
        extra = []
        mp = _resolve_mp(ns)
        if mp:
            extra += ["--mp", mp]
        extra += ["--device", ns.device]
        if getattr(ns, "baud", None):
            extra += ["--baud", str(ns.baud)]
        if getattr(ns, "mp_hints", None):
            extra += ["--mp-hints", ns.mp_hints]
        out(_engine_json("detect", extra))
        return
    if sub == "partitions":
        extra = [ns.part_action]
        mp = _resolve_mp(ns)
        if mp:
            extra += ["--mp", mp]
        if getattr(ns, "board", None):
            extra += ["--board", ns.board]
        if getattr(ns, "variant", None):
            extra += ["--variant", ns.variant]
        if ns.part_action == "set":
            if getattr(ns, "csv_file", None):
                extra += ["--csv-file", ns.csv_file]
            elif getattr(ns, "rows", None):
                extra += ["--rows", ns.rows]
            else:
                _die("partitions set requires --csv-file or --rows")
        elif ns.part_action == "split":
            if getattr(ns, "storage_bytes", None):
                extra += ["--storage-bytes", str(ns.storage_bytes)]
            if getattr(ns, "flash_bytes", None):
                extra += ["--flash-bytes", str(ns.flash_bytes)]
            if getattr(ns, "flash_mb", None):
                extra += ["--flash-mb", str(ns.flash_mb)]
        out(_engine_json("partitions", extra))
        return
    _die(f"unknown firmware command: {sub}")


def cmd_watch_repl(ns: argparse.Namespace) -> None:
    """Live-tail the board's own stdout without ever interrupting it (mcuctl#10).

    Unlike `get`/`exec`/`put`, this never enters raw REPL — no Ctrl-C is ever
    sent, so a running script keeps running. It only shows what the script
    itself prints; it cannot read an arbitrary board file (that fundamentally
    requires raw REPL). Ctrl-C here stops *watching*, not the board.
    """
    client, mode = get_client()
    try:
        ensure_device(client, ns.device, ns.baud)
        print(
            "watching board stdout (Ctrl-C stops watching, not the board) ...",
            file=sys.stderr,
        )

        def on_notify(method: str, params: dict) -> None:
            if method == "repl_data":
                b64 = params.get("data_b64")
                if b64:
                    sys.stdout.buffer.write(base64.b64decode(b64))
                    sys.stdout.buffer.flush()
            elif method == "repl_error":
                print(f"[repl_error] {params.get('message')}", file=sys.stderr)

        try:
            client.stream_repl(on_notify)
        except KeyboardInterrupt:
            pass
    finally:
        if mode.startswith("sidecar"):
            client.close()


def cmd_watch(ns: argparse.Namespace) -> None:
    path = Path(ns.file) if ns.file else (REPL_LOG if ns.repl else ACTIVITY_LOG)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    print(f"watching {path}", file=sys.stderr)
    with path.open("r", encoding="utf-8", errors="replace") as f:
        if not ns.from_start:
            f.seek(0, os.SEEK_END)
        while True:
            line = f.readline()
            if line:
                sys.stdout.write(line)
                sys.stdout.flush()
            else:
                time.sleep(0.25)


# `-d` finds a holder by the name it was started under, not by its device.
HOLD_NAME_NOTE = (
    "With -d, pass the name given to `hold start --name`: a holder started with a name "
    "is not found by its COM port or address."
)


def build_parser() -> argparse.ArgumentParser:
    device_opts = argparse.ArgumentParser(add_help=False)
    device_opts.add_argument(
        "--device",
        "-d",
        dest="device",
        default=None,
        help="Serial port (COM4, /dev/ttyACM0), WebREPL address (ws://HOST[:8266]) or "
        "bledev.repl board (ble://NAME); a ws:// device reads its password from "
        "MCUCTL_WEBREPL_PASSWORD or webreplPassword in ~/.mcuctl/config.json, a ble:// "
        "one from MCUCTL_BLE_PASSWORD or blePassword",
    )
    device_opts.add_argument("--baud", type=int, default=config.resolve("defaultBaud"))

    p = argparse.ArgumentParser(prog="mcuctl", description="mcuctl agent CLI (mpremote via sidecar)")
    p.add_argument("--version", action="version", version=f"mcuctl {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="RPC socket + session status").set_defaults(func=cmd_status)
    sub.add_parser("ports", parents=[device_opts], help="List serial ports").set_defaults(func=cmd_ports)

    c = sub.add_parser("connect", parents=[device_opts], help="Connect to device")
    c.add_argument(
        "device_pos", metavar="DEVICE", help="e.g. COM4, /dev/ttyACM0, ws://192.168.1.50:8266 or ble://rack"
    )
    c.set_defaults(func=cmd_connect)

    sub.add_parser("disconnect", parents=[device_opts], help="Disconnect").set_defaults(func=cmd_disconnect)
    sub.add_parser("resume", parents=[device_opts], help="Reconnect to last device").set_defaults(
        func=cmd_resume
    )

    ls = sub.add_parser("ls", parents=[device_opts], help="List board directory")
    ls.add_argument("path", nargs="?", default="/")
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(func=cmd_ls)

    tr = sub.add_parser("tree", parents=[device_opts], help="Tree board directory")
    tr.add_argument("path", nargs="?", default="/")
    tr.set_defaults(func=cmd_tree)

    put = sub.add_parser("put", parents=[device_opts], help="Upload local file to board")
    put.add_argument("local")
    put.add_argument("remote")
    put.add_argument(
        "-r",
        "--recursive",
        action="store_true",
        help="Copy a folder. A trailing slash (put -r lib/ /lib) copies LOCAL's contents "
        "into REMOTE, creating it if needed and updating files in place; files already "
        "on the board that LOCAL lacks are left alone. Without the slash it works like "
        "cp -r: if REMOTE is already a folder, LOCAL's folder goes inside it "
        "(put -r lib /lib, with /lib there, writes /lib/lib)",
    )
    put.add_argument(
        "--verify",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="SHA-256 verify after transfer (default: on; --no-verify to skip)",
    )
    put.add_argument(
        "--mpy",
        "--compile",
        dest="mpy",
        action="store_true",
        help="Compile .py to .mpy via mpy-cross before uploading (MicroPython only; "
        "boot.py/main.py are never compiled)",
    )
    put.set_defaults(func=cmd_put)

    get = sub.add_parser("get", parents=[device_opts], help="Download board file to local")
    get.add_argument("remote")
    get.add_argument("local")
    get.add_argument("-r", "--recursive", action="store_true", help="Copy a folder. REMOTE with a trailing slash (get -r /lib/ out) copies its "
        "contents into LOCAL; without it, if LOCAL is already a folder, REMOTE's folder goes inside it")
    get.add_argument(
        "--verify",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="SHA-256 verify after transfer (default: on; --no-verify to skip)",
    )
    get.set_defaults(func=cmd_get)

    cp = sub.add_parser(
        "cp",
        parents=[device_opts],
        help="Copy (use : prefix for board paths, e.g. ./a.py :/a.py)",
    )
    cp.add_argument("src")
    cp.add_argument("dest")
    cp.add_argument(
        "--verify",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="SHA-256 verify after transfer (default: on; --no-verify to skip)",
    )
    cp.add_argument(
        "--mpy",
        "--compile",
        dest="mpy",
        action="store_true",
        help="Compile .py to .mpy via mpy-cross on local->board copies (MicroPython "
        "only; boot.py/main.py are never compiled)",
    )
    cp.set_defaults(func=cmd_cp)

    hx = sub.add_parser("hash", parents=[device_opts], help="SHA-256 (or algo) of board file")
    hx.add_argument("path")
    hx.add_argument("--algo", default="sha256")
    hx.set_defaults(func=cmd_hash)

    ed = sub.add_parser("edit", parents=[device_opts], help="Edit board file with $EDITOR")
    ed.add_argument("path")
    ed.set_defaults(func=cmd_edit)

    mk = sub.add_parser("mkdir", parents=[device_opts], help="Create board directory")
    mk.add_argument("path")
    mk.set_defaults(func=cmd_mkdir)

    rm = sub.add_parser("rm", parents=[device_opts], help="Remove board file (or -r tree)")
    rm.add_argument("path")
    rm.add_argument("-r", "--recursive", action="store_true")
    rm.set_defaults(func=cmd_rm)

    touch = sub.add_parser("touch", parents=[device_opts], help="Create empty board file")
    touch.add_argument("path")
    touch.set_defaults(func=cmd_touch)

    ren = sub.add_parser("rename", parents=[device_opts], help="Rename board path")
    ren.add_argument("src")
    ren.add_argument("dest")
    ren.set_defaults(func=cmd_rename)

    ev = sub.add_parser("eval", parents=[device_opts], help="Eval expression on board")
    ev.add_argument("expr")
    ev.set_defaults(func=cmd_eval)

    ex = sub.add_parser("exec", parents=[device_opts], help="Exec code on board")
    ex.add_argument("code")
    ex.add_argument(
        "--no-follow",
        action="store_true",
        help="Do not wait for raw-REPL EOF (use for long-running / UI code)",
    )
    ex.add_argument(
        "--timeout",
        type=_follow_timeout_arg,
        metavar="SECONDS",
        help="How long the code may print nothing before mcuctl stops waiting (default 10); 0 waits until it ends",
    )
    ex.set_defaults(func=cmd_exec)

    run = sub.add_parser(
        "run",
        parents=[device_opts],
        help="Run local script on board (default: --no-follow)",
    )
    run.add_argument("file")
    run.add_argument(
        "--follow",
        action="store_true",
        help="Wait for the script to finish (default is no-follow for UI apps)",
    )
    run.add_argument(
        "--timeout",
        type=_follow_timeout_arg,
        metavar="SECONDS",
        help=(
            "With --follow, how long the script may print nothing before mcuctl "
            "stops waiting (default 10); 0 waits until the script ends"
        ),
    )
    run.set_defaults(func=cmd_run)

    pb = sub.add_parser(
        "probe",
        parents=[device_opts],
        help="Run a script, wait, and capture a result file in one shot",
    )
    pb.add_argument("file")
    pb.add_argument(
        "--reboot-first",
        action="store_true",
        help="Hard-reset and reconnect before running (clears stale module state; requires --device)",
    )
    pb.add_argument("--capture", metavar="PATH", help="Board file to read back after --wait")
    pb.add_argument(
        "--wait", type=float, default=0.0, metavar="SECONDS", help="Wait this long before capturing"
    )
    pb.set_defaults(func=cmd_probe)

    sub.add_parser(
        "interrupt",
        parents=[device_opts],
        help="Send Ctrl-C (interrupt running program; no reset)",
    ).set_defaults(func=cmd_interrupt)
    sub.add_parser(
        "soft-reset",
        parents=[device_opts],
        help="Soft reset (MP: skip main.py; CP: friendly↔raw, does not run code.py)",
    ).set_defaults(func=cmd_soft_reset)
    sub.add_parser(
        "soft-reboot",
        parents=[device_opts],
        help="Friendly Ctrl-D soft-reboot (runs main.py / code.py)",
    ).set_defaults(func=cmd_soft_reboot)
    hr = sub.add_parser(
        "hard-reset",
        parents=[device_opts],
        help="Hard reset; the board boots normally and runs main.py / code.py",
    )
    hr.add_argument(
        "--monitor",
        type=float,
        metavar="SECONDS",
        default=None,
        help="After the reset, wait for the same port to come back (native USB "
        "re-enumerates) and stream the boot read-only, as `monitor` does, for "
        "SECONDS. No REPL, no DTR/RTS, so main.py keeps running.",
    )
    hr.add_argument(
        "--log-path",
        help="With --monitor: append the raw console bytes here too",
    )
    hr.set_defaults(func=cmd_hard_reset)
    sub.add_parser("bootloader", parents=[device_opts], help="Enter bootloader").set_defaults(
        func=cmd_bootloader
    )

    ur = sub.add_parser(
        "usb-restart",
        help="Windows: restart a board's USB node (an ESP32 wedged by `bootloader`, a serial port that "
        "answers 'Incorrect function', a failed enumeration) without elevation",
    )
    ur.add_argument(
        "--instance",
        help="Device instance id from --list, e.g. 'USB\\VID_303A&PID_4003\\<serial>'",
    )
    ur.add_argument(
        "--list",
        action="store_true",
        help="List the attached USB devices the recovery accepts, with their instance ids",
    )
    ur.add_argument(
        "--all",
        action="store_true",
        help="With --list: include the devices it refuses (hubs, cameras, ...) and why",
    )
    ur.add_argument(
        "--status",
        action="store_true",
        help="Report whether the no-UAC recovery task is installed and would work; exit 1 if not",
    )
    ur.set_defaults(func=cmd_usb_restart)

    dtee = sub.add_parser(
        "debug-tee",
        help="Read-only monitor on a second COM (e.g. ESP native USB CDC)",
    )
    dtee.add_argument(
        "device_tee",
        nargs="?",
        help="Second serial device (required unless --stop)",
    )
    dtee.add_argument("--baud", type=int, default=config.resolve("defaultBaud"))
    dtee.add_argument("--log-path", help="Append raw bytes (default ~/.mcuctl/debug-tee.log)")
    dtee.add_argument("--stop", action="store_true", help="Stop an active debug tee")
    dtee.set_defaults(func=cmd_debug_tee)

    mon = sub.add_parser(
        "monitor",
        help="Read-only console capture on a COM, held open for --seconds "
        "(unlike debug-tee, does not die when the command returns)",
    )
    mon.add_argument(
        "device_mon",
        help="Serial device carrying the firmware console (e.g. COM4 or the "
        "native USB CDC debug port). Never enters REPL, never toggles DTR/RTS.",
    )
    mon.add_argument("--baud", type=int, default=config.resolve("defaultBaud"))
    mon.add_argument(
        "--seconds",
        type=float,
        default=None,
        help="Capture for this many seconds, then stop (default: until Ctrl-C)",
    )
    mon.add_argument(
        "--log-path",
        help="Append raw bytes here too (default: stdout only)",
    )
    mon.set_defaults(func=cmd_monitor)

    rtc = sub.add_parser("rtc", parents=[device_opts], help="Get or set RTC")
    rtc.add_argument("--set", action="store_true", help="Set RTC from the host clock, in UTC")
    rtc.set_defaults(func=cmd_rtc)

    sub.add_parser("df", parents=[device_opts], help="Disk free").set_defaults(func=cmd_df)

    cl = sub.add_parser(
        "clean",
        parents=[device_opts],
        help="Remove board debris (probe scratch files, .bak, __pycache__, ...)",
    )
    cl.add_argument("path", nargs="?", default="/")
    cl.add_argument(
        "--dry-run",
        action="store_true",
        help="List what would be removed without deleting anything",
    )
    cl.add_argument(
        "--pattern",
        action="append",
        help="Glob pattern to match (repeatable). Default: "
        + ", ".join(DEFAULT_CLEAN_PATTERNS),
    )
    cl.set_defaults(func=cmd_clean)

    mip = sub.add_parser("mip", parents=[device_opts], help="mip install package(s) (MicroPython)")
    mip.add_argument("packages", nargs="+")
    mip.add_argument(
        "--target",
        default="/lib",
        help="Board install directory (default: /lib)",
    )
    mip.add_argument("--no-mpy", action="store_true")
    mip.add_argument(
        "--index",
        default=None,
        help="Package index base URL (default: micropython.org/pi/v2)",
    )
    mip.set_defaults(func=cmd_mip)

    omip = sub.add_parser(
        "omip",
        parents=[device_opts],
        help="Install OmniPython packages and what they need, as omip does on the board (MicroPython and CircuitPython), or omip.py itself",
    )
    omip.add_argument("packages", nargs="*")
    omip.add_argument(
        "--self",
        dest="self_file",
        action="store_true",
        help="Copy omip.py to the board, so it can install for itself (MicroPython and CircuitPython)",
    )
    omip.add_argument(
        "--target",
        default="/lib",
        help="Board install directory (default: /lib)",
    )
    omip.add_argument("--no-mpy", action="store_true", help="Take .py source rather than the board's compiled .mpy files")
    omip.add_argument(
        "--force", action="store_true",
        help="Allow desktop-only packages and missing firmware features, and let named packages replace or shadow native modules",
    )
    omip.add_argument(
        "--index",
        default=None,
        help="Look for the packages on this index alone (default: the OmniPython index, then on CircuitPython "
        "Adafruit's bundle, then micropython-lib)",
    )
    omip.set_defaults(func=cmd_omip)

    circ = sub.add_parser(
        "circup",
        parents=[device_opts],
        help="circup install package(s) (prefers Web Workflow when Wi-Fi is up)",
    )
    circ.add_argument("packages", nargs="+")
    circ.add_argument("--target", default="/lib")
    circ.add_argument(
        "--py",
        action="store_true",
        help="Install .py sources instead of .mpy",
    )
    circ.add_argument("--host", help="Web Workflow host/IP (default: probe board Wi-Fi)")
    circ.add_argument(
        "--password",
        help="Web Workflow password (default: CIRCUITPY_WEB_API_PASSWORD / env)",
    )
    circ.add_argument(
        "--no-web",
        action="store_true",
        help="Skip Web Workflow; use USB staging/serial/MSC only",
    )
    circ.set_defaults(func=cmd_circup)

    srch = sub.add_parser(
        "search",
        help="Find a package in micropython-lib, the OmniPython index, or the CircuitPython bundles",
    )
    srch.add_argument("words", nargs="+", help="Words from the package's name or description")
    srch.add_argument(
        "--source",
        action="append",
        choices=package_search.SOURCE_KEYS,
        help="Search only this index (repeatable)",
    )
    srch.add_argument(
        "--interpreter",
        choices=["micropython", "circuitpython"],
        help="Only packages that install on this interpreter",
    )
    srch.add_argument("--limit", type=int, default=25, help="Results to show (default: 25)")
    srch.add_argument(
        "--refresh",
        action="store_true",
        help="Fetch the indexes again instead of using the cached copies",
    )
    srch.add_argument("--text", action="store_true", help="One line per result instead of JSON")
    srch.set_defaults(func=cmd_search)

    mnt = sub.add_parser("mount", parents=[device_opts], help="Mount local path on board (MicroPython)")
    mnt.add_argument("path")
    mnt.add_argument("--unsafe-links", action="store_true")
    mnt.set_defaults(func=cmd_mount)
    sub.add_parser("umount", parents=[device_opts], help="Umount local mount (MicroPython)").set_defaults(func=cmd_umount)

    cs = sub.add_parser(
        "convert-secrets",
        help="Write a settings.toml from a secrets.py (runs here, needs no board; never prints a value)",
    )
    cs.add_argument("file", help="the secrets.py to read (it is parsed, never run)")
    cs.add_argument(
        "-o",
        "--output",
        help="settings.toml to write (default: beside FILE). One that exists keeps what it has and gets only the missing keys",
    )
    cs.set_defaults(func=cmd_convert_secrets)

    wifi = sub.add_parser(
        "wifi",
        help="Reach boards over Wi-Fi: remembered boards, passwords, board setup, mDNS, SSDP",
    )
    wsub = wifi.add_subparsers(dest="wifi_cmd", required=True)
    wb = wsub.add_parser("boards", help="Boards remembered from serial connections")
    wb.add_argument("--json", action="store_true")
    wb.set_defaults(func=cmd_wifi_boards)
    wf = wsub.add_parser("find", help="Look up NAME.local by mDNS (best effort)")
    wf.add_argument("name", help="e.g. mpy-esp32p4 or mpy-esp32p4.local")
    wf.add_argument("--timeout", type=float, default=1.5)
    wf.add_argument("--json", action="store_true")
    wf.set_defaults(func=cmd_wifi_find)
    ws = wsub.add_parser("scan", help="List the boards on this network that answer over SSDP")
    ws.add_argument("--timeout", type=float, default=2.0)
    ws.add_argument("--json", action="store_true")
    ws.set_defaults(func=cmd_wifi_scan)
    wp = wsub.add_parser(
        "password",
        help="Save a board's WebREPL password in ~/.mcuctl/webrepl-passwords.json (plaintext, 0600)",
    )
    wp.add_argument("board", help="remembered name or uid, ws://HOST, or ble://NAME")
    wp.add_argument("--password", help="default: ask without echo")
    wp.add_argument("--forget", action="store_true")
    wp.set_defaults(func=cmd_wifi_password)
    ws = wsub.add_parser("status", parents=[device_opts], help="The board's uid, hostname and IP")
    ws.set_defaults(func=cmd_wifi_status)
    for name, text in (
        ("enable", "Set the board up for Wi-Fi access: boot.py and webrepl_cfg.py on MicroPython, settings.toml on CircuitPython (serial connection; shows the change first)"),
        ("disable", "Undo it: remove mcuctl's block and files, give the others back as they were (shows the change first)"),
    ):
        we = wsub.add_parser(name, parents=[device_opts], help=text)
        if name == "enable":
            we.add_argument("--ssid", help="CircuitPython with its USB drive mounted here: the Wi-Fi name (the password is asked for)")
            we.add_argument("--password", help="4-9 characters for WebREPL or the CircuitPython web workflow. Replaces an existing WebREPL config.")
        we.add_argument("--yes", action="store_true", help="Write without asking")
        we.add_argument(
            "--now",
            action="store_true",
            help="Also start (enable) or stop (disable) WebREPL now, without a reset",
        )
        we.set_defaults(func=cmd_wifi_access)

    hd = sub.add_parser(
        "hold",
        help="Keep one REPL open across commands: drive a running app, then let go",
        description="A holder owns one board's (or desktop interpreter's) connection and types "
        "into its friendly REPL. Nothing it does resets the board or enters the raw REPL, "
        "except `hold exec`. See docs/guides/drive-a-running-app.md.",
    )
    hsub = hd.add_subparsers(dest="hold_cmd", required=True)
    hs = hsub.add_parser("start", parents=[device_opts], help="Start a holder (-d DEVICE, or --spawn)")
    hs.add_argument("--spawn", help="Start a desktop interpreter on a pseudo terminal instead, "
                    "e.g. 'micropython -X heapsize=8M' or 'micropython.exe' (ConPTY)")
    hs.add_argument("--cwd", help="Working directory for --spawn")
    hs.add_argument("--env", action="append", metavar="NAME=VALUE", help="Environment for --spawn (repeatable)")
    hs.add_argument("--name", help="Name to address this holder by (default from the device or command)")
    hs.set_defaults(func=cmd_hold_start)
    hsend = hsub.add_parser("send", parents=[device_opts], help="Type a line (Enter added) and return at once")
    hsend.add_argument("text_in", nargs="?", metavar="TEXT")
    hsend.add_argument("--no-enter", action="store_true", help="Don't add Enter")
    hsend.add_argument("--ctrl", metavar="LETTER", help="Send one control character, e.g. --ctrl C")
    hsend.set_defaults(func=cmd_hold_send)
    for name, fn, text, default_t in (
        ("ask", cmd_hold_ask, "Type code and wait for the prompt; multi-line code goes in paste mode", 10.0),
        ("exec", cmd_hold_exec, "Run code through the raw REPL (Ctrl-A), then back to the friendly REPL", 30.0),
    ):
        ha = hsub.add_parser(name, parents=[device_opts], help=text, description=text + ". " + HOLD_NAME_NOTE)
        ha.add_argument("code", nargs="?")
        ha.add_argument("--file", help="Read the code from a file")
        ha.add_argument("--timeout", type=float, default=default_t)
        ha.add_argument("--text", action="store_true", help="Print only the answer, not JSON")
        if name == "ask":
            ha.add_argument("--marker", help="Also return the text after MARKER on each line that has it, e.g. '@@'")
        ha.set_defaults(func=fn)
    hr_ = hsub.add_parser("read", parents=[device_opts], help="What the device printed since the last read (or --since N)")
    hr_.add_argument("--since", type=int, help="Stream offset to read from (a `next` value)")
    hr_.add_argument("--wait", type=float, default=0.0, help="Wait up to this long for output (or for --until)")
    hr_.add_argument("--until", metavar="REGEX", help="Read up to the first line matching REGEX")
    hr_.add_argument("--text", action="store_true", help="Print only the text, not JSON")
    hr_.set_defaults(func=cmd_hold_read)
    hi = hsub.add_parser("interrupt", parents=[device_opts], help="Ctrl-C, and wait for the prompt")
    hi.add_argument("--timeout", type=float, default=5.0)
    hi.add_argument("--text", action="store_true")
    hi.set_defaults(func=cmd_hold_interrupt)
    hsub.add_parser("stop", parents=[device_opts], help="Let go of the device (the holder exits)").set_defaults(
        func=cmd_hold_stop
    )
    hsub.add_parser("status", parents=[device_opts], help="Holders, or one holder's state").set_defaults(
        func=cmd_hold_status
    )

    # The device options work before or after the subcommand: each subcommand
    # repeats them with no default, so a value given before it is kept.
    rom_dev = argparse.ArgumentParser(add_help=False)
    rom_dev.add_argument("--device", "-d", dest="device", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    rom_dev.add_argument("--baud", type=int, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    rom = sub.add_parser("romfs", parents=[device_opts], help="ROMFS query/build/deploy (MicroPython)")
    romsub = rom.add_subparsers(dest="romfs_cmd", required=True)
    rom_query = romsub.add_parser("query", parents=[rom_dev], help="Show the ROMFS partitions on the device")
    rom_query.set_defaults(path=None, output=None, partition=0, no_mpy=False)
    for name, what in (("build", "Build a .romfs image from a directory"), ("deploy", "Write a directory or .romfs image to the device")):
        rp = romsub.add_parser(name, parents=[rom_dev], help=what)
        if name == "deploy":
            source = rp.add_mutually_exclusive_group(required=True)
            source.add_argument("path", nargs="?", help="Source dir or .romfs image")
            source.add_argument(
                "--from-release", nargs="?", const="", metavar="VERSION",
                help="Deploy the OmniPython stock library from a release to partition 0 (MicroPython 1.29+)",
            )
            rp.add_argument("--preview", action="store_true", help="Select a pre-release when no version is named")
            rp.add_argument("--force", action="store_true", help="Refresh release information and download the image again")
        else:
            rp.add_argument("path", help="Source dir or .romfs image")
        rp.add_argument("-o", "--output", help="Output file for build" if name == "build" else argparse.SUPPRESS)
        rp.add_argument("--partition", type=int, default=0, help="ROMFS partition number (default: 0)")
        rp.add_argument("--no-mpy", action="store_true", help="Keep Python source when building from a directory")
    rom.set_defaults(func=cmd_romfs)

    rpc = sub.add_parser("rpc", parents=[device_opts], help="Raw RPC method")
    rpc.add_argument("method")
    rpc.add_argument("params", nargs="?", help='JSON object, e.g. {"path":"/"}')
    rpc.set_defaults(func=cmd_rpc)

    fw = sub.add_parser(
        "firmware",
        help="Build firmware with omnipython-builds' build_mp.py, download it, flash it (host-side)",
    )
    fwsub = fw.add_subparsers(dest="fw_cmd", required=True)

    fw_sel = argparse.ArgumentParser(add_help=False)
    fw_sel.add_argument("--mp", help="MicroPython tree path (auto-discovered if omitted)")
    fw_sel.add_argument("--build-system", dest="build_system", default="",
                        help="omnipython-builds checkout to build with (found from the "
                             "current folder, its parents, ~/omnipython-builds, or the "
                             "buildSystemPath setting if omitted)")
    fw_sel.add_argument("--interpreter", choices=["micropython", "circuitpython"], default="",
                        help="circuitpython: CircuitPython-compatible firmware, from "
                             "CircuitPython's own ports and boards (default micropython)")
    fw_sel.add_argument("--port", help="Port, e.g. esp32, unix, rp2 (circuitpython: espressif, raspberrypi, ...)")
    fw_sel.add_argument("--board", default="", help="Board name")
    fw_sel.add_argument("--variant", default="", help="Board or port variant")
    fw_sel.add_argument("--out-dir", dest="out_dir", default="",
                        help="Where builds go (build_mp.py's OUT_DIR; default: the checkout's builds/)")

    fwl = fwsub.add_parser(
        "list",
        parents=[fw_sel],
        help="build_mp.py's ports; with --port its boards or variants; then the modules",
    )
    fwl.add_argument("--json", action="store_true", help="The whole tree as JSON")
    fwl.set_defaults(func=cmd_firmware)
    fwm = fwsub.add_parser(
        "modules", parents=[fw_sel], help="Modules build_mp.py can compile in"
    )
    fwm.add_argument("--json", action="store_true", help="Machine-readable output")
    fwm.set_defaults(func=cmd_firmware)
    fwsub.add_parser("discover", parents=[fw_sel], help="Show resolved MP/IDF/emsdk paths").set_defaults(
        func=cmd_firmware
    )
    fwsub.add_parser("cmods", parents=[fw_sel], help="Old name for modules --json").set_defaults(
        func=cmd_firmware
    )
    fwsub.add_parser("artifact", parents=[fw_sel], help="Report built firmware for a selection").set_defaults(
        func=cmd_firmware
    )

    fwb = fwsub.add_parser(
        "build", parents=[fw_sel],
        help="Build firmware with build_mp.py (streams its log)",
        description="Runs omnipython-builds' build_mp.py with these choices. "
                    "mcuctl firmware list shows the ports, boards and variants it offers, "
                    "and mcuctl firmware modules the modules.",
    )
    fwb.add_argument("--modules", default="",
                     help='Modules to compile in, comma-separated: names from firmware modules, '
                          'full paths, or "all" (default: none)')
    fwb.add_argument("--flash", default="", help="esp32 flash size, e.g. 16MB (default: the board's own)")
    fwb.add_argument("--no-autosize", dest="no_autosize", action="store_true",
                     help="esp32/rp2: refuse instead of growing the app partition when the image doesn't fit")
    fwb.add_argument("--clean", action="store_true", help="Delete this target's build dir first")
    fwb.add_argument("--jobs", type=int, default=0, help="Parallel jobs (default: every core)")
    fwb.add_argument("--make-arg", dest="make_arg", action="append", default=[], metavar="ARG",
                     help="An argument for make, e.g. CIRCUITPY_ULAB=0 (repeatable)")
    fwb.add_argument("--preset", default="", help=argparse.SUPPRESS)  # gone; the engine says what replaces it
    fwb.set_defaults(func=cmd_firmware)

    fwsub.add_parser("clean", parents=[fw_sel], help="Delete a selection's build dir").set_defaults(
        func=cmd_firmware
    )

    fwp = fwsub.add_parser(
        "ptable", help="Print a firmware image's partition table; diff two, or a board's"
    )
    fwp.add_argument("image", help="Firmware .bin (firmware.bin or a whole-flash image)")
    fwp.add_argument("--compare", default="", help="Second image to diff against")
    fwp.add_argument("-d", "--device", default="", help="Also read and diff this board's table")
    fwp.add_argument("--offset", default="",
                     help="Where the image is written (default: from its header, else 0x0)")
    fwp.set_defaults(func=cmd_firmware)

    fwf = fwsub.add_parser(
        "flash", parents=[fw_sel, device_opts], help="Flash a built or downloaded artifact",
        description=FLASH_PORT_HELP,
    )
    fwf.add_argument("--artifact", help="Explicit firmware file (else last build)")
    fwf.add_argument("--family", default="", help="MCU family for flash offset (download mode)")
    fwf.add_argument("--offset", default="",
                     help="esp32 flash offset (default: the bootloader offset for the chip)")
    fwf.add_argument("--erase", action="store_true", help=FLASH_ERASE_HELP)
    fwf.add_argument("--uf2", action="store_true",
                     help="Copy a .uf2 to a bootloader volume instead of flashing over serial")
    fwf.add_argument("--uf2-timeout", dest="uf2_timeout", type=float, default=0.0,
                     help="Seconds to wait for the volume to unmount (default 30)")
    fwf.add_argument(
        "--before",
        default="",
        type=lambda s: str(s).replace("_", "-"),
        choices=["", "default-reset", "no-reset", "usb-reset"],
        help="esp32: esptool's reset before flashing (default default-reset; no-reset "
        "for a board already in its ROM loader)",
    )
    fwf.add_argument(
        "--after",
        default="",
        type=lambda s: str(s).replace("_", "-"),
        choices=["", "hard-reset", "soft-reset", "no-reset", "watchdog-reset"],
        help="esp32: esptool's reset after flashing (default hard-reset)",
    )
    fwf.set_defaults(func=cmd_firmware)

    fwdt = fwsub.add_parser(
        "download-tree", help="Firmware catalog (OmniPython's releases; --source micropython for micropython.org)"
    )
    fwdt.add_argument("--force", action="store_true", help="Refresh catalog cache")
    fwdt.add_argument(
        "--source",
        choices=("micropython", "omnipython"),
        default="omnipython",
        help="omnipython (default): OmniPython's own releases on GitHub (omnipython-builds). "
             "micropython: micropython.org's catalog.",
    )
    fwdt.add_argument(
        "--interpreter",
        choices=("micropython", "circuitpython"),
        default="",
        help="only the builds for this interpreter (OmniPython builds both)",
    )

    fwdt.set_defaults(func=cmd_firmware)

    fwdlist = fwsub.add_parser("download-list", help="List downloadable versions for a board")
    fwdlist.add_argument("--board", required=True, help=DOWNLOAD_BOARD_HELP)
    fwdlist.add_argument(
        "--variant",
        default="",
        help="MP board variant (e.g. C6_WIFI)",
    )
    fwdlist.add_argument("--preview", action="store_true", help="Probe board page for latest preview")
    fwdlist.add_argument("--force", action="store_true")
    fwdlist.add_argument(
        "--source",
        choices=("micropython", "omnipython"),
        default="omnipython",
        help="omnipython (default): OmniPython's own releases on GitHub (omnipython-builds). "
             "micropython: micropython.org's catalog.",
    )
    fwdlist.add_argument(
        "--interpreter",
        choices=("micropython", "circuitpython"),
        default="",
        help="only the builds for this interpreter (OmniPython builds both)",
    )

    fwdlist.set_defaults(func=cmd_firmware)

    fwdd = fwsub.add_parser("download", help="Download official firmware for a board")
    fwdd.add_argument("--board", required=True, help=DOWNLOAD_BOARD_HELP)
    fwdd.add_argument(
        "--variant",
        default="",
        help="MP board variant (e.g. C6_WIFI)",
    )
    fwdd.add_argument(
        "--version", default="",
        help=DOWNLOAD_VERSION_HELP,
    )
    fwdd.add_argument("--preview", action="store_true", help="Latest preview build")
    fwdd.add_argument("--nightly", action="store_true", help=NIGHTLY_HELP)
    fwdd.add_argument(
        "--uf2",
        action="store_true",
        help="Prefer .uf2 (default: .bin for esp32 serial, .uf2 for rp2/samd)",
    )
    fwdd.add_argument("--force", action="store_true",
                      help="Refresh the catalog cache and download the file again")
    fwdd.add_argument(
        "--source",
        choices=("micropython", "omnipython"),
        default="omnipython",
        help="omnipython (default): OmniPython's own releases on GitHub (omnipython-builds). "
             "micropython: micropython.org's catalog.",
    )
    fwdd.add_argument(
        "--interpreter",
        choices=("micropython", "circuitpython"),
        default="",
        help="only the builds for this interpreter (OmniPython builds both)",
    )
    fwdd.set_defaults(func=cmd_firmware)

    fwd = fwsub.add_parser("detect", parents=[fw_sel, device_opts],
                           help="esptool-first chip/flash/security probe")
    fwd.add_argument("--mp-hints", dest="mp_hints",
                     help="JSON of MicroPython interpreter hints (optional)")
    fwd.set_defaults(func=cmd_firmware)

    fwp = fwsub.add_parser("partitions", parents=[fw_sel], help="esp32 partition override")
    fwp.add_argument("part_action", choices=["get", "set", "reset", "candidates", "split"])
    fwp.add_argument("--rows", help="JSON array of partition rows (set)")
    fwp.add_argument("--csv-file", dest="csv_file", help="CSV file to import (set)")
    fwp.add_argument("--storage-bytes", dest="storage_bytes", type=int,
                     help="storage partition size in bytes (split)")
    fwp.add_argument("--flash-bytes", dest="flash_bytes", type=int,
                     help="total flash in bytes (split)")
    fwp.add_argument("--flash-mb", dest="flash_mb", type=int,
                     help="flash size in MB for the sdkconfig fragment (split)")
    fwp.set_defaults(func=cmd_firmware)

    w = sub.add_parser("watch", help="Tail activity or REPL log")
    w.add_argument("--repl", action="store_true", help="Watch REPL log instead of activity")
    w.add_argument("--file", help="Custom log path")
    w.add_argument("--from-start", action="store_true")
    w.set_defaults(func=cmd_watch)

    em = sub.add_parser(
        "emu",
        allow_abbrev=False,
        help="Run and manage ESP32 hardware emulators (esp-emu + esp-emu-relay)",
        description=(
            "Auto-installs esp-emu / esp-emu-relay / WASM parts, autodetects chip, "
            "flash layout, ELF, PSRAM, camera and peripherals from a firmware .bin, "
            "and passes additional esp-emu options on. The WebAssembly engine, which runs "
            "on Windows and Intel Macs, takes only some of them and refuses the rest. "
            "Run `mcuctl emu help` to see every esp-emu option."
        ),
    )
    emsub = em.add_subparsers(dest="emu_cmd", required=True)

    emi = emsub.add_parser("install", help="Download and verify esp-emu, relay, WASM and virtual parts")
    emi.add_argument("--version", default="", help="Pin esp-emu release version (default: latest)")
    emi.add_argument("--relay-version", dest="relay_version", default="", help="Pin esp-emu-relay version")
    emi.add_argument("--wasm", action="store_true", help="Also install WASM bundle on native platforms")
    emi.add_argument("--force", action="store_true", help="Re-download even if already installed")
    emi.set_defaults(func=cmd_emu)

    emsub.add_parser("status", help="Show installed emulator components and instances").set_defaults(
        func=cmd_emu
    )

    eml = emsub.add_parser("list", help="List running ESP32 emulator instances")
    eml.add_argument("--all", action="store_true", help="Include stopped instances")
    eml.set_defaults(func=cmd_emu)

    emx = emsub.add_parser("inspect", help="Inspect a firmware .bin and print autodetected settings")
    emx.add_argument("firmware", help="Path to ESP32 firmware .bin")
    emx.add_argument("--chip", default="", help="Override detected chip family")
    emx.add_argument("--elf", default="", help="Override sibling .elf path")
    emx.set_defaults(func=cmd_emu)

    ems = emsub.add_parser(
        "start",
        allow_abbrev=False,
        help="Start a background ESP32 emulator (passes esp-emu flags on; the WASM engine takes only some)",
    )
    ems.add_argument("firmware", help="Path to ESP32 firmware .bin (never modified in place)")
    ems.add_argument("--name", default="default", help="Instance name (reached as emu://<name>)")
    ems.add_argument("--fresh", action="store_true", help="Reset working flash copy from source .bin")
    ems.add_argument("--ephemeral", action="store_true", help="Do not persist flash/NVS via --save-state")
    ems.add_argument("--engine", choices=("auto", "native", "wasm"), default="auto", help="Execution engine")
    ems.add_argument("--sd-dir", dest="sd_dir", default="", help="Pack a directory into a FAT32 SD card image")
    ems.add_argument("--hosted-slave", dest="hosted_slave", default="", help="ESP32-C6/C5 ESP-Hosted slave .bin for P4")
    ems.add_argument("--mirror", action="store_true", help="Mirror the display over HTTP after boot")
    ems.add_argument(
        "--open",
        dest="open_display",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Open the live display page in a browser (default with the WASM engine, which runs in that page)",
    )
    ems.set_defaults(func=cmd_emu)

    emr = emsub.add_parser(
        "run",
        allow_abbrev=False,
        help="Run esp-emu attached to this terminal (passes all extra flags to esp-emu)",
    )
    emr.add_argument("firmware", help="Path to ESP32 firmware .bin (never modified in place)")
    emr.add_argument("--name", default="default", help="Instance name for persistent working flash")
    emr.add_argument("--fresh", action="store_true", help="Reset working flash copy from source .bin")
    emr.add_argument("--ephemeral", action="store_true", help="Do not persist flash/NVS via --save-state")
    emr.add_argument("--sd-dir", dest="sd_dir", default="", help="Pack a directory into a FAT32 SD card image")
    emr.add_argument("--hosted-slave", dest="hosted_slave", default="", help="ESP32-C6/C5 ESP-Hosted slave .bin for P4")
    emr.set_defaults(func=cmd_emu)

    emstop = emsub.add_parser("stop", help="Stop a running ESP32 emulator instance")
    emstop.add_argument("name", nargs="?", default="", help="Instance name (default: sole/default running)")
    emstop.add_argument("--all", action="store_true", help="Stop all running instances")
    emstop.set_defaults(func=cmd_emu)

    emctl = emsub.add_parser(
        "control",
        allow_abbrev=False,
        help="Send a command over esp-emu's --control-tcp channel",
    )
    emctl.add_argument("--name", default="", help="Instance name (default: sole/default running)")
    emctl.add_argument("command", nargs="*", help="Control command (e.g. reset, erase-flash, part list)")
    emctl.set_defaults(func=cmd_emu)

    emscr = emsub.add_parser("screen", help="Capture the emulator's current display to a PNG file")
    emscr.add_argument("out", help="Output PNG path")
    emscr.add_argument("--name", default="", help="Instance name (default: sole/default running)")
    emscr.set_defaults(func=cmd_emu)

    emsub.add_parser("help", help="Show esp-emu's full upstream --help options").set_defaults(func=cmd_emu)

    wr = sub.add_parser(
        "watch-repl",
        parents=[device_opts],
        help="Non-interrupting live tail of the board's own stdout (never sends Ctrl-C)",
    )
    wr.set_defaults(func=cmd_watch_repl)

    return p


_EMU_SUBCOMMANDS = frozenset(
    {"install", "status", "list", "inspect", "start", "run", "stop", "control", "screen", "help"}
)


def _normalize_emu_argv(raw_argv: list[str]) -> tuple[list[str], bool]:
    """Allow ``mcuctl emu <fw.bin> ...`` shorthand and pass-through flags for ``start``/``run``/``control``."""
    args = list(raw_argv)
    # Find the top-level subcommand index (skipping global flags like --json/--text).
    idx = 0
    while idx < len(args) and args[idx].startswith("-"):
        idx += 1
    if idx >= len(args) or args[idx] != "emu":
        return args, False
    if idx + 1 < len(args):
        nxt = args[idx + 1]
        if not nxt.startswith("-") and nxt not in _EMU_SUBCOMMANDS:
            args.insert(idx + 1, "start")
        sub = args[idx + 1]
        if sub in ("start", "run", "control"):
            return args, True
    return args, False


def main(argv: Optional[list[str]] = None) -> None:
    from .config import adopt_legacy_state_dir

    adopt_legacy_state_dir()
    adopt_legacy_state_dir(HOME_MCUCTL.parent)
    parser = build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    norm_argv, allow_passthrough = _normalize_emu_argv(raw_argv)
    if allow_passthrough:
        ns, extra = parser.parse_known_args(norm_argv)
        ns.emu_extra = extra
    else:
        ns = parser.parse_args(norm_argv)
        ns.emu_extra = []
    if getattr(ns, "cmd", None) == "connect":
        ns.device = ns.device_pos
    elif not hasattr(ns, "device"):
        ns.device = None
    global _device_hint
    _device_hint = ns.device
    if not hasattr(ns, "baud"):
        ns.baud = 115200
    try:
        if ns.cmd not in ("hold", "ports", "status") and getattr(ns, "device", None):
            pid = hold.held_by(ns.device)
            if pid:
                raise RuntimeError(
                    f"{ns.device} is held by `mcuctl hold` (pid {pid}). Talk to it with "
                    f"`mcuctl hold ask`/`exec`, or let go first with `mcuctl hold stop -d {ns.device}`"
                )
        ns.func(ns)
    except BrokenPipeError:
        pass
    except SystemExit:
        raise
    except Exception as e:
        _emit_error_envelope(e)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
