/**
 * ESP32 hardware emulator (esp-emu + esp-emu-relay) launcher dialog and
 * live display dock/window for the browser UI and desktop app.
 *
 * Users can boot any ESP32 firmware without external downloads by picking a
 * build from OmniPython's releases or micropython.org, or by selecting a local
 * .bin file. All esp-emu CLI flags can be passed in the optional Flags box.
 */
import type { Rpc } from "./rpc";
import { inDesktopApp } from "./rpc";
import { button, buttons, h, openDialog } from "./wifi";

const CHUNK = 512 * 1024;
type Source = "omnipython" | "micropython";

export interface EmuInstance {
  name: string;
  device: string;
  socketUrl?: string;
  chip: string;
  engine: string;
  firmware?: string;
  displayUrl?: string;
  httpUrl?: string;
  webreplUrl?: string;
  uartPort?: number;
  httpPort?: number;
  webreplPort?: number;
  running?: boolean;
  wantMirror?: boolean;
}

interface CatalogBoard {
  board: string;
  label: string;
  family: string;
}

interface CatalogPort {
  port: string;
  boards: CatalogBoard[];
}

interface FirmwareFile {
  name: string;
  version: string;
  date: string;
  url: string;
  kind: string;
  variant: string;
  channel: string;
  release?: string;
  role?: string;
}

function bytesToBase64(bytes: Uint8Array): string {
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  }
  return btoa(binary);
}

function splitShellArgs(line: string): string[] {
  const out: string[] = [];
  let cur = "";
  let quote = "";
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (quote) {
      if (ch === quote) {
        quote = "";
      } else if (ch === "\\" && quote === '"' && i + 1 < line.length) {
        cur += line[++i];
      } else {
        cur += ch;
      }
    } else if (ch === "'" || ch === '"') {
      quote = ch;
    } else if (/\s/.test(ch)) {
      if (cur) {
        out.push(cur);
        cur = "";
      }
    } else {
      cur += ch;
    }
  }
  if (cur) {
    out.push(cur);
  }
  return out;
}

