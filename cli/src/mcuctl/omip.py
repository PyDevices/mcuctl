# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""Work out what an OmniPython package needs, from the computer.

A board with no network can't run ``omip`` on itself, so the host does the same
walk and copies the files. The rules are the board's own, in omnipython's
``lib/omip.py``, for MicroPython and CircuitPython alike:

- A package is looked for on the OmniPython index, then, on CircuitPython, on
  the copy of Adafruit's bundle for the board's major version, then on
  micropython-lib. ``upstream`` in its JSON comes from micropython-lib, and
  on CircuitPython only a URL there counts. ``circuitpython`` comes from
  Adafruit's bundle on CircuitPython only, ``micropython`` from the package's
  own index on MicroPython only. ``mip`` and mpremote ignore all three keys.
- A board config for CircuitPython is named for the MicroPython one with
  ``cp-`` in front. On CircuitPython a board's plain name installs its ``cp-``
  config, and one with only a MicroPython config stops the install; on
  MicroPython a ``cp-`` config stops it the same way.
- ``omnipython-stock``, once installed, stands in for ``omnipython`` when a
  package needs it.
- A dep can name the oldest version that will do, as ``["omnipython",
  ">=0.8.3"]``: when the copy that would run (the firmware's frozen one,
  omnipython-stock, or the index's) is older, nothing is copied and the
  install says which firmware it needs.
- The index's ``.mpy`` channel is the board's bytecode version on MicroPython,
  and its major version (``10.x``) on the CircuitPython majors in
  `CP_MPY_MAJORS`, since CircuitPython's ``.mpy`` files are its own.
- A package with a native module lists builds by architecture and object
  representation under ``native_v2``. On MicroPython a build that matches the
  board replaces the Python files. If none matches, the installer uses the
  Python files and logs its choice. A package that is only a
  native module stops the install when none fits, and is skipped when another
  package needs it.

Nothing here touches a board: `walk` returns the files, and the sidecar copies
them and writes the record of each package in ``.omip-installed``, as
``omip`` does. A package the board's firmware has frozen in is left out, as
``omip`` leaves it out on the board, when the plan is given a way to ask the
board (`Plan.firmware`).
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Optional

INDEX = "https://lib.omnipython.org"
#: Adafruit's CircuitPython library bundle, with a channel for each major version.
ADAFRUIT = "https://lib.omnipython.org/adafruit"
UPSTREAM = "https://micropython.org/pi/v2"
#: A CircuitPython board config is named for its MicroPython one with this in front.
CP_PREFIX = "cp-"
#: The CircuitPython majors the OmniPython index has compiled ``.mpy`` files for,
#: the same list as ``omip.CP_MPY_MAJORS`` on the board. Any other major takes ``.py``.
CP_MPY_MAJORS = (10, 11)
#: The folder in each library folder that holds a record of each package installed there.
RECORDS = ".omip-installed"
#: A board's package installs one of these: its config, or its peripherals
#: alone, as a board package several display configs build on has. A compiled
#: channel lists the .mpy.
BOARD_CONFIG_FILES = ("board_config.py", "board_config.mpy", "board_peripherals.py", "board_peripherals.mpy")
#: {package: the package that stands in for it once installed}: a board config's
#: dep on omnipython is met by omnipython-stock on stock firmware.
STOCK = {"omnipython": "omnipython-stock"}
#: MicroPython's native architectures, by the number ``sys.implementation._mpy`` carries.
ARCHS = ("", "x86", "x64", "armv6", "armv6m", "armv7m", "armv7em", "armv7emsp", "armv7emdp", "xtensa", "xtensawin", "rv32imc", "rv64imc")
#: The one file that gives a board ``omip.install``, the bootstrap ``mip`` uses too.
OMIP_FILE = "github:PyDevices/omnipython/lib/omip.py"

_URL_PREFIXES = ("http://", "https://", "github:", "gitlab:", "codeberg:")
_HOSTS = {
    "codeberg:": "codeberg.org/api/v1/repos/{}/{}/raw/{p}?ref={}",
    "github:": "raw.githubusercontent.com/{}/{}/{}/{p}",
    "gitlab:": "gitlab.com/{}/{}/-/raw/{}/{p}",
}
_TIMEOUT = 30


class OmipError(RuntimeError):
    """A package or a file it needs can't be had."""


@dataclass
class Root:
    """A package asked for, or one that names its own folder; its files land in ``folder``."""

    folder: Optional[str] = None  # None: the plan's library folder


@dataclass
class Package:
    """A package the walk installs files of, for its record: the name it goes by and its version."""

    name: str
    version: str = ""


@dataclass
class PlannedFile:
    path: str  # relative to the folder of its root
    url: str
    short_hash: Optional[str] = None  # set when the file comes from an index, or its package gives the sha256
    root: Root = field(default_factory=Root)
    package: Optional[Package] = None


@dataclass
class RequirementScan:
    """Board features and heap to ask about after reading the package tree."""

    features: set[str] = field(default_factory=set)
    heap: bool = False
    visited: set[tuple] = field(default_factory=set)


@dataclass
class Plan:
    """What `walk` found for one package, laid out as ``omip.install`` on a board would.

    ``target`` is the folder given to install into. A package that names its
    own folder under ``target`` in its JSON, as an app does, lands beside it
    when it is a ``lib`` folder and inside it otherwise, and what it needs goes
    in a ``lib`` folder: `dest` says where each file goes. The rule is the
    board's, in omnipython's ``lib/omip.py``.
    """

    channel: str  # "py", the board's .mpy version, or "<major>.x" on CircuitPython
    target: str = "/lib"
    files: list[PlannedFile] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)
    libs: str = ""
    roots: list[Root] = field(default_factory=list)
    #: Asks the board about module names: ``firmware(names, libs)`` gives each
    #: one's state ("frozen", "built-in" or None), the modules the firmware
    #: left out on purpose and built-in versions. It gives None when a copy
    #: in ``libs`` would run ahead of a frozen one.
    firmware: Optional[Callable[[list[str], str], Optional[tuple[list[Optional[str]], tuple[str, ...], dict[str, str]]]]] = None
    logs: list[str] = field(default_factory=list)
    #: "micropython" or "circuitpython": which of the board's rules apply.
    interpreter: str = "micropython"
    #: The board's CircuitPython major version, for the Adafruit bundle's channel.
    cp_major: Optional[int] = None
    #: Reads a record on the board: ``read_record(path)`` gives (version, files),
    #: or None when there's none. Without it, no record is there.
    read_record: Optional[Callable[[str], Optional[tuple[str, list[str]]]]] = None
    #: The board's ``sys.implementation._mpy``: the ``.mpy`` version and the
    #: architecture of native code it loads. 0 when it has none.
    mpy: int = 0
    #: Asks the board which packages its firmware froze in, with their versions:
    #: ``firmware_packages(libs)`` gives its ``firmware_info`` as ``{name: version}``,
    #: or None when a copy in ``libs`` would run ahead of a frozen one.
    firmware_packages: Optional[Callable[[str], Optional[dict]]] = None
    #: (package, its version, the package it needs, the oldest version that will do).
    needs: list[tuple[str, str, str, str]] = field(default_factory=list)
    #: {package: (version, index)} for each package the walk read from an index.
    versions: dict[str, tuple[str, str]] = field(default_factory=dict)
    #: Versions of built-in modules whose Python stand-ins were skipped, by package.
    builtins: dict[str, str] = field(default_factory=dict)
    #: The packages the firmware has frozen in, whole or in part, where that copy runs.
    frozen: list[str] = field(default_factory=list)
    #: {package: the packages it needs}, by the names their records go by,
    #: so a package whose dependency doesn't land can come off too.
    requires: dict[str, set[str]] = field(default_factory=dict)
    #: {spec: the name its record goes by}, for a spec the walk has seen.
    names: dict[str, str] = field(default_factory=dict)

    object_repr: Optional[str] = None
    platform: str = ""
    force: bool = False
    requested: set[str] = field(default_factory=set)
    missing_features: set[str] = field(default_factory=set)
    requirement_scan: Optional[RequirementScan] = None
    features: dict[str, bool] = field(default_factory=dict)
    exec_heap: Optional[int] = None
    read_json: Callable[[str], Optional[dict]] = field(default_factory=lambda: _read_json)
    _empty_packages: list[Package] = field(default_factory=list, init=False, repr=False)

    @property
    def circuitpython(self) -> bool:
        return self.interpreter == "circuitpython"

    def __post_init__(self):
        self.target = self.target.rstrip("/") or "/"
        self.libs = self.libs or self.target

    def dest(self, file: PlannedFile) -> str:
        """Where ``file`` goes on the board."""
        return join(file.root.folder or self.libs, file.path)


