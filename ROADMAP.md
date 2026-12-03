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
- **ROMFS from the panels.** Build a ROMFS image from a folder and write it
  to the board from the desktop app, the browser page and VS Code, as
  `mcuctl romfs build` and `deploy` do now.
- **Forget a Wi-Fi board in the browser page.** The desktop app and the
  browser page get the Connect list's counterpart of VS Code's Forget a
  Wi-Fi Board.