/** Open the ESP32 Emulator launcher dialog; resolves to the started instance, or null. */
export function emuLauncherDialog(rpc: Rpc): Promise<EmuInstance | null> {
  return openDialog<EmuInstance>("Start ESP32 Emulator", (body, finish) => {
    let busy = false;
    let boards: CatalogBoard[] = [];
    let files: FirmwareFile[] = [];
    let pickedFile: File | null = null;
    let catalogSeq = 0;
    let filesSeq = 0;

    const fromOmni = h("input", { type: "radio", name: "mp-emu-src", checked: true });
    const fromMp = h("input", { type: "radio", name: "mp-emu-src" });
    const fromFile = h("input", { type: "radio", name: "mp-emu-src" });
    const currentSource = (): Source => (fromMp.checked ? "micropython" : "omnipython");

    const sourceChoice = (input: HTMLInputElement, label: string, note: string) =>
      h(
        "label",
        { class: "mp-choice" },
        input,
        h("span", { class: "mp-choice-label" }, label),
        h("span", { class: "mp-choice-note" }, note)
      );

    const boardInput = h("input", {
      type: "text",
      placeholder: "Loading ESP32 boards…",
      spellcheck: false,
      "aria-label": "ESP32 board",
    });
    boardInput.setAttribute("list", "mp-emu-boards");
    const boardList = h("datalist", { id: "mp-emu-boards" });
    const variantSelect = h("select", { "aria-label": "Variant" });
    const versionSelect = h("select", { "aria-label": "Version" });

    const catalogBox = h(
      "fieldset",
      { class: "mp-fieldset" },
      h("legend", {}, "Download ESP32 firmware"),
      h("label", { class: "mp-field" }, "Board", boardInput, boardList),
      h(
        "div",
        { class: "mp-fw-row" },
        h("label", { class: "mp-field" }, "Variant", variantSelect),
        h("label", { class: "mp-field" }, "Version", versionSelect)
      )
    );

    const fileInput = h("input", { type: "file", accept: ".bin,.hex" });
    const fileBox = h(
      "fieldset",
      { class: "mp-fieldset" },
      h("legend", {}, "Firmware file on this computer"),
      h("label", { class: "mp-field" }, "Image (.bin or .hex)", fileInput),
      h("p", { class: "mp-dialog-hint" }, "Chip, flash offset, PSRAM, ELF and peripherals are autodetected. The original file is never modified.")
    );
    fileBox.hidden = true;

    const nameInput = h("input", { type: "text", value: "default", spellcheck: false, "aria-label": "Instance name" });
    const engineSelect = h(
      "select",
      { "aria-label": "Engine" },
      h("option", { value: "auto" }, "Auto (native where available, WASM + relay elsewhere)"),
      h("option", { value: "native" }, "Native esp-emu"),
      h("option", { value: "wasm" }, "Browser WASM + esp-emu-relay")
    );
    const freshCheck = h("input", { type: "checkbox" });
    const mirrorCheck = h("input", { type: "checkbox" });
    const extraInput = h("input", {
      type: "text",
      placeholder: "e.g. --psram-size 32M --csi-sensor ov5647 --i2s-wav out.wav",
      spellcheck: false,
      "aria-label": "Extra esp-emu flags",
    });

    const optionsBox = h(
      "details",
      { class: "mp-emu-options" },
      h("summary", {}, "Emulator options (all esp-emu flags supported)"),
      h("div", { class: "mp-fw-row" }, h("label", { class: "mp-field" }, "Instance name", nameInput), h("label", { class: "mp-field" }, "Engine", engineSelect)),
      h("label", { class: "mp-check" }, freshCheck, "Fresh flash (reset saved flash/NVS state)"),
      h("label", { class: "mp-check" }, mirrorCheck, "Mirror FBDisplay over HTTP /display/ after boot"),
      h("label", { class: "mp-field" }, "Extra esp-emu flags", extraInput)
    );

    const status = h("p", { class: "mp-dialog-hint" }, "");
    const startBtn = button("Start Emulator", true);
    const cancelBtn = button("Cancel");

    const syncVisibility = () => {
      const useFile = fromFile.checked;
      catalogBox.hidden = useFile;
      fileBox.hidden = !useFile;
      startBtn.disabled = busy || (useFile ? !pickedFile : !versionSelect.value);
    };

    const loadBoardFiles = async () => {
      const seq = ++filesSeq;
      const query = boardInput.value.trim();
      const match =
        boards.find((b) => b.board === query || b.label === query) ||
        boards.find((b) => b.label.toLowerCase() === query.toLowerCase());
      variantSelect.replaceChildren();
      versionSelect.replaceChildren();
      files = [];
      if (!match) {
        syncVisibility();
        return;
      }
      status.textContent = `Loading versions for ${match.label}…`;
      try {
        const res: { files?: FirmwareFile[] } = await rpc.call("firmware_board", {
          board: match.board,
          source: currentSource(),
        });
        if (seq !== filesSeq) {
          return;
        }
        files = (res.files || []).filter((f) => f.kind === "bin" && (!f.role || f.role === "flash"));
        const variants = Array.from(new Set(files.map((f) => f.variant || "")));
        for (const v of variants) {
          variantSelect.append(h("option", { value: v }, v || "Default"));
        }
        const fillVersions = () => {
          versionSelect.replaceChildren();
          const chosenVar = variantSelect.value;
          for (const f of files.filter((x) => (x.variant || "") === chosenVar)) {
            const label = f.release ? `${f.release} (${f.version})` : `${f.version} (${f.date})`;
            versionSelect.append(h("option", { value: f.url }, label));
          }
          syncVisibility();
        };
        variantSelect.onchange = fillVersions;
        fillVersions();
        status.textContent = files.length ? "" : "No flashable .bin builds found for this board.";
      } catch (e: any) {
        if (seq !== filesSeq) {
          return;
        }
        status.textContent = `Could not load board files: ${e?.message || e}`;
      }
      if (seq === filesSeq) {
        syncVisibility();
      }
    };

    const loadCatalog = async () => {
      const seq = ++catalogSeq;
      ++filesSeq;
      boardInput.placeholder = "Loading ESP32 boards…";
      boardList.replaceChildren();
      variantSelect.replaceChildren();
      versionSelect.replaceChildren();
      boards = [];
      files = [];
      try {
        const res: { ports?: CatalogPort[] } = await rpc.call("firmware_catalog", {
          source: currentSource(),
        });
        if (seq !== catalogSeq) {
          return;
        }
        const esp = (res.ports || []).find((p) => p.port === "esp32");
        boards = esp?.boards || [];
        for (const b of boards) {
          boardList.append(h("option", { value: b.board }, b.label));
        }
        boardInput.placeholder = boards.length ? "Type or pick an ESP32 board…" : "No ESP32 boards in catalog";
        if (!boardInput.value && boards.length) {
          boardInput.value = boards[0].board;
          void loadBoardFiles();
        }
      } catch (e: any) {
        if (seq !== catalogSeq) {
          return;
        }
        status.textContent = `Could not load catalog: ${e?.message || e}`;
      }
      if (seq === catalogSeq) {
        syncVisibility();
      }
    };

    fromOmni.addEventListener("change", () => {
      boardInput.value = "";
      syncVisibility();
      void loadCatalog();
    });
    fromMp.addEventListener("change", () => {
      boardInput.value = "";
      syncVisibility();
      void loadCatalog();
    });
    fromFile.addEventListener("change", syncVisibility);
    boardInput.addEventListener("change", () => void loadBoardFiles());
    fileInput.addEventListener("change", () => {
      pickedFile = fileInput.files?.[0] || null;
      syncVisibility();
    });

    startBtn.addEventListener("click", async () => {
      if (busy) {
        return;
      }
      busy = true;
      startBtn.disabled = true;
      cancelBtn.disabled = true;
      try {
        const params: Record<string, unknown> = {
          name: nameInput.value.trim() || "default",
          engine: engineSelect.value,
          fresh: freshCheck.checked,
          mirror: false,
          extra_args: splitShellArgs(extraInput.value),
        };
        if (fromFile.checked && pickedFile) {
          status.textContent = `Uploading ${pickedFile.name}…`;
          const buf = new Uint8Array(await pickedFile.arrayBuffer());
          for (let offset = 0; offset < buf.length; offset += CHUNK) {
            const slice = buf.subarray(offset, Math.min(offset + CHUNK, buf.length));
            await rpc.call("firmware_upload", {
              name: pickedFile.name,
              size: buf.length,
              offset,
              data_b64: bytesToBase64(slice),
            });
          }
          params.useUpload = true;
        } else {
          const url = versionSelect.value;
          const file = files.find((f) => f.url === url);
          status.textContent = "Downloading firmware & ensuring esp-emu is installed…";
          params.download = {
            board: boardInput.value.trim(),
            url,
            name: file?.name || "",
            source: currentSource(),
          };
        }
        status.textContent = "Starting ESP32 emulator…";
        const inst = (await rpc.call("emu_start", params)) as EmuInstance;
        inst.wantMirror = mirrorCheck.checked;
        finish(inst);
      } catch (e: any) {
        status.textContent = `Start failed: ${e?.message || e}`;
        busy = false;
        cancelBtn.disabled = false;
        syncVisibility();
      }
    });

    cancelBtn.addEventListener("click", () => finish(null));

    body.append(
      h(
        "div",
        { class: "mp-choices", role: "radiogroup", "aria-label": "Firmware source" },
        sourceChoice(fromOmni, "OmniPython", "ESP32 releases"),
        sourceChoice(fromMp, "micropython.org", "official ESP32 builds"),
        sourceChoice(fromFile, "Local .bin", "any ESP32 firmware on disk")
      ),
      catalogBox,
      fileBox,
      optionsBox,
      status,
      buttons(cancelBtn, startBtn)
    );
    void loadCatalog();
  });
}

