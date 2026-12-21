/**
 * The Connect picker (the panel's plug button): USB serial ports, remembered
 * Wi-Fi boards, a typed address, or a Bluetooth scan. Resolves to the device
 * to connect to, or null.
 */
import type { Rpc } from "./rpc";
import { toast } from "./dialogs";
import { WifiBoard, askAddress, button, buttons, h, openDialog, pickBleBoard, pickWifiBoard } from "./wifi";

interface Port {
  device: string;
  description?: string | null;
  product?: string | null;
  manufacturer?: string | null;
  /** false for CircuitPython's second (data) CDC interface. */
  repl?: boolean;
}

const LAST_DEVICE_KEY = "mcuctl-last-device";

export function lastDevice(): string {
  try {
    return localStorage.getItem(LAST_DEVICE_KEY) || "";
  } catch {
    return "";
  }
}

export function rememberDevice(device: string): void {
  try {
    localStorage.setItem(LAST_DEVICE_KEY, device);
  } catch {
    /* private browsing */
  }
}

export async function connectPickedDevice(
  device: string,
  connect: (device: string) => Promise<void>,
  showEmulator: (device: string) => Promise<void>
): Promise<void> {
  // A WASM emulator runs in its display page, so open it before asking for a REPL.
  if (device.startsWith("emu://")) {
    await showEmulator(device);
  }
  await connect(device);
}

/** Forget a remembered Wi-Fi board and its saved password; true when it is gone. */
export async function forgetWifiBoard(
  rpc: Pick<Rpc, "call">,
  board: Pick<WifiBoard, "uid" | "name" | "hasPassword">,
  report: (text: string, kind: "info" | "error") => void = toast
): Promise<boolean> {
  try {
    await rpc.call("wifi_board_forget", { uid: board.uid });
  } catch (e: any) {
    report(`Could not forget ${board.name}: ${e?.message ?? e}`, "error");
    return false;
  }
  report(`Forgot ${board.name}${board.hasPassword ? " and its saved password" : ""}.`, "info");
  return true;
}

type Choice =
  | { device: string }
  | { typeAddress: true }
  | { scanWifi: true }
  | { scanBle: true }
  | { startEmu: true };

export async function pickDevice(rpc: Rpc): Promise<string | null> {
  const choice = await openDialog<Choice>("Connect to a board", (body, finish) => {
    const list = h("div", { class: "mp-device-list" });
    const note = h("p", { class: "mp-dialog-hint" }, "Looking for boards…");
    const status = h("p", { class: "mp-dialog-status", role: "status", "aria-live": "polite" });
    status.hidden = true;
    const report = (text: string, kind: "info" | "error") => {
      status.textContent = text;
      status.classList.toggle("mp-dialog-status-error", kind === "error");
      status.hidden = !text;
    };
    let loadSeq = 0;
    const refresh = button("Refresh");
    const cancel = button("Cancel");
    const last = lastDevice();

    const row = (label: string, detail: string, onPick: () => void, primary = false) => {
      const b = button("", primary);
      b.classList.add("mp-device");
      b.append(h("span", { class: "mp-device-name" }, label), h("span", { class: "mp-device-detail" }, detail));
      b.addEventListener("click", onPick);
      return b;
    };

    const load = async () => {
      const seq = ++loadSeq;
      refresh.disabled = true;
      let ports: Port[] = [];
      let boards: WifiBoard[] = [];
      try {
        ports = await rpc.call("list_ports");
      } catch (e: any) {
        if (seq !== loadSeq) {
          return;
        }
        note.textContent = `Could not list serial ports: ${e.message}`;
      }
      try {
        boards = await rpc.call("wifi_boards");
      } catch {
        /* an older server; serial still works */
      }
      if (seq !== loadSeq) {
        return;
      }
      list.replaceChildren();
      const isSim = (p: Port) => p.device.startsWith("sim://");
      const isEmu = (p: Port) => p.device.startsWith("emu://");
      const simulators = ports.filter(isSim);
      const emulators = ports.filter(isEmu);
      const usable = ports.filter((p) => p.repl !== false && !isSim(p) && !isEmu(p));
      note.textContent =
        usable.length || boards.length || simulators.length || emulators.length
          ? ""
          : "No USB serial ports found. Plug a board in, start an ESP32 emulator, or press Refresh.";
      list.append(h("div", { class: "mp-device-group" }, "ESP32 Emulator"));
      for (const p of emulators) {
        const detail = p.description || p.product || "ESP32 hardware emulator";
        list.append(row(p.device, detail, () => finish({ device: p.device }), p.device === last));
      }
      list.append(row("Start ESP32 Emulator…", "boot any ESP32 firmware in esp-emu", () => finish({ startEmu: true })));
      if (simulators.length) {
        list.append(h("div", { class: "mp-device-group" }, "Simulator"));
        for (const p of simulators) {
          list.append(row("Simulator", "MicroPython in a window", () => finish({ device: p.device }), p.device === last));
        }
      }
      if (usable.length) {
        list.append(h("div", { class: "mp-device-group" }, "USB serial"));
        for (const p of usable) {
          const detail = p.description || p.product || "";
          list.append(row(p.device, detail, () => finish({ device: p.device }), p.device === last));
        }
      }
      list.append(h("div", { class: "mp-device-group" }, "Wi-Fi (WebREPL)"));
      for (const b of boards) {
        const pick = row(
          b.name,
          `${b.ip}${b.hasPassword ? "" : " · no password saved"}`,
          () => finish({ device: b.device }),
          b.device === last
        );
        const forget = button("Forget");
        forget.classList.add("mp-device-forget");
        forget.title = `Forget ${b.name}${b.hasPassword ? " and its saved password" : ""}`;
        forget.setAttribute("aria-label", `Forget ${b.name}`);
        const entry = h("div", { class: "mp-device-row" }, pick, forget);
        forget.addEventListener("click", (event) => {
          event.stopPropagation();
          pick.disabled = true;
          forget.disabled = true;
          void forgetWifiBoard(rpc, b, report).then((gone) => {
            if (gone) {
              entry.remove();
              void load();
            } else {
              pick.disabled = false;
              forget.disabled = false;
            }
          });
        });
        list.append(entry);
      }
      list.append(row("Look for Wi-Fi boards…", "boards in Home on this network", () => finish({ scanWifi: true })));
      list.append(row("Type an address…", "IP address or NAME.local", () => finish({ typeAddress: true })));
      list.append(h("div", { class: "mp-device-group" }, "Bluetooth (bledev)"));
      list.append(row("Look for Bluetooth boards…", "", () => finish({ scanBle: true })));
      refresh.disabled = false;
    };

    refresh.addEventListener("click", () => void load());
    cancel.addEventListener("click", () => finish(null));
    body.append(note, list, status, buttons(refresh, cancel));
    void load();
  });
  if (!choice) {
    return null;
  }
  if ("typeAddress" in choice) {
    return askAddress(rpc);
  }
  if ("scanWifi" in choice) {
    return pickWifiBoard(rpc);
  }
  if ("scanBle" in choice) {
    return pickBleBoard(rpc);
  }
  if ("startEmu" in choice) {
    return "__start_emu__";
  }
  return choice.device;
}
