# Roadmap

What's planned for mcuctl. Work here also follows bug reports and requests, so
if something is broken or missing for you, open an
[issue](https://github.com/PyDevices/mcuctl/issues).

## Planned

- **One-click installers.** mcuctl with its own Python inside. [Desktop](desktop/README.md)
  is a preview for Windows and Linux, attached to every release; next come
  signed installers and macOS.
- **Desktop updates itself.** Today it links to the latest release; an
  updater would fetch and install a new version for you.
- **Translations.** The browser interface and the extension in your
  language, with English as the fallback for anything not yet translated.
- **ROMFS from the panels.** Build a ROMFS image from a folder, or fetch the
  OmniPython library's, and write it to the board from the desktop app and VS
  Code, as `mcuctl romfs build` and `deploy` do now.
- **mpremote's grammar.** Board paths written `:path` in every command, the
  device named first, and shared commands taking mpremote's arguments. An old
  form gets an error that shows the new one.
- **The browser page points to Workbench.** It keeps mcuctl's own sign-in
  flows and links to Workbench for working with a board.
- **Room for ROMFS on an ESP32.** Turn a spare OTA slot, or part of the
  filesystem, into a `romfs` partition, on firmware that supports ROMFS.
- **Faster large package installs.** Batch small files over serial or run
  `omip` on the board over Wi-Fi for packages with hundreds of files.
