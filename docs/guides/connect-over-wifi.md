# Connect over Wi-Fi

Once a board is set up, you can reach it without a cable. Every board command
takes `-d ws://HOST[:8266]`, and the REPL, file transfer, run, exec and resets
all work as they do over serial. The editor's Connect list and the browser
interface list the board under **Wi-Fi** by name. To drop a board from the
list, press **Forget** beside it in the desktop app or the browser interface
(**mcuctl: Forget a Wi-Fi Board** in VS Code): its saved password goes too.

## Set a board up

Connect over USB once and run **mcuctl: Enable Wi-Fi Access** (the browser
interface's **Wi-Fi access...** button, or `mcuctl wifi enable -d PORT`). You
choose a password. mcuctl shows you the exact change to the board's files and
writes nothing until you say yes, and refuses to write if one of those files
changed after you looked. It works with stock firmware: nothing beyond what
MicroPython or CircuitPython ship has to be on the board.

Either way the Wi-Fi name and password come from the board's `settings.toml`,
never from mcuctl: it only checks they are there, and the board reads them.
They are two lines, with the keys CircuitPython itself uses and the values in
double quotes:

```toml
CIRCUITPY_WIFI_SSID = "your network name"
CIRCUITPY_WIFI_PASSWORD = "your password"
```

If your board has them in a `secrets.py` instead, [move them across](#move-your-old-secrets-file)
first.

### MicroPython

The board needs the two Wi-Fi keys in its `settings.toml` and the `webrepl`
module. **Enable** then writes two files in the folder the board runs `boot.py`
from. That's `/` on most boards, and `/flash` (or `/sd`)
on an STM32 board such as the Arduino Giga R1; mcuctl asks the board, and the
change it shows you names the full paths.

- `/webrepl_cfg.py` holds `PASS = "..."`, the line upstream's `webrepl_setup`
  writes, and `BASE = "https://workbench.pydevices.com/"`. WebREPL reads its
  password from there, so it isn't in `boot.py`. `BASE` makes the page the board
  serves at `http://<board>:8266/` open Workbench, which connects back to the
  board. Firmware whose `webrepl.py` doesn't read `BASE` ignores the line, and
  a `BASE` already in the file is kept.
- `/boot.py` gets a block between `# >>> mcuctl wifi-access >>>` and
  `# <<< mcuctl wifi-access <<<` at the top. It joins your network with the
  built-in `network.WLAN` and the Wi-Fi keys in the `settings.toml` beside it
  (`/flash/settings.toml` on an STM32 board), waits up to 20 seconds (with
  `wifi_manager`, see below), then calls `webrepl.start()`. If it can't join it
  prints a line and boot carries on. The block reads those two keys itself, so it
  needs nothing else on the board.

A `webrepl_cfg.py` that is already there keeps its password, and `mcuctl wifi enable`
asks for no password unless the board has none. If it has no `BASE` line, enable adds
one under a note, and keeps the original as `/webrepl_cfg.py.mcuctl-orig`. Give `--password` to replace it:
the old file is shown in the change and kept as `/webrepl_cfg.py.mcuctl-orig`. **Disable Wi-Fi access** (`mcuctl wifi disable`)
removes the block, gives back `boot.py` byte for byte (or deletes it if mcuctl
created it), and puts the old `webrepl_cfg.py` back or deletes the one mcuctl
wrote. `mcuctl wifi disable` also forgets the password mcuctl saved for the board,
since it no longer matches.

If the board has a `wifi_manager` module that can `remember` a network, the
block hands it the name and password and then tries
`wifi_manager.connect(setup=False, deadline_s=30)`. It remembers networks and
joins faster. If it hasn't joined after 30 seconds the block stops waiting, and
the manager keeps trying in the background; the block doesn't start a second
join. A board without `wifi_manager`, or with an older one, gets the plain join
described above.

With no `CIRCUITPY_WIFI_SSID` in `/settings.toml`, a board that has `wifi_manager`
still tries the networks it already remembers.

A board that already has a block from an older mcuctl, one that read
`secrets.py`, gets it replaced in place when you run **Enable** again: the change
shows the old lines going and the new ones arriving, and the rest of `boot.py` is
untouched. **Disable** removes either kind.

### CircuitPython

The board's `settings.toml` needs `CIRCUITPY_WIFI_SSID` and
`CIRCUITPY_WIFI_PASSWORD`. **Enable** puts `CIRCUITPY_WEB_API_PASSWORD`, which is
your password, at the top of `/settings.toml`, and the change you confirm shows
it as `*****`. If the Wi-Fi keys are missing, mcuctl says which two lines to add,
or, when the board still has a `secrets.py`, the commands that
[move it across](#move-your-old-secrets-file).

CircuitPython has no WebREPL, so `webrepl_cfg.py` is MicroPython-only and mcuctl
writes none here. Reset the board afterwards: CircuitPython reads `settings.toml` at boot, then
joins and serves its [web workflow](https://docs.circuitpython.org/en/latest/docs/workflows.html#web)
at `http://BOARD-IP/`. **Disable** removes the block and gives back
`settings.toml` byte for byte. mcuctl's own Wi-Fi connection (below) is
WebREPL's, so you use a CircuitPython board through its web workflow, for
example `mcuctl circup --host`.

While your computer has the board's `CIRCUITPY` drive mounted, the board can't
write its own files. Then mcuctl writes `settings.toml` through the drive, which
means the Wi-Fi keys can't come from the board: `mcuctl wifi enable` asks you to
type the Wi-Fi name and password (nothing is printed or logged), and writes them
with the web password. The browser and editor stop with an error instead; turn
the board's USB drive off with `storage.disable_usb_drive()` in `boot.py` and try
again, or add the two Wi-Fi lines to `settings.toml` yourself first.

## Move your old secrets file

`mcuctl wifi enable` reads the Wi-Fi name and password from `settings.toml`, and
`secrets.py` is being retired. If `CIRCUITPY_WIFI_SSID` or
`CIRCUITPY_WIFI_PASSWORD` is missing, the command stops and changes nothing,
unless your computer has a CircuitPython board's drive mounted, when it asks you
for them. `mcuctl convert-secrets` turns a `secrets.py` into a `settings.toml`
on your computer, with no board attached:

```bash
mcuctl get /secrets.py secrets.py
mcuctl convert-secrets secrets.py
mcuctl put settings.toml /settings.toml
```

It reads `secrets.py` as text and never runs it, so a compiled `secrets.mpy` can't
be converted: use the original `secrets.py`, or write the two lines yourself. The Wi-Fi name and password,
under any of the names people used (`WIFI_SSID`, `SSID`, `ssid`, or Adafruit's
`secrets = {"ssid": ..., "password": ...}`), become `CIRCUITPY_WIFI_SSID` and
`CIRCUITPY_WIFI_PASSWORD`. Every other string or whole number keeps its own
name. It prints the names it wrote and how many, never a value:

```text
Wrote 4 key(s) to settings.toml: CIRCUITPY_WIFI_SSID, CIRCUITPY_WIFI_PASSWORD, API_TOKEN, PORT
Wi-Fi access reads settings.toml, and secrets.py is being retired. Copy the new file to the board with mcuctl put; once the board has joined, you can delete secrets.py (mcuctl doesn't).
```

A float, a list, a `True`, a calculation or a name that can't be a settings key
can't go into `settings.toml`. Neither can an assignment inside a `try`, `if`,
`with` or loop, or one changed with `+=`. Those are listed by name (and line,
for the ones inside a block) on the error output, the rest is still written, the
command exits with status 1, and it doesn't tell you `secrets.py` can be deleted.

If the board already has a `settings.toml`, `mcuctl get /settings.toml settings.toml`
first, then run the same `mcuctl convert-secrets secrets.py`: it merges into the
`settings.toml` it finds beside it. It keeps every byte already in that file and
adds only the keys it lacks, above the first `[table]`. A key that's already there with a different value stops it, naming the
key, and nothing is written. Delete `secrets.py` from the board once it has joined,
and only if the command listed nothing as left behind.

## Connect

```bash
mcuctl wifi boards                          # boards mcuctl has seen with Wi-Fi up
mcuctl wifi find mpy-board                # NAME.local by mDNS, best effort
mcuctl wifi scan                          # boards on this network that answer over SSDP
mcuctl exec -d ws://BOARD-IP "print('hello')"
mcuctl put -r -d ws://BOARD-IP lib /lib
mcuctl get -r -d ws://BOARD-IP /lib ./lib-copy
```

A serial connect to a board with Wi-Fi up records it under `wifiBoards` in
`~/.mcuctl/config.json`, and that is where the Connect lists get their names.
You can also type an address, or a `NAME.local` that mcuctl looks up by mDNS.

**Look for Wi-Fi boards…** in the Connect list (or `mcuctl wifi scan`) asks the
network instead, over SSDP, and lists every board that answers with WebREPL on,
by name, including ones mcuctl has never seen. An OmniPython board in Home, on
firmware with OmniPython's `ssdp` module, answers while its Settings app's
Network folder switch is on, which it is by default. The same board shows in the Network folder of Windows' File Explorer.
From WSL the answers reach only a Windows Python, which is what the editor's
sidecar runs on there.
A board keeps every address you reach it at, and its password works at each of
them, including a new name that resolves to an address it already has.

## Passwords

WebREPL keeps at most 9 characters, and a password mcuctl writes to a board is
4 to 9. Each board has its own, kept in one of these places:

- The CLI and the browser interface keep them in
  `~/.mcuctl/webrepl-passwords.json`, plaintext, readable only by you.
  `mcuctl wifi password BOARD` saves one. `MCUCTL_WEBREPL_PASSWORD` or
  `webreplPassword` in `config.json` is the fallback for a board with none.
- VS Code keeps its own in its secret storage and reads that file too. When
  you type a password there, it asks once whether other tools may have it
  (`mcuctl.sharePasswords`: `ask`, `always` or `never` answers for every
  board). Say yes and the CLI and agents can reach the board you just set up.

WebREPL has no TLS. The password and everything after it cross your network
in the clear, so use it on a network you trust. mcuctl keeps passwords out of
its logs and refuses them in the address (`ws://:pw@host`).

The first connect to a board asks for its password and remembers it for that
board.

## On a weak link

WebREPL serves one session at a time and has no timeout, so a session that was
lost on a bad link can keep the board's only slot long after you stopped. The
next login then connects, gets a `101` and is hung up on before the password
prompt, and mcuctl says the board is holding a session.

mcuctl ends an abandoned login with a close frame and a clean TCP close, so the
board sees it end, and it waits longer for each login step when the link is
slow (at least 10 s, up to 60 s). A board in Wi-Fi power saving answers
only when its radio next wakes, and one busy drawing a screen has taken 4 s
to answer the first step. Set `MCUCTL_WEBREPL_LOGIN_TIMEOUT` to a number
of seconds to fix that wait yourself. If the slot is held anyway, reset the
board, or run `import webrepl; webrepl.stop(); webrepl.start()` on it over USB
serial.

## Limits

- **A loop that never yields.** On stock esp32 firmware, a program that never
  sleeps can't be interrupted over WebREPL and blocks new Wi-Fi connections.
  mcuctl says "The board is busy in a loop that never yields; use serial, or
  reset it." Serial Ctrl-C or a reset still works.
- **One client at a time.** WebREPL serves one session at a time: while
  something holds it (such as a running `watch-repl`, another client, or an app
  loop that keeps WebREPL busy), `exec`, `get` and `hard-reset` over Wi-Fi are
  refused as busy. A second connection is hung up on before the password
  prompt; mcuctl retries twice in about a second and then says another client
  may be connected. Stop the other session, or reset the board over serial
  instead.
- **No `mount`.** Mounting over Wi-Fi is refused: every file the board opens
  goes through the REPL a byte at a time.
- **Connect doesn't soft-reset.** Over Wi-Fi it interrupts only, so the
  program's state survives; a reset would end the connection being made.
- **Power save.** For the length of a transfer mcuctl turns Wi-Fi power saving
  off and restores the board's own value after, unless Bluetooth is active.

How the transport is built and what it costs: [Wi-Fi and Bluetooth transports](../how-it-works/wifi-and-bluetooth.md).
