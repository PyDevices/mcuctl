# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""What mcuctl says to a board about Wi-Fi: identity, boot.py, settings.toml, power save.

Pure functions and board-side snippets, so the sidecar stays a caller and the
tests need no board. The decisions behind each piece are in
``docs/guides/connect-over-wifi.md`` and ``docs/how-it-works/wifi-and-bluetooth.md``.
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import re
from typing import Any, Optional

#: What a user sees when a board that should answer over WebREPL doesn't.
STUCK_MESSAGE = "The board is busy in a loop that never yields; use serial, or reset it."

#: ``webrepl_setup`` asks for 4 to 9 characters; modwebrepl keeps at most 9.
MIN_PASSWORD_LEN = 4
MAX_PASSWORD_LEN = 9

BOOT_PATH = "/boot.py"

#: MicroPython's webrepl reads its password from this module.
WEBREPL_CFG_PATH = "/webrepl_cfg.py"

#: Where "Enable Wi-Fi access" keeps a webrepl_cfg.py that was already there,
#: so "Disable Wi-Fi access" can put it back.
WEBREPL_CFG_BACKUP_PATH = "/webrepl_cfg.py.mcuctl-orig"

#: The three paths above are for a board whose filesystem is mounted at ``/``.
#: An STM32 board mounts its drive at ``/flash`` (or ``/sd``), runs boot.py
#: from there, and has nothing writable at ``/`` (mcuctl#316). This asks the
#: board which folder holds the boot.py it runs: the folder it started in
#: first, then ``/``, ``/flash`` and ``/sd``, and with no boot.py anywhere, the
#: first of those that is a filesystem with room in it. webrepl imports
#: webrepl_cfg from the same folder, since that is where the board starts.
BOOT_DIR_CODE = """\
import os
def _mcuctl_bd():
 def kind(p):
  try:
   return os.stat(p)[0] & 0xF000
  except OSError:
   return 0
 def fs(d):
  try:
   return os.statvfs(d)[2] > 0
  except OSError:
   return False
 roots = ['/', '/flash', '/sd']
 cwd = os.getcwd().rstrip('/') or '/'
 if cwd in roots:
  roots.remove(cwd)
  roots.insert(0, cwd)
 for d in roots:
  if kind(d.rstrip('/') + '/boot.py') == 0x8000:
   return d
 for d in roots:
  if kind(d) == 0x4000 and fs(d):
   return d
print('MCUCTL-BOOTDIR', repr(_mcuctl_bd()))
del _mcuctl_bd
"""


def parse_boot_dir(text: Any) -> Optional[str]:
    """The folder BOOT_DIR_CODE printed, or None when the board has no
    filesystem to hold boot.py. Raises ValueError when there is no answer."""
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8", "replace")
    for line in str(text or "").splitlines():
        if line.startswith("MCUCTL-BOOTDIR "):
            value = ast.literal_eval(line.split(None, 1)[1].strip())
            if value is None or isinstance(value, str):
                return value
    raise ValueError(f"the board didn't say where its boot.py lives: {str(text or '').strip()!r}")


def mp_paths(boot_dir: str) -> dict[str, str]:
    """boot.py, webrepl_cfg.py, the kept copy of it and settings.toml, in the board's boot folder."""
    base = boot_dir.rstrip("/")
    return {
        "boot": f"{base}/boot.py",
        "settings": f"{base}/settings.toml",
        "cfg": f"{base}/webrepl_cfg.py",
        "backup": f"{base}/webrepl_cfg.py.mcuctl-orig",
    }

#: CircuitPython reads its Wi-Fi and web workflow settings from here.
SETTINGS_PATH = "/settings.toml"

#: The three settings CircuitPython's web workflow needs, in the order written.
SETTINGS_KEYS = ("CIRCUITPY_WIFI_SSID", "CIRCUITPY_WIFI_PASSWORD", "CIRCUITPY_WEB_API_PASSWORD")

# --------------------------------------------------------------------------
# Identity: which board is this, and is its Wi-Fi up?
# --------------------------------------------------------------------------