def channel_for(interpreter: str, mpy: bool, mpy_version: Optional[int] = None, cp_major: Optional[int] = None) -> str:
    """The channel of the OmniPython index a board takes, by the board's own rule (``omip._channel``)."""
    if not mpy:
        return "py"
    if interpreter == "circuitpython":
        return f"{cp_major}.x" if cp_major in CP_MPY_MAJORS else "py"
    return str(mpy_version) if mpy_version else "py"


def indexes_for(interpreter: str) -> list[str]:
    """Where a bare name is looked for, in order, as ``omip._indexes`` on the board."""
    return [INDEX, ADAFRUIT, UPSTREAM] if interpreter == "circuitpython" else [INDEX, UPSTREAM]


def record_name(spec: str) -> str:
    """The name a package's record goes by: its name on an index, or the last part of its URL."""
    if not _is_url(spec):
        return spec
    name = spec.rstrip("/")
    if name.endswith("/package.json"):
        name = name[: -len("/package.json")]
    name = name.rpartition("/")[2].rpartition(":")[2]
    for ext in (".json", ".py", ".mpy"):
        if name.endswith(ext):
            name = name[: -len(ext)]
    return name


def record_path(libs: str, name: str) -> str:
    """A record's path, or the records folder's for an empty name, with no trailing slash:
    CircuitPython's os.stat raises Errno 22 for a folder spelled that way."""
    return f"{libs.rstrip('/')}/{RECORDS}/{name}".rstrip("/")


