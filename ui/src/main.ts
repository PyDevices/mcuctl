import "@xterm/xterm/css/xterm.css";
import "./style.css";
import { Rpc, inDesktopApp } from "./rpc";
import { Plotter } from "./plotter";
import { Repl } from "./repl";
import { Editor } from "./editor";
import { initSplitters } from "./splitters";
import { BROWSER_COMMANDS, PanelState, installVsCodeShim, panelStatus } from "./host";
import { connectPickedDevice, pickDevice, rememberDevice } from "./connect";
import { confirmDialog, pickOne, promptText, saveAsDialog, toast } from "./dialogs";
import { firmwareDialog } from "./firmware";
import { EmuDisplayHost, EmuInstance, emuLauncherDialog } from "./emu";
import { PackageResult, installersFor, searchPackagesDialog } from "./packages";
import { askPassword, isBleDevice, isWifiDevice, needsPassword, wifiAccessDialog } from "./wifi";

const rpc = new Rpc();
const THEME_KEY = "mcuctl-theme";

function el<T extends HTMLElement>(id: string): T {
  const found = document.getElementById(id);
  if (!found) {
    throw new Error(`missing #${id}`);
  }
  return found as T;
}

function textToBase64(str: string): string {
  const bytes = new TextEncoder().encode(str);
  let binary = "";
  for (const b of bytes) {
    binary += String.fromCharCode(b);
  }
  return btoa(binary);
}

function base64ToText(b64: string): string | null {
  const binary = atob(b64 || "");
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) {
    bytes[i] = binary.charCodeAt(i);
  }
  try {
    return new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    return null;
  }
}

/** The board as the panel last described it. */
let board: PanelState = { connected: false, device: "", interpreter: "", localPath: "", remotePath: "" };

const repl = new Repl(el("repl"), rpc);

// The plotter sits beside the REPL and draws the numbers the board prints.
const plotToggle = el<HTMLButtonElement>("plot-toggle");
const plotter = new Plotter((open) => {
  plotToggle.setAttribute("aria-pressed", String(open));
  plotToggle.classList.toggle("is-active", open);
  requestAnimationFrame(() => repl.fit());
});
el("console-body").append(plotter.pane);
repl.onOutput((bytes) => plotter.feed(bytes));
plotToggle.addEventListener("click", () => plotter.toggle());
plotter.restore();

// The REPL can be connected to firmware from before OmniPython 0.11.
const MIRROR_SNIPPET = [
  "import board_config",
  "try:",
  "    from displaydev.httpdisplay import mirror",
  "except ImportError:",
  "    from displaydev.remotedisplay import mirror",
  "_d = getattr(board_config, 'display_drv', None)",
  "if _d is None:",
  "    raise RuntimeError('board_config has no display_drv')",
  "try:",
  "    mirror(_d, port=80, password=None, advertise=False)",
  "except TypeError:",
  "    mirror(_d)",
  "print('MIRROR_OK')",
].join("\n");

async function mirrorConnectedBoard(force = false): Promise<void> {
  if (!force && !board.connected) {
    toast("Connect to the emulator REPL first before mirroring", "warning");
    return;
  }
  try {
    const res: { output?: string } = await rpc.call("exec", { code: MIRROR_SNIPPET, follow: true });
    if (String(res.output || "").includes("MIRROR_OK")) {
      toast("HttpDisplay mirror started on /display/");
    }
  } catch (e: any) {
    toast(`HttpDisplay mirror failed: ${e?.message || e}`, "warning");
  }
}

// Live ESP32 hardware emulator display (docked in browser UI; Tauri window in desktop app).
const emuDisplayToggle = el<HTMLButtonElement>("emu-display-toggle");
const emuDisplay = new EmuDisplayHost(
  (open) => {
    emuDisplayToggle.setAttribute("aria-pressed", String(open));
    emuDisplayToggle.classList.toggle("is-active", open);
    requestAnimationFrame(() => repl.fit());
  },
  () => void mirrorConnectedBoard(true)
);
el("workspace").append(emuDisplay.pane);
emuDisplayToggle.addEventListener("click", () => {
  if (emuDisplay.open) {
    emuDisplay.hide();
  } else {
    void showEmuDisplayFlow();
  }
});

