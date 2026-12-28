# Run firmware without a board

`mcuctl emu` boots ESP32 firmware on your computer, in the
[esp-emu](../reference/cli.md#mcuctl-emu) emulator. It's the same `.bin` you
would flash, and every mcuctl command reaches it as `emu://` where a board
would have a port.

```bash
mcuctl firmware download --board ESP32_GENERIC_C3 --source micropython  # prints the file's path
mcuctl emu start PATH/TO/FIRMWARE.bin
mcuctl exec -d emu:// "import os; print(os.uname())"
mcuctl emu stop
```

The first start downloads the emulator into `~/.mcuctl/emu`. Your firmware file
is never changed: files you put on the emulated board are kept in a copy, so
they're still there the next time you start it. `--fresh` starts over.

It runs ESP32, C3, C5, C6, H2, P4, S3 and S31 images. Give it the whole image,
the one that flashes a blank board. An image with only the app has no
bootloader to start from, and `start` says so.

## See the display

```bash
mcuctl emu screen shot.png
```

`start` prints a `displayUrl` too. Open it in a browser to watch the screen
change. The browser interface, the desktop app and VS Code show the same
picture in a panel of their own: choose **Start ESP32 Emulator…** when you
connect.

That live picture works for MIPI-DSI and SPI panels, and on Windows and Intel
Macs for MIPI-DSI only. An RGB panel's picture isn't shown live; `emu screen`
saves it.

On Windows and Intel Macs the emulator runs inside that page, so `start` opens
it for you, and closing it stops the emulator. If a command stops waiting while
the computer is busy, give it longer with `--timeout`.

## Pass esp-emu its own flags

`start` hands any [esp-emu flag](https://github.com/espressif/esp-emulator/blob/main/docs/guides/CLI.md)
on to the emulator, and one you pass wins over what mcuctl worked out from the
image.

On Windows and Intel Macs it takes these: `--chip`, `--console`, `--csi-fps`,
`--csi-sensor`, `--efuse`, `--elf`, `--i2c-dev`, `--psram-size`, `--sd`,
`--skip-rom`, `--wifi-auth`, `--wifi-password`, `--wifi-sae-pwe` and
`--wifi-ssid`. `start` refuses any other, and `--hosted-slave` and `--mirror`
too.

## Who else can reach it

An emulator listens on your computer only, never on your network. Any program
on the computer can open its serial port and run code in the firmware, as on a
board you've plugged in. On Linux and Apple Silicon it can also use esp-emu's
control port, which reads and writes files as you, so don't run an emulator on
a computer you share with people you don't trust.

A website can't open either port: mcuctl picks numbers that browsers refuse to
connect to. If you choose your own with `--uart-tcp` or `--control-tcp`, take
one of 1719, 1720, 1723, 3659, 4045, 5060, 5061, 6566, 6665 to 6669, 6697 and
10080 to keep it that way. Those 15 are also the limit on how many emulators
can run at once: seven on Linux and Apple Silicon.

## What it can tell you

Use it to find out whether an image boots, whether its modules import, whether
a program runs to the end, and whether a screen is drawn as you meant. Frozen
modules, file storage, hashing and encryption give the same answers as the
board. So do memory sizes, once the external RAM matches.

An image that uses external RAM doesn't say how much its board has, so `start`
assumes 32 MB on a P4, 16 MB on an S31 and 8 MB on any other chip. If your board
differs, say so: `mcuctl emu start firmware.bin --psram-size 2M`.

Use a board for the rest:

- **Speed.** Sleeps and timers keep real time, but code runs at your computer's
  pace, and `ticks_us` counts the emulator's clock. Neither tells you how fast
  a board is.
- **Wiring.** A picture is read from the memory the display is sent, so a wrong
  pin, a wrong panel timing or a wrong `invert` still looks right.
- **Devices on I2C.** Only the parts that mcuctl recognizes in your board file
  answer.
- **Radio.** Wi-Fi joins the emulator's own access point, the only one a scan
  finds. A P4 has no Wi-Fi until you give it a co-processor with
  `--hosted-slave`.
- **Resets and identity.** `machine.reset_cause()` is always a power-on, and
  every emulator has the same `unique_id` and MAC address.

Two kinds of firmware need more than `start`:

- CircuitPython built for a console on the chip's own USB Serial/JTAG port (the
  ESP32-P4 builds, and the official C3 and C6 ones) boots but stays silent.
- ESP32-P4 images for the first chips, revision 1 and older, need that
  revision's ROM: add `--rom esp32p4_rev0_rom.elf` and an `--efuse` file that
  names the revision.