def parse_record(text: str) -> tuple[str, list[str]]:
    """The (version, files) a record's text holds."""
    lines = text.splitlines()
    version = lines[0].strip() if lines else ""
    return version, [line.strip() for line in lines[1:] if line.strip()]


def records(plan: Plan) -> list[tuple[str, str, list[str]]]:
    """Each package's record as (path on the board, version, files), with empty packages last."""
    packages: list[Package] = []
    for file in plan.files:
        if file.package is not None and all(file.package is not p for p in packages):
            packages.append(file.package)
    return [
        (record_path(plan.libs, package.name), package.version, [plan.dest(f) for f in plan.files if f.package is package])
        for package in packages + plan._empty_packages
    ]


def record_text(version: str, files: list[str]) -> str:
    return "".join(line + "\n" for line in [version, *files])


def join(folder: str, path: str) -> str:
    return folder.rstrip("/") + "/" + path


def beside(target: str, folder: str) -> str:
    """Where a package's own folder is: beside a target named ``lib``, inside any other."""
    if folder.startswith("/"):
        return folder.rstrip("/")
    folder = folder.strip("/")
    head, slash, last = target.rpartition("/")
    if last == "lib":
        return head + slash + folder
    return target.rstrip("/") + "/" + folder


def libs_for_app(target: str) -> str:
    """The library folder for what an app needs: ``target`` when it is a ``lib`` folder, else inside it."""
    if target.rpartition("/")[2] == "lib":
        return target
    return target.rstrip("/") + "/lib"


def fetch(url: str) -> Optional[bytes]:
    """The bytes at ``url``, or None when the server says it isn't there."""
    # Some hosts refuse urllib's own user agent.
    request = urllib.request.Request(url, headers={"User-Agent": "mcuctl"})
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:
            return response.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise OmipError(f"HTTP {e.code} from {url}") from e
    except (urllib.error.URLError, OSError) as e:
        raise OmipError(f"Can't reach {url}: {getattr(e, 'reason', e)}") from e


def module_names(paths: list[str]) -> list[str]:
    """The modules a package's files would be imported as, leaving out those inside another of them."""
    names = []
    for path in paths:
        stem, dot, ext = path.rpartition(".")
        if not dot or ext not in ("py", "mpy"):
            continue
        if stem.endswith("/__init__"):
            stem = stem[: -len("/__init__")]
        names.append(stem.replace("/", "."))
    return [n for n in names if not any(n.startswith(other + ".") for other in names)]


def in_modules(path: str, names: list[str]) -> bool:
    """Whether the file at ``path`` belongs to one of the modules named."""
    stem, dot, ext = path.rpartition(".")
    dotted = (stem if dot and ext in ("py", "mpy") else path).replace("/", ".")
    return any(dotted == name or dotted.startswith(name + ".") for name in names)