const editorTitle = el<HTMLElement>("editor-where");
const saveBtn = el<HTMLButtonElement>("save-btn");
const saveAsBtn = el<HTMLButtonElement>("save-as-btn");
const editor = new Editor(el("editor-container"), el("editor-tabs"), {
  onChange: (file, dirty) => {
    saveBtn.disabled = !file || !dirty;
    saveAsBtn.disabled = !file;
    editorTitle.textContent = file ? `${file.side === "remote" ? "Board" : "Local"} · ${file.path}` : "";
    editorTitle.title = editorTitle.textContent;
  },
  onSave: () => void saveCurrentFile(),
  onSaveAs: () => void saveCurrentFileAs(),
  confirmClose: (name) => confirmDialog(`${name} has unsaved changes. Close it anyway?`, "Close without saving"),
});

// --- saving: the panel's host writes the buffer back where it came from ----

interface SaveReply {
  ok: boolean;
  error?: string;
  cancelled?: boolean;
  side?: string;
  path?: string;
}

let nextSave = 1;
const pendingSaves = new Map<number, (r: SaveReply) => void>();

function askPanel(msg: Record<string, unknown>): Promise<SaveReply> {
  const reqId = nextSave++;
  return new Promise<SaveReply>((resolve) => {
    pendingSaves.set(reqId, resolve);
    rpc.sendPanel({ ...msg, reqId });
  });
}

async function saveCurrentFile(): Promise<void> {
  const file = editor.current();
  if (!file) {
    return;
  }
  const text = editor.getContent();
  saveBtn.disabled = true;
  const reply = await askPanel({ type: "saveFile", side: file.side, path: file.path, data_b64: textToBase64(text) });
  if (reply.ok) {
    editor.markClean(file, text);
  } else {
    toast(`Save failed: ${reply.error || "unknown error"}`, "error");
    saveBtn.disabled = false;
  }
}
saveBtn.addEventListener("click", () => void saveCurrentFile());

/** Save As: either side, any folder; the tab then belongs to the new copy. */
async function saveCurrentFileAs(): Promise<void> {
  const file = editor.current();
  if (!file) {
    return;
  }
  const name = file.path.split(/[\\/]/).filter(Boolean).pop() || "untitled.py";
  const target = await saveAsDialog({
    name,
    side: file.side,
    folders: { local: board.localPath, remote: board.remotePath || "/" },
    boardAvailable: board.connected,
  });
  if (!target) {
    return;
  }
  const text = editor.getContent();
  const reply = await askPanel({
    type: "saveFileAs",
    side: target.side,
    path: target.path,
    data_b64: textToBase64(text),
    sourceSide: file.side,
    sourcePath: file.path,
  });
  if (reply.ok) {
    const side = reply.side === "remote" ? "remote" : "local";
    editor.rebind(file, { side, path: String(reply.path || target.path) }, text);
  } else if (!reply.cancelled) {
    toast(`Save As failed: ${reply.error || "unknown error"}`, "error");
  }
}
saveAsBtn.addEventListener("click", () => void saveCurrentFileAs());

// --- connecting --------------------------------------------------------------

/** Connect; over Wi-Fi, ask for the password when the server has none (or a wrong one). */
async function connectTo(device: string): Promise<void> {
  const params: Record<string, unknown> = { device, baud: 115200 };
  for (let attempt = 0; ; attempt++) {
    try {
      await rpc.call("connect", params);
      return;
    } catch (e: any) {
      const remote = isWifiDevice(device) || isBleDevice(device);
      if (!remote || !needsPassword(e.message) || attempt >= 3) {
        throw e;
      }
      const why = /rejected/i.test(e.message)
        ? "The board said no to that password."
        : `mcuctl has no ${isBleDevice(device) ? "bledev" : "WebREPL"} password saved for this board.`;
      const answer = await askPassword(device, why);
      if (!answer) {
        throw new Error("cancelled");
      }
      params.password = answer.password;
      params.remember = answer.remember;
    }
  }
}

