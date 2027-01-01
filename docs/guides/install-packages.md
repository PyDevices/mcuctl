# Install packages

mcuctl installs with `mip` on MicroPython and `circup` on CircuitPython, chosen
by the interpreter it detected, and OmniPython packages with `omip` on either.

```bash
mcuctl mip github:org/repo                  # MicroPython; installs to /lib by default
mcuctl mip NAME --index https://lib.omnipython.org
mcuctl omip NAME                            # an OmniPython package and what it needs, on either
mcuctl circup adafruit_display_text         # CircuitPython; installs to /lib
```

In the editor and the browser interface, **mcuctl: Install Package** asks
whether to use `omip` or `mip` on MicroPython, then for the name; on
CircuitPython it runs `circup`.

## Install an OmniPython package

`mcuctl omip NAME` looks on the OmniPython index and then on micropython-lib, and
brings what the package names from micropython-lib as well. `mip` can't do that:
it takes every file from the one index it was given, so `mcuctl mip` keeps doing
what `mip` does. The computer does the fetching, so the board needs no network.
It follows the same rules `omip.install` follows on the board, and keeps the
same record of each package in the library folder's `.omip-installed`, so
`omip.versions()` on the board sees what the computer installed.

```bash
mcuctl omip palettes
mcuctl omip fnmatch --no-mpy --target /flash/lib
```

An app package names its own folder in its `package.json`, as Home does with
`"target": "apps/home"`. That folder goes beside a `--target` named `lib` and
inside any other, and what the app needs goes in a `lib` folder: `--target
/flash` puts Home in `/flash/apps/home` and its libraries in `/flash/lib`, the
same places `omip.install` on the board puts them.

Everything is downloaded before the first file is written, so a package that
can't be found leaves the board as it was. A package that doesn't fit on the
board's drive is skipped, with `Skipping backline: the drive is full`, and the
packages after it still land; the last line lists what was left out, so you can
free some space or install less and run it again. `--index` looks for the package on
that index alone; what it needs from micropython-lib still comes from there.

A package with a native module, as pygraphics has, goes on as the build for
the board's architecture, read from the board's `sys.implementation._mpy`, and
the output says so: `Installing pygraphics native, built for rv32imc (.mpy
6.3)`. A board none fits gets the Python package, with `No native pygraphics
for this MicroPython (...): installing the Python one`. If the install would
replace a native `.mpy` with Python files or put a package folder ahead of it
on MicroPython, it stops before writing anything. To allow the install, name
the package that supplies the files and pass `--force`. On MicroPython, omip
also warns when an existing package folder loads ahead of a newly installed
same-named `.mpy`.

On a microcontroller, omip also refuses packages marked desktop-only, such as
`omnipython-desktop`. Use `--force` to allow them when testing.

Packages can require a firmware module or an attribute such as `machine.CAN`.
If a feature is missing, omip refuses a package you named or skips a dependency
that needs it and installs the rest. Omip checks built-in, frozen and ROMFS
modules for these features. Use `--force` to install despite missing features.

On MicroPython ESP32 boards, omip warns when the largest free block of
executable memory is smaller than a package needs. The install continues.

To let the board install for itself, put `omip.py` on it:

```bash
mcuctl omip --self
```

Then, on the board, with Wi-Fi:

```python
import omip
omip.install("palettes")
```

## Install an OmniPython package on CircuitPython

The same lines work on a CircuitPython board:

```bash
mcuctl omip qualia_tl040hds20 apps
mcuctl omip github:PyDevices/apps/apps/home/main.py --target /
```

The board's rules for CircuitPython apply. A board config's plain name installs
its CircuitPython config, `cp-qualia_tl040hds20` here, and a board with only a
MicroPython config stops before anything is written. OmniPython packages come
as `.mpy` files compiled for the board's major version on CircuitPython 10 and
11, and as `.py` on any other. What a package needs from Adafruit's bundle
comes from the copy of it on the OmniPython index, for that major, and what it
needs from micropython-lib is left out:
`Skipping aioble: it's for MicroPython`.

The files go through the CIRCUITPY drive when the computer can write it, and
over the serial REPL when the board's `boot.py` has taken the filesystem for
itself (`storage.remount("/", False)`) or when no computer sees its drive, as
on a board cabled through a USB-to-serial chip. mcuctl picks; it never edits
`boot.py`.

CircuitPython runs `code.py` ahead of `main.py`, so an app's `main.py`
installed to `/` would never start. When the `code.py` there is the untouched
one CircuitPython wrote, mcuctl removes it. Any other `code.py` stops the
install before a write, naming it, so you can decide what to do with it.

`mcuctl circup` still installs an Adafruit library by name the way circup
does.

## Find a package

If you don't know the exact name, search by words from its name or
description:

```bash
mcuctl search display text --text
```

The first hit looks like this:

```text
adafruit_display_text 5.0.6  [Adafruit CircuitPython Bundle] — Displays text using CircuitPython's displayio.
    mcuctl circup adafruit_display_text
```

Search needs no board. It covers micropython-lib, the OmniPython index and the
CircuitPython bundles (Adafruit and community); with a
board connected it keeps to the indexes that board installs from. In the editor
it is **mcuctl: Search Packages…**, and also in the ⋯ menu of the File Transfer
view and the browser interface. An OmniPython package installs with
`mcuctl omip`. A package on both indexes is listed from each, with its own
version.

Without `--text` the answer is JSON: each result has `name`, `source`,
`version`, `description` and an `install` with the `command` to run. Pass
`--interpreter` to keep to what one interpreter can install, `--source` to search one index and `--limit` to change the 25 results it shows. The indexes are
cached for six hours under `~/.mcuctl/package-cache`; `--refresh` fetches them
again, and with no network the search runs on the cached copies and says so.

## How CircuitPython installs

`mcuctl circup` picks the fastest route available:

1. With **CIRCUITPY** mounted and writable, `circup --path` writes to the drive.
2. Otherwise, if Wi-Fi is up and `/settings.toml` holds `CIRCUITPY_WIFI_*` and
   `CIRCUITPY_WEB_API_PASSWORD`, and the filesystem is writable over the web
   workflow, `circup --host` installs over Wi-Fi. While USB storage is enabled,
   CircuitPython keeps the filesystem read-only to the board, so the host
   "Eject" button isn't enough; use the mounted drive, or call
   `storage.disable_usb_drive()` in `boot.py` if you want the web workflow with
   the cable plugged in.
3. Otherwise, mcuctl stages the package on the host and copies it over serial.

`circup` has to be installed on the same Python as mcuctl's sidecar.
