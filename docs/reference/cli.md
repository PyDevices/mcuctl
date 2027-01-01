# Command line

Every command is `mcuctl COMMAND [options]`; `python -m mcuctl COMMAND` is the
same. `mcuctl COMMAND --help` lists a command's options. Board commands take
`-d DEVICE` (also `--device`) after the command name: a serial port
(`COM4`, `/dev/ttyACM0`), `socket://HOST:PORT` or `rfc2217://HOST:PORT` for a
networked serial bridge, `emu://[NAME]` for a running ESP32 emulator,
`ws://HOST[:8266]` for WebREPL, or `ble://NAME` for a `bledev` board. With an editor session connected and no `-d`, a command uses
that session. A failure prints `{"ok": false, "error": "...", "hint": "..."}`
and exits non-zero. An error the board raised also has
`"traceback"`, which shows the `mcuctl` call that raised it.

## Session and connection

| Command | What it does |
|---|---|
| `status` | Whether a session is up, which device, which interpreter |
| `ports` | List serial ports; `role` says `repl` or `cdc_debug` |
| `connect`, `disconnect`, `resume` | Connect, let go, reconnect to the last device |
| `watch` | Tail the activity log (`--repl` for the REPL log) |
| `rpc METHOD [JSON]` | Call a session method directly (`rpc ping`) |

## Files