async function showEmuDisplayFlow(deviceHint?: string): Promise<void> {
  const res: { instances?: EmuInstance[] } = await rpc.call("emu_list", { all: false });
  const running = res.instances || [];
  if (!running.length) {
    toast("No ESP32 emulator is running", "warning");
    return;
  }
  const wantedName = deviceHint?.startsWith("emu://") ? deviceHint.slice("emu://".length) : "";
  let chosen = running.find((i) => wantedName && i.name === wantedName) || (running.length === 1 ? running[0] : null);
  if (!chosen) {
    chosen = await pickOne(
      "Show display for which ESP32 emulator?",
      running.map((i) => ({ label: `emu://${i.name}`, detail: `${i.chip} · ${i.engine}`, value: i }))
    );
  }
  if (chosen) {
    emuDisplayToggle.hidden = false;
    await emuDisplay.show(chosen);
  }
}

async function startEmuFlow(): Promise<void> {
  const inst = await emuLauncherDialog(rpc);
  if (!inst) {
    return;
  }
  emuDisplayToggle.hidden = false;
  await emuDisplay.show(inst);
  panelStatus(`Waiting for ${inst.device} (${inst.chip})…`, "active");
  try {
    let lastErr: any;
    const attempts = inst.engine === "wasm" ? 3 : 1;
    for (let i = 0; i < attempts; i++) {
      try {
        await connectTo(inst.device);
        lastErr = null;
        break;
      } catch (e: any) {
        lastErr = e;
        if (i + 1 < attempts) {
          await new Promise((r) => setTimeout(r, 1500));
        }
      }
    }
    if (lastErr) {
      throw lastErr;
    }
    rememberDevice(inst.device);
    if (inst.wantMirror) {
      await mirrorConnectedBoard(true);
    }
    toast(`ESP32 emulator ready: ${inst.device} (${inst.chip})`);
  } catch (e: any) {
    toast(`Emulator started (${inst.device}), REPL connect: ${e?.message || e}`, "warning");
    panelStatus("Disconnected");
  }
}

async function stopEmuFlow(): Promise<void> {
  const res: { instances?: EmuInstance[] } = await rpc.call("emu_list", { all: false });
  const running = res.instances || [];
  if (!running.length) {
    toast("No ESP32 emulator is running");
    return;
  }
  let targetName = running.length === 1 ? running[0].name : "";
  if (!targetName) {
    const pick = await pickOne(
      "Stop which ESP32 emulator?",
      [
        ...running.map((i) => ({ label: `emu://${i.name}`, detail: `${i.chip} · ${i.engine}`, value: i.name })),
        { label: "Stop all running emulators", detail: `${running.length} running`, value: "__all__" },
      ]
    );
    if (!pick) {
      return;
    }
    targetName = pick;
  }
  if (board.connected && (targetName === "__all__" || board.device === `emu://${targetName}`)) {
    await disconnectFlow();
  }
  const stopped: { stopped?: string[] } = await rpc.call(
    "emu_stop",
    targetName === "__all__" ? { all: true } : { name: targetName }
  );
  const stoppedNames = stopped.stopped || [];
  emuDisplay.closeDesktop(targetName === "__all__" ? undefined : (stoppedNames.length ? stoppedNames : [targetName]));
  const rest: { instances?: EmuInstance[] } = await rpc.call("emu_list", { all: false }).catch(() => ({}));
  if (!(rest.instances || []).length) {
    emuDisplay.clear();
    emuDisplayToggle.hidden = true;
  } else if (emuDisplay.activeInstance && stoppedNames.includes(emuDisplay.activeInstance.name)) {
    emuDisplay.clear();
  }
  toast(`Stopped emulator: ${stoppedNames.join(", ") || "none"}`);
}

async function connectFlow(): Promise<void> {
  const device = await pickDevice(rpc);
  if (!device) {
    return;
  }
  if (device === "__start_emu__") {
    await startEmuFlow();
    return;
  }
  panelStatus(`Connecting to ${device}…`, "active");
  try {
    await connectPickedDevice(device, connectTo, showEmuDisplayFlow);
    rememberDevice(device);
  } catch (e: any) {
    if (e.message !== "cancelled") {
      toast(`mcuctl connect failed: ${e.message}`, "error");
      // The toast fades; the terminal keeps the whole reason.
      repl.note(`connect failed: ${e.message}`);
    }
    panelStatus("Disconnected");
  }
}

