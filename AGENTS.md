# AGENTS.md

- The extension is TypeScript in [`extension/`](extension/): `npm install`, then `npm run compile`, `npm run lint` and `npm test`.
- The CLI and firmware engine are Python in [`cli/`](cli/). Run its tests from the repo root with `PYTHONPATH=cli/src python -m unittest discover -s cli/tests` (about 80 seconds). Use a venv with the CLI's dependencies installed: the system `python3` fails 11 of them.
- `python3 tools/test_cli_workflows.py` drives attached boards, and skips flashing unless you pass `--install-latest-firmware`.
- Prefer the extension's TCP RPC over opening a second serial connection to the same board ([how commands find a session](docs/guides/drive-a-board-from-an-agent.md#how-commands-find-a-session)).
- On WSL, a `COMn` port, and flashing an ESP32 on one, need Windows Python (`python.exe`); a `/dev/tty*` port (usbipd) runs, and flashes, in the Linux interpreter ([install](docs/get-started/install.md#vs-code-and-compatible-editors)).
- Board operations, CLI workflows, firmware build and flash, and troubleshooting: [drive a board from an agent](docs/guides/drive-a-board-from-an-agent.md).
- To show a new test fails without your change, don't point `PYTHONPATH` at an old tree's `cli/src` while running tests from another: `test_helpers` refuses an `mcuctl` that isn't the one beside the tests. Make a worktree of the old commit, copy the new test files into its `cli/tests`, and run the suite there with `PYTHONPATH=cli/src`.
