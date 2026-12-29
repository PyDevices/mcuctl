# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""
Official firmware: a catalog of boards, the images each one has, and the
download.

Boards and their images come from *sources*. A source answers two questions:
which boards it has (``boards``), and which firmware files one board has
(``firmware``). Everything else here, the CLI's ``download-tree``,
``download-list`` and ``download`` and the browser's Firmware dialog, shows
whatever the configured sources return.

The source is MicroPython's own download site, read the way the site
itself is built:

* ``https://micropython.org/resources/boards/index.json`` lists every board.
  MicroPython's ``tools/autobuild/build-downloads.py`` writes it from each
  ``ports/<port>/boards/<BOARD>/board.json``, so it carries the board's port,
  MCU, vendor, product name, variants and ``deploy_options.flash_offset``.
* ``https://micropython.org/download/<BOARD>/`` is the board's page. Its links
  to ``/resources/firmware/`` are the files, named by the autobuild's contract
  ``<BOARD>[-<VARIANT>]-<YYYYMMDD>-v<version>.<ext>``; a version with
  ``-preview.`` in it is a nightly. The firmware directory itself has no
  listing, so the page is the only list of files.

A second source reads OmniPython's own firmware releases on GitHub
(``PyDevices/omnipython-builds``): each release carries a ``firmware.json``
manifest that names every build, its files, their checksums and flash offsets.

How this was worked out, and how to check it still holds, is in
``docs/how-it-works/firmware-downloads.md``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request
from contextlib import nullcontext
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, Optional
from urllib.parse import quote, unquote, urlparse

MICROPYTHON_ORG = "https://micropython.org"
MICROPYTHON_BOARD_INDEX = MICROPYTHON_ORG + "/resources/boards/index.json"
# A board's board.json, for a board the catalog doesn't carry (the flash
# offset of a board built from a local tree): same file the index is made of.
MP_BOARD_JSON_PREFIX = (
    "https://raw.githubusercontent.com/micropython/micropython/master/ports"
)

OMNIPYTHON_BUILDS_REPO = "PyDevices/omnipython-builds"
OMNIPYTHON_LIBRARY_REPO = "PyDevices/omnipython"
GITHUB_API = "https://api.github.com"
#: How many of a repo's newest releases a board's file list looks through.
RELEASES_SCANNED = 10
#: The release list is read in pages of this size, at most this many pages.
RELEASE_PAGE_SIZE = 100
RELEASE_PAGES_MAX = 5

DOWNLOAD_BOARD_HELP = (
    "Board name or build id. For OmniPython you can also use the release image's "
    "filename with or without the extension, or the board name in it. "
    "If several builds match, mcuctl lists them."
)
DOWNLOAD_VERSION_HELP = (
    "OmniPython firmware set version or tag (e.g. 2026.12.28), or with --source micropython "
    "a MicroPython version (e.g. 1.28.0). "
    "If it isn't found, mcuctl lists available versions, newest first."
)

NIGHTLY_HELP = "Download the rolling OmniPython nightly (requires --source omnipython)"
NIGHTLY_MANIFEST = "nightly-firmware.json"

CACHE_ROOT = Path.home() / ".mcuctl" / "firmware-cache"
INDEX_TTL_SEC = 24 * 3600
#: A board's page changes with every nightly; an hour keeps a session snappy.
PAGE_TTL_SEC = 3600

USER_AGENT = "mcuctl (MicroPython firmware download)"

#: How each port's boards are flashed from a downloaded image: ``esptool``
#: writes an ESP ``.bin``, ``uf2`` copies a ``.uf2`` to the bootloader drive.
#: Ports missing here have images in other formats (``.dfu``, ``.hex``) that
#: mcuctl doesn't write; their boards aren't in the catalog.
FLASHERS = {
    "esp32": "esptool",
    "rp2": "uf2",
    "samd": "uf2",
    "nrf": "uf2",
    "mimxrt": "uf2",
    "stm32": "dfu",
}
PORT_ORDER = ("esp32", "rp2", "samd", "nrf", "mimxrt", "stm32")
#: Ports whose boards are flashable only from OmniPython's own releases, which
#: name each file's address (a board's ``.dfu`` from micropython.org isn't written).
OMNIPYTHON_ONLY_PORTS = ("stm32",)

FLASH_PORT_HELP = "Pass --port unless the port can be inferred from --artifact."
FLASH_ERASE_HELP = (
    "Erase all ESP32 flash first. This deletes your files. Without --erase, mcuctl "
    "stops if it detects that the image would move or overwrite the filesystem."
)
FLASH_PORT_ERROR = "mcuctl firmware flash needs --port when the port cannot be inferred from --artifact."

Fetcher = Callable[[str, float], str]


# --------------------------------------------------------------------------- #
# Fetching and caching
# --------------------------------------------------------------------------- #

def cache_root() -> Path:
    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    (CACHE_ROOT / "index").mkdir(exist_ok=True)
    (CACHE_ROOT / "files").mkdir(exist_ok=True)
    return CACHE_ROOT


def _github_token() -> str:
    return os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""


def _request(url: str) -> urllib.request.Request:
    """A request for ``url``. GitHub's API gets the token from ``GH_TOKEN`` or
    ``GITHUB_TOKEN`` when one is set: that is how a draft release's files are
    reached, and it lifts the anonymous rate limit."""
    headers = {"User-Agent": USER_AGENT}
    if urlparse(url).hostname == "api.github.com":
        headers["Accept"] = (
            "application/octet-stream" if "/releases/assets/" in url else "application/vnd.github+json"
        )
        token = _github_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
    return urllib.request.Request(url, headers=headers)


class _DropAuthOffHost(urllib.request.HTTPRedirectHandler):
    """GitHub redirects an asset download to a signed storage URL that refuses
    a second credential, so the token goes only to the host that was asked."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urlparse(newurl).hostname != urlparse(req.full_url).hostname:
            new.headers.pop("Authorization", None)
            new.headers.pop("Accept", None)
        return new


def _open(req: urllib.request.Request, timeout: float):
    if req.has_header("Authorization"):
        return urllib.request.build_opener(_DropAuthOffHost).open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def default_fetch(url: str, timeout: float = 30.0) -> str:
    with _open(_request(url), timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _fresh_github_json(url: str, fetch: Optional[Fetcher]) -> Any:
    if fetch:
        return json.loads(fetch(url, 30.0))
    req = _request(url)
    req.add_header("Cache-Control", "no-cache")
    with _open(req, 30.0) as resp:
        return json.load(resp)


def _safe(name: str) -> str:
    return re.sub(r"[^\w.-]+", "_", name or "unknown")


def _load_cached(path: Path, ttl: float) -> Optional[str]:
    try:
        if not path.is_file() or time.time() - path.stat().st_mtime > ttl:
            return None
        return path.read_text("utf-8")
    except OSError:
        return None


def _save_cached(path: Path, text: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except OSError:
        pass


def _fetch_cached(
    url: str, cache: Path, ttl: float, fetch: Optional[Fetcher], force: bool
) -> str:
    if not force:
        text = _load_cached(cache, ttl)
        if text is not None:
            return text
    text = (fetch or default_fetch)(url, 30.0)
    _save_cached(cache, text)
    return text


def _github_asset_url(release: dict[str, Any], asset: dict[str, Any]) -> str:
    # A draft's public URL answers 404; its files are reached through the API.
    return asset["url"] if release.get("draft") else asset["browser_download_url"]


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def normalize_flash_offset(raw: Any) -> str:
    """Normalize board.json flash_offset values (``0``, ``0x0``, ``0x2000``)."""
    s = str(raw).strip()
    if not s:
        return "0x0"
    try:
        return hex(int(s, 0))
    except ValueError:
        return s if s.lower().startswith("0x") else f"0x{s}"


def artifact_kind(url: str) -> str:
    """A firmware file's kind from its name: ``bin``, ``uf2``, ``app-bin``, ``hex``…"""
    name = unquote(urlparse(url or "").path.rsplit("/", 1)[-1]).lower()
    for kind in ("app-bin", "meta.zip"):
        if name.endswith("." + kind):
            return kind
    return name.rsplit(".", 1)[-1] if "." in name else ""