async function disconnectFlow(): Promise<void> {
  repl.detach();
  try {
    await rpc.call("repl_stop");
  } catch {
    /* board may already be gone */
  }
  try {
    await rpc.call("disconnect");
  } catch {
    /* already gone */
  }
}

/** A call that may never answer (the board resets under it). */
function bounded(method: string, ms: number): Promise<unknown> {
  return Promise.race([
    rpc.call(method),
    new Promise((_, reject) => setTimeout(() => reject(new Error(`${method} timeout`)), ms)),
  ]);
}

async function reconnectAfterReset(device: string, tries = 20): Promise<boolean> {
  panelStatus(`Waiting to reconnect ${device}…`, "active");
  for (let i = 0; i < tries; i++) {
    await new Promise((r) => setTimeout(r, 1000));
    try {
      if (!isWifiDevice(device) && !isBleDevice(device)) {
        const ports: Array<{ device: string }> = await rpc.call("list_ports");
        if (!ports.some((p) => p.device === device)) {
          continue;
        }
      }
      await rpc.call("connect", { device, baud: 115200 });
      return true;
    } catch {
      /* not back yet */
    }
  }
  return false;
}

// --- the mcuctl.* commands (the panel's ⋯ menu and toolbar) ----------------------

function needBoard(): boolean {
  if (!board.connected) {
    toast("mcuctl: connect to a board first", "warning");
    return false;
  }
  return true;
}

