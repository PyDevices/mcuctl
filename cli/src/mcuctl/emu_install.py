# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""Download, verify, and manage ``esp-emu``, ``esp-emu-relay``, WASM, and virtual parts.

Installs release assets from ``espressif/esp-emulator`` into ``~/.mcuctl/emu/``
(overridable via ``MCUCTL_EMU_DIR``) using only the Python standard library.
Native ``esp-emu`` is published for Linux (x86_64/aarch64) and Apple Silicon
macOS; ``esp-emu-relay`` and the WASM runtime also cover Windows and Intel Mac.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable, Optional

from . import config

DEFAULT_REPO = "espressif/esp-emulator"
DEFAULT_DL_BASE = "https://github.com"
DEFAULT_RELAY_VERSION = "2.0.0"

#: Release tags checked for the latest relay binary when online.
_GITHUB_API_BASE = "https://api.github.com"
_USER_AGENT = "mcuctl-emu-installer/1"


class InstallError(RuntimeError):
    """Could not download, verify, or unpack an emulator asset."""


def emu_root() -> Path:
    """Base directory for installed emulator binaries, WASM, examples, and instances."""
    env = os.environ.get("MCUCTL_EMU_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    return config.CONFIG_DIR / "emu"


def bin_dir() -> Path:
    return emu_root() / "bin"


def wasm_dir() -> Path:
    return emu_root() / "wasm"


def examples_dir() -> Path:
    return emu_root() / "examples"


def manifest_path() -> Path:
    return emu_root() / "manifest.json"


def _repo() -> str:
    return os.environ.get("MCUCTL_EMU_REPO") or os.environ.get("ESP_EMU_REPO") or DEFAULT_REPO


def _dl_base() -> str:
    return (
        os.environ.get("MCUCTL_EMU_DL_BASE")
        or os.environ.get("ESP_EMU_DL_BASE")
        or DEFAULT_DL_BASE
    ).rstrip("/")


def native_emu_target(
    sysname: Optional[str] = None, machine: Optional[str] = None
) -> Optional[str]:
    """Target triple for native ``esp-emu``, or None on platforms that use WASM."""
    os_name = (sysname or platform.system()).lower()
    arch = (machine or platform.machine()).lower()
    if os_name == "linux":
        if arch in ("x86_64", "amd64"):
            return "x86_64-unknown-linux-gnu"
        if arch in ("aarch64", "arm64"):
            return "aarch64-unknown-linux-gnu"
        return None
    if os_name == "darwin":
        if arch in ("arm64", "aarch64"):
            return "aarch64-apple-darwin"
        return None
    return None


def relay_target(
    sysname: Optional[str] = None, machine: Optional[str] = None
) -> Optional[tuple[str, str]]:
    """``(target_triple, archive_ext)`` for ``esp-emu-relay``, or None if unsupported."""
    os_name = (sysname or platform.system()).lower()
    arch = (machine or platform.machine()).lower()
    if os_name == "linux":
        if arch in ("x86_64", "amd64"):
            return ("x86_64-unknown-linux-gnu", "tar.gz")
        if arch in ("aarch64", "arm64"):
            return ("aarch64-unknown-linux-gnu", "tar.gz")
    elif os_name == "darwin":
        if arch in ("arm64", "aarch64"):
            return ("aarch64-apple-darwin", "tar.gz")
        if arch in ("x86_64", "amd64"):
            return ("x86_64-apple-darwin", "tar.gz")
    elif (os_name == "windows" or os_name.startswith(("mingw", "msys", "cygwin"))) and arch in (
        "x86_64",
        "amd64",
        "arm64",
        "aarch64",
    ):
        return ("x86_64-pc-windows-gnu", "zip")
    return None


def native_emu_supported() -> bool:
    """True when this host OS/architecture has a published native ``esp-emu`` binary."""
    return native_emu_target() is not None


def _exe_name(base: str) -> str:
    return f"{base}.exe" if sys.platform == "win32" else base


def _override_binary(env_var: str) -> Optional[Path]:
    """Path named by ``env_var``, or None when it is unset.

    Raises:
        InstallError: If the variable names a file that isn't there. Falling back
            to another copy would run a different emulator than the one asked for.
    """
    env = os.environ.get(env_var, "").strip()
    if not env:
        return None
    p = Path(env).expanduser()
    if not p.is_file():
        raise InstallError(f"{env_var} is set to {p}, which is not a file")
    return p


def find_esp_emu() -> Optional[Path]:
    """Locate an installed native ``esp-emu`` binary, or None."""
    override = _override_binary("MCUCTL_ESP_EMU")
    if override is not None:
        return override
    managed = bin_dir() / _exe_name("esp-emu")
    if managed.is_file():
        return managed
    on_path = shutil.which("esp-emu")
    if on_path:
        return Path(on_path)
    local_bin = Path.home() / ".local" / "bin" / "esp-emu"
    if local_bin.is_file():
        return local_bin
    return None


def find_esp_emu_relay() -> Optional[Path]:
    """Locate an installed ``esp-emu-relay`` binary, or None."""
    override = _override_binary("MCUCTL_ESP_EMU_RELAY")
    if override is not None:
        return override
    exe = _exe_name("esp-emu-relay")
    managed = bin_dir() / exe
    if managed.is_file():
        return managed
    on_path = shutil.which(exe) or shutil.which("esp-emu-relay")
    if on_path:
        return Path(on_path)
    candidates = [Path.home() / ".local" / "bin" / exe]
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    if local_app_data:
        candidates.append(Path(local_app_data) / "Programs" / "esp-emu-relay" / exe)
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def find_wasm_www() -> Optional[Path]:
    """Locate the unpacked ``esp-emu`` WASM ``www/`` folder, or None."""
    root = wasm_dir()
    for cand in (root / "www", root):
        if (cand / "pkg" / "esp_emu.js").is_file() and (cand / "pkg" / "esp_emu_bg.wasm").is_file():
            return cand
    return None


def find_examples_root() -> Optional[Path]:
    """Locate the unpacked ``esp-emu`` examples/parts folder, or None."""
    root = examples_dir()
    if root.is_dir() and any(root.rglob("*.wasm")):
        return root
    return None


def find_wasm_part(name: str) -> Optional[Path]:
    """Find a virtual ``.wasm`` part by filename (e.g. ``ov5647.wasm``) in installed examples."""
    root = find_examples_root()
    if root is None:
        return None
    wanted = name if name.endswith(".wasm") else f"{name}.wasm"
    for match in sorted(root.rglob(wanted)):
        if match.is_file():
            return match
    return None


def binary_version(exe: Path) -> str:
    """Read ``--version`` from an ``esp-emu`` or ``esp-emu-relay`` executable."""
    try:
        r = subprocess.run(
            [str(exe), "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if r.returncode != 0:
            return ""
        first = (r.stdout or r.stderr or "").strip().splitlines()
        if not first:
            return ""
        parts = first[0].strip().split()
        return parts[-1].lstrip("v") if parts else ""
    except Exception:
        return ""


def read_manifest() -> dict[str, Any]:
    try:
        data = json.loads(manifest_path().read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_manifest(data: dict[str, Any]) -> None:
    root = emu_root()
    root.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(root), prefix=".manifest-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, manifest_path())
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def status() -> dict[str, Any]:
    """Report what simulator components are currently installed on this machine."""
    emu = find_esp_emu()
    relay = find_esp_emu_relay()
    emu_version = binary_version(emu) if emu else ""
    relay_version = binary_version(relay) if relay else ""
    wasm_www = find_wasm_www()
    examples = find_examples_root()
    manifest = read_manifest()
    parts = sorted(p.name for p in examples.rglob("*.wasm")) if examples else []
    return {
        "root": str(emu_root()),
        "nativeSupported": native_emu_supported(),
        "nativeTarget": native_emu_target(),
        "relayTarget": (relay_target() or ("", ""))[0] or None,
        "espEmu": {
            "installed": bool(emu_version),
            "path": str(emu) if emu else None,
            "version": emu_version or None,
        },
        "relay": {
            "installed": bool(relay_version),
            "path": str(relay) if relay else None,
            "version": relay_version or None,
        },
        "wasm": {
            "installed": wasm_www is not None,
            "path": str(wasm_www) if wasm_www else None,
            "version": manifest.get("wasmVersion"),
        },
        "examples": {
            "installed": examples is not None,
            "path": str(examples) if examples else None,
            "version": manifest.get("examplesVersion"),
            "partsCount": len(parts),
        },
    }


def _http_open(url: str, timeout: float = 30.0) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    return urllib.request.urlopen(req, timeout=timeout)


def resolve_latest_version(repo: Optional[str] = None, dl_base: Optional[str] = None) -> str:
    """Resolve the latest ``esp-emu`` release version via GitHub's ``/releases/latest`` redirect."""
    r = repo or _repo()
    base = (dl_base or _dl_base()).rstrip("/")
    url = f"{base}/{r}/releases/latest"
    try:
        with _http_open(url, timeout=20.0) as resp:
            final = resp.geturl()
    except urllib.error.URLError as e:
        raise InstallError(f"could not query latest esp-emu release at {url}: {e}") from e
    if "/releases/tag/" not in final:
        raise InstallError(f"unexpected redirect target while resolving latest release: {final}")
    tag = final.rsplit("/releases/tag/", 1)[-1].strip("/")
    return tag[1:] if tag.startswith("v") else tag


def resolve_latest_relay_version(repo: Optional[str] = None) -> str:
    """Resolve the newest ``relay-vX.Y.Z`` release tag."""
    env = os.environ.get("ESP_EMU_RELAY_VERSION", "").strip()
    if env:
        return env.lstrip("v")
    r = repo or _repo()
    url = f"{_GITHUB_API_BASE}/repos/{r}/releases?per_page=30"
    try:
        with _http_open(url, timeout=15.0) as resp:
            releases = json.loads(resp.read().decode("utf-8"))
        tags = [str(rel.get("tag_name") or "") for rel in releases if not rel.get("draft")]
    except (OSError, ValueError, AttributeError) as e:
        raise InstallError(
            f"couldn't look up the latest esp-emu-relay at {url}: {e}. "
            f"Try again, or name one: mcuctl emu install --relay-version {DEFAULT_RELAY_VERSION}"
        ) from e
    for tag in tags:
        if tag.startswith("relay-v"):
            return tag[len("relay-v") :]
    raise InstallError(f"no esp-emu-relay release listed at {url}")


def _parse_sha256sums(text: str) -> dict[str, str]:
    sums: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) == 2:
            digest = parts[0].strip().lower()
            fname = parts[1].strip().lstrip("*")
            if len(digest) == 64:
                sums[fname] = digest
    return sums


def _fetch_sha256sums(tag: str, repo: str, dl_base: str) -> dict[str, str]:
    url = f"{dl_base}/{repo}/releases/download/{tag}/SHA256SUMS"
    try:
        with _http_open(url, timeout=20.0) as resp:
            return _parse_sha256sums(resp.read().decode("utf-8", "replace"))
    except Exception as e:
        raise InstallError(f"could not read checksums from {url}: {e}") from e


def _expected_sha256(sums: dict[str, str], archive_name: str, tag: str) -> str:
    digest = sums.get(archive_name, "")
    if not digest:
        raise InstallError(f"SHA256SUMS of release {tag} has no entry for {archive_name}")
    return digest


def _download_file(
    url: str,
    dest: Path,
    expected_sha256: str = "",
    on_progress: Optional[Callable[[str, int, int], None]] = None,
    label: str = "",
) -> str:
    """Download ``url`` to ``dest``, checking ``expected_sha256`` when provided."""
    h = hashlib.sha256()
    try:
        with _http_open(url, timeout=120.0) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            with open(dest, "wb") as out:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    out.write(chunk)
                    h.update(chunk)
                    done += len(chunk)
                    if on_progress is not None:
                        on_progress(label or dest.name, done, total)
    except urllib.error.URLError as e:
        raise InstallError(f"download failed ({url}): {e}") from e
    got = h.hexdigest()
    if expected_sha256 and got != expected_sha256.lower():
        raise InstallError(
            f"sha256 mismatch for {dest.name}: expected {expected_sha256}, got {got}"
        )
    return got


def _safe_extract_tar(archive: Path, dest: Path) -> None:
    dest_resolved = dest.resolve()
    with tarfile.open(archive, "r:gz") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk():
                continue
            target = (dest / member.name).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise InstallError(f"refusing archive member outside target: {member.name}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is not None:
                    with src, open(target, "wb") as out:
                        shutil.copyfileobj(src, out)
                    if member.mode & 0o111:
                        try:
                            target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                        except OSError:
                            pass


def _safe_extract_zip(archive: Path, dest: Path) -> None:
    dest_resolved = dest.resolve()
    with zipfile.ZipFile(archive, "r") as zf:
        for info in zf.infolist():
            target = (dest / info.filename).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise InstallError(f"refusing archive member outside target: {info.filename}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)


def _install_binary(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    staged = dest.with_name(dest.name + ".new")
    shutil.copy2(src, staged)
    if sys.platform != "win32":
        staged.chmod(staged.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    os.replace(staged, dest)


def _replace_dir(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    old = dest.with_name(dest.name + ".old")
    if old.exists():
        shutil.rmtree(old, ignore_errors=True)
    if dest.exists():
        os.replace(dest, old)
    os.replace(src, dest)
    if old.exists():
        shutil.rmtree(old, ignore_errors=True)


def _find_extracted_binary(root: Path, exe_name: str) -> Path:
    for match in sorted(root.rglob(exe_name)):
        if match.is_file() and "tools" not in match.parts:
            return match
    raise InstallError(f"{exe_name} not found inside downloaded archive")


def _unwrap_single_root(extract_dir: Path) -> Path:
    entries = [p for p in extract_dir.iterdir() if not p.name.startswith(".")]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return extract_dir


def default_components(include_wasm: bool = False) -> list[str]:
    """Components needed on this platform."""
    comps: list[str] = []
    if native_emu_supported():
        comps.append("esp-emu")
        if include_wasm:
            comps.append("wasm")
    else:
        comps.append("wasm")
    if relay_target() is not None:
        comps.append("relay")
    comps.append("examples")
    return comps


def _needs_fetch(
    existing: Optional[Path], wanted: str, env_var: str, log: Callable[[str], None]
) -> bool:
    """True when ``existing`` is missing, won't run, or isn't version ``wanted``.

    Raises:
        InstallError: If the binary that won't run is the one ``env_var`` names,
            since a fresh download would never be used.
    """
    if existing is None:
        return True
    found = binary_version(existing)
    if not found:
        if _override_binary(env_var) == existing:
            raise InstallError(f"{existing}, set by {env_var}, does not run")
        log(f"{existing} does not run; downloading a fresh copy")
        return True
    if wanted and found != wanted:
        return True
    if existing.parent != bin_dir():
        log(f"using {existing.name} {found} already at {existing}")
    return False


def ensure_installed(
    components: Optional[list[str]] = None,
    *,
    version: str = "",
    relay_version: str = "",
    force: bool = False,
    include_wasm: bool = False,
    on_progress: Optional[Callable[[str, int, int], None]] = None,
    on_log: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """Install missing (or outdated when ``force=True``) simulator components.

    Components may be any subset of ``("esp-emu", "relay", "wasm", "examples")``.
    Returns the updated `status` dict plus a list of ``installed`` actions taken.
    """
    log = on_log or (lambda _msg: None)
    wanted = list(components) if components else default_components(include_wasm=include_wasm)
    manifest = read_manifest()
    repo = _repo()
    dl_base = _dl_base()

    need_emu_ver = any(c in wanted for c in ("esp-emu", "wasm", "examples"))
    emu_ver = version.lstrip("v") if version else ""
    rel_ver = relay_version.lstrip("v") if relay_version else ""

    # Decide which components actually need network downloads.
    to_fetch: list[str] = []
    for comp in wanted:
        if comp == "esp-emu":
            if not native_emu_supported():
                log("native esp-emu is not published for this platform; using WASM runtime instead")
                if "wasm" not in wanted and find_wasm_www() is None:
                    to_fetch.append("wasm")
                continue
            if force or _needs_fetch(find_esp_emu(), emu_ver, "MCUCTL_ESP_EMU", log):
                to_fetch.append("esp-emu")
        elif comp == "relay":
            if relay_target() is None:
                continue
            if force or _needs_fetch(find_esp_emu_relay(), rel_ver, "MCUCTL_ESP_EMU_RELAY", log):
                to_fetch.append("relay")
        elif comp == "wasm":
            if force or find_wasm_www() is None or (emu_ver and manifest.get("wasmVersion") != emu_ver):
                to_fetch.append("wasm")
        elif comp == "examples":
            if (
                force
                or find_examples_root() is None
                or (emu_ver and manifest.get("examplesVersion") != emu_ver)
            ):
                to_fetch.append("examples")
        else:
            raise InstallError(f"unknown simulator component: {comp}")

    if not to_fetch:
        st = status()
        st["actions"] = []
        return st

    emu_sums: dict[str, str] = {}
    relay_sums: dict[str, str] = {}
    actions: list[str] = []

    if any(c in to_fetch for c in ("esp-emu", "wasm", "examples")) and need_emu_ver:
        if not emu_ver:
            log(f"resolving latest esp-emu release from {repo}...")
            emu_ver = resolve_latest_version(repo, dl_base)
        emu_tag = f"v{emu_ver}"
        emu_sums = _fetch_sha256sums(emu_tag, repo, dl_base)
    else:
        emu_tag = ""

    if "relay" in to_fetch:
        if not rel_ver:
            rel_ver = resolve_latest_relay_version(repo)
        relay_tag = f"relay-v{rel_ver}"
        relay_sums = _fetch_sha256sums(relay_tag, repo, dl_base)
    else:
        relay_tag = ""

    emu_root().mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mcuctl-emu-dl-", dir=str(emu_root())) as tmp_str:
        tmp = Path(tmp_str)

        if "esp-emu" in to_fetch:
            target = native_emu_target()
            assert target is not None
            archive_name = f"esp-emu-{emu_ver}-{target}.tar.gz"
            url = f"{dl_base}/{repo}/releases/download/{emu_tag}/{archive_name}"
            archive = tmp / archive_name
            log(f"downloading {archive_name}...")
            digest = _download_file(
                url, archive, _expected_sha256(emu_sums, archive_name, emu_tag), on_progress, archive_name
            )
            extract = tmp / "extract-emu"
            extract.mkdir()
            _safe_extract_tar(archive, extract)
            src_bin = _find_extracted_binary(extract, _exe_name("esp-emu"))
            _install_binary(src_bin, bin_dir() / _exe_name("esp-emu"))
            manifest["espEmuVersion"] = emu_ver
            manifest["espEmuSha256"] = digest
            actions.append(f"installed esp-emu {emu_ver}")

        if "relay" in to_fetch:
            rt = relay_target()
            assert rt is not None
            target, ext = rt
            archive_name = f"esp-emu-relay-{rel_ver}-{target}.{ext}"
            url = f"{dl_base}/{repo}/releases/download/{relay_tag}/{archive_name}"
            archive = tmp / archive_name
            log(f"downloading {archive_name}...")
            digest = _download_file(
                url, archive, _expected_sha256(relay_sums, archive_name, relay_tag), on_progress, archive_name
            )
            extract = tmp / "extract-relay"
            extract.mkdir()
            if ext == "zip":
                _safe_extract_zip(archive, extract)
            else:
                _safe_extract_tar(archive, extract)
            src_bin = _find_extracted_binary(extract, _exe_name("esp-emu-relay"))
            _install_binary(src_bin, bin_dir() / _exe_name("esp-emu-relay"))
            manifest["relayVersion"] = rel_ver
            manifest["relaySha256"] = digest
            actions.append(f"installed esp-emu-relay {rel_ver}")

        if "wasm" in to_fetch:
            archive_name = f"esp-emu-{emu_ver}-wasm.tar.gz"
            url = f"{dl_base}/{repo}/releases/download/{emu_tag}/{archive_name}"
            archive = tmp / archive_name
            log(f"downloading {archive_name}...")
            digest = _download_file(
                url, archive, _expected_sha256(emu_sums, archive_name, emu_tag), on_progress, archive_name
            )
            extract = tmp / "extract-wasm"
            extract.mkdir()
            _safe_extract_tar(archive, extract)
            payload = _unwrap_single_root(extract)
            staged = emu_root() / ".wasm.new"
            if staged.exists():
                shutil.rmtree(staged, ignore_errors=True)
            shutil.move(str(payload), str(staged))
            _replace_dir(staged, wasm_dir())
            manifest["wasmVersion"] = emu_ver
            manifest["wasmSha256"] = digest
            actions.append(f"installed esp-emu-wasm {emu_ver}")

        if "examples" in to_fetch:
            archive_name = f"esp-emu-{emu_ver}-examples.tar.gz"
            url = f"{dl_base}/{repo}/releases/download/{emu_tag}/{archive_name}"
            archive = tmp / archive_name
            log(f"downloading {archive_name}...")
            digest = _download_file(
                url, archive, _expected_sha256(emu_sums, archive_name, emu_tag), on_progress, archive_name
            )
            extract = tmp / "extract-examples"
            extract.mkdir()
            _safe_extract_tar(archive, extract)
            payload = _unwrap_single_root(extract)
            staged = emu_root() / ".examples.new"
            if staged.exists():
                shutil.rmtree(staged, ignore_errors=True)
            shutil.move(str(payload), str(staged))
            _replace_dir(staged, examples_dir())
            manifest["examplesVersion"] = emu_ver
            manifest["examplesSha256"] = digest
            actions.append(f"installed esp-emu-examples {emu_ver}")

    manifest["repo"] = repo
    _write_manifest(manifest)
    st = status()
    st["actions"] = actions
    return st
