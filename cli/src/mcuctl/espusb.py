# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""No-UAC recovery for a board wedged on its own USB: an ESP32 on its native
USB, or a USB-serial port that answers "Incorrect function" (mcuctl#31).

Which devices count as boards is decided on Windows, from what the device
presents, by ``tools/windows/usb-board-rule.ps1``: a serial port (CDC, CH340/
CH343, CP210x, FTDI, Prolific), a failed enumeration, or a bootloader from a
known board maker. Hubs, disks, sound cards, cameras, input devices and phones
are refused. A board bought next year needs no change here.

An ESP32-S3 whose only serial line is its native USB -- the LilyGO T-Embed --
cannot be reset by the host: DTR and RTS go nowhere, so `mcuctl bootloader` asks
the *firmware* to delete its USB PHY and reboot. Windows is often left serving
the node the chip no longer presents, and every open fails until that node is
re-enumerated. Re-enumerating it needs elevation, which an unattended session
has nobody to grant.

The way through is a scheduled task, ``mcuctl-restart-esp-usb``, registered once
with elevation and started on demand by any account. This module is the
unprivileged half: it finds the instance id, leaves it in the request file the
task's script reads, starts the task, and reports what came back.

**Check before you plan around it.** The task registered on a machine may not
be the task this repo ships. The first one on this bench ran
``Get-PnpDevice | Restart-PnpDevice``, and there is no ``Restart-PnpDevice`` in
Windows PowerShell -- so it failed on every device, reported LastTaskResult 1,
and was indistinguishable from a board that refused to come back. That cost a
night's unattended flashing. `task_state` exists so a caller can tell
"the recovery is not installed" from "the board did not make it", and
`recovery_available` is the one-line question to ask first.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

TASK_NAME = "mcuctl-restart-esp-usb"

#: The one shape a request may take: the parent node of a USB device, nothing
#: more. Anchored at both ends, so a trailing ``; calc`` or a second path
#: component cannot ride along, and the ``\\`` after the product id rejects
#: ``&MI_00`` children -- restarting the parent brings its interfaces with it.
#: The serial may contain colons because a chip in ROM download mode has no USB
#: serial number, so Windows uses its MAC address
#: (``USB\VID_303A&PID_0009\48:27:E2:E9:B0:10``). This is only the shape: the
#: task's PowerShell side applies the same shape independently and then judges
#: whether the device is a board, which needs the live device and so happens
#: only there. This copy is here so a bad id is refused before it is written down.
INSTANCE_ID_RE = re.compile(r"^USB\\VID_[0-9A-Fa-f]{4}&PID_[0-9A-Fa-f]{4}\\[0-9A-Za-z&_.:\-]+$")

MAX_REQUEST_CHARS = 200
_TASK_WAIT_SECS = 45.0
#: How long a caller waits for another's restart to finish before giving up.
_LOCK_WAIT_SECS = 180.0
#: A lock older than this was left by a caller that died holding it: a restart
#: holds it for at most _TASK_WAIT_SECS and a few PowerShell calls.
_LOCK_STALE_SECS = 120.0
#: The first line of each run in the task's transcript.
_RUN_START = "--- restart-esp-usb starting"


class RecoveryError(RuntimeError):
    """The recovery could not be driven -- not the same as the board failing."""


# --------------------------------------------------------------- powershell

def _powershell() -> str:
    exe = shutil.which("powershell.exe") or shutil.which("powershell")
    if not exe:
        raise RecoveryError(
            "powershell.exe is not on PATH. This recovery is Windows-only; from WSL it "
            "reaches Windows through interop, which needs /mnt/c/.../powershell.exe visible."
        )
    return exe


def _ps(script: str, timeout: float = 60.0) -> str:
    """Run a fixed PowerShell snippet. Never interpolate caller data in here."""
    proc = subprocess.run(
        [_powershell(), "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0 and not proc.stdout.strip():
        raise RecoveryError(f"powershell failed: {proc.stderr.strip() or proc.returncode}")
    return proc.stdout


def _win_to_local(win_path: str) -> Path:
    """Translate a Windows path to whatever this interpreter can open."""
    win_path = win_path.strip()
    if sys.platform == "win32":
        return Path(win_path)
    wslpath = shutil.which("wslpath")
    if not wslpath:
        raise RecoveryError(f"cannot translate {win_path!r} without wslpath")
    proc = subprocess.run([wslpath, "-u", win_path], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RecoveryError(f"wslpath could not translate {win_path!r}: {proc.stderr.strip()}")
    return Path(proc.stdout.strip())


def _known_folder(var: str) -> str:
    out = _ps(f"[Console]::Out.Write($env:{var})").strip()
    if not out:
        raise RecoveryError(f"Windows did not report %{var}%")
    return out


def request_path() -> Path:
    """Where an unprivileged caller leaves the instance id. Data, never code."""
    return _win_to_local(_known_folder("ProgramData")) / "mcuctl" / "restart-esp-usb.target"


def log_path() -> Path:
    """The task's transcript. Written by SYSTEM, readable here, not writable here."""
    return _win_to_local(_known_folder("ProgramFiles")) / "mcuctl" / "restart-esp-usb.log"


def lock_path() -> Path:
    """Held by the one caller driving the task, beside the request file.

    There is one request file and one task, so two callers at once would
    overwrite each other's request, and each would read the other's run as
    its own (mcuctl#323). A file created exclusively works the same from
    Windows Python and from WSL, where an flock on ``/mnt/c`` would not.
    """
    return request_path().with_name("restart-esp-usb.lock")


@contextmanager
def _one_at_a_time(path: Path, wait: float = _LOCK_WAIT_SECS) -> Iterator[None]:
    """Hold ``path`` while this caller drives the task, waiting for any other caller first."""
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + wait
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                age = time.time() - path.stat().st_mtime
            except FileNotFoundError:
                continue
            if age > _LOCK_STALE_SECS:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                continue
            if time.monotonic() > deadline:
                raise RecoveryError(
                    f"another usb-restart has held {path} for {age:.0f}s. Wait for it and run this again, "
                    f"or delete the file if no usb-restart is running."
                ) from None
            time.sleep(0.25)
            continue
        except OSError as exc:
            raise RecoveryError(f"could not create the lock file {path}: {exc}") from exc
        break
    try:
        os.write(fd, f"{os.getpid()}\n".encode())
        os.close(fd)
        yield
    finally:
        try:
            path.unlink()
        except OSError:
            pass


def _log_size() -> int:
    try:
        return log_path().stat().st_size
    except (OSError, RecoveryError):
        return 0


def _runs_since(offset: int) -> list[list[str]]:
    """The task's runs written to its transcript after byte ``offset``, each as its lines."""
    try:
        with open(log_path(), "rb") as f:
            if f.seek(0, 2) < offset:
                offset = 0  # the transcript was started again
            f.seek(offset)
            text = f.read().decode("utf-8", errors="replace")
    except (OSError, RecoveryError):
        return []
    runs: list[list[str]] = []
    for line in text.splitlines():
        if _RUN_START in line or not runs:
            runs.append([])
        runs[-1].append(line)
    return runs


def _names(run: list[str], instance_id: str) -> bool:
    """Whether ``run`` was a run for ``instance_id``: its ``target`` line names it."""
    want = f"target {instance_id}".lower()
    return any(line.lower().endswith(want) for line in run)


# ------------------------------------------------------------------ devices

def _rule_text() -> str:
    """The board rule, as installed if it is, else the checkout's copy.

    Read here and handed to PowerShell as text, so listing needs neither
    elevation nor an execution policy, and works before the task is installed.
    """
    installed = _win_to_local(_known_folder("ProgramFiles")) / "mcuctl" / "usb-board-rule.ps1"
    for candidate in (installed, Path(__file__).resolve().parents[3] / "tools" / "windows" / "usb-board-rule.ps1"):
        try:
            if candidate.is_file():
                return candidate.read_text(encoding="utf-8-sig")
        except OSError:
            continue
    raise RecoveryError(
        "usb-board-rule.ps1 is neither installed nor beside this checkout. "
        "Run tools/windows/install-restart-esp-usb-task.ps1 from an administrator PowerShell."
    )


def rule_installed() -> bool:
    """Is the board rule beside the installed script? Without it the script exits 1."""
    return (_win_to_local(_known_folder("ProgramFiles")) / "mcuctl" / "usb-board-rule.ps1").is_file()


def usb_devices(include_refused: bool = False) -> list[dict[str, Any]]:
    """Every attached USB parent node with the rule's verdict.

    By default only the ones the rule calls boards, which are the ids the
    recovery will accept. ``include_refused`` adds hubs, cameras and the rest,
    each with the reason, so a refusal can be read rather than guessed at.
    """
    out = _ps(_rule_text() + "\nGet-UsbBoardList", timeout=120.0)
    devices = []
    for line in out.splitlines():
        parts = line.strip().split("|", 4)
        if len(parts) != 5 or not parts[0].startswith("USB\\"):
            continue
        allowed = parts[1] == "True"
        if allowed or include_refused:
            devices.append(
                {"instanceId": parts[0], "board": allowed, "why": parts[2], "status": parts[3], "name": parts[4]}
            )
    return devices


restartable_devices = usb_devices


def validate_instance_id(instance_id: str) -> str:
    """Return *instance_id* if it is one we will ever write down, else raise."""
    if not isinstance(instance_id, str) or not instance_id.strip():
        raise ValueError("no instance id given")
    candidate = instance_id.strip()
    if len(candidate) > MAX_REQUEST_CHARS:
        raise ValueError(f"instance id is {len(candidate)} chars, limit is {MAX_REQUEST_CHARS}")
    if not INSTANCE_ID_RE.match(candidate):
        raise ValueError(
            f"{instance_id!r} is not a USB instance id. Expected the parent node of a device, e.g. "
            f"'USB\\VID_303A&PID_4003\\3485186BFCAC0000' or 'USB\\VID_1A86&PID_55D3\\5ABA052144' -- "
            f"not an &MI_ child, nothing appended. "
            f"`mcuctl usb-restart --list` prints the attached ones."
        )
    return candidate


# --------------------------------------------------------------- the task

def task_state() -> dict[str, Any]:
    """What the registered task would actually do, and how it last went."""
    out = _ps(
        f"$t = Get-ScheduledTask -TaskName '{TASK_NAME}' -ErrorAction SilentlyContinue; "
        "if (-not $t) { 'installed|no' } else { "
        "  'installed|yes'; "
        "  'execute|'   + $t.Actions[0].Execute; "
        "  'arguments|' + ($t.Actions[0].Arguments -replace '[\\r\\n]+', ' '); "
        "  'user|'      + $t.Principal.UserId; "
        "  'runlevel|'  + $t.Principal.RunLevel; "
        f"  $i = Get-ScheduledTaskInfo -TaskName '{TASK_NAME}'; "
        "  'lastResult|' + $i.LastTaskResult; "
        "  'lastRun|'    + $i.LastRunTime; "
        "  'state|'      + $t.State }"
    )
    fields: dict[str, str] = {}
    for line in out.splitlines():
        key, _, value = line.strip().partition("|")
        if key:
            fields[key] = value

    state: dict[str, Any] = {
        "taskName": TASK_NAME,
        "installed": fields.get("installed") == "yes",
        "action": None,
        "runsAs": fields.get("user"),
        "runLevel": fields.get("runlevel"),
        "lastResult": None,
        "lastRun": fields.get("lastRun") or None,
        "usable": False,
        "reason": "",
    }
    if fields.get("lastResult", "").strip().lstrip("-").isdigit():
        state["lastResult"] = int(fields["lastResult"])

    if not state["installed"]:
        state["reason"] = (
            f"no scheduled task named {TASK_NAME}. Nothing can recover a wedged ESP32 USB "
            f"node without elevation until an administrator runs "
            f"tools/windows/install-restart-esp-usb-task.ps1."
        )
        return state

    arguments = fields.get("arguments", "")
    state["action"] = f"{fields.get('execute', '')} {arguments}".strip()

    if "Restart-PnpDevice" in arguments:
        state["reason"] = (
            "the registered task calls Restart-PnpDevice, which does not exist in Windows "
            "PowerShell's PnpDevice module -- it fails on every device and reports "
            "LastTaskResult 1, which looks exactly like a board that refused to come back "
            "(mcuctl#31). Re-register it with tools/windows/install-restart-esp-usb-task.ps1 "
            "from an administrator PowerShell."
        )
    elif "restart-esp-usb.ps1" not in arguments:
        state["reason"] = (
            "the registered task does not run restart-esp-usb.ps1, so mcuctl cannot say what "
            f"it would do. Its action is: {state['action']}"
        )
    elif (state["runsAs"] or "").upper() not in ("SYSTEM", "NT AUTHORITY\\SYSTEM"):
        state["reason"] = (
            f"the task runs as {state['runsAs']}, not SYSTEM, so pnputil /restart-device "
            f"inside it will fail with Access is denied."
        )
    else:
        state["usable"] = True
        state["reason"] = "ready"
    return state


def recovery_available() -> tuple[bool, str]:
    """Ask before planning around it: is the no-prompt recovery really there?"""
    try:
        state = task_state()
    except RecoveryError as exc:
        return False, str(exc)
    return bool(state["usable"]), state["reason"]


def _task_is_running() -> bool:
    out = _ps(f"(Get-ScheduledTask -TaskName '{TASK_NAME}').State")
    return out.strip().lower() == "running"


def restart_device(instance_id: str, wait: float = _TASK_WAIT_SECS) -> dict[str, Any]:
    """Restart one board's USB node through the task. No elevation here.

    Returns the task's exit code and its transcript of this call's run. The
    exit codes are the script's: 0 restarted, 2 no request, 3 request
    refused, 4 no such device attached, 5 the restart itself failed, 6 the
    restart was accepted and the node came back not OK.

    One caller drives the task at a time, so a call made while another runs
    waits its turn, and its result is the run that named its own device.
    """
    target = validate_instance_id(instance_id)

    available, reason = recovery_available()
    if not available:
        raise RecoveryError(reason)

    request = request_path()
    with _one_at_a_time(lock_path()):
        # A caller from before the lock may still have the task running.
        deadline = time.monotonic() + wait
        while _task_is_running():
            if time.monotonic() > deadline:
                raise RecoveryError(f"{TASK_NAME} was already running, and still was after {wait:.0f}s.")
            time.sleep(0.5)
        offset = _log_size()
        try:
            request.parent.mkdir(parents=True, exist_ok=True)
            # The id goes into a file and nowhere else. It is never spliced into a
            # command line, here or on the PowerShell side.
            request.write_text(target + "\n", encoding="utf-8")
        except OSError as exc:
            raise RecoveryError(f"could not write the request file {request}: {exc}") from exc

        _ps(f"Start-ScheduledTask -TaskName '{TASK_NAME}'")

        # The task may not show as running yet when first asked, so a run is
        # over once it isn't running and its transcript has grown, or it has
        # stayed stopped for a few seconds without writing anything.
        deadline = time.monotonic() + wait
        idle_since: Optional[float] = None
        while True:
            if not _task_is_running():
                if _log_size() > offset:
                    break
                idle_since = idle_since or time.monotonic()
                if time.monotonic() - idle_since > 5.0:
                    break
            else:
                idle_since = None
            if time.monotonic() > deadline:
                raise RecoveryError(
                    f"{TASK_NAME} was still running after {wait:.0f}s. Read its transcript at {log_path()}."
                )
            time.sleep(0.5)

        after = task_state()
        runs = _runs_since(offset)

    mine = [run for run in runs if _names(run, target)]
    result: dict[str, Any] = {
        "instanceId": target,
        "taskResult": after.get("lastResult"),
        "lastRun": after.get("lastRun"),
        "ranThisTime": bool(mine),
        "log": mine[-1] if mine else [line for run in runs for line in run][-20:],
    }
    if not mine:
        result["ok"] = False
        result["hint"] = (
            "the task ran, but not for this device: another request took its place, "
            "from a caller that doesn't wait its turn. Nothing was restarted for this one; run it again."
            if runs
            else "the task wrote nothing to its transcript, so this device wasn't restarted. "
            f"Read {log_path()} and the task's history."
        )
        return result
    if runs[-1] is not mine[-1]:
        # Another run came after this one, so the task's result is that run's.
        result["taskResult"] = None
        result["ok"] = False
        result["hint"] = "another restart ran after this one, so its result can't be told. Read the log above."
        return result
    result["ok"] = result["taskResult"] == 0
    if not result["ok"]:
        result["hint"] = _EXIT_HINTS.get(
            result["taskResult"],
            "see the transcript; a non-zero result is the script's own exit code.",
        )
    return result


_EXIT_HINTS = {
    1: "PowerShell itself failed before the script ran -- check the task's action.",
    2: "the task found no request file. Something consumed it first, or the write did not land.",
    3: "the request was refused: malformed, or a device that is not a board (a hub, disk, camera, "
       "sound card, input device -- the transcript says which and why). mcuctl checks the shape "
       "before writing, so a malformed one means the file was changed between the two. If a real "
       "board is refused, the installed script may predate the current rule: an administrator "
       "needs to run tools/windows/install-restart-esp-usb-task.ps1 again.",
    4: "no device with that instance id is attached. A board may already have re-enumerated "
       "(an Espressif one shows as 303A:1001 on a new COM number) -- `mcuctl usb-restart --list` "
       "shows what is attached.",
    5: "the restart itself failed. The transcript has pnputil's own words.",
    6: "the restart was accepted and the node came back not OK -- same instance id, still "
       "there, still broken, and no COM port behind it. The transcript names the Problem "
       "code. A disabled node needs `pnputil /enable-device`; anything else is a board to "
       "unplug and plug in again.",
}


def tail_log(lines: int = 20) -> list[str]:
    try:
        path = log_path()
        if not path.exists():
            return []
        return path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]
    except (OSError, RecoveryError):
        return []