async function runCommand(command: string): Promise<void> {
  switch (command) {
    case "mcuctl.connect":
      await connectFlow();
      return;
    case "mcuctl.disconnect":
      await disconnectFlow();
      return;
    case "mcuctl.resume": {
      const res: { device?: string } = await rpc.call("resume");
      toast(`mcuctl resumed: ${res?.device || board.device}`);
      return;
    }
    case "mcuctl.openRepl":
      repl.focus();
      return;
    case "mcuctl.openFirmware":
      await firmwareDialog(rpc, {
        device: board.connected && !isWifiDevice(board.device) && !isBleDevice(board.device) ? board.device : "",
        release: async () => {
          repl.detach();
          await rpc.call("repl_stop").catch(() => undefined);
        },
        reconnect: (device) => reconnectAfterReset(device, 30),
      });
      return;
    case "mcuctl.startEmu":
      await startEmuFlow();
      return;
    case "mcuctl.showEmuDisplay":
      await showEmuDisplayFlow(board.device);
      return;
    case "mcuctl.stopEmu":
      await stopEmuFlow();
      return;
    case "mcuctl.usbRestart":
      await usbRestartFlow();
      return;
  }
  if (!needBoard()) {
    return;
  }
  switch (command) {
    case "mcuctl.interrupt":
      await rpc.call("interrupt");
      toast("Interrupt (Ctrl+C) sent");
      break;
    case "mcuctl.softReset": {
      const res: { interpreter?: string } = await rpc.call("soft_reset");
      toast(
        (res?.interpreter || board.interpreter) === "circuitpython"
          ? "Soft reset sent (CircuitPython: friendly↔raw; code.py not auto-run)"
          : "Soft reset sent (main.py not run)"
      );
      break;
    }
    case "mcuctl.hardReset": {
      const device = board.device;
      await bounded("hard_reset", 5000).catch(() => undefined);
      await disconnectFlow();
      if (device && (await reconnectAfterReset(device))) {
        toast(`mcuctl reconnected: ${device}`);
      } else if (device) {
        panelStatus("Disconnected");
        toast(`mcuctl: ${device} did not come back; press Connect when it's ready`, "warning");
      }
      break;
    }
    case "mcuctl.bootloader":
      await bounded("bootloader", 5000).catch(() => undefined);
      await disconnectFlow();
      toast("Entered bootloader — flash firmware, then Connect (auto-reconnect skipped)");
      break;
    case "mcuctl.runFile": {
      const file = editor.current();
      if (!file) {
        toast("mcuctl: open a .py file in the editor to run it", "warning");
        return;
      }
      // follow=false: leave the REPL free for prints and input(), like Run on the panel.
      await rpc.call("run_script", { source: editor.getContent(), follow: false });
      repl.focus();
      break;
    }
    case "mcuctl.enableWifiAccess":
    case "mcuctl.disableWifiAccess": {
      repl.detach();
      await rpc.call("repl_stop").catch(() => undefined);
      const said = await wifiAccessDialog(rpc, board.device);
      await repl.start().catch(() => undefined);
      if (said) {
        toast(said);
      }
      break;
    }
    case "mcuctl.editRemote": {
      const remote = await promptText({ prompt: "Board file path to edit", value: "/main.py" });
      if (remote) {
        rpc.sendPanel({ type: "openRemote", path: remote });
      }
      return;
    }
    case "mcuctl.eval": {
      const expr = await promptText({ prompt: "Expression to eval on board" });
      if (expr) {
        const res: { value?: string } = await rpc.call("eval", { expr });
        toast(String(res?.value ?? ""));
      }
      return;
    }
    case "mcuctl.exec": {
      const code = await promptText({ prompt: "Code to exec on board" });
      if (code) {
        const res: { output?: string } = await rpc.call("exec", { code, follow: true });
        repl.block(res?.output || "");
      }
      break;
    }
    case "mcuctl.rtcGet": {
      const res: { datetime?: string } = await rpc.call("rtc_get");
      toast(`RTC: ${res?.datetime}`);
      return;
    }
    case "mcuctl.rtcSet": {
      const res: { datetime?: number[] } = await rpc.call("rtc_set");
      toast(`RTC set: ${JSON.stringify(res?.datetime)}`);
      return;
    }
    case "mcuctl.installPackage": {
      const choices = installersFor(board.interpreter || "micropython");
      const how =
        choices.length === 1
          ? choices[0]
          : await pickOne(
              "Install with",
              choices.map((c) => ({ label: c.label, detail: c.detail, value: c }))
            );
      if (!how) {
        return;
      }
      const pkg = await promptText({ prompt: how.prompt, placeHolder: how.placeHolder });
      if (!pkg) {
        return;
      }
      panelStatus(`Installing ${pkg}…`, "active");
      const res: { output?: string; target?: string } = await rpc
        .call(how.method, how.params(pkg))
        .catch((e: any) => {
          panelStatus(`Install of ${pkg} failed`, "stalled");
          throw e;
        });
      repl.block((res?.output || "") + (res?.target ? `\ntarget: ${res.target}` : ""));
      panelStatus(`Installed ${pkg}`, "done");
      toast(`Installed ${pkg}`);
      break;
    }
    case "mcuctl.searchPackages": {
      const found: PackageResult | null = await searchPackagesDialog(rpc, board.interpreter || "micropython");
      if (!found) {
        return;
      }
      const label = `${found.name} (${found.source_label})`;
      panelStatus(`Installing ${label}…`, "active");
      const res: { output?: string; target?: string } = await rpc
        .call(found.install.method, found.install.params)
        .catch((e: any) => {
          panelStatus(`Install of ${label} failed`, "stalled");
          throw e;
        });
      repl.block((res?.output || "") + (res?.target ? `\ntarget: ${res.target}` : ""));
      panelStatus(`Installed ${label}`, "done");
      toast(`Installed ${label}`);
      break;
    }
    case "mcuctl.df": {
      const res: { mounts?: unknown[] } = await rpc.call("df");
      repl.block(JSON.stringify(res?.mounts, null, 2));
      return;
    }
    case "mcuctl.romfsQuery": {
      const res: { output?: string } = await rpc.call("romfs_query");
      repl.block(res?.output || "(no output)");
      return;
    }
    case "mcuctl.softReboot": {
      const res: { interpreter?: string } = await rpc.call("soft_reboot");
      toast(
        (res?.interpreter || board.interpreter) === "circuitpython"
          ? "Soft reboot sent (Ctrl-D; code.py will run)"
          : "Soft reboot sent (Ctrl-D; main.py will run)"
      );
      break;
    }
    case "mcuctl.mount": {
      const path = await promptText({
        prompt: "Folder on this computer to mount on the board as /remote",
        value: board.localPath,
      });
      if (path) {
        const res: { path?: string; mount?: string } = await rpc.call("mount", { path });
        toast(`Mounted ${res?.path || path} at ${res?.mount || "/remote"}`);
      }
      break;
    }
    case "mcuctl.umount":
      await rpc.call("umount");
      toast("Unmounted /remote");
      break;
    case "mcuctl.wifiStatus": {
      const res = await rpc.call("wifi_status");
      repl.block(JSON.stringify(res, null, 2));
      return;
    }
    case "mcuctl.partitionTable": {
      const res: { partitions?: Array<Record<string, any>> } = await rpc.call("partition_table");
      const hex = (n: number) => "0x" + Number(n).toString(16);
      const rows = (res?.partitions || []).map(
        (p) => `${String(p.label).padEnd(12)} type ${p.type} sub ${String(p.subtype).padEnd(3)} at ${hex(p.offset).padEnd(10)} ${Math.round(p.size / 1024)} KB${p.encrypted ? " (encrypted)" : ""}`
      );
      repl.block(rows.join("\n") || "(no partitions)");
      return;
    }
    case "mcuctl.clean": {
      const plan: { matched?: Array<{ path: string; isDir: boolean }>; patterns?: string[] } = await rpc.call(
        "fs_clean",
        { path: "/", dry_run: true }
      );
      const found = plan?.matched || [];
      if (!found.length) {
        toast(`Nothing to clean (looked for ${(plan?.patterns || []).join(", ")})`);
        return;
      }
      const list = found.map((m) => m.path + (m.isDir ? "/" : "")).join("\n");
      if (!(await confirmDialog(`Delete these from the board?\n\n${list}`, `Delete ${found.length}`))) {
        return;
      }
      const res: { removed?: string[]; errors?: Array<{ path: string; error: string }> } = await rpc.call(
        "fs_clean",
        { path: "/", dry_run: false }
      );
      const errs = res?.errors || [];
      toast(
        `Removed ${res?.removed?.length || 0}` + (errs.length ? `; couldn't remove ${errs.map((e) => e.path).join(", ")}` : ""),
        errs.length ? "warning" : "info"
      );
      break;
    }
    case "mcuctl.hashRemote": {
      const remote = await promptText({ prompt: "Board file to hash", value: "/main.py" });
      if (remote) {
        const res: { hash?: string; algo?: string } = await rpc.call("fs_hash", { path: remote, algo: "sha256" });
        toast(`${res?.algo}: ${res?.hash}`);
      }
      return;
    }
    default:
      return;
  }
  // As FtpViewProvider does after a command: redraw the board list.
  rpc.sendPanel({ type: "refreshRemote" });
}