/**
 * Live ESP32 display pane for the browser UI (and Tauri window opener in Desktop).
 */
export class EmuDisplayHost {
  readonly pane: HTMLElement;
  private readonly titleEl: HTMLElement;
  private readonly popoutLink: HTMLAnchorElement;
  private readonly iframe: HTMLIFrameElement;
  private current: EmuInstance | null = null;
  private onToggle: (open: boolean) => void;
  private onMirrorRequest?: (inst: EmuInstance) => void;
  private actionTimer: number | null = null;
  private lastActionSeq = 0;

  constructor(onToggle: (open: boolean) => void, onMirrorRequest?: (inst: EmuInstance) => void) {
    this.onToggle = onToggle;
    this.onMirrorRequest = onMirrorRequest;
    this.titleEl = h("span", { class: "mp-emu-dock-title" }, "ESP32 Display");
    this.popoutLink = h("a", {
      class: "mp-btn",
      target: "_blank",
      rel: "noopener",
      title: "Open display in a new tab",
    }, "Pop out") as HTMLAnchorElement;
    const closeBtn = button("Close");
    closeBtn.addEventListener("click", () => this.hide());

    this.iframe = h("iframe", {
      class: "mp-emu-dock-frame",
      title: "ESP32 Emulator Display",
      allow: "fullscreen",
    }) as HTMLIFrameElement;

    this.pane = h(
      "section",
      { class: "mp-emu-dock", hidden: true, "aria-label": "ESP32 Emulator Display" },
      h("div", { class: "mp-emu-dock-bar" }, this.titleEl, this.popoutLink, closeBtn),
      this.iframe
    );
  }