def frozen_part(plan: Plan, spec: str, paths: list[str]) -> tuple[list[str], bool]:
    """What of a package not to copy, as (modules, whole): the board's own rule, in omnipython's ``lib/omip.py``.

    The modules are the ones the firmware has frozen in, where they would win,
    and the ones it left out on purpose; ``whole`` is True when that is all of
    them. A module built in counts only beside frozen ones, as a package may
    extend a built-in module.
    """
    names = module_names(paths)
    if not names or plan.firmware is None:
        return [], False
    answer = plan.firmware(names, plan.libs)
    if answer is None:
        return [], False
    found, left_out, _ = answer
    if "frozen" not in found:
        return [], False
    missing = [n for n, f in zip(names, found) if f is None and n.split(".")[0] not in left_out]
    if not missing:
        plan.logs.append(f"Skipping {spec}: it's frozen into this firmware, and that copy runs ahead of one in {plan.libs}.")
        return names, True
    plan.logs.append(f"Installing only {', '.join(missing)} of {spec}: the firmware has the rest frozen in.")
    return [n for n, f in zip(names, found) if f == "frozen" or (f is None and n not in missing)], False


def skip_stand_in(plan: Plan, spec: str, module: Optional[str]) -> bool:
    """Whether ``spec`` is the Python stand-in for ``module``, and the firmware has ``module`` already.

    A package names the module it stands in for when it exists for boards that
    lack that module: pygraphics' pure-Python package beside the firmware's C
    one. A built-in module always wins the import, so the copy would only take
    up flash. The board's own `omip` does the same.
    """
    if not module or plan.firmware is None:
        return False
    answer = plan.firmware([module], plan.libs)
    if answer is None or not answer[0] or answer[0][0] is None:
        return False
    if answer[0][0] == "built-in":
        plan.builtins[spec] = answer[2].get(module, "")
    else:
        plan.frozen.append(spec)
    plan.logs.append(f"Skipping {spec}: it stands in for {module}, which this firmware has {answer[0][0]}.")
    return True


def _object_repr_from_ids(small: tuple, qstrs: tuple) -> Optional[str]:
    """Recognize stock MicroPython object tags, or return None."""
    if len(small) != 3 or len(qstrs) != 2 or any(type(v) is not int for v in (*small, *qstrs)) or qstrs[0] == qstrs[1]:
        return None
    if small == (1, 3, 5):
        if all((value & 7) == 2 for value in qstrs):
            return "A"
        if all((value & 15) == 6 and ((value >> 23) & 511) == 0 for value in qstrs):
            return "C"
    elif small == (1, 5, 9):
        if all((value & 7) == 3 for value in qstrs):
            return "B"
    elif small == ((1 << 48) | 1, (1 << 48) | 3, (1 << 48) | 5) and all(
        (value >> 48) == 2 and (value & 1) == 1 for value in qstrs
    ):
        return "D"
    return None


def _object_repr_from_identity(identity: object) -> Optional[str]:
    """Name the object representation of a stock MicroPython 1.29 or later, or None.

    The board's own object tags (the ``id()`` of small integers and qstrs) say
    which representation it runs, so a release needs no entry of its own: any
    1.x release from 1.29, final or preview, whose banner agrees with its
    version tuple is asked for them. A fork, an older release or a tag set
    that matches no known representation answers None.
    """
    try:
        version, banner, small, qstrs = identity
        if not isinstance(banner, str):
            return None
        major, minor, patch, pre = version
        if (major, minor) < (1, 29) or major != 1 or any(type(v) is not int for v in (major, minor, patch)):
            return None
        # sys.version is "3.4.0; MicroPython v1.30.0 on ..." or, for a preview,
        # "3.4.0; MicroPython v1.30.0-preview.478.g... on ...": the Python
        # version it follows comes first, so read what comes after "; ".
        text = banner.split("; ", 1)[-1]
        stem = f"MicroPython v{major}.{minor}.{patch}"
        if not text.startswith(stem) or text[len(stem):len(stem) + 1] not in (" ", "-"):
            return None
        if not isinstance(small, (tuple, list)) or not isinstance(qstrs, (tuple, list)):
            return None
        return _object_repr_from_ids(tuple(small), tuple(qstrs))
    except (TypeError, ValueError):
        return None


def is_native_mpy(data: bytes) -> bool:
    """Whether a MicroPython .mpy header carries a native architecture."""
    return len(data) >= 4 and data[:1] == b"M" and bool((data[2] >> 2) & 0x2F)