#: One exec over the raw REPL. Prints a single ``repr(dict)`` line. Reads no
#: file, so ``secrets.py`` is never touched.
IDENTITY_CODE = """\
_r={}
try:
 import binascii,machine
 _r['uid']=binascii.hexlify(machine.unique_id()).decode()
except Exception:
 pass
try:
 import sys
 _r['machine']=sys.implementation._machine
except Exception:
 pass
try:
 import network
 try:
  _r['hostname']=network.hostname()
 except Exception:
  pass
 _w=network.WLAN(network.STA_IF)
 if _w.active() and _w.isconnected():
  _r['ip']=_w.ifconfig()[0]
 del _w
except Exception:
 pass
try:
 import webrepl
 _r['webrepl']=bool(getattr(webrepl,'listen_s',None))
except Exception:
 _r['webrepl']=False
print(repr(_r))
del _r
"""


def parse_identity(text: Any) -> Optional[dict[str, Any]]:
    """The dict IDENTITY_CODE printed, or None if the output isn't one."""
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8", "replace")
    for line in reversed(str(text or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                value = ast.literal_eval(line)
            except (ValueError, SyntaxError):
                return None
            if not isinstance(value, dict):
                return None
            if value.get("ip") in ("0.0.0.0", ""):
                value.pop("ip")
            return value
    return None


def friendly_name(identity: dict[str, Any]) -> str:
    """A short label: the board's network hostname, else its uid."""
    return str(identity.get("hostname") or identity.get("uid") or "board")


# --------------------------------------------------------------------------
# boot.py: the "Enable Wi-Fi access" block
# --------------------------------------------------------------------------

BLOCK_BEGIN = "# >>> mcuctl wifi-access >>>"
BLOCK_END = "# <<< mcuctl wifi-access <<<"
_CREATED_NOTE = " (mcuctl created this file)"
_BEGIN_NOTE = ' written by mcuctl; "Disable Wi-Fi access" removes this block'


def check_new_password(password: Optional[str]) -> str:
    """The rule for a password mcuctl writes to a board (upstream's webrepl_setup rule)."""
    if not password or not (MIN_PASSWORD_LEN <= len(password) <= MAX_PASSWORD_LEN):
        raise ValueError(
            f"a WebREPL password is {MIN_PASSWORD_LEN} to {MAX_PASSWORD_LEN} characters "
            "(the board keeps only 9)"
        )
    if not password.isprintable() or not password.isascii():
        raise ValueError("a WebREPL password is plain printable ASCII")
    return password


#: What the MicroPython block runs, as a function so the names it uses don't
#: stay behind in boot.py. It needs only what stock MicroPython has (`network`,
#: `webrepl`): it reads CIRCUITPY_WIFI_SSID and CIRCUITPY_WIFI_PASSWORD from
#: settings.toml itself (the first line for a key wins, a [table] ends the
#: search, strings take \\ \" \n \r \t, \uXXXX and \UXXXXXXXX). `wifi_manager`, when the
#: board has one that can `remember` a network, is told the pair and joins
#: and keeps joining in the background, and the block waits for it at most 30 s.
#: Without it, a board gets the plain join below, which waits 20 s. ``@PATH@``
#: is the board's settings.toml, filled in by ``render_block``.
_BLOCK_BODY = r"""
def _mcuctl_wifi():
    import network, time, webrepl
    w = network.WLAN(network.STA_IF)
    w.active(True)
    if not w.isconnected():
        c = {}
        try:
            f = open(@PATH@, "rb")
            for ln in f:
                ln = ln.strip()
                if ln[:1] == b"[":
                    break
                k, e, v = ln.partition(b"=")
                k = k.strip()
                v = v.strip()
                if e and v[:1] == b'"' and k in (b"CIRCUITPY_WIFI_SSID", b"CIRCUITPY_WIFI_PASSWORD") and k not in c:
                    v = v.decode()
                    s = ""
                    i = 1
                    while i < len(v) and v[i] != '"':
                        if v[i] == "\\":
                            i += 1
                            if v[i : i + 1] == "u":
                                s += chr(int(v[i + 1 : i + 5], 16))
                                i += 4
                            elif v[i : i + 1] == "U":
                                s += chr(int(v[i + 1 : i + 9], 16))
                                i += 8
                            else:
                                s += {"n": "\n", "r": "\r", "t": "\t"}.get(v[i : i + 1], v[i : i + 1])
                        else:
                            s += v[i]
                        i += 1
                    c[k] = s
            f.close()
        except OSError:
            pass
        ssid = c.get(b"CIRCUITPY_WIFI_SSID")
        pw = c.get(b"CIRCUITPY_WIFI_PASSWORD", "")
        try:
            import wifi_manager
        except ImportError:
            wifi_manager = None
        if wifi_manager and (ssid is None or hasattr(wifi_manager, "remember")):
            # With no name in the file it still knows the networks it has joined.
            if ssid is not None:
                wifi_manager.remember(ssid, pw)
            # It keeps joining in the background after the deadline, so a
            # second join of our own would restart it.
            try:
                wifi_manager.connect(setup=False, deadline_s=30)
            except TypeError:
                wifi_manager.connect(setup=False)
            except Exception as e:
                print("mcuctl wifi-access:", e)
        elif ssid is None:
            print("mcuctl wifi-access: no CIRCUITPY_WIFI_SSID in", @PATH@)
        else:
            w.connect(ssid, pw)
            t = time.ticks_ms()
            while not w.isconnected() and time.ticks_diff(time.ticks_ms(), t) < 20000:
                time.sleep_ms(100)
    if w.isconnected():
        try:
            import webrepl_cfg
        except ImportError:
            print("mcuctl wifi-access: missing webrepl_cfg.py. Run 'import webrepl_setup'.")
        else:
            webrepl.start()
    else:
        print("mcuctl wifi-access: no Wi-Fi yet; reset to try again")
try:
    _mcuctl_wifi()
except Exception as e:
    # Only the type: a parse error's message can quote part of the password.
    print("mcuctl wifi-access:", type(e).__name__)
del _mcuctl_wifi
"""


def render_block(*, created: bool = False, settings_path: str = SETTINGS_PATH) -> str:
    """The lines "Enable Wi-Fi access" puts at the top of boot.py.

    Neither password is in it: the block reads the Wi-Fi login from
    ``settings_path`` on the board, and webrepl reads its own from /webrepl_cfg.py.
    """
    begin = BLOCK_BEGIN + (_CREATED_NOTE if created else _BEGIN_NOTE)
    body = _BLOCK_BODY.lstrip("\n").replace("@PATH@", repr(settings_path))
    return f"{begin}\n{body}{BLOCK_END}\n"


def find_block(content: str) -> Optional[tuple[int, int]]:
    """``(start, end)`` of the block, markers and final newline included."""
    start = content.find(BLOCK_BEGIN)
    if start < 0 or (start > 0 and content[start - 1] != "\n"):
        return None
    end_at = content.find(BLOCK_END, start)
    if end_at < 0:
        return None
    end = end_at + len(BLOCK_END)
    if content[end : end + 2] == "\r\n":
        end += 2
    elif content[end : end + 1] == "\n":
        end += 1
    return start, end


def block_is_current(content: str, settings_path: str = SETTINGS_PATH) -> bool:
    """Whether the block in ``content`` is the one this mcuctl writes (its first line aside)."""
    span = find_block(content)
    if span is None:
        return False
    found = content[span[0] : span[1]].partition("\n")[2]
    return found == render_block(settings_path=settings_path).partition("\n")[2]


def add_block(content: Optional[str], settings_path: str = SETTINGS_PATH) -> str:
    """boot.py with the block on top. ``content`` None means there is no boot.py.

    It goes first so a failure further down boot.py can't cost you Wi-Fi
    access, and so removing it gives back the original bytes exactly.
    """
    if content is not None and find_block(content):
        raise ValueError("boot.py already has mcuctl's Wi-Fi block; disable it first")
    return render_block(created=content is None, settings_path=settings_path) + (content or "")


def replace_block(content: str, settings_path: str = SETTINGS_PATH) -> str:
    """boot.py with an older mcuctl block swapped for the current one, in place."""
    return add_block(remove_block(content), settings_path)


def remove_block(content: str) -> Optional[str]:
    """boot.py without the block, or None when mcuctl created the file (delete it)."""
    span = find_block(content)
    if span is None:
        raise ValueError("boot.py has no mcuctl Wi-Fi block")
    start, end = span
    first_line = content[start : content.find("\n", start)]
    rest = content[:start] + content[end:]
    if _CREATED_NOTE in first_line and not rest:
        return None
    return rest


#: The page a board's WebREPL address serves loads its client from ``BASE``
#: in webrepl_cfg.py (MicroPython's webrepl.py reads it as a string and sends
#: it in ``<base href>``, so it ends in a slash). Firmware whose webrepl.py
#: doesn't read it ignores the line.
WEBREPL_BASE = "https://workbench.pydevices.com/"

_BASE_LINE = re.compile(r"^BASE\s*=.*$", re.MULTILINE)


def existing_base_line(content: Optional[str]) -> Optional[str]:
    """The ``BASE = ...`` line of a webrepl_cfg.py someone else wrote, or None."""
    m = _BASE_LINE.search(content or "")
    return m.group(0).rstrip() if m else None


def webrepl_cfg_text(password: str, base_line: Optional[str] = None) -> str:
    """The /webrepl_cfg.py "Enable Wi-Fi access" writes: ``PASS = "..."``, the
    line upstream's ``webrepl_setup`` writes, and ``BASE = "..."``, which points
    the board's WebREPL page at Workbench, under a note saying who wrote it.
    ``base_line`` carries a ``BASE`` line the replaced file already had."""
    check_new_password(password)
    quoted = password.replace("\\", "\\\\").replace('"', '\\"')
    base_line = base_line or f'BASE = "{WEBREPL_BASE}"'
    return f"{CFG_NOTE}\nPASS = \"{quoted}\"\n{base_line}\n"


def cfg_with_base(content: str) -> str:
    """A webrepl_cfg.py that has no ``BASE``, with the default added and its
    other lines as they were. A file mcuctl didn't write gets the note on top,
    so "Disable Wi-Fi access" knows to put the original back."""
    head = content if cfg_is_ours(content) else f"{CFG_NOTE}\n{content}"
    return head + ("" if head.endswith("\n") else "\n") + f'BASE = "{WEBREPL_BASE}"\n'


#: First line of a webrepl_cfg.py mcuctl wrote, so disable knows it is ours.
CFG_NOTE = '# written by mcuctl; "Disable Wi-Fi access" removes this file'


def cfg_is_ours(content: Optional[str]) -> bool:
    return bool(content) and content.startswith(CFG_NOTE)


_MASKED = "*****"
_NEW = "(new)"
_SECRET_LINE = re.compile(
    r"^(\s*(?:PASS|%s)\s*=\s*)(.*?)(\r?\n?)$" % "|".join(SETTINGS_KEYS),
    re.MULTILINE,
)
_START_PASSWORD = re.compile(r"(webrepl\.start\(password=)[^)]*\)")


def mask_secrets(text: str, password: Optional[str] = None) -> str:
    """Hide every password and Wi-Fi name before text is shown or logged. What
    an existing file holds shows as ``*****``; the password being written, when
    known, shows as ``(new)``, so a diff still shows that the line changed."""
    if password:
        text = text.replace(repr(password), repr(_NEW)).replace(f'"{password}"', f'"{_NEW}"')
    text = _START_PASSWORD.sub(lambda m: m.group(1) + repr(_MASKED) + ")", text)

    def hide(m):
        value = m.group(2) if m.group(2) == f'"{_NEW}"' else f'"{_MASKED}"'
        return m.group(1) + value + m.group(3)

    return _SECRET_LINE.sub(hide, text)


def unified_diff(
    old: Optional[str], new: Optional[str], path: str = BOOT_PATH, context: int = 3
) -> str:
    """A unified diff for the confirmation prompt. None means "no file"."""
    lines = difflib.unified_diff(
        (old or "").splitlines(keepends=True),
        (new or "").splitlines(keepends=True),
        fromfile=path if old is not None else "/dev/null",
        tofile=path if new is not None else "/dev/null",
        n=context,
    )
    text = "".join(line if line.endswith("\n") else line + "\n" for line in lines)
    return text


def sha256_text(content: Optional[str]) -> Optional[str]:
    if content is None:
        return None
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


#: What "Enable Wi-Fi access" needs on a MicroPython board, checked without
#: printing a value: webrepl, whether settings.toml exists and defines the two
#: Wi-Fi keys with a double-quoted value (the only kind the boot block reads),
#: and the path of a secrets file found by name only (never
#: imported), so the message can say how to move it. ``@PATH@`` is the board's
#: settings.toml.
PREREQ_CODE = """\
_r={'webrepl':False,'settings':False,'wifi':False,'secrets':None}
try:
 import webrepl
 _r['webrepl']=True
except Exception:
 pass
import os,sys
try:
 _k=set()
 for _l in open(@PATH@,'rb'):
  _l=_l.strip()
  if _l[:1]==b'[':
   break
  _a,_e,_v=_l.partition(b'=')
  if _e and _v.strip()[:1]==b'"':
   _k.add(_a.strip())
 _r['settings']=True
 _r['wifi']=b'CIRCUITPY_WIFI_SSID' in _k and b'CIRCUITPY_WIFI_PASSWORD' in _k
except OSError:
 pass
for _n in ('secrets.py','secrets.mpy'):
 for _d in sys.path:
  _p=(_d.rstrip('/') or '')+'/'+_n
  try:
   os.stat(_p)
   if not _r['secrets']:
    _r['secrets']=_p
  except OSError:
   pass
print(repr(_r))
del _r
"""


def prereq_code(settings_path: str = SETTINGS_PATH) -> str:
    return PREREQ_CODE.replace("@PATH@", repr(settings_path))


def wifi_missing_message(secrets_path: Optional[str], settings_path: str, settings_exists: bool) -> str:
    """What to say when a board has no Wi-Fi name and password in its settings.toml.

    With a secrets.py on the board, the commands that carry it across (one more
    when a settings.toml is already there to merge into); with only a compiled
    secrets.mpy, which can't be converted, or with neither, the two lines to add.
    """
    add_lines = (
        ("(mcuctl get it, edit it, mcuctl put it back)" if settings_exists else f"(mcuctl put a new settings.toml to {settings_path})")
        + ': CIRCUITPY_WIFI_SSID = "your network name" and CIRCUITPY_WIFI_PASSWORD = "your password".'
    )
    if secrets_path and secrets_path.endswith(".py"):
        steps = [f"mcuctl get {secrets_path} secrets.py"]
        if settings_exists:
            steps.insert(0, f"mcuctl get {settings_path} settings.toml")
        steps += ["mcuctl convert-secrets secrets.py", f"mcuctl put settings.toml {settings_path}"]
        return (
            f"The board has a {secrets_path}, but Wi-Fi access reads settings.toml, and secrets.py is being retired: "
            f"the Wi-Fi name and password belong in {settings_path} as CIRCUITPY_WIFI_SSID and CIRCUITPY_WIFI_PASSWORD. "
            "To move them across, run these, then enable again: " + "; ".join(steps) + "."
        )
    if secrets_path:
        return (
            f"The board has a {secrets_path}, which is compiled, so mcuctl can't convert it, and "
            f"secrets.py is being retired: the Wi-Fi name and password belong in {settings_path}. If you still have the "
            f"original secrets.py, run mcuctl convert-secrets on it and mcuctl put the result to {settings_path}. "
            f"Or add these two lines to {settings_path} " + add_lines
        )
    return (
        f"{settings_path} has no CIRCUITPY_WIFI_SSID and CIRCUITPY_WIFI_PASSWORD, so the board "
        "can't join your network. Add these two lines to it " + add_lines
    )


def prereq_problems(prereqs: dict[str, Any], settings_path: str = SETTINGS_PATH) -> list[str]:
    """Plain sentences for whatever a MicroPython board is missing."""
    problems = []
    if not prereqs.get("webrepl"):
        problems.append("This firmware has no webrepl module, so it can't be reached over Wi-Fi.")
    if not prereqs.get("wifi"):
        problems.append(
            wifi_missing_message(prereqs.get("secrets"), settings_path, bool(prereqs.get("settings")))
        )
    return problems


# --------------------------------------------------------------------------
# CircuitPython: the settings.toml block
# --------------------------------------------------------------------------

#: Looks for a secrets file on a CircuitPython board by name only, never
#: importing it, so the message can say how to move it into settings.toml.
CP_PREREQ_CODE = """\
import os,sys
_r={'secrets':None}
for _n in ('secrets.py','secrets.mpy'):
 for _d in sys.path:
  _p=(_d.rstrip('/') or '')+'/'+_n
  try:
   os.stat(_p)
   if not _r['secrets']:
    _r['secrets']=_p
  except OSError:
   pass
print(repr(_r))
del _r
"""

#: Prints True when the board can't write its own drive (the computer has it mounted).
CP_READONLY_CODE = "import storage\nprint(storage.getmount('/').readonly)\n"

_KEY_LINE = re.compile(r"^\s*([A-Za-z0-9_]+)\s*=", re.MULTILINE)


def settings_keys_outside_block(content: Optional[str]) -> set[str]:
    """Which of the three Wi-Fi settings the file already defines itself."""
    text = content or ""
    span = find_block(text)
    if span:
        text = text[: span[0]] + text[span[1] :]
    return {k for k in _KEY_LINE.findall(text) if k in SETTINGS_KEYS}


def settings_block_keys(content: Optional[str]) -> list[str]:
    """The settings mcuctl's block would add: the ones the file doesn't define."""
    have = settings_keys_outside_block(content)
    return [k for k in SETTINGS_KEYS if k not in have]


def render_settings_block(keys: list[str], *, created: bool = False, values: Optional[dict] = None) -> str:
    """The lines "Enable Wi-Fi access" puts at the top of settings.toml. Without
    ``values`` they are the masked preview shown for confirmation."""
    begin = BLOCK_BEGIN + (_CREATED_NOTE if created else _BEGIN_NOTE)
    lines = [begin]
    for key in keys:
        value = (values or {}).get(key, _MASKED)
        escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'{key} = "{escaped}"')
    lines.append(BLOCK_END)
    return "\n".join(lines) + "\n"


#: Runs on the CircuitPython board: puts the settings.toml block at the top of
#: the file. The Wi-Fi login is already in the file, so the block holds only the
#: web workflow password, and it prints only an ``MCUCTL-`` status line.
CP_ENABLE_CODE = """\
def _mcuctl_cp(path, begin, note_new, note_old, end, keys, webpw):
 try:
  f=open(path)
  old=f.read()
  f.close()
  created=False
 except OSError:
  old=''
  created=True
 v={{'CIRCUITPY_WEB_API_PASSWORD':webpw}}
 out=begin+(note_new if created else note_old)+'\\n'
 for k in keys:
  out+=k+' = "'+str(v[k]).replace('\\\\','\\\\\\\\').replace('"','\\\\"')+'"\\n'
 out+=end+'\\n'
 try:
  f=open(path,'w')
  f.write(out+old)
  f.close()
 except OSError as e:
  return 'MCUCTL-ERR the board can not write '+path+' (%s)'%e
 return 'MCUCTL-OK'
print(_mcuctl_cp({path!r},{begin!r},{note_new!r},{note_old!r},{end!r},{keys!r},{webpw!r}))
del _mcuctl_cp
"""


def cp_enable_code(keys: list[str], web_password: str, *, path: str = SETTINGS_PATH) -> str:
    return CP_ENABLE_CODE.format(
        path=path, begin=BLOCK_BEGIN, note_new=_CREATED_NOTE, note_old=_BEGIN_NOTE, end=BLOCK_END, keys=list(keys), webpw=web_password
    )


def parse_cp_enable(text: Any) -> Optional[str]:
    """None when the board wrote the block, else the reason it didn't."""
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8", "replace")
    for line in str(text or "").splitlines():
        if line.startswith("MCUCTL-OK"):
            return None
        if line.startswith("MCUCTL-ERR "):
            return line[len("MCUCTL-ERR ") :].strip()
    return "the board didn't answer"


#: Runs the block now, so no reset is needed, then prints the address. The
#: sidecar keeps only the MCUCTL-IP line: the helper's own messages name the
#: network, and they stay out of every reply and log.
START_NOW_CODE = """\
exec(open({boot!r}).read().split({end!r})[0])
import network
_w=network.WLAN(network.STA_IF)
print('MCUCTL-IP', _w.ifconfig()[0] if _w.isconnected() else '-')
del _w
"""


def parse_start_now(text: Any) -> Optional[str]:
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8", "replace")
    for line in str(text or "").splitlines():
        if line.startswith("MCUCTL-IP "):
            ip = line.split(None, 1)[1].strip()
            return None if ip in ("-", "0.0.0.0") else ip
    return None


# --------------------------------------------------------------------------
# Power save during transfers
# --------------------------------------------------------------------------

#: Prints ``(pm, PM_NONE, ble_active)``. Bluetooth being active means leave pm
#: alone: ESP-IDF needs modem sleep for Wi-Fi/BLE coexistence.
PM_READ_CODE = """\
import network
_w=network.WLAN(network.STA_IF)
try:
 import bluetooth
 _b=bool(bluetooth.BLE().active())
except Exception:
 _b=False
print(repr((_w.config('pm'),getattr(_w,'PM_NONE',0),_b)))
del _w,_b
"""


def pm_set_code(value: int) -> str:
    return f"import network\nnetwork.WLAN(network.STA_IF).config(pm={int(value)})\n"


def parse_pm(text: Any) -> Optional[tuple[int, int, bool]]:
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8", "replace")
    for line in reversed(str(text or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("("):
            try:
                pm, none, ble = ast.literal_eval(line)
                return int(pm), int(none), bool(ble)
            except (ValueError, SyntaxError, TypeError):
                return None
    return None