/** `mcuctl usb-restart` for a board whose USB is wedged (Windows, or WSL on Windows). */
async function usbRestartFlow(): Promise<void> {
  panelStatus("Listing USB devices…", "active");
  const found: { usable: boolean; reason?: string; devices: Array<{ instanceId: string; name: string; status: string }> } =
    await rpc.call("usb_devices");
  panelStatus("");
  if (!found.usable) {
    toast(`USB restart isn't available here: ${found.reason}`, "warning");
    return;
  }
  const pick = await pickOne(
    "Restart which board's USB?",
    found.devices.map((d) => ({ label: d.name || d.instanceId, detail: `${d.status} · ${d.instanceId}`, value: d.instanceId }))
  );
  if (!pick) {
    return;
  }
  panelStatus("Restarting the board's USB…", "active");
  const res: { ok?: boolean; error?: string; status?: string } = await rpc.call("usb_restart", { instanceId: pick });
  panelStatus(res?.ok ? "USB restarted" : "USB restart failed", res?.ok ? "done" : "stalled");
  toast(res?.ok ? "The board's USB restarted; connect when its port is back" : `USB restart failed: ${res?.error || res?.status}`, res?.ok ? "info" : "error");
}

function runSafely(command: string): void {
  runCommand(command).catch((e: any) => {
    toast(`mcuctl: ${e?.message || e}`, "error");
  });
}

// --- the panel's host, page side ------------------------------------------------

