# Download and flash firmware

Official MicroPython images need no checkout and no toolchain. To build your
own, see [Build firmware](build-firmware.md); flashing works the same for both.

## Find out what you have

```bash
mcuctl firmware detect -d PORT
```

Detect uses esptool first, so it works on a bare board with no interpreter,
and reports chip, flash size, secure boot and flash encryption. If secure boot
or flash encryption is on, stop and be sure before you erase anything. In the
editor's Firmware panel and the browser interface, **Detect** does the same
and can then add what a live MicroPython session reports.

## Download

These commands read micropython.org's stock builds, so they name that source. Without
`--source`, mcuctl reads [OmniPython's own firmware](#omnipythons-own-firmware).

```bash
mcuctl firmware download-tree --source micropython                        # boards, by port
mcuctl firmware download-list --board RPI_PICO --source micropython       # versions, newest release first
mcuctl firmware download --board ESP32_GENERIC_S3 --source micropython [--variant SPIRAM_OCT] [--version 1.29.0 | --preview] [--uf2]
```

`download` prints the cached file's path: a `.bin` for ESP boards and a `.uf2`
elsewhere. Releases come first, then the nightly previews. The catalog covers
esp32 (written with esptool) and rp2, samd, nrf and mimxrt (UF2). A board
whose images are only `.dfu` or `.hex` (stm32, most nrf) isn't listed; use its
page on micropython.org. In Flash Firmware, choose **MicroPython**, and in VS
Code's Firmware panel **micropython.org**; type part of the board's name (Pico,
ESP32-S3, XIAO), then pick its variant and version. Flash Firmware's **File**
and the panel's **Browse local…** flash a `.bin` or `.uf2` you already have. Images are kept in
`~/.mcuctl/firmware-cache/`, and downloading one that's already there reuses it
without going online; `--force` fetches it again.

If `--version` doesn't match, the error lists the versions available for your
board, variant and image format, newest first. This works with both sources.

### OmniPython's own firmware

OmniPython's images, MicroPython and CircuitPython, are published as releases
of [omnipython-builds](https://github.com/PyDevices/omnipython-builds/releases).
In the desktop app and the browser page, **Flash Firmware** opens on
**OmniPython** when the connected board runs one of its builds, with that build
chosen. Choose **MicroPython** for micropython.org's images, or **File** for
one you have. In VS Code, the Firmware panel's **OmniPython** tab does the
same, and **Detect** picks the build the board runs. Each version says whether
it is a release or a pre-release.

On the command line, OmniPython's releases are the default source:

```bash
mcuctl firmware download-tree
mcuctl firmware download-list --board LCD-7 --interpreter micropython
mcuctl firmware download --board mp-p4-devkit [--version VERSION | --preview]
```

`--board` takes a build's id (`mp-s3-lcd7`, `cp-p4-panel`) or the board's name,
or part of it (`LCD-7`, `T-Embed`). A name that fits more than one build is an
error that lists them, so give the id or add `--interpreter micropython` or
`circuitpython`.

You can also ask the way MicroPython names a board: `--board ESP32_GENERIC_S31
--variant ZERO` selects `mp-s31-zero`. The board and variant must match one
build exactly. If they don't, mcuctl stops and lists the five closest ids, and
never picks another board.

You can also copy a release image's filename into `--board`, with or without
the extension. For example, `omnipython-2026.12.27-waveshare_esp32_s3_touch_lcd_7.bin`
and `mp-waveshare_esp32s3_touch_lcd_7` both select `mp-s3-lcd7`. The filename
identifies the board. Use `--version` to select that particular set.

`download` fetches the whole-flash image for ESP builds and
the `.uf2` for RP2, checks it against the sha256 the release lists, and prints
the offset to flash it at. Use `--version 2026.12.27` to select the
`firmware-2026.12.27` set, even though it is a pre-release. You can also pass
the full tag, including published sets older than those shown by
`download-list`, such as `firmware-0.10.0rc6`. Use
`--preview` for the newest preview. A board the source doesn't have is an
error that lists the boards it does, and mcuctl never tries the other catalog in its place, in any of the
interfaces. When the other catalog has the name, the error says so. For micropython.org's stock
builds, add `--source micropython`:

```bash
mcuctl firmware download --board ESP32_GENERIC_S3 --source micropython
```

Before this changed, `--source` defaulted to micropython.org. A script that relied on that now adds
`--source micropython`.

A draft release is visible only with a GitHub token: set `GH_TOKEN` or
`GITHUB_TOKEN` and mcuctl sends it to api.github.com and nowhere else.

### Download the rolling OmniPython nightly

```bash
mcuctl firmware download --nightly --board ESP32_GENERIC_S31 --variant LCD_4_3C
```

Use the exact board and variant, the build ID (such as `mp-s31-box`), or the
full firmware filename. The command reads the current nightly, verifies the
image's SHA-256 checksum and prints the build date, commit and local path.
If the release changes during the download, mcuctl checks the new release and
tries again. If GitHub is still replacing it, retry once the nightly is available.

Use `--nightly` with the OmniPython source. It conflicts with `--preview`,
`--version` and `--source micropython`. Use `--force` to fetch the image
again even if you already downloaded this nightly.

### Flash an Arduino GIGA

The GIGA's firmware is three files: the application, the Wi-Fi firmware and the
ROMFS. Flash Firmware and the Firmware panel fetch and write all three. On the
command line, `download` fetches all three and checks each against the
release's hash:

```bash
mcuctl firmware download --board mp-giga-shield --version VERSION
mcuctl bootloader -d PORT          # puts the board in DFU
mcuctl firmware flash --port stm32 --artifact PATH_PRINTED_BY_DOWNLOAD
```

The names of the files carry the addresses they are written to
(`...firmware0-at-0x08040000.bin`), so `--artifact` takes the application and
finds the other two beside it. mcuctl writes with `dfu-util`, which has to be
installed. Before each write it reads that part back, and a part the board
already holds isn't written again. The application goes last, and the board
leaves DFU when it's done. On WSL, attach the board to the Linux side first
(`usbipd attach --wsl --busid ID`).

## Install the OmniPython library on stock MicroPython

If your board runs MicroPython 1.29 or newer and has a ROMFS partition, you
can install the OmniPython library there and import it directly from flash.

```bash
mcuctl romfs deploy --from-release -d PORT
```

The command finds the newest stable OmniPython release with a stock ROMFS
image. Use `--from-release VERSION` for a specific release or pre-release, or
add `--preview` to find the newest pre-release with an image. Add `--force`
to refresh the release list and fetch the image again.

Before replacing partition 0, mcuctl checks that the image fits, that its
`.mpy` version matches the board's, and that the firmware doesn't already
carry the library. Run `mcuctl romfs query -d PORT` to see your board's ROMFS
partitions. To deploy an image you already have, use `mcuctl romfs deploy PATH -d PORT`.

Reset the board after deployment, then run `import omnipython` at the REPL.
If the command reports an automatic reset, reconnect and run the import.
To update a stock library image, deploy a newer release the same way.

## Flash an ESP board

```bash
mcuctl firmware flash --port esp32 --artifact PATH.bin -d PORT
```

An ESP `.bin` (the combined image, such as `ESP32_GENERIC_S3-...bin`) is
written over serial with esptool at the offset the chip needs: 0x1000 on the
ESP32 and S2, 0x2000 on the P4 and C5, 0x0 on the rest. `--port` can only be
omitted when `--artifact` points to a file in mcuctl's download cache or has an
`ESP32_GENERIC…` release filename; for any other local `.bin`, pass
`--port esp32` (plus `-d PORT`, and `--offset` if it differs from the chip
default). mcuctl lets go of the
board first, shows progress, and reconnects when the board restarts. Tick
**Erase all of flash first** (`--erase`) for a clean board; it deletes the
files on it. A board whose REPL is its own USB (an S2 or S3 on native USB) is
put into its bootloader first, and flashed on the ROM download port it comes
back on, found by the MAC in its USB serial number. If no download port
appears, hold BOOT, tap RESET, choose the new port and flash again;
[Recover a board](recover-a-board.md) covers the stubborn cases.

An image's header names the chip revisions it runs on, and mcuctl refuses one
whose range leaves out the attached chip before writing anything, because the
board wouldn't boot it. The message gives both revisions and, for a P4
before v3.0 refused an image built for later chips, the `PRE_REV3` variant to
download instead. `esptool image-info FILE` shows an image's range.

`--before` and `--after` choose esptool's reset on either side of the write:
`--before no-reset` for a board already in its ROM loader, or `--after
watchdog-reset` for one that a plain reset leaves in download mode.

Flashing without a rebuild to another board is `mcuctl firmware flash -d OTHER_PORT`
after a build.

## Flash a UF2 board

A `.uf2` (rp2, samd, and the nrf and mimxrt boards that have one) is copied to
the board's UF2 bootloader drive. In Flash Firmware and the Firmware panel,
pick the drive, or leave it to mcuctl: with none mounted, they restart the
connected board into its bootloader. On the command line, `mcuctl firmware
flash --uf2` doesn't (on rp2 it tries picotool if that's installed): run
`mcuctl bootloader -d PORT` first. Otherwise hold BOOTSEL (or BOOT) while you
plug the board in, or double-tap reset.

`--uf2` forces this path for any port, which reaches a board whose UF2
bootloader its MicroPython port doesn't imply, such as an ESP32-S3 carrying
tinyuf2:

```bash
mcuctl bootloader -d PORT                  # or double-tap reset / hold BOOTSEL
mcuctl firmware flash --port esp32 --uf2 --artifact build/firmware.uf2
```

The artifact must be a `.uf2`; mcuctl refuses a `.bin` rather than copy
something the bootloader will ignore. A UF2 copy can look like success and do
nothing, so mcuctl validates the file first (magic, block count against the
header, family IDs), checks the byte count it wrote, and then waits for the
bootloader volume to unmount, which only happens once the board has accepted a
complete image and rebooted. A volume still mounted after `--uf2-timeout`
seconds (default 30) is reported as a failure naming the image's family,
because a family mismatch is the usual cause.

The flash also fails when the copy fails and the drive is still there, when `INFO_UF2.TXT` can't be read or
gives no `Board-ID`, or when Windows can't be asked about a drive (on WSL,
PowerShell exiting with an error). The message names the drive or the
PowerShell command, with its exit status and output.

mcuctl finds volumes by `INFO_UF2.TXT`, not by label. If more than one is
mounted it stops and asks for `--device`. On WSL a removable drive is usually
not mounted under `/mnt`, so discovery also asks Windows for drive letters, and
`--device 'D:'` works there too.

## Partition layout

When mcuctl can read both ESP32 partition tables, it checks whether the image
would overwrite the board's filesystem or change its location or size. Earlier
partitions can move without an erase if the filesystem stays in place and the
write leaves it untouched. On MicroPython boards with no filesystem entry,
the filesystem starts after the last partition.

If mcuctl stops and asks for an erase, copy your files off the board first.
Flashing again with `--erase` or **Erase flash before writing** wipes every
file on the board.
[Build firmware](build-firmware.md#when-the-image-doesnt-fit) covers the build
side.
