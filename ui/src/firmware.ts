/**
 * The Firmware button: put MicroPython or CircuitPython on a board.
 *
 * The image comes from OmniPython's own releases or micropython.org (pick a
 * board, a variant and a version; the local server downloads it with
 * firmware_fetch), or from a file on this computer (its bytes go to the server
 * in chunks, firmware_upload). Then firmware_flash writes it: an ESP .bin
 * with esptool over the serial port at the offset its release names, a .uf2
 * by copying it to the board's UF2 bootloader drive, a DFU set (an Arduino
 * Giga's) with dfu-util. Output streams back (firmware_log,
 * firmware_progress) until firmware_flash answers.
 *
 * A board missing from the chosen source is said so, never looked up in the
 * other one.
 */
import type { Rpc } from "./rpc";
import { button, buttons, h, openDialog } from "./wifi";

/** Bytes per firmware_upload call, before base64. */
const CHUNK = 512 * 1024;
const MAX_LOG_LINES = 2000;
const LAST_BOARD_KEY = "mcuctl.firmware.board";
const LAST_SOURCE_KEY = "mcuctl.firmware.source";

type Source = "omnipython" | "micropython";
const SOURCE_NAMES: Record<Source, string> = {
  omnipython: "OmniPython's releases",
  micropython: "micropython.org",
};

interface FlashResult {
  ok: boolean;
  error?: string;
  needErase?: boolean;
  reconnect?: boolean;
  device?: string;
  port?: string;
  chip?: string;
  offset?: string;
}

interface CatalogBoard {
  board: string;
  label: string;
  family: string;
  interpreter?: string;
}

interface CatalogPort {
  port: string;
  flasher: string;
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
  /** OmniPython: the release's name, "OmniPython firmware 0.8.2 (2026-12-02)". */
  release?: string;
  /** OmniPython: what the file is ("flash", "wifi", "romfs", "uf2"). */
  role?: string;
  offset?: string;
}

interface Match {
  device: string;
  interpreter?: string;
  build?: string;
  board_id?: string;
  matches: Array<{ board: string; label: string; interpreter: string }>;
}

interface BoardFiles {
  board: string;
  title: string;
  port: string;
  info_url: string;
  preferred: string;
  variantNotes: Record<string, string>;
  files: FirmwareFile[];
  /** micropython.org boards OmniPython builds too. */
  omnipython?: Array<{ board: string; label: string }>;
}

function bytesToBase64(bytes: Uint8Array): string {
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  }
  return btoa(binary);
}

function remembered(key: string): string {
  try {
    return localStorage.getItem(key) || "";
  } catch {
    return "";
  }
}

function remember(key: string, value: string): void {
  try {
    localStorage.setItem(key, value);
  } catch {
    /* private window: nothing to keep */
  }
}

/** "20260929" or "202612021150" → "2026-09-29". */
function day(date: string): string {
  return /^\d{8}(\d{4})?$/.test(date) ? `${date.slice(0, 4)}-${date.slice(4, 6)}-${date.slice(6, 8)}` : date;
}

/** A version's line in the list: says plainly which are pre-releases. */
function versionText(f: FirmwareFile): string {
  if (f.release) {
    const name = f.release.replace(/^OmniPython firmware\s*/, "") || f.version;
    const tag = name.includes(f.version) ? "" : ` · ${f.version}`;
    return `${name}${f.channel === "preview" ? ", pre-release" : ", release"}${tag}`;
  }
  return `${f.version}${f.channel === "preview" ? " (preview)" : ""}, ${day(f.date)}`;
}

/** Files a version is flashed as: a DFU set lists all of them, shown once by its application. */
function shown(f: FirmwareFile): boolean {
  return !f.role || f.role === "flash" || f.role === "uf2";
}

function option(value: string, text: string): HTMLOptionElement {
  return h("option", { value }, text);
}