  get open(): boolean {
    return !this.pane.hidden;
  }

  get activeInstance(): EmuInstance | null {
    return this.current;
  }

  async show(inst: EmuInstance): Promise<void> {
    if (!inst.displayUrl) {
      return;
    }
    this.current = inst;
    this.startActionPoll(inst);
    const tauri = (globalThis as any).__TAURI__;
    if (inDesktopApp && tauri?.core?.invoke) {
      try {
        await tauri.core.invoke("open_esp_emu_window", {
          name: inst.name,
          url: inst.displayUrl,
          title: `ESP32 Emulator — ${inst.name} (${inst.chip})`,
        });
        return;
      } catch {
        /* fall back to docked iframe if window open fails */
      }
    }
    this.titleEl.textContent = `emu://${inst.name} (${inst.chip})`;
    this.popoutLink.href = inst.displayUrl;
    if (this.iframe.src !== inst.displayUrl) {
      this.iframe.src = inst.displayUrl;
    }
    this.pane.hidden = false;
    this.onToggle(true);
  }

  private startActionPoll(inst: EmuInstance): void {
    this.stopActionPoll();
    const base = (inst.displayUrl || "").replace(/\/$/, "");
    if (!base) {
      return;
    }
    this.actionTimer = window.setInterval(async () => {
      try {
        const resp = await fetch(`${base}/api/status`);
        if (!resp.ok) {
          return;
        }
        const st = await resp.json();
        const seq = Number(st.actionSeq || 0);
        if (st.pendingAction === "mirror" && seq > this.lastActionSeq) {
          this.lastActionSeq = seq;
          await fetch(`${base}/api/ack-action`, { method: "POST" });
          this.onMirrorRequest?.(inst);
        }
      } catch {
        /* display server may have stopped */
      }
    }, 1200);
  }

  private stopActionPoll(): void {
    if (this.actionTimer !== null) {
      window.clearInterval(this.actionTimer);
      this.actionTimer = null;
    }
  }

  hide(): void {
    this.pane.hidden = true;
    this.onToggle(false);
  }

  closeDesktop(names?: string[]): void {
    const tauri = (globalThis as any).__TAURI__;
    if (!inDesktopApp || !tauri?.core?.invoke) {
      return;
    }
    if (names && names.length) {
      for (const n of names) {
        void tauri.core.invoke("close_esp_emu_window", { name: n }).catch(() => {});
      }
    } else {
      void tauri.core.invoke("close_esp_emu_window", {}).catch(() => {});
    }
  }

  clear(): void {
    this.stopActionPoll();
    this.current = null;
    this.iframe.src = "about:blank";
    this.hide();
  }
}