| Command | What it does |
|---|---|
| `ls`, `tree`, `df` | List, tree and free space |
| `put LOCAL REMOTE` | Upload. `-r` for a folder; `put -r lib/ /lib` (trailing slash) copies the folder's contents into `/lib`, and without the slash an existing REMOTE gets the folder inside it, [like `cp -r`](../guides/transfer-files.md), `--no-verify` to skip SHA-256, `--mpy` to compile |
| `get REMOTE LOCAL` | Download, same options |
| `cp SRC DST` | Copy; `:` before a path marks the board side |
| `hash`, `mkdir`, `rm`, `touch`, `rename` | As named. `rm -r` removes a tree |
| `edit` | Edit a board file with `$EDITOR` |
| `clean` | Remove debris a session leaves (probe scratch files, `.bak`, `__pycache__`) |
| `mount`, `umount` | MicroPython over serial only |
| `romfs query`, `romfs build DIR`, `romfs deploy PATH` | Read, build or write a MicroPython ROMFS image. Over WebREPL, `deploy` writes the image in one step and resets the board when it's done, so a program running from `/rom` can't run while its image is rewritten |
| `romfs deploy --from-release [VERSION]` | [Install the OmniPython library on stock MicroPython](../guides/download-and-flash-firmware.md#install-the-omnipython-library-on-stock-micropython). `--preview` selects a pre-release and `--force` refreshes the download |

For the `romfs_deploy` RPC method, send `{"from_release":""}` to select a
release automatically, or set `from_release` to a version. `preview` and
`force` are optional booleans. Send `{"path":"image.romfs"}` to deploy a
local image.

## Run and reset

| Command | What it does |
|---|---|
| `eval`, `exec` | Evaluate an expression, or run code; `exec --no-follow` for loops |
| `run FILE` | Run a local script; `--follow` waits for it to end, giving up after 10 s with no output. `--timeout SECONDS` changes that, and `--timeout 0` waits until the script ends |
| `probe FILE` | Run, wait, and read a result file (`--reboot-first`, `--capture`, `--wait`) |
| `watch-repl` | Tail the board's output without interrupting it |
| `interrupt`, `soft-reset`, `soft-reboot`, `hard-reset` | See [Run code and use the REPL](../guides/run-code-and-use-the-repl.md#interrupt-and-reset). `hard-reset --monitor SECONDS [--log-path FILE]` captures the boot |
| `bootloader` | Enter the bootloader |
| `rtc [--set]` | Read the board clock, or set it to the host's UTC |
| `monitor PORT` | Read-only console capture (`--seconds`, `--log-path`) |
| `debug-tee` | Read-only tee of a second port that dies with the command; prefer `monitor` |
| `usb-restart` | Windows: restart a board's wedged USB node, without elevation (`--status`, `--list` with `--all`, `--instance`) |

## Packages

| Command | What it does |
|---|---|
| `mip PKG` | Install with mip (MicroPython); `--target` defaults to `/lib`, `--index` names an index |
| `omip PKG` | Install an OmniPython package and what it needs, by the board's own `omip` rules (MicroPython and CircuitPython). `--target` defaults to `/lib`, `--index` names an index, and `--no-mpy` takes source. `--force` allows desktop-only packages and missing firmware features, and lets a named package replace or shadow native modules. |
| `omip --self` | Copy `omip.py` to the board (MicroPython and CircuitPython) |
| `circup PKG` | Install with circup (CircuitPython); `--target` defaults to `/lib` |
| `search WORDS` | Search the package indexes. `--source`, `--interpreter`, `--limit` (25), `--refresh`, `--text` |

## Wi-Fi

`wifi boards`, `find NAME`, `password BOARD`, `status`, `enable`, `disable`: see
[Connect over Wi-Fi](../guides/connect-over-wifi.md).

`convert-secrets FILE [-o OUT]` writes a `settings.toml` from a `secrets.py` on
this computer, with no board: see
[Move your old secrets file](../guides/connect-over-wifi.md#move-your-old-secrets-file).

## `mcuctl hold`

Holds one device's friendly REPL open across commands. See
[Drive a running app](../guides/drive-a-running-app.md).

| Command | What it does |
|---|---|
| `start` | Opens the connection and stays (`-d DEVICE`, or `--spawn CMD` with `--cwd`, `--env NAME=VALUE`, `--name`). Sends nothing: no Ctrl-C, no reset, no raw REPL. Refuses a board that is already held |
| `ask CODE` | Types the code, waits for the prompt after it, and returns what came back. `--marker @@` also returns the text after `@@` on each line, `--file` reads the code from a file, `--timeout` defaults to 10 s. Exit code 2 if no prompt came |
| `send TEXT` | Types it (Enter is added unless `--no-enter`; `--ctrl C` sends one control key) and returns at once, with the stream offset it went at |
| `read` | What the device printed since the last `read` or `ask`, or since `--since N`. `--wait` and `--until REGEX` wait for it |
| `interrupt` | Ctrl-C, then waits for the prompt |
| `exec CODE` | Runs the code through the raw REPL and returns to the friendly REPL. The one command that leaves it |
| `stop`, `status` | Lets go (asks the holder, then the PID from its PID file), or shows holders and offsets |

Every answer is JSON with a `next` offset; `--text` prints only the answer.

## `mcuctl firmware`

Use `download --board BOARD [--nightly]` to save a firmware image locally.
See [Download the rolling OmniPython nightly](../guides/download-and-flash-firmware.md#download-the-rolling-omnipython-nightly)
for board selection and flag compatibility.

See [Firmware build options](firmware-build-options.md).

## `mcuctl emu`

Runs ESP32 series firmware locally using `esp-emu` (native on Linux and Apple
Silicon, or `esp-emu-wasm` with `esp-emu-relay` elsewhere). Required binaries
are downloaded and SHA-256 verified on first run. `mcuctl emu FIRMWARE.bin` is
shorthand for `mcuctl emu start FIRMWARE.bin`. Extra flags go to `esp-emu` and
override autodetected defaults; on Windows and Intel Macs `start` takes
[some of them](../guides/run-firmware-without-a-board.md#pass-esp-emu-its-own-flags)
and refuses the rest.
[Run firmware without a board](../guides/run-firmware-without-a-board.md) shows it in use.

| Command | What it does |
|---|---|
| `install` | Download and verify `esp-emu`, `esp-emu-relay`, WASM bundle (`--wasm`), and virtual parts (`--version`, `--relay-version`, `--force`) |
| `status`, `list` | Show installed components and running instances (`list --all` includes stopped) |
| `inspect FIRMWARE.bin` | Print autodetected chip, flash layout, ELF, PSRAM, camera, display, and Wi-Fi settings |
| `start FIRMWARE.bin [esp-emu flags...]` | Boot a background emulator reached as `emu://<name>` (`--name`, `--fresh`, `--ephemeral`, `--engine`, `--sd-dir`, `--hosted-slave`, `--mirror`, `--open`). The WASM engine runs inside the display page, so there `start` opens it in your browser unless you add `--no-open`, and the emulator stops when you close it |
| `run FIRMWARE.bin [esp-emu flags...]` | Run `esp-emu` attached to the current terminal |
| `stop [NAME]` | Stop a running instance (`--all` stops all) |
| `control CMD...` | Send a command over `--control-tcp` (`--name`, e.g. `ping`, `reset`, `part list`) |
| `screen OUT.png` | Capture the live hardware display or framebuffer to a PNG file (`--name`) |
| `help` | Print `esp-emu`'s upstream `--help` option reference |