export function firmwareDialog(
  rpc: Rpc,
  opts: {
    /** The connected board's serial port ("" when none, or over Wi-Fi/Bluetooth). */
    device: string;
    /** Stop the page's REPL before the server lets go of the board. */
    release: () => Promise<void>;
    /** Wait for the board to come back and connect to it again. */
    reconnect: (device: string) => Promise<boolean>;
  }
): Promise<void> {
  let busy = false;
  return openDialog<void>(
    "Flash firmware",
    (body, finish) => {
      // --- where the image comes from ---------------------------------------
      const fromOmni = h("input", { type: "radio", name: "mp-fw-source", checked: true });
      const fromMp = h("input", { type: "radio", name: "mp-fw-source" });
      const fromFile = h("input", { type: "radio", name: "mp-fw-source" });
      /** Either catalog: an alias kept so the checks below read as before. */
      const fromCatalog = {
        get checked() {
          return fromOmni.checked || fromMp.checked;
        },
      };
      const source = (): Source => (fromMp.checked ? "micropython" : "omnipython");
      const sourceChoice = (input: HTMLInputElement, label: string, note: string) =>
        h(
          "label",
          { class: "mp-choice" },
          input,
          h("span", { class: "mp-choice-label" }, label),
          h("span", { class: "mp-choice-note" }, note)
        );

      // Catalog: board, variant, version, format.
      const boardInput = h("input", {
        type: "text",
        placeholder: "Loading the board list…",
        spellcheck: false,
        "aria-label": "Board",
      });
      boardInput.setAttribute("list", "mp-fw-boards");
      const boardList = h("datalist", { id: "mp-fw-boards" });
      const variant = h("select", { "aria-label": "Variant" });
      const version = h("select", { "aria-label": "Version" });
      const format = h("select", { "aria-label": "Image format" });
      const boardLink = h("a", { target: "_blank", rel: "noopener", class: "mp-fw-link" });
      const formatField = h("label", { class: "mp-field" }, "Format", format);
      const variantField = h("label", { class: "mp-field" }, "Variant", variant);
      const legend = h("legend", {}, "OmniPython firmware");
      // "This board runs…" and "OmniPython builds this board too".
      const boardHint = h("p", { class: "mp-dialog-hint" });
      boardHint.hidden = true;
      const catalogBox = h(
        "fieldset",
        { class: "mp-fieldset mp-fw-catalog" },
        legend,
        h("label", { class: "mp-field" }, "Board", boardInput, boardList),
        boardHint,
        h("div", { class: "mp-fw-row" },
          variantField,
          h("label", { class: "mp-field" }, "Version", version)
        ),
        formatField,
        boardLink
      );

      // File: any .bin or .uf2 on this computer.
      const file = h("input", { type: "file", accept: ".bin,.uf2", "aria-label": "Firmware file" });
      const fileBox = h(
        "fieldset",
        { class: "mp-fieldset" },
        h("legend", {}, "Firmware file"),
        h("label", { class: "mp-field" }, "An ESP .bin (the combined image) or a .uf2", file)
      );

      // --- where it goes ------------------------------------------------------
      const port = h("input", {
        type: "text",
        value: opts.device,
        placeholder: "COM4, /dev/ttyACM0",
        spellcheck: false,
        "aria-label": "Serial port",
      });
      port.setAttribute("list", "mp-fw-ports");
      const portList = h("datalist", { id: "mp-fw-ports" });
      const erase = h("input", { type: "checkbox" });
      const detect = button("Detect");
      detect.title = "Ask the chip on this port what it is: chip, flash, PSRAM, security (esptool)";
      const serialBox = h(
        "div",
        {},
        h("label", { class: "mp-field" }, "Serial port", h("div", { class: "mp-fw-row" }, port, detect), portList),
        h("label", { class: "mp-check" }, erase, " Erase all of flash first (also wipes the files on the board)")
      );
      const volume = h("select", { "aria-label": "UF2 drive" });
      const lookAgain = button("Look again");
      const dfuBox = h(
        "p",
        { class: "mp-dialog-hint" },
        "Written with dfu-util: the board's firmware, its Wi-Fi firmware and its ROMFS, each at the " +
          "address the release names. A connected board is restarted into DFU mode; otherwise " +
          "double-tap its reset button first."
      );
      const uf2Box = h(
        "div",
        {},
        h("label", { class: "mp-field" }, "UF2 drive", h("div", { class: "mp-fw-row" }, volume, lookAgain)),
        h(
          "p",
          { class: "mp-dialog-hint" },
          "With no drive mounted, the connected board is restarted into its UF2 bootloader. " +
            "Otherwise hold BOOTSEL (or BOOT) while plugging it in, or double-tap reset."
        )
      );

      const statusLine = h("p", { class: "mp-dialog-note mp-fw-status" });
      const bar = h("progress", { class: "mp-fw-progress", max: 100 });
      const log = h("pre", { class: "mp-diff mp-fw-log" });
      bar.hidden = true;
      log.hidden = true;
      const flash = button("Flash", true);
      const close = button("Close");

      // --- state ---------------------------------------------------------------
      // Each source's boards: label or id (upper case) → id, and the datalist options.
      const catalogs: Partial<Record<Source, { ids: Map<string, string>; options: HTMLOptionElement[] }>> = {};
      const boardIds = () => catalogs[source()]?.ids ?? new Map<string, string>();
      let current: BoardFiles | null = null;
      let running: Match | null = null;

      const say = (text: string, kind: "" | "ok" | "error" = "") => {
        statusLine.textContent = text;
        statusLine.className = `mp-dialog-note mp-fw-status${kind ? " mp-fw-" + kind : ""}`;
      };
      const addLog = (line: string) => {
        log.hidden = false;
        const atEnd = log.scrollTop + log.clientHeight >= log.scrollHeight - 4;
        log.append(line + "\n");
        while (log.childNodes.length > MAX_LOG_LINES) {
          log.firstChild?.remove();
        }
        if (atEnd) {
          log.scrollTop = log.scrollHeight;
        }
      };

      /** The image kind the Flash button will write: "bin", "uf2" or "". */
      const kind = (): string => {
        if (fromFile.checked) {
          const name = file.files?.[0]?.name || "";
          return /\.uf2$/i.test(name) ? "uf2" : /\.bin$/i.test(name) ? "bin" : "";
        }
        return format.value;
      };
      const chosenFile = (): FirmwareFile | undefined =>
        current?.files.find(
          (f) => shown(f) && f.variant === variant.value && f.version === version.value && f.kind === format.value
        );

      const showTarget = () => {
        catalogBox.hidden = !fromCatalog.checked;
        fileBox.hidden = !fromFile.checked;
        const k = kind();
        serialBox.hidden = k === "uf2" || k === "dfu";
        uf2Box.hidden = k !== "uf2";
        dfuBox.hidden = k !== "dfu";
        if (k === "uf2" && !volume.options.length) {
          void refreshVolumes();
        }
      };

      const refreshVolumes = async () => {
        volume.replaceChildren(option("", "Find it when flashing"));
        try {
          const found: Array<{ path: string; board_id?: string }> = await rpc.call("firmware_volumes");
          for (const v of found || []) {
            volume.append(option(v.path, v.board_id ? `${v.path} (${v.board_id})` : v.path));
          }
          if (found?.length === 1) {
            volume.value = found[0].path;
          }
        } catch {
          /* the list is a convenience; Flash finds the drive itself */
        }
      };

      const fillVersions = () => {
        const files = (current?.files || []).filter((f) => shown(f) && f.variant === variant.value);
        const versions: FirmwareFile[] = [];
        for (const f of files) {
          if (!versions.some((v) => v.version === f.version)) {
            versions.push(f);
          }
        }
        version.replaceChildren(...versions.map((f) => option(f.version, versionText(f))));
        fillFormats();
      };

      const fillFormats = () => {
        const kinds = new Set(
          (current?.files || [])
            .filter((f) => shown(f) && f.variant === variant.value && f.version === version.value)
            .map((f) => f.kind)
        );
        const names: Record<string, string> = {
          bin: ".bin, written over the serial port with esptool",
          uf2: ".uf2, copied to the UF2 bootloader drive",
          dfu: "DFU set, written with dfu-util",
        };
        format.replaceChildren(...[...kinds].map((k) => option(k, names[k] || k)));
        if (current && kinds.has(current.preferred)) {
          format.value = current.preferred;
        }
        formatField.hidden = kinds.size < 2;
        showTarget();
      };

      /** "This board runs…" under the board name; a button when OmniPython builds it too. */
      const showHint = () => {
        boardHint.replaceChildren();
        const ours = source() === "micropython" ? current?.omnipython || [] : [];
        if (ours.length) {
          const use = button(ours.length === 1 ? "Use OmniPython's build" : "Show OmniPython's builds");
          use.addEventListener("click", () => {
            fromOmni.checked = true;
            void switchSource(ours[0].board);
          });
          boardHint.append(
            `OmniPython builds this board too: ${ours.map((b) => b.label).join("; ")}. `,
            use
          );
        } else if (running?.matches.length && source() === "omnipython") {
          const runs = running.build || running.board_id || running.interpreter || "";
          const others = running.matches.slice(1).map((m) => m.label);
          boardHint.append(
            `The connected board runs ${runs}.` + (others.length ? ` Also built for it: ${others.join("; ")}.` : "")
          );
        }
        boardHint.hidden = !boardHint.childNodes.length;
      };

      const loadBoard = async () => {
        const typed = boardInput.value.trim();
        const from = source();
        const id = boardIds().get(typed.toUpperCase());
        current = null;
        variant.replaceChildren();
        version.replaceChildren();
        format.replaceChildren();
        boardLink.textContent = "";
        showHint();
        if (!id) {
          if (typed) {
            say(`${typed} isn't in ${SOURCE_NAMES[from]}. Type part of the board's name and pick it.`, "error");
          }
          return;
        }
        say(`Looking up ${id}'s firmware…`);
        try {
          const info: BoardFiles = await rpc.call("firmware_board", { board: id, source: from });
          if (source() !== from || boardIds().get(boardInput.value.trim().toUpperCase()) !== id) {
            return; // the board or the source changed while this one loaded
          }
          current = info;
          remember(`${LAST_BOARD_KEY}.${from}`, id);
          boardLink.href = info.info_url;
          boardLink.textContent =
            from === "omnipython" ? "OmniPython's firmware releases" : `${info.title}: board page and install notes`;
          showHint();
          if (!info.files.some(shown)) {
            say(`${SOURCE_NAMES[from]} has no image for ${id} that mcuctl can flash; see its page.`, "error");
            return;
          }
          const variants = [...new Set(info.files.filter(shown).map((f) => f.variant))].sort();
          variant.replaceChildren(
            ...variants.map((v) => {
              const note = v ? info.variantNotes[v] : "";
              return option(v, v ? (note ? `${v}: ${note}` : v) : "Default");
            })
          );
          variant.value = variants.includes("") ? "" : variants[0];
          variantField.hidden = variants.length < 2 && variants[0] === "";
          fillVersions();
          say("");
        } catch (e: any) {
          say(`Couldn't load ${id}'s firmware list: ${e?.message || e}`, "error");
        }
      };

      /** The board list of one source, loaded once. */
      const loadCatalog = async (from: Source) => {
        if (catalogs[from]) {
          return;
        }
        const tree: { ports: CatalogPort[] } = await rpc.call("firmware_catalog", { source: from });
        const ids = new Map<string, string>();
        const options: HTMLOptionElement[] = [];
        for (const p of tree.ports || []) {
          for (const b of p.boards || []) {
            options.push(option(b.label, `${p.port}${b.family ? ", " + b.family : ""}`));
            ids.set(b.label.toUpperCase(), b.board);
            ids.set(b.board.toUpperCase(), b.board);
          }
        }
        catalogs[from] = { ids, options };
      };

      const labelOf = (id: string): string => {
        for (const [key, value] of boardIds()) {
          if (value === id && key !== id.toUpperCase()) {
            return catalogs[source()]!.options.find((o) => o.value.toUpperCase() === key)?.value || id;
          }
        }
        return id;
      };

      /** Show the chosen source's boards, and pick `board` (or the one last used). */
      const switchSource = async (board = "") => {
        const from = source();
        remember(LAST_SOURCE_KEY, from);
        legend.textContent = from === "omnipython" ? "OmniPython firmware" : "micropython.org firmware";
        boardList.replaceChildren();
        boardInput.value = "";
        boardInput.placeholder = "Loading the board list…";
        current = null;
        variant.replaceChildren();
        version.replaceChildren();
        format.replaceChildren();
        boardLink.textContent = "";
        showHint();
        showTarget();
        if (fromFile.checked) {
          return;
        }
        try {
          await loadCatalog(from);
        } catch (e: any) {
          if (source() === from) {
            boardInput.placeholder = "";
            say(
              `Couldn't load ${SOURCE_NAMES[from]}' board list: ${e?.message || e}. A file on this computer still works.`,
              "error"
            );
          }
          return;
        }
        if (source() !== from) {
          return;
        }
        say("");
        boardList.replaceChildren(...catalogs[from]!.options);
        boardInput.placeholder =
          from === "omnipython"
            ? "Type part of a name: T-HMI, LCD-7, Pico, Giga…"
            : "Type part of a name: Pico, ESP32-S3, XIAO…";
        const pick = board || remembered(`${LAST_BOARD_KEY}.${from}`) || (from === "micropython" ? remembered(LAST_BOARD_KEY) : "");
        if (pick && boardIds().has(pick.toUpperCase())) {
          boardInput.value = labelOf(boardIds().get(pick.toUpperCase())!);
          await loadBoard();
        }
      };

      /** Which source to open on: OmniPython's when the connected board is one it builds. */
      const start = async () => {
        if (opts.device) {
          say(`Asking the board on ${opts.device} what it runs…`);
          try {
            running = await rpc.call("firmware_match", {});
          } catch {
            running = null;
          }
        }
        const last = remembered(LAST_SOURCE_KEY) as Source;
        if (running?.matches.length) {
          fromOmni.checked = true;
          await switchSource(running.matches[0].board);
        } else if (running && (running.build || running.board_id)) {
          // A board OmniPython doesn't build: micropython.org has more.
          fromMp.checked = true;
          await switchSource();
        } else {
          (last === "micropython" ? fromMp : fromOmni).checked = true;
          await switchSource();
        }
      };

      const setBusy = (on: boolean) => {
        busy = on;
        for (const c of [fromOmni, fromMp, fromFile, boardInput, variant, version, format, file, port, detect, erase, volume, lookAgain, flash, close]) {
          c.disabled = on;
        }
      };

      const listen = () => {
        const offLog = rpc.onNotify("firmware_log", (p) => addLog(String(p.line ?? "")));
        const offProgress = rpc.onNotify("firmware_progress", (p) => {
          say(String(p.text || ""));
          if (typeof p.percent === "number") {
            bar.hidden = false;
            bar.value = p.percent;
          }
        });
        return () => {
          offLog();
          offProgress();
        };
      };

      /** Get the image onto the server; returns its name, or "" after saying why not. */
      const stage = async (): Promise<string> => {
        if (fromCatalog.checked) {
          const chosen = chosenFile();
          if (!current || !chosen) {
            say("Choose a board and a version first.", "error");
            return "";
          }
          const got: { files?: string[]; offset?: string } = await rpc.call("firmware_fetch", {
            board: current.board,
            url: chosen.url,
            source: source(),
          });
          for (const name of got.files || [chosen.name]) {
            addLog(`[mcuctl] downloaded ${name}${got.files && got.files.length > 1 ? "" : ` from ${chosen.url}`}`);
          }
          if (got.offset && chosen.kind === "bin") {
            addLog(`[mcuctl] the release puts it at ${got.offset}`);
          }
          return chosen.name;
        }
        const chosen = file.files?.[0];
        if (!chosen || !chosen.size) {
          say("Choose a firmware .bin or .uf2 first.", "error");
          return "";
        }
        const bytes = new Uint8Array(await chosen.arrayBuffer());
        for (let offset = 0; offset < bytes.length; offset += CHUNK) {
          say(`Sending ${chosen.name} to mcuctl… ${Math.round((100 * offset) / bytes.length)}%`);
          await rpc.call("firmware_upload", {
            name: chosen.name,
            size: bytes.length,
            offset,
            data_b64: bytesToBase64(bytes.subarray(offset, offset + CHUNK)),
          });
        }
        return chosen.name;
      };

      const run = async () => {
        const k = kind();
        if (!k) {
          say(fromFile.checked ? "Choose a firmware .bin or .uf2 first." : "Choose a board and a version first.", "error");
          return;
        }
        const device = port.value.trim();
        if (k === "bin" && !device) {
          say("Type the board's serial port, or connect to it first.", "error");
          return;
        }
        setBusy(true);
        log.textContent = "";
        bar.hidden = false;
        bar.value = 0;
        const unlisten = listen();
        try {
          const name = await stage();
          if (!name) {
            return;
          }
          bar.value = 0;
          let params: Record<string, unknown>;
          if (k === "dfu") {
            params = {};
          } else if (k === "uf2") {
            // With no drive chosen the server may restart the connected board.
            if (opts.device && !volume.value) {
              await opts.release();
            }
            params = { volume: volume.value, port: current?.port || "" };
          } else {
            if (device === opts.device) {
              await opts.release();
            }
            params = { device, erase: erase.checked };
          }
          const res: FlashResult = await rpc.call("firmware_flash", params);
          if (res.ok) {
            bar.value = 100;
            say(
              k === "uf2"
                ? `Flashed ${name} through ${res.port}.`
                : k === "dfu"
                  ? `Flashed ${name} and the files beside it over DFU.`
                  : `Flashed ${name} (${res.chip} at ${res.offset}) on ${res.port}.`,
              "ok"
            );
          } else {
            say(res.error || "The flash failed.", "error");
            if (res.needErase) {
              erase.checked = true;
              addLog("[mcuctl] Erase is now ticked: Flash again to apply the new partition table (the board's files are wiped).");
            }
          }
          if (res.reconnect && res.device) {
            const was = statusLine.textContent || "";
            say(`${was} Reconnecting to ${res.device}…`, res.ok ? "ok" : "error");
            if (await opts.reconnect(res.device)) {
              say(`${was} Reconnected to ${res.device}.`, res.ok ? "ok" : "error");
            } else {
              say(`${was} ${res.device} didn't come back; press Connect when it's ready.`, res.ok ? "ok" : "error");
            }
          }
        } catch (e: any) {
          say(`Flash failed: ${e?.message || e}`, "error");
        } finally {
          unlisten();
          setBusy(false);
          if (k === "uf2") {
            void refreshVolumes();
          }
        }
      };

      /** esptool's view of the board on the port (mcuctl firmware detect). */
      const runDetect = async () => {
        const device = port.value.trim();
        if (!device) {
          say("Type the board's serial port, or connect to it first.", "error");
          return;
        }
        setBusy(true);
        log.textContent = "";
        const unlisten = listen();
        try {
          if (device === opts.device) {
            await opts.release();
          }
          const res: { ok: boolean; error?: string; detect?: any; reconnect?: boolean; device?: string } =
            await rpc.call("firmware_detect", { device });
          const d = res.detect || {};
          if (res.ok && d.chip) {
            const psram = d.psram?.present ? `, ${d.psram.label || "PSRAM"}${d.psram.sizeMb ? " " + d.psram.sizeMb + " MB" : ""}` : "";
            const sec = d.security || {};
            say(`${d.chip}${d.revision ? " " + d.revision : ""}: ${d.flashMb ?? "?"} MB flash${psram}, MAC ${d.mac || "?"}.`, "ok");
            addLog(`[mcuctl] chip ${d.chip} ${d.revision || ""}, ${d.cores ?? "?"} cores at ${d.maxMhz ?? "?"} MHz, crystal ${d.crystalMhz ?? "?"} MHz`);
            addLog(`[mcuctl] flash ${d.flashMb ?? "?"} MB${psram}; MAC ${d.mac || "?"}`);
            addLog(`[mcuctl] secure boot: ${sec.secureBoot || "unknown"}; flash encryption: ${sec.flashEncryption || "unknown"}`);
            if (d.match?.board) {
              addLog(`[mcuctl] micropython.org board that fits: ${d.match.board}${d.match.variant ? " / " + d.match.variant : ""}`);
            }
          } else {
            say(res.error || d.reason || "esptool didn't recognise a chip on that port.", "error");
          }
          if (res.reconnect && res.device) {
            await opts.reconnect(res.device);
          }
        } catch (e: any) {
          say(`Detect failed: ${e?.message || e}`, "error");
        } finally {
          unlisten();
          setBusy(false);
        }
      };

      // --- wiring --------------------------------------------------------------
      void rpc
        .call("list_ports")
        .then((ports: Array<{ device: string; description?: string }>) => {
          for (const p of ports || []) {
            portList.append(option(p.device, p.description || ""));
          }
          if (!port.value && ports?.length) {
            port.value = ports[0].device;
          }
        })
        .catch(() => undefined);
      fromOmni.addEventListener("change", () => void switchSource());
      fromMp.addEventListener("change", () => void switchSource());
      fromFile.addEventListener("change", showTarget);
      file.addEventListener("change", showTarget);
      boardInput.addEventListener("change", () => void loadBoard());
      variant.addEventListener("change", fillVersions);
      version.addEventListener("change", fillFormats);
      format.addEventListener("change", showTarget);
      lookAgain.addEventListener("click", () => void refreshVolumes());
      detect.addEventListener("click", () => void runDetect());
      flash.addEventListener("click", () => void run());
      close.addEventListener("click", () => finish(null));

      body.append(
        h(
          "p",
          { class: "mp-dialog-hint" },
          "Download firmware for a board, MicroPython or CircuitPython from OmniPython's releases or " +
            "MicroPython from micropython.org, or use a file you have, and write it: an ESP .bin over " +
            "the serial port, a .uf2 to the board's UF2 drive, a Giga's files over DFU."
        ),
        h(
          "div",
          { class: "mp-choices" },
          sourceChoice(fromOmni, "OmniPython", "our releases"),
          sourceChoice(fromMp, "MicroPython", "micropython.org"),
          sourceChoice(fromFile, "File", "on this computer")
        ),
        catalogBox,
        fileBox,
        serialBox,
        uf2Box,
        dfuBox,
        statusLine,
        bar,
        log,
        buttons(close, flash)
      );
      showTarget();
      void start();
    },
    { canCancel: () => !busy }
  ).then(() => undefined);
}