def pick_native(plan: Plan, spec: str, native: dict, hashes: list, urls: list, needed: bool = False) -> tuple[list, list]:
    """The files to install of a package with native builds: the build that fits the board, or its Python files.

    ``native`` is the package JSON's ``native_v2`` map, shaped as
    ``{".mpy version": {"architecture": {"representation": hashes}}}``.
    An ARM board loads a build for any ARM architecture from armv6m up to its
    own, as MicroPython does. ``needed`` says another package needs ``spec``:
    one with no build that fits and no Python is then skipped, as what needs it
    works without it. The board's own `omip` does the same.
    """
    mpy = 0 if plan.circuitpython else plan.mpy
    version, arch = f"{mpy & 0xFF}.{(mpy >> 8) & 3}", (mpy >> 10) & 0x2F
    builds = native.get(version) or {}
    for n in range(arch, 3, -1) if 4 <= arch <= 8 else (arch,):
        if plan.object_repr and n and n < len(ARCHS) and plan.object_repr in builds.get(ARCHS[n], {}):
            plan.logs.append(f"Installing {spec} native, built for {ARCHS[n]} (.mpy {version})")
            return list(builds[ARCHS[n]][plan.object_repr]), []
    if plan.circuitpython:
        here = "CircuitPython"
    else:
        architecture = ARCHS[arch] if 0 < arch < len(ARCHS) else "no native code"
        representation = plan.object_repr or "unknown"
        here = f"this MicroPython ({architecture}, .mpy {version}, object representation {representation})"
    if hashes or urls:
        plan.logs.append(f"No native {spec} for {here}: installing the Python one")
        return hashes, urls
    if needed:
        plan.logs.append(f"Skipping {spec}: no native build for {here}, and it has no Python version")
        return [], []
    built = sorted(
        f"{arch} (.mpy {version}, object representation {tag})"
        for version, builds in native.items()
        for arch, representations in builds.items()
        for tag in representations
    )
    available = f"Verified builds: {', '.join(built)}" if built else "No verified native builds are listed"
    raise OmipError(f"No native {spec} for {here}, and it has no Python version. {available}.")


def skip_for_stock(plan: Plan, spec: str) -> bool:
    """Whether ``spec`` is met by the stock package for it, installed in the library folder."""
    stock = STOCK.get(spec)
    if not stock or plan.read_record is None or plan.read_record(record_path(plan.libs, stock)) is None:
        return False
    plan.logs.append(f"Skipping {spec}: {stock} is installed in {plan.libs} and stands in for it.")
    return True


def look_up(plan: Plan, spec: str, version: Optional[str], indexes: list[str]):
    """``spec``'s package JSON and the index it's on, the first of ``indexes`` that has it.

    Returns (None, None) when none has it, and (False, None) when it's frozen
    into the firmware and micropython-lib, which lists its files, didn't answer.
    """
    for index in indexes:
        channel = f"{plan.cp_major}.x" if index == ADAFRUIT and plan.circuitpython else plan.channel
        try:
            body = plan.read_json(f"{index}/package/{channel}/{spec}/{version or 'latest'}.json")
        except OmipError:
            if index != UPSTREAM or plan.firmware is None:
                raise
            answer = plan.firmware([spec], plan.libs)
            if not answer or answer[0][0] != "frozen":
                raise
            plan.logs.append(f"Skipping {spec}: it's frozen into this firmware, and {index} didn't answer.")
            return False, None
        if body is not None:
            return body, index
    return None, None


def is_board_config(body: dict) -> bool:
    """Whether a package JSON is a board's: it installs ``board_config`` or ``board_peripherals``.

    A compiled channel lists them as ``.mpy`` files.
    """
    return any(path in BOARD_CONFIG_FILES for path, _ in [*body.get("hashes", ()), *body.get("urls", ())])


