# What each interface can do

mcuctl has four faces: the command line, the desktop app, the browser page
(`python -m mcuctl`) and the VS Code extension. The desktop app and the browser
page are the same page, so they offer the same things. This table lists every
command and where you find it; a dash means the interface doesn't have it, and
the last column says why.

In the desktop app, the browser page and VS Code, most of these are in the `⋯`
menu over the file lists, grouped as below. VS Code also has each one in the
Command Palette, under "MCU Control".

## Connection and the REPL

| Command | Desktop and browser | VS Code | Why not everywhere |
|---|---|---|---|
| `ports`, `connect`, `disconnect`, `resume` | Connect button | Connect to Board, Resume Last Device | |
| `wifi boards`, `wifi scan`, `wifi find` | Connect button (Look for Wi-Fi boards, Type an address) | Connect to Board | |
| `wifi password` | Asked for when you connect | Asked for when you connect | |
| `status` | — | Agent Status (RPC / logs) | Reports the command line's own session; the page shows its connection in the status line |
| REPL | REPL pane | Open REPL | |

## Run code and edit files

| Command | Desktop and browser | VS Code | Why not everywhere |
|---|---|---|---|
| `run` | Run Editor Buffer, the run buttons | Run Editor Buffer, the run buttons | |
| `eval`, `exec` | Eval Expression, Exec Code | Eval Expression, Exec Code | |
| `ls`, `put`, `get`, `cp`, `mkdir`, `rm`, `touch`, `rename` | The file lists and the arrows between them | The file lists and the arrows between them | |
| `edit` | Edit Board File, or double-click | Edit Board File, or double-click | |
| `tree` | — | — | The file lists browse a folder at a time |

## Packages

| Command | Desktop and browser | VS Code | Why not everywhere |
|---|---|---|---|
| `mip`, `omip`, `circup` | Install Package | Install Package | |
| `search` | Search Packages | Search Packages | |

## Board control

| Command | Desktop and browser | VS Code | Why not everywhere |
|---|---|---|---|
| `interrupt`, `soft-reset`, `soft-reboot`, `hard-reset` | Toolbar and menu | Toolbar and menu | |
| `bootloader` | Enter Bootloader | Enter Bootloader | |
| `usb-restart` | Restart a Board's USB (Windows) | Restart a Board's USB (Windows) | Windows only, and the browser page only when `python -m mcuctl` runs on Windows or WSL |
| `rtc` | Get RTC, Set RTC from Host | Get RTC, Set RTC from Host | |

## Firmware

| Command | Desktop and browser | VS Code | Why not everywhere |
|---|---|---|---|
| `firmware download-tree`, `download-list`, `download` | Flash Firmware (OmniPython, micropython.org) | Build & Flash Firmware (OmniPython, micropython.org) | |
| `firmware flash` | Flash Firmware | Build & Flash Firmware | |
| `firmware detect` | Flash Firmware, Detect | Build & Flash Firmware, Detect | |
| `firmware ptable` | Partition Table (the running board's) | Partition Table (the running board's) | Reading an image's table, or comparing two, is command line only |
| `firmware build`, `list`, `modules`, `discover`, `artifact`, `clean` | — | Build & Flash Firmware, Build | A build needs a checkout of omnipython-builds and its toolchains on the computer the page runs on |
| `firmware partitions` | — | — | Changes the partition table a build uses; it belongs with the build, on the command line |

## Wi-Fi

| Command | Desktop and browser | VS Code | Why not everywhere |
|---|---|---|---|
| `wifi enable`, `wifi disable` | Enable Wi-Fi Access, Disable Wi-Fi Access | Enable Wi-Fi Access, Disable Wi-Fi Access | |
| `wifi status` | Wi-Fi Status | Wi-Fi Status | |
| `wifi boards --forget` | — | Forget a Wi-Fi Board | Planned for the page, on the [roadmap](https://github.com/PyDevices/mcuctl/blob/main/ROADMAP.md) |

## Storage and diagnostics

| Command | Desktop and browser | VS Code | Why not everywhere |
|---|---|---|---|
| `df` | Disk Free | Disk Free | |
| `mount`, `umount` | Mount Local Folder, Unmount | Mount Local Folder, Unmount | MicroPython only |
| `romfs query` | ROMFS Query | ROMFS Query | |
| `romfs build`, `romfs deploy PATH` | — | — | Planned, on the [roadmap](https://github.com/PyDevices/mcuctl/blob/main/ROADMAP.md) |
| `romfs deploy --from-release [VERSION]` | — | — | [Install the OmniPython library on stock MicroPython](../guides/download-and-flash-firmware.md#install-the-omnipython-library-on-stock-micropython) |
| `hash` | Hash Board File | Hash Board File | |
| `clean` | Clean Up Board Debris | Clean Up Board Debris | |
| `monitor`, `debug-tee` | — | — | Timed captures for scripts; the REPL pane is the live console |
| `watch`, `watch-repl` | — | — | Tail the command line's logs; the REPL pane shows the same output |
| `hold`, `probe`, `rpc` | — | — | For scripts and agents that drive a board across several commands |