def _is_preview_version(version: str) -> bool:
    return "preview" in (version or "").lower()


def _version_key(version: str) -> tuple:
    """Sort key for ``1.28.0`` / ``1.30.0-preview.95.g5b5f06cb48``."""
    base, _, rest = (version or "").lstrip("v").partition("-")
    nums = tuple(int(n) if n.isdigit() else 0 for n in base.split("."))
    m = re.search(r"preview\.(\d+)", rest)
    # A release sorts after its own previews.
    return nums + ((int(m.group(1)),) if m else (1 << 30,))


def _sort_files(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Releases newest first, then previews newest first."""
    releases = [d for d in items if d["channel"] == "release"]
    previews = [d for d in items if d["channel"] == "preview"]
    for group in (releases, previews):
        group.sort(key=lambda d: (_version_key(d["version"]), d.get("date", "")), reverse=True)
    return releases + previews


# --------------------------------------------------------------------------- #
# Sources
# --------------------------------------------------------------------------- #

class FirmwareSource:
    """Where a catalog's boards and their firmware files come from.

    ``boards`` returns board entries::

        {"source", "board", "vendor", "model", "title", "family", "port",
         "info_url", "variants": {name: description}, "flash_offset",
         "features"}

    ``firmware`` returns one board's files, any order::

        {"name", "version", "date", "url", "kind", "variant", "channel",
         "offset"}

    ``kind`` is the file's format (``bin``, ``uf2``, ``hex``…), ``variant``
    is ``""`` for the board's default build, ``channel`` is ``release`` or
    ``preview``, and ``offset`` is where an ESP ``.bin`` is written (``""``
    when it isn't one).
    """

    name = ""
    #: What ``--source`` calls it.
    key = ""
    label = ""

    def boards(self, *, fetch: Optional[Fetcher] = None, force: bool = False) -> list[dict[str, Any]]:
        raise NotImplementedError

    def firmware(
        self, board: dict[str, Any], *, fetch: Optional[Fetcher] = None, force: bool = False
    ) -> list[dict[str, Any]]:
        raise NotImplementedError


class MicroPythonOrg(FirmwareSource):
    """micropython.org: its board index and each board's download page."""

    name = "micropython.org"
    key = "micropython"
    label = "MicroPython (micropython.org)"

    def __init__(self, base: str = MICROPYTHON_ORG) -> None:
        self.base = base.rstrip("/")

    def boards(self, *, fetch: Optional[Fetcher] = None, force: bool = False) -> list[dict[str, Any]]:
        text = _fetch_cached(
            self.base + "/resources/boards/index.json",
            cache_root() / "index" / "micropython-boards.json",
            INDEX_TTL_SEC,
            fetch,
            force,
        )
        data = json.loads(text)
        if not isinstance(data, list):
            raise ValueError("micropython.org's board index isn't a list")
        return [b for b in (self._board(raw) for raw in data if isinstance(raw, dict)) if b]

    def _board(self, raw: dict[str, Any]) -> Optional[dict[str, Any]]:
        board = str(raw.get("id") or raw.get("build") or "")
        if not board:
            return None
        deploy = raw.get("deploy_options") if isinstance(raw.get("deploy_options"), dict) else {}
        offset = deploy.get("flash_offset")
        variants = raw.get("variants") if isinstance(raw.get("variants"), dict) else {}
        vendor = str(raw.get("vendor") or "")
        model = str(raw.get("product") or "")
        return {
            "source": self.name,
            "board": board,
            "vendor": vendor,
            "model": model,
            "title": f"{vendor} {model}".strip() or board,
            "family": str(raw.get("mcu") or ""),
            "port": str(raw.get("port") or ""),
            "info_url": f"{self.base}/download/{board}/",
            "variants": {str(k): str(v) for k, v in variants.items()},
            "flash_offset": normalize_flash_offset(offset) if offset not in (None, "") else "",
            "features": [str(f) for f in raw.get("features") or []],
        }

    def firmware(
        self, board: dict[str, Any], *, fetch: Optional[Fetcher] = None, force: bool = False
    ) -> list[dict[str, Any]]:
        name = board.get("board") or ""
        html = _fetch_cached(
            f"{self.base}/download/{name}/",
            cache_root() / "pages" / f"{_safe(name)}.html",
            PAGE_TTL_SEC,
            fetch,
            force,
        )
        files = parse_board_page(name, html, base=self.base)
        offset = board.get("flash_offset") or ""
        if not offset and board.get("port") == "esp32":
            from .firmware import esp32_flash_offset_for_family

            offset = esp32_flash_offset_for_family(board.get("family") or "")
        for f in files:
            f["offset"] = offset if f["kind"] == "bin" and board.get("port") == "esp32" else ""
        return files


def _omnipython_port(chip: str) -> str:
    return next((p for p in ("esp32", "rp2", "stm32") if chip.startswith(p)), chip)


class OmnipythonBuilds(FirmwareSource):
    """OmniPython's own firmware: the releases of ``PyDevices/omnipython-builds``.

    Each release has a ``firmware.json`` asset listing its builds. A build's
    ``id`` (``mp-s3-octal``, ``mp-p4-devkit``...) is the board name here, and
    its files come with a size and a sha256. A release that has no manifest
    isn't a firmware release and is skipped; a draft release shows up only to a
    caller with ``GH_TOKEN`` or ``GITHUB_TOKEN`` set.
    """

    name = "omnipython-builds"
    key = "omnipython"
    label = "OmniPython (omnipython-builds releases)"

    def __init__(self, repo: str = OMNIPYTHON_BUILDS_REPO, api: str = GITHUB_API) -> None:
        self.repo = repo
        self.api = api.rstrip("/")

    def _releases(self, fetch: Optional[Fetcher], force: bool) -> list[dict[str, Any]]:
        # A caller with a token sees draft releases and one without doesn't, so each
        # keeps its own copy of the list.
        who = "token" if _github_token() else "anon"
        cache = cache_root() / "index" / f"omnipython-releases-{who}.json"
        url = f"{self.api}/repos/{self.repo}/releases?per_page={RELEASE_PAGE_SIZE}"

        def all_pages(_url: str, timeout: float = 30.0) -> str:
            # GitHub lists a token holder's drafts ahead of every published release,
            # so a page can hold nothing but drafts: read on until a short page.
            rows: list[Any] = []
            for page in range(1, RELEASE_PAGES_MAX + 1):
                chunk = json.loads((fetch or default_fetch)(f"{url}&page={page}", timeout))
                if not isinstance(chunk, list):
                    raise ValueError(f"the release list for {self.repo} isn't a list")
                rows += chunk
                if len(chunk) < RELEASE_PAGE_SIZE:
                    break
            return json.dumps(rows)

        data = json.loads(_fetch_cached(url, cache, PAGE_TTL_SEC, all_pages, force))
        if not isinstance(data, list):
            raise ValueError(f"the release list for {self.repo} isn't a list")
        # Newest first by creation date: drafts and published sets sort together.
        releases = [r for r in data if isinstance(r, dict) and self._manifest_asset(r)]
        releases.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
        if not releases:
            cache.unlink(missing_ok=True)  # an empty list is not worth keeping
            hint = "" if _github_token() else " Draft releases show only with GH_TOKEN or GITHUB_TOKEN set."
            raise RuntimeError(f"{self.repo} has no release with a firmware.json that this caller can see.{hint}")
        return releases

    def _release_by_tag(self, tag: str, fetch: Optional[Fetcher]) -> dict[str, Any]:
        url = f"{self.api}/repos/{self.repo}/releases/tags/{quote(tag, safe='')}"
        release = _fresh_github_json(url, fetch)
        if not isinstance(release, dict) or release.get("tag_name") != tag:
            raise ValueError(f"{self.repo} did not return the release for {tag}")
        return release

    def _tagged_release(
        self, version: str, fetch: Optional[Fetcher], force: bool
    ) -> Optional[dict[str, Any]]:
        tags = [version]
        want = version.lstrip("v")
        if want and want[0].isdigit():
            tags += [f"firmware-{want}", f"v{want}"]
        for tag in dict.fromkeys(tags):
            try:
                release = self._release_by_tag(tag, fetch)
            except urllib.error.HTTPError as error:
                if error.code != 404:
                    raise
                continue
            if self._manifest_asset(release):
                return release
        # The published-tag endpoint does not expose drafts. A token holder
        # can still name one through the release list.
        if _github_token():
            for release in self._releases(fetch, force):
                if release.get("draft") and release["tag_name"] in tags:
                    return release
        return None

    @staticmethod
    def _manifest_asset(
        release: dict[str, Any], name: str = "firmware.json"
    ) -> Optional[dict[str, Any]]:
        return next((a for a in release.get("assets") or [] if a.get("name") == name), None)

    @staticmethod
    def _parse_manifest(text: str, name: str, tag: str) -> dict[str, Any]:
        data = json.loads(text)
        if not isinstance(data, dict) or not isinstance(data.get("builds"), list):
            raise ValueError(f"{name} of release {tag} has no builds list")
        return data

    def _manifest(
        self, release: dict[str, Any], fetch: Optional[Fetcher], force: bool
    ) -> dict[str, Any]:
        asset = self._manifest_asset(release)
        tag = str(release.get("tag_name"))
        text = _fetch_cached(
            _github_asset_url(release, asset),
            cache_root() / "pages" / f"omnipython-{_safe(tag)}.json",
            PAGE_TTL_SEC,
            fetch,
            force,
        )
        return self._parse_manifest(text, "firmware.json", tag)

    def boards(self, *, fetch: Optional[Fetcher] = None, force: bool = False) -> list[dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for rel in self._releases(fetch, force)[:RELEASES_SCANNED]:
            self._add_boards(out, self._manifest(rel, fetch, force))
        return list(out.values())

    def _add_boards(self, out: dict[str, dict[str, Any]], manifest: dict[str, Any]) -> None:
        for b in manifest["builds"]:
            entry = self._board(b)
            if entry:
                # Keep the newest board details, but accept older filenames too.
                board = out.setdefault(entry["board"], entry)
                board.setdefault("asset_names", []).extend(self._asset_names(b, manifest))
                aliases = board.setdefault("asset_aliases", [])
                for file in b.get("files") or []:
                    if file.get("role") in ("flash", "uf2") and file.get("name"):
                        suffix = Path(file["name"]).suffix
                        for alias in b.get("asset_aliases") or []:
                            aliases.extend((alias, alias + suffix))

    @staticmethod
    def _asset_names(build: dict[str, Any], manifest: dict[str, Any]) -> list[str]:
        """Names from the release image, with and without its set version."""
        tag = str(manifest.get("tag") or "")
        version = manifest.get("version") or tag.removeprefix("firmware-")
        prefix = f"omnipython-{version}-"
        names = []
        for file in build.get("files") or []:
            if file.get("role") not in ("flash", "uf2") or not file.get("name"):
                continue
            path = Path(file["name"])
            stem = path.stem
            aliases = [stem]
            if stem.startswith(prefix):
                short = stem[len(prefix):]
                aliases.append(short)
                # MicroPython images can omit the interpreter prefix.
                if build["id"].startswith("mp-") and not short.startswith("mp-"):
                    aliases.extend((f"mp-{short}", f"{prefix}mp-{short}"))
            elif tag and stem.endswith(f"-{tag}"):
                aliases.append(stem.removeprefix("omnipython-").removesuffix(f"-{tag}"))
            for alias in aliases:
                names.extend((alias, alias + path.suffix))
        return names

    def _board(self, build: dict[str, Any]) -> Optional[dict[str, Any]]:
        ident = str(build.get("id") or "")
        if not ident:
            return None
        chip = str(build.get("chip") or "")
        port = _omnipython_port(chip)
        label = str(build.get("label") or ident)
        interpreter = str(build.get("interpreter") or ("circuitpython" if ident.startswith("cp-") else "micropython"))
        return {
            "source": self.name,
            "board": ident,
            "vendor": "",
            "model": label,
            "title": label,
            "family": chip,
            "port": port,
            "info_url": f"https://github.com/{self.repo}/releases",
            "variants": {},
            "flash_offset": normalize_flash_offset(build.get("flash_offset") or "0x0") if port == "esp32" else "",
            "features": [],
            "interpreter": interpreter,
            # What the firmware calls itself once it runs: MicroPython's
            # ``sys.implementation._build`` is ``BOARD[-VARIANT]``, CircuitPython's
            # ``board.board_id`` is the board.
            "build_board": str(build.get("board") or ""),
            "build_variant": str(build.get("variant") or ""),
            "board_configs": list(build.get("board_configs") or []),
        }

    def firmware(
        self, board: dict[str, Any], *, fetch: Optional[Fetcher] = None, force: bool = False
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for rel in self._releases(fetch, force)[:RELEASES_SCANNED]:
            manifest = self._manifest(rel, fetch, force)
            out.extend(self._release_files(board, rel, manifest))
        return out

    def _release_files(
        self, board: dict[str, Any], rel: dict[str, Any], manifest: dict[str, Any], *, nightly: bool = False
    ) -> list[dict[str, Any]]:
        out = []
        build = next((b for b in manifest["builds"] if b.get("id") == board["board"]), None)
        if build is None:
            return []
        tag = str(rel.get("tag_name") or manifest.get("tag") or "")
        by_name = {a.get("name"): a for a in rel.get("assets") or []}
        channel = "preview" if manifest.get("preview") or rel.get("prerelease") else "release"
        release_name = str(rel.get("name") or tag)
        date = re.sub(r"\D", "", str(manifest.get("built") or ""))[:12]
        for f in build.get("files") or []:
            role, name = f.get("role"), str(f.get("name") or "")
            dfu = board["port"] == "stm32"
            if role not in (("flash", "wifi", "romfs") if dfu else ("flash", "app", "uf2")):
                continue
            if nightly and role == "app":
                continue
            asset = by_name.get(name)
            if asset is None:
                raise RuntimeError(
                    f"release {tag} lists {name} for {board['board']} but has no such file"
                )
            offset = ""
            if dfu:
                # The file's name carries where it goes: ``...firmware0-at-0x08040000.bin``.
                at = re.search(r"-at-(0x[0-9a-fA-F]+)\.\w+$", name)
                offset = normalize_flash_offset(at.group(1)) if at else ""
            if board["port"] == "esp32":
                if role == "flash":
                    offset = board["flash_offset"]
                elif role == "app":
                    offset = normalize_flash_offset(build.get("app_offset") or "0x10000")
            if nightly and (
                not re.fullmatch(r"[A-Za-z0-9_.-]+", name)
                or name in (".", "..")
            ):
                raise RuntimeError(f"nightly lists an invalid filename: {name!r}")
            out.append(
                {
                    "name": name,
                    "version": tag,
                    "date": date,
                    "url": asset["url"] if nightly else _github_asset_url(rel, asset),
                    "kind": "dfu" if dfu else ("app-bin" if role == "app" else artifact_kind(name)),
                    "role": role,
                    "variant": "",
                    "channel": channel,
                    "offset": offset,
                    "sha256": str(f.get("sha256") or ""),
                    "release": release_name,
                }
            )
        return out


def parse_board_page(board: str, html: str, base: str = MICROPYTHON_ORG) -> list[dict[str, Any]]:
    """The firmware files a micropython.org board page links to.

    Filenames follow the autobuild's contract::

        ESP32_GENERIC_P4-20260406-v1.28.0.bin           variant ""
        ESP32_GENERIC_P4-C6_WIFI-20260406-v1.28.0.bin   variant "C6_WIFI"
        RPI_PICO-20260929-v1.30.0-preview.95.g5b5f06cb48.uf2
    """
    # A variant starts with a letter, so the 8-digit date is never one.
    file_re = re.compile(
        rf"{re.escape(board)}(?:-([A-Za-z_][A-Za-z0-9_]*))?-(\d{{8}})-v(.+?)"
        r"\.(app-bin|meta\.zip|[a-z0-9]+)$",
        re.I,
    )
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rel in re.findall(r'href="(/resources/firmware/[^"]+)"', html, flags=re.I):
        filename = unquote(rel.rsplit("/", 1)[-1])
        m = file_re.fullmatch(filename)
        if not m:
            continue
        url = base + rel
        if url in seen:
            continue
        seen.add(url)
        version = m.group(3)
        out.append(
            {
                "name": filename,
                "version": version,
                "date": m.group(2),
                "url": url,
                "kind": m.group(4).lower(),
                "variant": m.group(1) or "",
                "channel": "preview" if _is_preview_version(version) else "release",
                "offset": "",
            }
        )
    return out


#: The sources the catalog reads when no ``--source`` is given, in order. A
#: board found in two keeps the first one's entry.
SOURCES: list[FirmwareSource] = [OmnipythonBuilds()]

#: Every source ``--source`` can name. A board missing from the named source is
#: an error, never a quiet switch to the other one.
SELECTABLE_SOURCES: list[FirmwareSource] = [MicroPythonOrg(), OmnipythonBuilds()]
DEFAULT_SOURCE = "omnipython"


def configured_sources() -> list[FirmwareSource]:
    return list(SOURCES)


def sources_for(key: str = "") -> Optional[list[FirmwareSource]]:
    """The one source ``key`` names (``micropython``, ``omnipython``), or None for the configured ones."""
    if not key:
        return None
    for s in configured_sources() + SELECTABLE_SOURCES:
        if s.key == key:
            return [s]
    known = ", ".join(s.key for s in SELECTABLE_SOURCES)
    raise RuntimeError(f"unknown firmware source {key!r}; the sources are: {known}")


def _source_named(name: str) -> FirmwareSource:
    for s in configured_sources() + SELECTABLE_SOURCES:
        if s.name == name:
            return s
    raise RuntimeError(f"unknown firmware source {name!r}")


# --------------------------------------------------------------------------- #
# The catalog
# --------------------------------------------------------------------------- #

def load_catalog(
    *,
    fetch: Optional[Fetcher] = None,
    force: bool = False,
    sources: Optional[list[FirmwareSource]] = None,
    source: str = "",
) -> list[dict[str, Any]]:
    """Every board the sources list whose port mcuctl can flash, sorted.

    ``source`` names one source (``sources_for``) in place of the configured ones.
    """
    if sources is None:
        sources = sources_for(source)
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for source in sources if sources is not None else configured_sources():
        for b in source.boards(fetch=fetch, force=force):
            if b["port"] not in FLASHERS or b["board"].upper() in seen:
                continue
            if b["port"] in OMNIPYTHON_ONLY_PORTS and b["source"] != OmnipythonBuilds.name:
                continue
            seen.add(b["board"].upper())
            merged.append(b)
    order = {p: i for i, p in enumerate(PORT_ORDER)}
    merged.sort(
        key=lambda b: (order.get(b["port"], 99), b["vendor"].lower(), b["model"].lower(), b["board"])
    )
    return merged


INTERPRETER_NAMES = {"micropython": "MicroPython", "circuitpython": "CircuitPython"}


def board_label(b: dict[str, Any]) -> str:
    named = f"{b.get('vendor', '')} {b.get('model', '')}".strip()
    interp = INTERPRETER_NAMES.get(b.get("interpreter") or "", "")
    if named and interp:
        named = f"{named}, {interp}"
    return f"{named} ({b['board']})" if named else b["board"]


def catalog_tree(
    catalog: Optional[list[dict[str, Any]]] = None, **load_kw: Any
) -> dict[str, Any]:
    """The catalog grouped by port, each with the flasher its boards use."""
    interpreter = load_kw.pop("interpreter", "") or ""
    if catalog is None:
        catalog = load_catalog(**load_kw)
    ports: dict[str, dict[str, Any]] = {}
    for b in catalog:
        if interpreter and b.get("interpreter", "micropython") != interpreter:
            continue
        bucket = ports.setdefault(
            b["port"],
            {
                "port": b["port"],
                "kind": "boards",
                "flashable": True,
                "flasher": FLASHERS.get(b["port"], ""),
                "boards": [],
            },
        )
        bucket["boards"].append(
            {
                "board": b["board"],
                "vendor": b["vendor"],
                "model": b["model"],
                "family": b["family"],
                "title": b["title"],
                "label": board_label(b),
                "info_url": b["info_url"],
                "catalogSource": b["source"],
                "popular": False,
                "variants": sorted(b["variants"]),
                "interpreter": b.get("interpreter", ""),
                "names": board_names(b),
                "runs": _runs(b),
            }
        )
    ordered = [ports[p] for p in PORT_ORDER if p in ports]
    used = sources_for(load_kw.get("source", "")) or configured_sources()
    return {"ports": ordered, "sources": [s.name for s in used]}


def _runs(b: dict[str, Any]) -> str:
    """What an OmniPython build calls itself once it runs ("" for other sources):
    MicroPython's ``sys.implementation._build``, CircuitPython's ``board.board_id``
    (or the start of it, for a build named ``<board_id>_single_app``)."""
    board = str(b.get("build_board") or "")
    if not board or b.get("interpreter") == "circuitpython":
        return board
    return f"{board}-{b['build_variant']}" if b.get("build_variant") else board


def find_variant(
    board: str, catalog: Optional[list[dict[str, Any]]] = None, **load_kw: Any
) -> Optional[dict[str, Any]]:
    """The catalog entry for ``board`` (case-insensitive), or None."""
    if catalog is None:
        catalog = load_catalog(**load_kw)
    want = (board or "").upper()
    for b in catalog:
        if b["board"].upper() == want:
            return b
    return None


find_board = find_variant


def _norm(text: str) -> str:
    """A name compared without case, spaces or punctuation: ``T-HMI`` is ``thmi``."""
    return re.sub(r"[^0-9a-z]+", "", (text or "").lower())


def board_names(entry: dict[str, Any]) -> list[str]:
    """The human names a catalog board answers to: its title, and each board a
    build's label lists (``ESP32-S3 with octal PSRAM (Qualia ESP32-S3, T-HMI)``
    names ``Qualia ESP32-S3`` and ``T-HMI``; ``A and B`` names both)."""
    title = str(entry.get("title") or "")
    names = [title] if title else []
    m = re.match(r"^(.*?)\s*\((.*)\)\s*$", title)
    head, inner = (m.group(1), m.group(2)) if m else (title, "")
    for part in [*re.split(r"\s+and\s+", head), *re.split(r",\s*", inner)]:
        part = part.strip()
        if part and part not in names:
            names.append(part)
    return names


def resolve_board(
    board: str,
    catalog: list[dict[str, Any]],
    *,
    interpreter: str = "",
) -> Optional[dict[str, Any]]:
    """Resolve a build id, a release image name or a board's name.

    A name matches a board whose title, or one of the boards its title lists,
    is that name (``T-HMI``, ``ESP32-S3-Touch-LCD-7``), or failing that, a
    title that contains it. ``interpreter`` (``micropython``,
    ``circuitpython``) narrows the choice. A name that fits more than one build
    is an error listing them, never a guess; one that fits none returns None.
    """
    pool = [b for b in catalog if not interpreter or b.get("interpreter", "micropython") == interpreter]
    exact = find_variant(board, catalog=pool)
    if exact:
        return exact
    want = _norm(board)
    if not want:
        return None
    named = [
        b for b in pool
        if any(_norm(n) == want for n in (*b.get("asset_names", ()), *b.get("board_configs", ())))
    ]
    if not named:
        # A historical filename selects the board. The download picker handles the version.
        historical = re.fullmatch(r"omnipython-[0-9]{4}[.][0-9]{2}[.][0-9]{2}(?:[.][0-9]+)?-(.+)", board, re.I)
        alias = _norm(historical[1]) if historical else want
        named = [b for b in pool if any(_norm(n) == alias for n in b.get("asset_aliases", ()))]
    if not named:
        named = [b for b in pool if any(_norm(n) == want for n in board_names(b))]
    if not named:
        named = [b for b in pool if want in _norm(str(b.get("title") or ""))]
    if len(named) == 1:
        return named[0]
    if not named:
        return None
    shown = [board_label(b) for b in named[:20]]
    more = f", and {len(named) - 20} more" if len(named) > 20 else ""
    hint = "" if interpreter else " or add --interpreter"
    raise RuntimeError(
        f"{board!r} names {len(named)} boards: {'; '.join(shown)}{more}. "
        f"Give the build id, the name in parentheses,{hint} to choose one"
    )


def match_running(
    catalog: list[dict[str, Any]], *, build: str = "", board_id: str = "", interpreter: str = ""
) -> list[dict[str, Any]]:
    """The catalog builds that fit the firmware a board runs now, best first.

    ``build`` is MicroPython's ``sys.implementation._build`` (``ESP32_GENERIC_S3-LCD_7``),
    ``board_id`` CircuitPython's ``board.board_id``. A build for the same board
    under the other interpreter (same title) follows the ones that match.
    """
    found: list[dict[str, Any]] = []
    b_up = (build or "").upper()
    cp_id = (board_id or "").lower()
    for b in catalog:
        bb = str(b.get("build_board") or "")
        if not bb:
            continue
        if b.get("interpreter") == "circuitpython":
            if cp_id and (bb.lower() == cp_id or bb.lower().startswith(cp_id + "_")):
                found.append(b)
        elif b_up:
            want = bb.upper() + (f"-{b['build_variant'].upper()}" if b.get("build_variant") else "")
            if want == b_up:
                found.append(b)
    titles = {b["title"] for b in found}
    twins = [b for b in catalog if b not in found and b["title"] in titles]
    if interpreter:
        found.sort(key=lambda b: b.get("interpreter") != interpreter)
    return found + twins


NEAREST_NAMES = 5


def nearest_ids(want: str, catalog: Optional[list[dict[str, Any]]], count: int = NEAREST_NAMES) -> list[str]:
    """The catalog ids closest to ``want``, closest first.

    An id is compared by its own name and, for a build, by the name it runs as
    (``ESP32_GENERIC_S31-ZERO``), so a MicroPython board and variant lands
    beside the id it belongs to.
    """
    import difflib

    want = (want or "").lower()
    scored = []
    for b in catalog or []:
        names = [b["board"], _runs(b), str(b.get("build_board") or "")]
        score = max(difflib.SequenceMatcher(None, want, n.lower()).ratio() for n in names if n)
        scored.append((-score, b["board"]))
    return [ident for _, ident in sorted(scored)[:count]]


def _cached_only(url: str, timeout: float = 30.0) -> str:
    raise RuntimeError("not cached")


def _other_source_has(
    board: str, source: str, mp_variant: str, interpreter: str
) -> Optional[FirmwareSource]:
    """The other source, when its catalog is already cached and has ``board``.

    Never fetches: a miss that would cost a download just names the flag.
    """
    other = next((s for s in SELECTABLE_SOURCES if s.key != source), None)
    if other is None:
        return None
    try:
        catalog = load_catalog(fetch=_cached_only, sources=[other])
        entry, _ = resolve_build(board, mp_variant, catalog, interpreter=interpreter)
    except Exception:  # noqa: BLE001 - a hint must never hide the real error
        return None
    return other if entry else None


def _not_in_catalog(
    board: str,
    source: str,
    catalog: Optional[list[dict[str, Any]]],
    mp_variant: str = "",
    interpreter: str = "",
) -> RuntimeError:
    source = source or DEFAULT_SOURCE
    asked = f"{board} --variant {mp_variant}" if mp_variant else board
    near = nearest_ids(f"{board}-{mp_variant}" if mp_variant else board, catalog)
    msg = (
        f"board not in the download catalog: {asked} (source {source}). "
        f"Closest catalog names: {', '.join(near) or 'none, the source has no flashable boards'}"
    )
    if source == OmnipythonBuilds.key:
        msg += ". You can also give --board a release asset name"
    other = _other_source_has(board, source, mp_variant, interpreter)
    if other is not None:
        msg += f". {other.name} lists it: add --source {other.key} to use that catalog"
    elif source == DEFAULT_SOURCE:
        msg += ". For micropython.org's builds, add --source micropython"
    else:
        msg += f". For OmniPython's builds, add --source {DEFAULT_SOURCE}"
    return RuntimeError(msg)


def resolve_build(
    board: str,
    mp_variant: str,
    catalog: list[dict[str, Any]],
    *,
    interpreter: str = "",
) -> tuple[Optional[dict[str, Any]], str]:
    """The catalog entry for a board name, and the variant left to ask it for.

    A catalog id (``mp-s31-zero``) is its own answer and keeps ``mp_variant``.
    A MicroPython board name with a variant (``ESP32_GENERIC_S31`` and ``ZERO``)
    names one build exactly when a catalog entry has that board and variant: the
    entry is the build, so no variant is left to ask for. A board that has
    builds but none with that variant is an error, never another build.
    """
    if mp_variant and not find_variant(board, catalog=catalog):
        pool = [
            b for b in catalog
            if str(b.get("build_board") or "").upper() == board.upper()
            and (not interpreter or b.get("interpreter", "micropython") == interpreter)
        ]
        if pool:
            exact = [b for b in pool if str(b.get("build_variant") or "").upper() == mp_variant.upper()]
            if len(exact) == 1:
                return exact[0], ""
            if exact:
                raise RuntimeError(
                    f"{board} --variant {mp_variant} names {len(exact)} boards: "
                    f"{', '.join(sorted(b['board'] for b in exact))}. Give one of those ids"
                )
            return None, mp_variant
    return resolve_board(board, catalog, interpreter=interpreter), mp_variant


def board_files(
    entry: dict[str, Any], *, fetch: Optional[Fetcher] = None, force: bool = False
) -> list[dict[str, Any]]:
    """Every firmware file a board's source has for it, newest first."""
    return _sort_files(_source_named(entry["source"]).firmware(entry, fetch=fetch, force=force))


def preferred_artifact_kind(entry: dict[str, Any], *, uf2: bool = False) -> str:
    """The image a board's flasher writes: ``bin`` for esptool, ``uf2`` for UF2.

    ``uf2=True`` asks for the UF2 even on an ESP board (an S2 or S3 running a
    UF2 bootloader).
    """
    if uf2:
        return "uf2"
    flasher = FLASHERS.get(entry.get("port") or "")
    return "bin" if flasher == "esptool" else "dfu" if flasher == "dfu" else "uf2"


def flashable_files(entry: dict[str, Any], files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The files mcuctl can write to this board: ESP ``.bin`` or any ``.uf2``."""
    esp = entry.get("port") == "esp32"
    dfu = entry.get("port") == "stm32"
    return [
        f for f in files if f["kind"] == "uf2" or (esp and f["kind"] == "bin") or (dfu and f["kind"] == "dfu")
    ]


def downloads_by_variant(
    entry: dict[str, Any], *, fetch: Optional[Fetcher] = None, force: bool = False
) -> dict[str, list[dict[str, Any]]]:
    """Flashable files grouped by variant (``""`` is the default build)."""
    return _group_downloads(entry, board_files(entry, fetch=fetch, force=force))


def _group_downloads(
    entry: dict[str, Any], files: list[dict[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for f in flashable_files(entry, files):
        out.setdefault(f["variant"], []).append(
            {
                "version": f["version"],
                "date": f["date"],
                "url": f["url"],
                "name": f["name"],
                "kind": f["kind"],
                "channel": f["channel"],
                "mp_variant": f["variant"],
                "offset": f["offset"],
                "role": f.get("role", ""),
                "sha256": f.get("sha256", ""),
                "release": f.get("release", ""),
            }
        )
    return out


def _select(items: list[dict[str, Any]], kind: str) -> Optional[dict[str, Any]]:
    for item in items:
        if item.get("kind") == kind:
            return item
    return None


def pick_download(
    entry: dict[str, Any],
    *,
    version: Optional[str] = None,
    preview: bool = False,
    mp_variant: str = "",
    fetch: Optional[Fetcher] = None,
    uf2: bool = False,
    by_variant: Optional[dict[str, list[dict[str, Any]]]] = None,
) -> dict[str, Any]:
    """The file to download for a board, variant and version.

    The newest release by default, the newest preview with ``preview``, or an
    exact ``version``. OmniPython firmware sets also match the version after
    the ``firmware-`` tag prefix. The file is in the format the board's flasher
    writes (see ``preferred_artifact_kind``).
    """
    if by_variant is None:
        by_variant = downloads_by_variant(entry, fetch=fetch)
    board = entry.get("board")
    mp_variant = mp_variant or ""
    extra = f" / {mp_variant}" if mp_variant else ""
    if mp_variant not in by_variant:
        known = ", ".join(sorted(k or "(default)" for k in by_variant)) or "(none)"
        raise RuntimeError(f"no {mp_variant or 'default'} build for {board}; it has: {known}")
    kind = preferred_artifact_kind(entry, uf2=uf2)
    items = [d for d in by_variant[mp_variant] if d["kind"] == kind]
    if not items:
        raise RuntimeError(
            f"{board}{extra} has no .{kind} image to flash; see {entry.get('info_url')}"
        )
    if version:
        want = version.lstrip("v")
        chosen = _select([d for d in items if d["version"].lstrip("v") == want], kind)
        if chosen is None and entry.get("source") == OmnipythonBuilds.name:
            chosen = _select([d for d in items if d["version"] == f"firmware-{want}"], kind)
        if chosen:
            return chosen
        # The picker groups releases before previews. Show both together by date.
        newest = sorted(items, key=lambda d: d.get("date", ""), reverse=True)
        versions = ", ".join(dict.fromkeys(d["version"] for d in newest))
        raise RuntimeError(f"version {version} not found for {board}{extra}. Available versions: {versions}")
    channel = "preview" if preview else "release"
    chosen = _select([d for d in items if d["channel"] == channel], kind)
    if chosen:
        return chosen
    if preview:
        raise RuntimeError(f"no preview build for {board}{extra}")
    previews = [d for d in items if d["channel"] == "preview"]
    if previews:
        raise RuntimeError(
            f"no release build for {board}{extra}, only a preview ({previews[0]['version']}); "
            "add --preview to take it"
        )
    raise RuntimeError(f"no release build for {board}{extra}")


def list_board(
    board: str,
    *,
    mp_variant: str = "",
    fetch: Optional[Fetcher] = None,
    catalog: Optional[list[dict[str, Any]]] = None,
    include_preview_probe: bool = False,
    force: bool = False,
    source: str = "",
    interpreter: str = "",
) -> dict[str, Any]:
    """A board's variants and the downloads for one of them.

    ``board`` is a build id or a board's name (``resolve_board``).
    """
    if catalog is None:
        catalog = load_catalog(fetch=fetch, force=force, source=source)
    entry, mp_variant = resolve_build(board, mp_variant, catalog, interpreter=interpreter)
    if not entry:
        raise _not_in_catalog(board, source, catalog, mp_variant, interpreter)
    by_var = downloads_by_variant(entry, fetch=fetch, force=force)
    mp_variant = mp_variant or ""
    downloads = list(by_var.get(mp_variant, [])) if mp_variant else list(by_var.get("", []))
    preview = None
    if include_preview_probe:
        preview = next((d for d in downloads if d["channel"] == "preview"), None)
    out: dict[str, Any] = {
        "board": entry["board"],
        "catalogSource": entry["source"],
        "vendor": entry["vendor"],
        "model": entry["model"],
        "title": entry["title"],
        "interpreter": entry.get("interpreter", ""),
        "family": entry["family"],
        "port": entry["port"],
        "flasher": FLASHERS.get(entry["port"], ""),
        "info_url": entry["info_url"],
        "variants": sorted(k for k in by_var if k),
        "variantNotes": dict(entry.get("variants") or {}),
        "variant": mp_variant,
        "downloads": downloads,
        "preview": preview,
    }
    if entry.get("flash_offset"):
        out["flashOffset"] = entry["flash_offset"]
    return out


# --------------------------------------------------------------------------- #
# board.json for a board built locally (flash offset when no tree has it)
# --------------------------------------------------------------------------- #

def board_json_url(board: str, port: str = "esp32") -> str:
    return f"{MP_BOARD_JSON_PREFIX.rstrip('/')}/{port}/boards/{board}/board.json"


def fetch_board_json(
    board: str,
    *,
    port: str = "esp32",
    fetch: Optional[Fetcher] = None,
    force: bool = False,
) -> Optional[dict[str, Any]]:
    """A board's ``board.json`` from MicroPython's GitHub tree, cached."""
    if not board:
        return None
    try:
        text = _fetch_cached(
            board_json_url(board, port),
            cache_root() / "board-json" / _safe(port) / f"{_safe(board)}.json",
            INDEX_TTL_SEC,
            fetch,
            force,
        )
        data = json.loads(text)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def flash_offset_from_board_json(data: dict[str, Any]) -> Optional[str]:
    """Return deploy_options.flash_offset when present (normalized)."""
    deploy = data.get("deploy_options") or {}
    if not isinstance(deploy, dict):
        return None
    raw = deploy.get("flash_offset")
    if raw is None or str(raw).strip() == "":
        return None
    return normalize_flash_offset(raw)


def resolve_remote_flash_offset(
    board: str,
    *,
    port: str = "esp32",
    fetch: Optional[Fetcher] = None,
    force: bool = False,
) -> Optional[str]:
    """Flash offset from upstream board.json, or None if unavailable."""
    data = fetch_board_json(board, port=port, fetch=fetch, force=force)
    if not data:
        return None
    return flash_offset_from_board_json(data)


# --------------------------------------------------------------------------- #
# Download
# --------------------------------------------------------------------------- #

def _read_catalog_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None


def _cached_artifact_ports(name: str) -> set[str]:
    # Catalog entries are useful for older downloads even after their refresh TTL.
    pages = CACHE_ROOT / "pages"
    ports: set[str] = set()
    for path in pages.glob("omnipython-*.json"):
        manifest = _read_catalog_json(path)
        builds = manifest.get("builds") if isinstance(manifest, dict) else None
        for build in builds if isinstance(builds, list) else []:
            files = build.get("files") if isinstance(build, dict) else None
            if isinstance(files, list) and any(isinstance(f, dict) and f.get("name") == name for f in files):
                port = _omnipython_port(str(build.get("chip") or ""))
                if port in FLASHERS:
                    ports.add(port)

    boards = _read_catalog_json(CACHE_ROOT / "index" / "micropython-boards.json")
    for raw in boards if isinstance(boards, list) else []:
        if not isinstance(raw, dict):
            continue
        board = str(raw.get("id") or raw.get("build") or "")
        port = str(raw.get("port") or "")
        if not board or port not in FLASHERS or not name.lower().startswith(board.lower() + "-"):
            continue
        try:
            html = (pages / f"{_safe(board)}.html").read_text("utf-8")
        except (OSError, UnicodeError):
            continue
        if any(f["name"] == name for f in parse_board_page(board, html)):
            ports.add(port)
    return ports


def infer_flash_port(artifact: str) -> Optional[str]:
    """Find a flash port from the cached catalog or a recognizable release name."""
    if not artifact:
        return None
    try:
        path = Path(artifact).expanduser().resolve()
        if not path.is_file():
            return None
        in_cache = path.parent == (CACHE_ROOT / "files").resolve()
        if (
            path.parent.parent.parent == (CACHE_ROOT / "nightly").resolve()
            and path.parent.parent.name.isdecimal()
            and path.parent.name in FLASHERS
        ):
            return path.parent.name
    except (OSError, RuntimeError):
        return None
    if in_cache:
        ports = _cached_artifact_ports(path.name)
        if ports:
            return next(iter(ports)) if len(ports) == 1 else None
    # ESP32_GENERIC names the port even if the catalog was cleared or refreshed.
    if re.fullmatch(
        r"(?:omnipython-(?:mp|cp)-)?esp32_generic(?:_\w+)?-.+\.(?:bin|uf2)", path.name, re.I
    ):
        return "esp32"
    return None


def cached_file(url: str, dest_dir: Optional[Path] = None, name: str = "") -> Path:
    """Where ``download_file`` keeps ``url`` in the firmware cache.

    ``name`` is the file's own name when the URL doesn't end in it (a draft
    release's files are reached by asset id).
    """
    dest_dir = dest_dir or (cache_root() / "files")
    name = name or unquote(urlparse(url).path.rsplit("/", 1)[-1]) or "firmware.bin"
    return dest_dir / name


def download_file(
    url: str,
    *,
    dest_dir: Optional[Path] = None,
    progress: Optional[Callable[[int, int], None]] = None,
    force: bool = False,
    name: str = "",
) -> Path:
    """Download ``url`` into the firmware cache, or reuse the copy already there.

    A firmware file's name carries its build date and version, so a file of
    that name in the cache is the same build. Only a finished download is
    given its name (it arrives as ``.partial``), so one that was cut off is
    never reused. ``force`` downloads it again.
    """
    dest = cached_file(url, dest_dir, name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    name = dest.name
    if not force and dest.is_file() and dest.stat().st_size:
        return dest

    with _open(_request(url), 120) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        tmp = dest.with_suffix(dest.suffix + ".partial")
        written = 0
        with open(tmp, "wb") as f:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                written += len(chunk)
                if progress and total:
                    progress(written, total)
        if total and written != total:
            tmp.unlink()
            raise RuntimeError(f"download of {name} stopped at {written} of {total} bytes")
        tmp.replace(dest)
    return dest


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _download_checked(
    url: str,
    name: str,
    expected: str,
    *,
    progress: Optional[Callable[[int, int], None]] = None,
    on_url: Optional[Callable[[str], None]] = None,
    force: bool = False,
    dest_dir: Optional[Path] = None,
) -> tuple[Path, bool]:
    dest = cached_file(url, dest_dir, name)
    cached = not force and dest.is_file() and bool(dest.stat().st_size)
    if on_url and not cached:
        on_url(url)
    staging = nullcontext(dest_dir)
    if dest_dir is not None and not cached:
        # Publish only verified bytes in a nightly's own cache directory.
        dest_dir.mkdir(parents=True, exist_ok=True)
        staging = TemporaryDirectory(dir=dest_dir)
    with staging as directory:
        path = download_file(
            url, dest_dir=Path(directory) if directory is not None else None,
            progress=progress, force=force, name=name,
        )
        if expected:
            actual = _sha256(path)
            if actual != expected:
                if not cached:
                    path.unlink()
                raise RuntimeError(
                    f"{path.name} has sha256 {actual}, but the release lists {expected}"
                    + (f"; the copy in {path.parent} is not the published file, run again with --force" if cached else "")
                )
        if dest_dir is not None and path != dest:
            path.replace(dest)
            path = dest
    return path, cached


def download_stock_romfs(
    version: str = "", *, preview: bool = False, force: bool = False
) -> tuple[Path, str, int, bool]:
    """Find and download a stock library image, returning its tag and .mpy ABI."""
    who = "token" if _github_token() else "anon"
    index = cache_root() / "index"
    scanned = []
    per_page = 100
    found_release = False
    for page in count(1):
        cache = index / f"omnipython-stock-romfs-{who}-{page}.json"
        scanned.append(cache)
        url = f"{GITHUB_API}/repos/{OMNIPYTHON_LIBRARY_REPO}/releases?per_page={per_page}&page={page}"
        releases = json.loads(_fetch_cached(url, cache, PAGE_TTL_SEC, None, force))
        if not isinstance(releases, list):
            raise ValueError(f"the release list for {OMNIPYTHON_LIBRARY_REPO} isn't a list")
        named_release = False
        for release in releases:
            tag = release["tag_name"]
            if version:
                if tag.removeprefix("v") != version.removeprefix("v"):
                    continue
                named_release = found_release = True
            elif release.get("draft") or bool(release.get("prerelease")) != preview:
                continue
            asset_pattern = re.compile(rf"omnipython-stock-{re.escape(tag.removeprefix('v'))}-mpy([0-9]+)\.romfs")
            for asset in release.get("assets") or []:
                match = asset_pattern.fullmatch(asset["name"])
                if not match or asset.get("state", "uploaded") != "uploaded":
                    continue
                digest = asset.get("digest") or ""
                if not digest:
                    raise RuntimeError(
                        f"OmniPython {tag} lists no SHA-256 digest for {asset['name']}, so it can't be checked before writing"
                    )
                if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                    raise RuntimeError(f"OmniPython {tag} lists an invalid SHA-256 digest for {asset['name']}")
                path, cached = _download_checked(
                    _github_asset_url(release, asset), asset["name"],
                    digest.removeprefix("sha256:"), force=force,
                )
                return path, tag, int(match[1]), cached
        if named_release or len(releases) < per_page:
            break

    # An image can be attached after its release first appears.
    for cache in scanned:
        cache.unlink(missing_ok=True)
    if version and not found_release:
        raise RuntimeError(f"No OmniPython release named {version} was found")
    if version:
        raise RuntimeError(f"OmniPython release {version} has no stock ROMFS image")
    if preview:
        raise RuntimeError("No OmniPython pre-release carries a stock ROMFS image")
    raise RuntimeError("No stable OmniPython release carries a stock ROMFS image. Use --preview to look for a pre-release.")


def _nightly_release(
    source: OmnipythonBuilds, fetch: Optional[Fetcher]
) -> tuple[dict[str, Any], dict[str, Any]]:
    release = source._release_by_tag("nightly", fetch)
    asset = source._manifest_asset(release, NIGHTLY_MANIFEST)
    if release.get("draft") or not release.get("prerelease") or not asset:
        raise RuntimeError(f"the OmniPython nightly has no published {NIGHTLY_MANIFEST}")
    return release, asset


def _nightly_build(
    source: OmnipythonBuilds, manifest: dict[str, Any], board: str, variant: str, interpreter: str
) -> tuple[dict[str, Any], str]:
    matches = []
    for build in manifest["builds"]:
        entry = source._board(build)
        if not entry or entry["port"] not in FLASHERS or (interpreter and entry["interpreter"] != interpreter):
            continue
        build_variant = entry["build_variant"].casefold()
        if variant and build_variant != variant.casefold():
            continue
        file = next((
            f["name"] for f in build.get("files") or []
            if f.get("role") in ("flash", "uf2") and f.get("name") == board
        ), "")
        if file or board.casefold() == entry["board"].casefold() or (
            board.casefold() == entry["build_board"].casefold() and build_variant == variant.casefold()
        ):
            matches.append((entry, file))
    if len(matches) == 1:
        return matches[0]
    asked = f"{board} --variant {variant}" if variant else board
    if not matches:
        raise RuntimeError(f"no exact build for {asked} in the OmniPython nightly; give the build id or board and variant")
    raise RuntimeError(f"{asked} names several nightly builds: {', '.join(e['board'] for e, _ in matches)}")


def _download_nightly(
    source: OmnipythonBuilds,
    board: str,
    variant: str,
    interpreter: str,
    uf2: bool,
    fetch: Optional[Fetcher],
    **download_kw: Any,
) -> dict[str, Any]:
    # The publishing job replaces the release behind a moving tag. Use asset
    # IDs for both requests and check the release and tag again before returning.
    for attempt in range(2):
        try:
            release, asset = _nightly_release(source, fetch)
            asset_id = asset.get("id")
            commit = str(release.get("target_commitish") or "")
            if not (type(asset_id) is int and re.fullmatch(r"[0-9a-f]{40}", commit)):
                raise RuntimeError("the OmniPython nightly has no manifest asset ID or build commit")
            text = (fetch or default_fetch)(asset["url"], 30.0)
            digest = asset.get("digest")
            if digest and digest != "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest():
                raise RuntimeError(f"the OmniPython {NIGHTLY_MANIFEST} failed its release checksum")
            manifest = source._parse_manifest(text, NIGHTLY_MANIFEST, "nightly")
            built = manifest.get("built")
            if not isinstance(built, str) or not re.match(r"^\d{4}-\d{2}-\d{2}T", built):
                raise RuntimeError(f"the OmniPython {NIGHTLY_MANIFEST} does not name its build date")
            entry, file = _nightly_build(source, manifest, board, variant, interpreter)
            files = flashable_files(entry, source._release_files(entry, release, manifest, nightly=True))
            if file:
                chosen = next((f for f in files if f["name"] == file and (not uf2 or f["kind"] == "uf2")), None)
                if chosen is None:
                    raise RuntimeError(f"nightly asset {file} does not match the requested format")
            else:
                chosen = pick_download(
                    entry, version="nightly", uf2=uf2, by_variant=_group_downloads(entry, files),
                )
            if entry["port"] == "stm32":
                if {f["role"] for f in files} != set(_DFU_ROLE_ORDER):
                    raise RuntimeError(f"the OmniPython nightly is missing DFU parts for {entry['board']}")
                checked = files
            else:
                checked = [chosen]
            for f in checked:
                if not re.fullmatch(r"[0-9a-f]{64}", f["sha256"]):
                    raise RuntimeError(f"nightly lists no valid sha256 for {f['name']}")
            dest = cache_root() / "nightly" / str(asset_id) / entry["port"]
            result = _save_download(entry, chosen, files, entry["build_variant"], dest_dir=dest, **download_kw)
            current, current_asset = _nightly_release(source, fetch)
            ref = _fresh_github_json(f"{source.api}/repos/{source.repo}/git/ref/tags/nightly", fetch)["object"]
            if (
                current.get("id") == release.get("id")
                and current_asset.get("id") == asset_id
                and current.get("target_commitish") == ref.get("sha") == commit
            ):
                return dict(result, built=built, commit=commit, channel="nightly")
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
            if attempt == 1:
                raise RuntimeError("the OmniPython nightly or one of its assets is unavailable; try again later") from error
    raise RuntimeError("the OmniPython nightly changed during the download; try again")


def download_board(
    board: str,
    *,
    version: Optional[str] = None,
    preview: bool = False,
    nightly: bool = False,
    mp_variant: str = "",
    uf2: bool = False,
    fetch: Optional[Fetcher] = None,
    catalog: Optional[list[dict[str, Any]]] = None,
    progress: Optional[Callable[[int, int], None]] = None,
    on_url: Optional[Callable[[str], None]] = None,
    force: bool = False,
    source: str = "",
    interpreter: str = "",
) -> dict[str, Any]:
    """Choose, download and describe one board's firmware (the CLI's result).

    ``board`` is a build id or a board's name (``resolve_board``). A file
    whose source publishes a sha256 is checked against it, and a mismatch is
    an error.
    """
    if nightly:
        if version or preview:
            raise ValueError("--nightly cannot be combined with --version or --preview")
        if source and source != OmnipythonBuilds.key:
            raise ValueError("--nightly requires --source omnipython")
        return _download_nightly(
            _source_named(OmnipythonBuilds.name), board, mp_variant, interpreter, uf2, fetch,
            progress=progress, on_url=on_url, force=force,
        )

    sources = sources_for(source) or configured_sources()
    omni = next((s for s in sources if isinstance(s, OmnipythonBuilds)), None)
    release = None
    if version and omni:
        if version.lower() == "nightly":
            raise ValueError("use --nightly to download the rolling OmniPython nightly")
        if catalog is None:
            release = omni._tagged_release(version, fetch, force)
    if release is not None:
        manifest = omni._manifest(release, fetch, force)
        boards: dict[str, dict[str, Any]] = {}
        omni._add_boards(boards, manifest)
        catalog = [b for b in boards.values() if b["port"] in FLASHERS]
    elif catalog is None:
        catalog = load_catalog(fetch=fetch, force=force, source=source)

    entry, mp_variant = resolve_build(board, mp_variant, catalog, interpreter=interpreter)
    if not entry:
        if release is not None:
            raise RuntimeError(f"{board} {mp_variant} is not in release {release['tag_name']}")
        raise _not_in_catalog(board, source, catalog, mp_variant, interpreter)
    if release is not None:
        if mp_variant.casefold() == entry["build_variant"].casefold():
            mp_variant = ""
        by_variant = _group_downloads(entry, omni._release_files(entry, release, manifest))
    else:
        by_variant = downloads_by_variant(entry, fetch=fetch, force=force)
    chosen = pick_download(
        entry, version=version, preview=preview, mp_variant=mp_variant, uf2=uf2,
        by_variant=by_variant,
    )
    return _save_download(
        entry, chosen, by_variant[mp_variant], mp_variant, progress=progress, on_url=on_url, force=force,
    )


def _save_download(
    entry: dict[str, Any],
    chosen: dict[str, Any],
    files: list[dict[str, Any]],
    mp_variant: str,
    *,
    progress: Optional[Callable[[int, int], None]] = None,
    on_url: Optional[Callable[[str], None]] = None,
    force: bool = False,
    dest_dir: Optional[Path] = None,
) -> dict[str, Any]:
    if entry["port"] == "stm32":
        parts = [
            d for d in files
            if d["kind"] == "dfu" and d["version"] == chosen["version"]
        ]
        return download_parts(
            entry, chosen, parts, mp_variant, progress=progress, on_url=on_url, force=force, dest_dir=dest_dir,
        )
    expected = chosen.get("sha256") or ""
    path, cached = _download_checked(
        chosen["url"], chosen["name"], expected,
        progress=progress, on_url=on_url, force=force, dest_dir=dest_dir,
    )
    st = path.stat()
    out: dict[str, Any] = {
        "ready": True,
        "artifact": str(path),
        "size": st.st_size,
        "mtime": st.st_mtime,
        "source": "download",
        "cached": cached,
        "catalogSource": entry["source"],
        "board": entry["board"],
        "variant": mp_variant or "",
        "version": chosen["version"],
        "kind": chosen["kind"],
        "family": entry["family"],
        "port": entry["port"],
        "url": chosen["url"],
        "info_url": entry["info_url"],
        "vendor": entry["vendor"],
        "model": entry["model"],
        "title": entry["title"],
        "interpreter": entry.get("interpreter", ""),
        "channel": chosen["channel"],
        "release": chosen.get("release", ""),
    }
    if chosen.get("offset"):
        out["flashOffset"] = chosen["offset"]
    if expected:
        out["sha256"] = expected
    return out


#: The order a DFU board's files are written in. The application goes last: it
#: ends with the board leaving DFU, and the files it reads (the ROMFS, the radio
#: firmware) have to be in place by then.
_DFU_ROLE_ORDER = ("wifi", "romfs", "flash")


def download_parts(
    entry: dict[str, Any],
    chosen: dict[str, Any],
    parts: list[dict[str, Any]],
    mp_variant: str,
    *,
    progress: Optional[Callable[[int, int], None]] = None,
    on_url: Optional[Callable[[str], None]] = None,
    force: bool = False,
    dest_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Download every file of a board that is flashed as several (a Giga's two firmwares and its ROMFS).

    Each file is checked against the release's sha256, and the files are kept
    together in the cache so `firmware flash --artifact` on the application finds the rest.
    The result is `download_board`'s, with ``parts`` listing each file with the address it is written to.
    """
    if not parts:
        raise RuntimeError(f"{entry['board']} has no files in {chosen['version']}")
    done: list[dict[str, Any]] = []
    cached_all = True
    for part in sorted(parts, key=lambda d: _DFU_ROLE_ORDER.index(d["role"]) if d["role"] in _DFU_ROLE_ORDER else 9):
        path, cached = _download_checked(
            part["url"], part["name"], part.get("sha256") or "",
            progress=progress, on_url=on_url, force=force, dest_dir=dest_dir,
        )
        actual = part.get("sha256") or _sha256(path)
        cached_all = cached_all and cached
        done.append(
            {
                "role": part["role"],
                "name": part["name"],
                "path": str(path),
                "size": path.stat().st_size,
                "offset": part["offset"],
                "sha256": actual,
            }
        )
    app = next((p for p in done if p["role"] == "flash"), done[-1])
    return {
        "ready": True,
        "artifact": app["path"],
        "size": app["size"],
        "mtime": Path(app["path"]).stat().st_mtime,
        "source": "download",
        "cached": cached_all,
        "catalogSource": entry["source"],
        "board": entry["board"],
        "variant": mp_variant or "",
        "version": chosen["version"],
        "kind": "dfu",
        "family": entry["family"],
        "port": entry["port"],
        "url": chosen["url"],
        "info_url": entry["info_url"],
        "vendor": entry["vendor"],
        "model": entry["model"],
        "flashOffset": app["offset"],
        "sha256": app["sha256"],
        "parts": done,
        "title": entry["title"],
        "interpreter": entry.get("interpreter", ""),
        "channel": chosen["channel"],
        "release": chosen.get("release", ""),
    }