def board_config_for_here(plan: Plan, spec: str, version: Optional[str], indexes: list[str], body: Optional[dict]):
    """The (name, JSON, index) of the CircuitPython board config to install for ``spec``, or None.

    On CircuitPython a board's plain name brings its ``cp-`` config, and when
    the plain name is only a MicroPython config, with no CircuitPython one to
    take its place, the install stops before a write. On MicroPython a ``cp-``
    config stops it the same way. ``body`` is spec's JSON, or None when no
    index has spec.
    """
    if not plan.circuitpython:
        if spec.startswith(CP_PREFIX) and body is not None and is_board_config(body):
            raise OmipError(f"{spec} is a board config for CircuitPython. On MicroPython, install {spec[len(CP_PREFIX):]}")
        return None
    if spec.startswith(CP_PREFIX) or (body is not None and not is_board_config(body)):
        return None
    twin = CP_PREFIX + spec
    found, where = look_up(plan, twin, version, indexes)
    if found:
        if body is not None:
            plan.logs.append(f"Installing {twin}, the CircuitPython config for {spec}")
        return twin, found, where
    if body is None:
        return None
    named = f"{twin}@{version}" if version else twin
    message = f"{spec} is a board config for MicroPython, and there's no CircuitPython one, {named}, on {', '.join(indexes)}"
    if INDEX in indexes:
        # Board configs nobody has run on a board yet, looked in only to say so.
        untested_index = INDEX + "/untested"
        try:
            untested = plan.read_json(f"{untested_index}/package/{plan.channel}/{twin}/{version or 'latest'}.json")
        except OmipError:
            untested = None
        if untested:
            message += f". It's on the index of configs not yet tested on a board: mcuctl omip {named} --index {untested_index}"
    raise OmipError(message)


def _is_url(spec: str) -> bool:
    return spec.startswith(_URL_PREFIXES)


def _rewrite_url(url: str, version: Optional[str]) -> str:
    for host, form in _HOSTS.items():
        if url.startswith(host):
            parts = url[len(host) :].split("/")
            return "https://" + form.format(parts[0], parts[1], version or "HEAD", p="/".join(parts[2:]))
    return url


def _read_json(url: str) -> Optional[dict]:
    body = fetch(url)
    if body is None:
        return None
    try:
        return json.loads(body)
    except ValueError as e:
        raise OmipError(f"Not JSON at {url}: {e}") from e


#: Where a pre-release sorts among the releases of one version: 0.8.3.dev4 < 0.8.3a1 < 0.8.3b1 < 0.8.3rc1 < 0.8.3.
_PRE = (("rc", 3), ("a", 1), ("b", 2))


def version_key(text: str) -> tuple:
    """A key that sorts versions as the board's ``omip._version_key`` does.

    The forms are a release's: 0.8.3, 0.8.3.dev4, 0.8.3rc1 (or a1, b1) and
    0.8.3.post1. Raises ValueError for anything else.
    """
    release: list[int] = []
    pre = None
    post = -1
    dev = None
    for part in text.split("."):
        if part.startswith("dev") and part[3:].isdigit() and release:
            dev = int(part[3:])
            continue
        if part.startswith("post") and part[4:].isdigit() and release:
            post = int(part[4:])
            continue
        digits = 0
        while digits < len(part) and part[digits].isdigit():
            digits += 1
        if not digits or pre is not None or post >= 0 or dev is not None:
            raise ValueError(f"Not a version: {text!r}")
        release.append(int(part[:digits]))
        tail = part[digits:]
        if tail:
            for tag, rank in _PRE:
                if tail.startswith(tag) and tail[len(tag) :].isdigit():
                    pre = (rank, int(tail[len(tag) :]))
                    break
            else:
                raise ValueError(f"Not a version: {text!r}")
    while len(release) > 1 and release[-1] == 0:
        release.pop()
    if pre is None:
        # A dev release with no pre-release comes before them all.
        pre = (0, 0) if dev is not None and post < 0 else (4, 0)
    return tuple(release), pre, post, (1 << 30) if dev is None else dev


def _newer_than(have: str, need: str) -> bool:
    try:
        return version_key(have) >= version_key(need)
    except ValueError:
        return False


