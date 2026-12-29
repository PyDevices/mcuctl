# Official firmware downloads

`firmware_download.py` builds the download catalog from OmniPython's releases by
default, and from micropython.org with `--source micropython`, the way that site
builds its own download pages, so nothing in between has to be kept up to date.
The browser interface's Firmware dialog and the `firmware download-*` commands
share this code.

## The board list

The board list is `https://micropython.org/resources/boards/index.json`.
MicroPython's `tools/autobuild/build-downloads.py` writes it from every
`ports/<port>/boards/<BOARD>/board.json`, and the site's board pages are rendered
from it. Each entry has `id` (the board, `ESP32_GENERIC_S3`), `port`, `mcu`,
`vendor`, `product`, `variants` (name to description) and, for ESP boards,
`deploy_options.flash_offset`. The catalog keeps the ports mcuctl can flash from
a download: esp32 (esptool) and rp2, samd, nrf and mimxrt (UF2).

## The files

The files have no listing of their own: `https://micropython.org/resources/firmware/`
answers 403. A board's page, `https://micropython.org/download/<BOARD>/`, links
every file it has, and the names follow the autobuild's contract
(`tools/autobuild/autobuild.sh`):

```text
<BOARD>[-<VARIANT>]-<YYYYMMDD>-v<version>.<ext>
ESP32_GENERIC_P4-C6_WIFI-20260406-v1.28.0.bin
RPI_PICO-20260929-v1.30.0-preview.95.g5b5f06cb48.uf2
```

A variant name starts with a letter, so it can't be mistaken for the date. A
version with `-preview.` in it is a nightly; the server keeps the last few of
those and every release. ESP boards have `.bin` (the combined image, written at
the board's `flash_offset`), `.uf2`, `.app-bin`, `.elf`, `.map` and `.meta.zip`;
rp2 and samd have `.uf2`; stm32 has `.dfu` and `.hex`.

The index is cached for a day and each page for an hour in
`~/.mcuctl/firmware-cache/`, along with the downloaded images. `firmware_fetch`
downloads only a URL the board's page listed.

If you ask for a version that isn't available, mcuctl lists each version once
in order of build date, newest first. Both sources include previews in this
list and limit it to the selected board, variant and image format.

## OmniPython's releases

The default source, `--source omnipython`, reads `PyDevices/omnipython-builds` the
way its releases are made. `GET /repos/PyDevices/omnipython-builds/releases`
lists them; each firmware release has a `firmware.json` asset with a `builds`
list. A build has an `id` (`mp-s3-octal`, which is the board name here), a
`chip`, a `flash_offset` and `app_offset`, and `files`: a `role` (`flash` is the
whole-flash image, `app` the app-only image, `uf2` for RP2), a name, a size and
a sha256. The manifest's `preview` flag or GitHub's pre-release flag marks a
preview. The catalog identifies each set by its release tag. For a
`firmware-<version>` tag, `--version` also accepts the version without
the prefix. An explicit published tag is looked up directly, so both board
selection and the download use that release's manifest. The recent catalog can
still offer versions when a tag is unavailable.

For `download` and `download-list`, mcuctl matches `--board` against the build
id first, then the image names in the manifests, then the board labels. It
accepts the image filename, the filename without its extension, or the board
part of a versioned filename. Case and punctuation are ignored, and you can
add `mp-` to a MicroPython image's board name if the filename omits it.
The result reports the build id. Only `--version` pins the set.

A draft release's public URL answers 404, so its files are fetched through the
API's asset URL with a token from `GH_TOKEN` or `GITHUB_TOKEN`. The token goes to
api.github.com only, and is dropped when GitHub redirects the download to its
storage. The release list and each manifest are cached for an hour, the same as a
micropython.org page. A release with no manifest is skipped; if none has one, or a
file the manifest lists isn't on the release, or a download doesn't match its
sha256, the command stops and says which.

The rolling OmniPython nightly has its own manifest, `nightly-firmware.json`,
at the `nightly` release. Only `download --nightly` reads it. mcuctl fetches
release metadata afresh and uses GitHub's asset IDs to read the manifest and
images from that build. It verifies SHA-256 before placing images in a cache
directory keyed to the manifest asset ID. It checks the release and the tag
again before returning the image path.

## Check it still holds

```bash
curl -s https://micropython.org/resources/boards/index.json | python -m json.tool | head
curl -s https://micropython.org/download/RPI_PICO/ | grep -o '/resources/firmware/[^"]*' | head
mcuctl firmware download-list --board ESP32_GENERIC_S3 --source micropython --force
gh release list -R PyDevices/omnipython-builds
mcuctl firmware download-list --board mp-s3-octal --force
```