installVsCodeShim(rpc, {
  local: (msg) => {
    switch (msg.type) {
      case "connect":
        runSafely("mcuctl.connect");
        return true;
      case "disconnect":
        runSafely("mcuctl.disconnect");
        return true;
      case "openRepl":
        repl.focus();
        return true;
      case "command":
        if (BROWSER_COMMANDS.includes(String(msg.command))) {
          runSafely(String(msg.command));
        } else {
          toast(`${msg.command} isn't available in the browser`, "warning");
        }
        return true;
      default:
        return false;
    }
  },
  onHost: (msg) => {
    switch (msg.action) {
      case "ask": {
        const answer =
          msg.kind === "confirm"
            ? confirmDialog(String(msg.prompt || ""), String(msg.okLabel || "OK"))
            : promptText({
                prompt: String(msg.prompt || ""),
                value: msg.value || "",
                placeHolder: msg.placeHolder || "",
                selection: Array.isArray(msg.selection) ? (msg.selection as [number, number]) : undefined,
              });
        void answer.then((value) => rpc.answerPanel(msg.askId, value));
        break;
      }
      case "info":
        toast(String(msg.text || ""));
        break;
      case "error":
        toast(String(msg.text || ""), "error");
        break;
      case "openRepl":
        repl.focus();
        break;
      case "open": {
        const text = base64ToText(msg.data_b64 || "");
        if (text === null) {
          toast(`${msg.path} isn't a text file, so it can't be edited here`, "warning");
          break;
        }
        editor.open(msg.side === "remote" ? "remote" : "local", String(msg.path), text);
        break;
      }
      case "reply": {
        const done = pendingSaves.get(msg.reqId);
        if (done) {
          pendingSaves.delete(msg.reqId);
          done({ ok: !!msg.ok, error: msg.error, cancelled: !!msg.cancelled, side: msg.side, path: msg.path });
        }
        break;
      }
    }
  },
  onState: (state) => {
    const was = board.connected;
    board = state;
    if (state.connected && state.device.startsWith("emu://")) {
      emuDisplayToggle.hidden = false;
    }
    if (state.connected && !repl.running) {
      // A connect from this tab, another tab, or before a reload: show the REPL.
      repl.start().catch((e: any) => repl.note(`REPL failed to start: ${e.message}`));
    } else if (!state.connected && was) {
      repl.detach();
      repl.note("disconnected");
    }
  },
});

// --- page chrome ------------------------------------------------------------------

document.addEventListener("keydown", (event) => {
  // The editor handles its own Ctrl+S and Ctrl+Shift+S (and prevents the default).
  if (event.defaultPrevented || !(event.ctrlKey || event.metaKey) || event.key.toLowerCase() !== "s") {
    return;
  }
  event.preventDefault();
  void (event.shiftKey ? saveCurrentFileAs() : saveCurrentFile());
});

window.addEventListener("beforeunload", (event) => {
  if (editor.isDirty()) {
    event.preventDefault();
  }
});

function currentTheme(): "dark" | "light" {
  return document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark";
}

function applyTheme(theme: "dark" | "light"): void {
  if (theme === "light") {
    document.documentElement.setAttribute("data-theme", "light");
  } else {
    document.documentElement.removeAttribute("data-theme");
  }
  try {
    localStorage.setItem(THEME_KEY, theme);
  } catch {
    /* private browsing, etc. */
  }
  editor.setTheme(theme === "dark");
  repl.setTheme(theme === "dark");
}

el<HTMLButtonElement>("theme-toggle").addEventListener("click", () => {
  applyTheme(currentTheme() === "light" ? "dark" : "light");
});
applyTheme(currentTheme());

// The toolbar's Firmware button flashes here; building is the extension's.
el<HTMLButtonElement>("btnFirmware").title = "Download official firmware, or use a file, and flash a board";

// The desktop app doesn't update itself: a button beside the theme toggle
// opens the latest release in the browser, where the newest installer is.
if (inDesktopApp) {
  const updates = document.createElement("a");
  updates.className = "mp-btn mp-icon-btn";
  updates.href = "https://github.com/PyDevices/mcuctl/releases/latest";
  updates.target = "_blank";
  updates.rel = "noopener";
  updates.title = "Get the latest version (opens the releases page)";
  updates.setAttribute("aria-label", "Get the latest version");
  updates.innerHTML = '<i class="codicon codicon-cloud-download"></i>';
  el<HTMLButtonElement>("theme-toggle").before(updates);
}

initSplitters(() => repl.fit());
rpc.connect();

if ("serviceWorker" in navigator && !inDesktopApp) {
  window.addEventListener("load", () => {
    void navigator.serviceWorker.register("/sw.js");
  });
}