def check_needs(plan: Plan) -> None:
    """Stop before a file is copied when a package needs a newer copy of another than the board would run.

    The board's own rule, ``omip._check_needs``: a package's deps can name the
    oldest version that will do, as ``["omnipython", ">=0.8.3"]``. The copy that
    runs is the firmware's when it froze the package in and that copy comes
    first, omnipython-stock's when that stands in, and otherwise the index's.
    """
    needs = [need for need in plan.needs if need[2] not in plan.missing_features]
    if not needs:
        return
    firmware = (plan.firmware_packages(plan.libs) if plan.firmware_packages else None) or {}
    for who, who_version, spec, need in needs:
        try:
            version_key(need)
        except ValueError:
            raise OmipError(f"{who} {who_version} needs {spec} {need}, which isn't a version omip can read") from None
        wanted = f"{who} {who_version} needs {spec} {need} or newer. "
        flash = f"Flash a firmware with {spec} {need} or newer"
        stock = STOCK.get(spec)
        record = plan.read_record(record_path(plan.libs, stock)) if stock and plan.read_record else None
        if spec in plan.builtins:
            have = plan.builtins[spec] or firmware.get(spec, "")
            if _newer_than(have, need):
                continue
            raise OmipError(wanted + f"This firmware has built-in {spec} {have or 'of no known version'}. {flash}")
        if spec in firmware:
            if _newer_than(firmware[spec], need):
                continue
            raise OmipError(wanted + f"This firmware has {spec} {firmware[spec]} frozen in, which runs ahead of a copy in {plan.libs}. {flash}")
        if spec in plan.frozen:
            raise OmipError(
                wanted + f"This firmware has {spec} frozen in and doesn't say which version, "
                f"and that copy runs ahead of one in {plan.libs}. {flash}"
            )
        if record is not None:
            if _newer_than(record[0], need):
                continue
            raise OmipError(
                wanted + f"{stock} {record[0] or 'of no known version'} in {plan.libs} stands in for it. Install {stock} again for a newer one"
            )
        have, where = plan.versions.get(spec, ("", ""))
        if _newer_than(have, need):
            continue
        if not where:
            raise OmipError(wanted + f"Cannot determine which version of {spec} would run")
        raise OmipError(wanted + f"The newest {spec} on {where} is {have or 'of no known version'}")


def _allows_requirements(plan: Plan, asked: str, spec: str, body: dict, dependency: bool) -> bool:
    features = () if plan.force else body.get("requires", ())
    heap = body.get("exec_heap") if not plan.circuitpython and plan.platform == "esp32" else None
    scan = plan.requirement_scan
    if scan is not None:
        scan.features.update(features)
        scan.heap |= bool(heap)
        return True
    for feature in features:
        if not plan.features[feature]:
            if dependency and asked not in plan.requested and spec not in plan.requested:
                plan.logs.append(f"Skipping {spec}: it needs {feature}, which this board lacks")
                plan.missing_features.update((asked, spec))
                return False
            raise OmipError(f"{spec} needs {feature}, which this board lacks. Use --force to install anyway")
    if heap and plan.exec_heap is not None and plan.exec_heap < heap:
        plan.logs.append(
            f"Warning: {spec} needs {heap} bytes of executable heap; largest free block is {plan.exec_heap} bytes"
        )
    return True


def walk(plan: Plan, spec: str, version: Optional[str], indexes: list[str], owner: Optional[Root] = None) -> Optional[str]:
    """Add the files of ``spec``, and of everything it needs, to ``plan``.

    ``owner`` is the root whose folder ``spec``'s files land in; with none,
    ``spec`` is a root of its own.

    Returns:
        The name ``spec``'s record goes by, or None when nothing of it is
        installed (the firmware or a stock package has it).
    """
    scan = plan.requirement_scan
    if scan is not None:
        # Skipping a branch can expose another version or index of a package
        # that the first visit would have hidden.
        key = (spec, version, tuple(indexes), plan.libs, owner is None, not plan.roots)
        if key in scan.visited or (spec in plan.seen and not scan.features):
            return plan.names.get(spec)
        scan.visited.add(key)
    elif spec in plan.seen:
        return plan.names.get(spec)
    try:
        return _walk(plan, spec, version, indexes, owner)
    except OmipError:
        # A branch with an unmet requirement can hide a missing package.
        # Resolve errors on the second walk once the board's features are known.
        if scan is None or not scan.features:
            raise
        return None


def _walk(plan: Plan, spec: str, version: Optional[str], indexes: list[str], owner: Optional[Root]) -> Optional[str]:
    dependency = bool(plan.roots)
    if plan.roots and skip_for_stock(plan, spec):
        return None
    plan.seen.add(spec)
    asked = spec
    entry = Root()
    package = Package(record_name(spec), version or "")
    if owner is None:
        owner = entry
        plan.roots.append(entry)
    source = indexes[0]
    base = None
    if _is_url(spec):
        url = _rewrite_url(spec, version)
        if spec.endswith((".py", ".mpy")):
            name = spec.rsplit("/", 1)[-1]
            if frozen_part(plan, spec, [name])[1]:
                return None
            plan.files.append(PlannedFile(name, url, root=owner, package=package))
            plan.names[spec] = package.name
            return package.name
        if not spec.endswith(".json"):
            url = url.rstrip("/") + "/package.json"
        body = plan.read_json(url)
        if body is None:
            raise OmipError(f"Package not found: {url}")
        base = url.rpartition("/")[0]
    else:
        body, where = look_up(plan, spec, version, indexes)
        if body is False:
            return None
        found = board_config_for_here(plan, spec, version, indexes, body)
        if found:
            spec, body, where = found
            package.name = spec
            plan.seen.add(spec)
        elif body is None:
            raise OmipError(f"Package not found: {spec} (looked on {', '.join(indexes)})")
        source = where
        indexes = [source]
    if body.get("desktop_only") and not plan.force and plan.platform not in (
        "unix", "linux", "darwin", "freebsd", "win32", "android", "webassembly", "emscripten",
    ):
        raise OmipError(f"{spec} is desktop-only and cannot be installed on {plan.platform}. Use --force to allow it")
    package.version = body.get("version") or package.version
    folder = body.get("target")
    if folder:
        # Its own folder: what it needs is a root of its own, bound for the library folder.
        if entry is not owner:
            plan.roots.append(entry)
            owner = entry
        entry.folder = beside(plan.target, folder)
        if entry is plan.roots[0]:
            plan.libs = libs_for_app(plan.target)
    hashes = list(body.get("hashes", ()))
    urls = list(body.get("urls", ()))
    empty = not hashes and not urls and "native" not in body and "native_v2" not in body
    stand_in = not folder and skip_stand_in(plan, spec, body.get("stands_in_for"))
    if stand_in:
        hashes = urls = []
    elif not folder:
        if "native" in body or "native_v2" in body:
            hashes, urls = pick_native(plan, spec, body.get("native_v2", {}), hashes, urls, entry is not plan.roots[0])
        drop, whole = frozen_part(plan, spec, [path for path, _ in hashes] + [path for path, _ in urls])
        if drop or whole:
            plan.frozen.append(spec)
        if whole:
            hashes = urls = []
        elif drop:
            hashes = [h for h in hashes if not in_modules(h[0], drop)]
            urls = [u for u in urls if not in_modules(u[0], drop)]
    if (hashes or urls or (empty and not stand_in)) and not _allows_requirements(plan, asked, spec, body, dependency):
        if plan.roots[-1] is entry:
            plan.roots.pop()
        return None
    plan.names[asked] = plan.names[spec] = package.name
    plan.versions[spec] = (package.version, source)
    if empty:
        # A manifest with no payload can replace an older record that owned files.
        plan._empty_packages.append(package)
    for path, short_hash in hashes:
        plan.files.append(PlannedFile(path, f"{source}/file/{short_hash[:2]}/{short_hash}", short_hash, owner, package))
    # A URL file whose sha256 the package gives is left alone when the copy there matches.
    known = dict(body.get("url_hashes", ()))
    for path, url in urls:
        if base and not _is_url(url):
            url = f"{base}/{url[2:] if url.startswith('./') else url}"
        plan.files.append(PlannedFile(path, _rewrite_url(url, version), known.get(path), owner, package))
    def need(name: Optional[str]) -> None:
        if name and name != package.name:
            plan.requires.setdefault(package.name, set()).add(name)

    for dep, dep_version in body.get("deps", ()):
        if dep_version and dep_version.startswith(">="):
            # The oldest version that will do, not one to fetch: the newest is
            # looked up, and check_needs holds the copy that runs to it.
            plan.needs.append((package.name, package.version, dep, dep_version[2:]))
            dep_version = None
        need(walk(plan, dep, dep_version, indexes, None if folder else owner))
    for dep, dep_version in body.get("upstream", ()):
        # micropython-lib is for MicroPython: CircuitPython's own libraries come
        # from Adafruit's bundle, so only a URL means anything there.
        if plan.circuitpython and not _is_url(dep):
            plan.logs.append(f"Skipping {dep}: it's for MicroPython")
        else:
            need(walk(plan, dep, dep_version, [UPSTREAM]))
    if plan.circuitpython:
        # What it needs from Adafruit's bundle in place of those.
        for dep, dep_version in body.get("circuitpython", ()):
            need(walk(plan, dep, dep_version, [ADAFRUIT]))
    else:
        # What only MicroPython takes, such as a bus driver built on ``machine``.
        for dep, dep_version in body.get("micropython", ()):
            need(walk(plan, dep, dep_version, indexes, None if folder else owner))
    return package.name
