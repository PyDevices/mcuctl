import * as vscode from "vscode";
import { FirmwareEngine } from "./firmware/engine";
import { ActivityLog } from "./activityLog";
import { adoptLegacyStateDir } from "./legacyState";
import { AgentRpcServer } from "./agent/AgentRpcServer";
import {
  SidecarBridge,
  PortInfo,
  isBleDevice,
  isEmuDevice,
  isRemoteDevice,
  isWifiDevice,
} from "./bridge/SidecarBridge";
import { openBoardFileInEditor, registerEditSaveHook, saveAs } from "./editRemote";
import { openRepl } from "./terminal/ReplTerminal";
import { FtpViewProvider } from "./webview/FtpViewProvider";
import { FirmwarePanel } from "./firmware/FirmwarePanel";
import { EmuDisplayPanel, EmuInstanceInfo } from "./emu/EmuDisplayPanel";
import {
  WifiPasswords,
  askWifiAddress,
  connectWifi,
  deviceFor,
  forgetBoard,
  loadBoards,
  pickBleBoard,
  pickWifiBoard,
  registerWifi,
  rememberBoard,
  uidForDevice,
  wifiAccessCommand,
} from "./wifi/wifi";
import {
  detectHost,
  filterAndSortPorts,
  getConfig,
  resolvePython,
} from "./platform";

/** One hit from the sidecar's package_search, and how to install it. */
interface PackageSearchResult {
  name: string;
  source: string;
  source_label: string;
  version: string;
  description: string;
  install: { command: string; method: string; params: Record<string, unknown> };
}

interface PackageSearchAnswer {
  query: string;
  results: PackageSearchResult[];
  total: number;
  offline: boolean;
  note: string | null;
}

let bridge: SidecarBridge;
let log: vscode.OutputChannel;
let activity: ActivityLog;
let agentRpc: AgentRpcServer;
let ftpProvider: FtpViewProvider;
let firmwarePanel: FirmwarePanel;
let emuDisplayPanel: EmuDisplayPanel;
let statusBar: vscode.StatusBarItem;

export async function activate(context: vscode.ExtensionContext): Promise<void> {
  log = vscode.window.createOutputChannel("mcuctl");
  const moveError = adoptLegacyStateDir();
  if (moveError) {
    log.appendLine(`mcuctl: ${moveError}`);
  }
  activity = new ActivityLog();
  bridge = new SidecarBridge(
    context.extensionPath,
    log,
    activity,
    context.globalState,
    vscode.env.sessionId
  );
  bridge.seedLastDeviceFromGlobalState();
  registerWifi(context);
  const wifiPasswords = new WifiPasswords(context.secrets, context.globalState);
  bridge.passwordFor = (device) => wifiPasswords.get(device);
  bridge.isKnownWifiBoard = (device) => !!uidForDevice(device);
  // Any connect (picker, resume, agent RPC) that finds Wi-Fi up remembers the
  // board; a password that just worked over Wi-Fi is kept under its uid.
  bridge.on("connect_result", (device: string, res: any, password?: string) => {
    const board = res?.board;
    const wifi = isWifiDevice(device);
    rememberBoard(board, wifi ? device : undefined);
    if (wifi && password && board?.uid) {
      void wifiPasswords.set(board.uid, password);
    } else if (isBleDevice(device) && password) {
      // bledev passwords are kept by the name the board advertises (ble:NAME).
      void wifiPasswords.set(device, password);
    }
  });
  agentRpc = new AgentRpcServer(bridge, activity, context.extensionPath);
  agentRpc.start();

  statusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 80);
  statusBar.command = "mcuctl.connect";
  statusBar.text = "$(plug) mcuctl";
      statusBar.tooltip = "Connect to MicroPython or CircuitPython board";
  statusBar.show();

  const ensureConnected = async (): Promise<boolean> => {
    if (bridge.connected) {
      return true;
    }
    await connectCommand();
    return bridge.connected;
  };

  const connectCommand = async (): Promise<void> => {
    if (bridge.connected) {
      // Labels match package.json / ⋯ menu (without the "mcuctl: " prefix).
      const choice = await vscode.window.showQuickPick(
        [
          { label: "Disconnect", id: "disconnect" },
          { label: "Open REPL", id: "repl" },
          { label: "Open File Transfer in Panel", id: "ftp" },
          { label: "Open File Transfer in Editor", id: "ftpEditor" },
          ...(isEmuDevice(bridge.connectedDevice) || /^socket:\/\//i.test(bridge.connectedDevice || "")
            ? [
                { label: "Show Emulator Display", id: "emuDisplay" },
                { label: "Stop ESP32 Emulator", id: "emuStop" },
              ]
            : []),
          ...(isWifiDevice(bridge.connectedDevice)
            ? []
            : [{ label: "Enable Wi-Fi Access…", id: "wifiOn" }]),
          { label: "Disable Wi-Fi Access…", id: "wifiOff" },
        ],
        { title: `Connected to ${bridge.connectedDevice}` }
      );
      if (choice?.id === "disconnect") {
        await bridge.disconnect();
        updateStatus();
      } else if (choice?.id === "repl") {
        openRepl(bridge, activity);
      } else if (choice?.id === "ftp") {
        await ftpProvider.openInPanel();
      } else if (choice?.id === "ftpEditor") {
        ftpProvider.openInEditor();
      } else if (choice?.id === "emuDisplay") {
        await vscode.commands.executeCommand("mcuctl.showEmuDisplay");
      } else if (choice?.id === "emuStop") {
        await vscode.commands.executeCommand("mcuctl.stopEmu");
      } else if (choice?.id === "wifiOn") {
        await vscode.commands.executeCommand("mcuctl.enableWifiAccess");
      } else if (choice?.id === "wifiOff") {
        await vscode.commands.executeCommand("mcuctl.disableWifiAccess");
      }
      return;
    }

    await vscode.window.withProgress(
      { location: vscode.ProgressLocation.Notification, title: "mcuctl: listing serial ports…" },
      async () => {
        await bridge.ensureStarted();
      }
    );

    const ports = filterAndSortPorts(await bridge.listPorts(), {
      lastDevice: bridge.lastDevice,
      lastVidPid: bridge.rememberedVidPid,
    });
    const emuInstances = await listEmuInstances(emuEngine);
    const emuItems = emuQuickPicks(emuInstances);
    const serialItems = ports
      .filter((p) => !isEmuDevice(p.device))
      .map((p) => portQuickPick(p));
    const wifiItems = [...wifiQuickPicks(bridge.lastDevice), ...bleQuickPicks(bridge.lastDevice)];
    if (!serialItems.length && !emuInstances.length) {
      const host = detectHost();
      void vscode.window.showWarningMessage(
        host === "wsl"
          ? "No serial ports found. On WSL, mcuctl uses Windows python.exe / COM ports. Is the board plugged in? You can also start an ESP32 Emulator, or connect over Wi-Fi / Bluetooth."
          : "No serial ports found. You can start an ESP32 Emulator, or connect over Wi-Fi / Bluetooth."
      );
    }
    const lastIsWifi = isRemoteDevice(bridge.lastDevice);
    const items: PortPickItem[] = lastIsWifi
      ? [...wifiItems, ...emuItems, ...serialSection(serialItems)]
      : [...emuItems, ...serialSection(serialItems), ...wifiItems];

    const cfg = getConfig();
    let device = cfg.autoConnectDevice;
    let pickedEmu: EmuInstanceInfo | undefined;
    if (!device) {
      // Last-good port is sorted first; preselect it in the quick pick.
      const pick = await showPortQuickPick(items, "Select a board: ESP32 Emulator, USB serial, Wi-Fi or Bluetooth");
      if (!pick) {
        return;
      }
      if (pick.device === EMU_START) {
        await vscode.commands.executeCommand("mcuctl.startEmu");
        return;
      }
      if (pick.emuInstance) {
        pickedEmu = pick.emuInstance;
        device = pick.emuInstance.socketUrl || pick.emuInstance.device;
      } else if (pick.device === WIFI_ADDRESS) {
        const typed = await askWifiAddress(bridge);
        if (!typed) {
          return;
        }
        device = typed;
      } else if (pick.device === WIFI_SCAN) {
        const found = await pickWifiBoard(bridge);
        if (!found) {
          return;
        }
        device = found;
      } else if (pick.device === BLE_SCAN) {
        const found = await pickBleBoard(bridge);
        if (!found) {
          return;
        }
        device = found;
      } else {
        device = pick.device;
      }
    }

    try {
      const connected = isRemoteDevice(device)
        ? await connectWifi(bridge, wifiPasswords, device)
        : await vscode.window.withProgress(
            {
              location: vscode.ProgressLocation.Notification,
              title: `mcuctl: connecting ${device}…`,
            },
            async () => bridge.connect(device)
          );
      updateStatus();
      if (pickedEmu) {
        await emuDisplayPanel.show(pickedEmu);
      }
      const fsWarn =
        connected && typeof connected === "object"
          ? connected.filesystem_warning
          : undefined;
      if (fsWarn) {
        void vscode.window.showWarningMessage(`mcuctl connected: ${device} — ${fsWarn}`);
      } else {
        void vscode.window.showInformationMessage(`mcuctl connected: ${device}`);
      }
    } catch (e: any) {
      void vscode.window.showErrorMessage(`mcuctl connect failed: ${e.message || e}`);
      log.appendLine(String(e));
    }
  };

  ftpProvider = new FtpViewProvider(
    context.extensionUri,
    bridge,
    () => {
      if (!bridge.connected) {
        void vscode.window.showWarningMessage("Connect to a board first");
        return;
      }
      openRepl(bridge, activity);
    },
    connectCommand,
    async () => {
      await bridge.disconnect();
      updateStatus();
    }
  );

  firmwarePanel = new FirmwarePanel(context.extensionUri, context.extensionPath, bridge, activity);
  emuDisplayPanel = new EmuDisplayPanel(context.extensionUri);
  const emuEngine = new FirmwareEngine(context.extensionPath);

  const showEmuDisplayCommand = async (nameArg?: string): Promise<void> => {
    const running = await listEmuInstances(emuEngine);
    if (!running.length) {
      void vscode.window.showWarningMessage("mcuctl: no ESP32 emulator is running");
      return;
    }
    let chosen: EmuInstanceInfo | undefined;
    if (nameArg) {
      chosen = running.find((i) => i.name === nameArg);
    }
    if (!chosen && running.length === 1) {
      chosen = running[0];
    }
    if (!chosen) {
      const pick = await vscode.window.showQuickPick(
        running.map((i) => ({
          label: `emu://${i.name}`,
          description: `${i.chip} · ${i.engine}`,
          detail: i.firmware,
          inst: i,
        })),
        { placeHolder: "Select an ESP32 emulator display to show" }
      );
      chosen = pick?.inst;
    }
    if (chosen) {
      await emuDisplayPanel.show(chosen);
    }
  };

  const stopEmuCommand = async (nameArg?: string): Promise<void> => {
    const running = await listEmuInstances(emuEngine);
    if (!running.length) {
      void vscode.window.showInformationMessage("mcuctl: no ESP32 emulator is running");
      return;
    }
    let targetName = nameArg || (running.length === 1 ? running[0].name : "");
    let stopAll = false;
    if (!targetName) {
      const pick = await vscode.window.showQuickPick(
        [
          ...running.map((i) => ({
            label: `emu://${i.name}`,
            description: `${i.chip} · ${i.engine}`,
            name: i.name,
            all: false,
          })),
          { label: "Stop all running emulators", description: `${running.length} running`, name: "", all: true },
        ],
        { placeHolder: "Stop which ESP32 emulator?" }
      );
      if (!pick) {
        return;
      }
      targetName = pick.name;
      stopAll = pick.all;
    }
    const dev = bridge.connectedDevice || "";
    const stopping = stopAll ? running : running.filter((i) => i.name === targetName);
    // A bare emu:// is the default instance, or the only one.
    const ofThis = (i: EmuInstanceInfo): boolean =>
      [`emu://${i.name}`, i.socketUrl].includes(dev) ||
      (dev === "emu://" && (i.name === "default" || running.length === 1));
    if (bridge.connected && stopping.some(ofThis)) {
      await bridge.disconnect().catch(() => undefined);
      updateStatus();
    }
    try {
      const args = stopAll ? ["emu", "stop", "--all"] : ["emu", "stop", targetName];
      const res = await emuEngine.cli<{ stopped?: string[] }>(args);
      for (const n of res.stopped || []) {
        emuDisplayPanel.close(n);
      }
      void vscode.window.showInformationMessage(
        `mcuctl stopped emulator: ${(res.stopped || []).join(", ") || "none"}`
      );
    } catch (e: any) {
      void vscode.window.showErrorMessage(`mcuctl stop emulator failed: ${e?.message || e}`);
    }
  };

  const startEmuCommand = async (): Promise<void> => {
    const src = await vscode.window.showQuickPick(
      [
        { label: "$(cloud-download) Download from OmniPython releases", id: "omnipython" },
        { label: "$(cloud-download) Download from micropython.org", id: "micropython" },
        { label: "$(file-binary) Pick local ESP32 firmware .bin file…", id: "file" },
      ],
      { title: "Start ESP32 Emulator — choose firmware" }
    );
    if (!src) {
      return;
    }
    let firmwarePath = "";
    if (src.id === "file") {
      const picked = await vscode.window.showOpenDialog({
        canSelectMany: false,
        openLabel: "Boot in ESP32 Emulator",
        filters: { "ESP32 Firmware": ["bin"] },
      });
      if (!picked?.length) {
        return;
      }
      firmwarePath = picked[0].fsPath;
    } else {
      const tree = await vscode.window.withProgress(
        { location: vscode.ProgressLocation.Notification, title: `mcuctl: loading ${src.id} ESP32 catalog…` },
        async () => emuEngine.run<{ ports?: Array<{ port: string; boards: Array<{ board: string; label: string; family: string }> }> }>("download-tree", { source: src.id })
      );
      const esp = (tree.ports || []).find((p) => p.port === "esp32");
      const boards = esp?.boards || [];
      if (!boards.length) {
        void vscode.window.showErrorMessage(`mcuctl: no ESP32 boards returned from ${src.id}`);
        return;
      }
      const boardPick = await vscode.window.showQuickPick(
        boards.map((b) => ({ label: b.label || b.board, description: b.family, detail: b.board, board: b.board })),
        { title: `Choose ESP32 board (${src.id})`, matchOnDescription: true, matchOnDetail: true }
      );
      if (!boardPick) {
        return;
      }
      const dl = await vscode.window.withProgress(
        { location: vscode.ProgressLocation.Notification, title: `mcuctl: downloading ${boardPick.label}…` },
        async () => emuEngine.run<{ artifact?: string; error?: string }>("download", { board: boardPick.board, source: src.id })
      );
      if (!dl.artifact) {
        void vscode.window.showErrorMessage(`mcuctl: firmware download failed: ${dl.error || "no artifact"}`);
        return;
      }
      firmwarePath = dl.artifact;
    }

    const extraLine = await vscode.window.showInputBox({
      title: "Optional esp-emu flags (leave blank for autodetect)",
      prompt: "Pass esp-emu CLI flags (e.g. --fresh --psram-size 32M --csi-sensor ov5647)",
      placeHolder: "Optional extra flags…",
    });
    if (extraLine === undefined) {
      return;
    }
    const extraTokens = splitCliFlags(extraLine);
    try {
      const inst = await vscode.window.withProgress(
        {
          location: vscode.ProgressLocation.Notification,
          title: "mcuctl: starting ESP32 emulator (downloading esp-emu if needed)…",
        },
        async () => emuEngine.cli<EmuInstanceInfo>(["emu", "start", firmwarePath, "--no-open", ...extraTokens])
      );
      await emuDisplayPanel.show(inst);
      const target = inst.socketUrl || inst.device;
      await bridge.ensureStarted();
      try {
        await bridge.connect(target);
        updateStatus();
        void vscode.window.showInformationMessage(`mcuctl ESP32 emulator ready: emu://${inst.name} (${inst.chip})`);
      } catch (connErr: any) {
        void vscode.window.showWarningMessage(
          `ESP32 emulator emu://${inst.name} started, but REPL connect failed: ${connErr?.message || connErr}`
        );
      }
    } catch (e: any) {
      void vscode.window.showErrorMessage(`mcuctl start ESP32 emulator failed: ${e?.message || e}`);
      log.appendLine(String(e));
    }
  };

  registerEditSaveHook(bridge, context, log);

  context.subscriptions.push(
    log,
    statusBar,
    bridge,
    vscode.window.registerWebviewViewProvider(FtpViewProvider.viewType, ftpProvider),
    vscode.commands.registerCommand("mcuctl.connect", connectCommand),
    vscode.commands.registerCommand("mcuctl.disconnect", async () => {
      await bridge.disconnect();
      updateStatus();
    }),
    vscode.commands.registerCommand("mcuctl.resume", async () => {
      try {
        await bridge.ensureStarted();
        await bridge.resume();
        updateStatus();
        void vscode.window.showInformationMessage(`mcuctl resumed: ${bridge.connectedDevice}`);
      } catch (e: any) {
        void vscode.window.showErrorMessage(`mcuctl resume failed: ${e.message || e}`);
      }
    }),
    vscode.commands.registerCommand("mcuctl.openFtp", () => ftpProvider.openInPanel()),
    vscode.commands.registerCommand("mcuctl.openFtpEditor", () => ftpProvider.openInEditor()),
    vscode.commands.registerCommand("mcuctl.openFirmware", () => firmwarePanel.reveal()),
    vscode.commands.registerCommand("mcuctl.startEmu", startEmuCommand),
    vscode.commands.registerCommand("mcuctl.showEmuDisplay", showEmuDisplayCommand),
    vscode.commands.registerCommand("mcuctl.stopEmu", stopEmuCommand),
    vscode.commands.registerCommand("mcuctl.openRepl", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      openRepl(bridge, activity);
    }),
    vscode.commands.registerCommand("mcuctl.editRemote", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      const remote = await vscode.window.showInputBox({
        prompt: "Board file path to edit",
        value: "/main.py",
      });
      if (!remote) {
        return;
      }
      try {
        await openBoardFileInEditor(bridge, remote, log);
      } catch (e: any) {
        void vscode.window.showErrorMessage(`mcuctl edit failed: ${e.message || e}`);
      }
    }),
    vscode.commands.registerCommand("mcuctl.saveAs", () => saveAs(bridge, ftpProvider, log)),
    vscode.commands.registerCommand("mcuctl.agentStatus", async () => {
      await bridge.ensureStarted();
      const info = {
        connected: bridge.connected,
        device: bridge.connectedDevice || null,
        rpc: agentRpc.path || null,
        activityLog: activity.activityPath,
        replLog: activity.replPath,
      };
      log.appendLine(JSON.stringify(info, null, 2));
      log.show(true);
      void vscode.window.showInformationMessage(
        `mcuctl agent RPC: ${info.rpc || "not listening"}` +
          (info.connected ? ` · ${info.device}` : " · not connected")
      );
    }),
    vscode.commands.registerCommand("mcuctl.interrupt", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      await bridge.request("interrupt");
      void vscode.window.showInformationMessage("Interrupt (Ctrl+C) sent");
    }),
    vscode.commands.registerCommand("mcuctl.softReset", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      const res = await bridge.request<{ interpreter?: string; main_skipped?: boolean }>("soft_reset");
      const interpreter = res.interpreter || bridge.interpreter || "micropython";
      if (interpreter === "circuitpython") {
        void vscode.window.showInformationMessage(
          "Soft reset sent (CircuitPython: friendly↔raw; code.py not auto-run)"
        );
      } else {
        void vscode.window.showInformationMessage("Soft reset sent (main.py not run)");
      }
    }),
    vscode.commands.registerCommand("mcuctl.softReboot", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      const res = await bridge.request<{ interpreter?: string; note?: string }>("soft_reboot");
      const interpreter = res.interpreter || bridge.interpreter || "micropython";
      void vscode.window.showInformationMessage(
        interpreter === "circuitpython"
          ? "Soft reboot sent (Ctrl-D; code.py will run)"
          : "Soft reboot sent (Ctrl-D; main.py will run)"
      );
    }),
    vscode.commands.registerCommand("mcuctl.hardReset", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      const device = bridge.connectedDevice;
      try {
        await Promise.race([
          bridge.request("hard_reset"),
          new Promise((_, rej) => setTimeout(() => rej(new Error("hard_reset timeout")), 5000)),
        ]);
      } catch (e) {
        log.appendLine(`hard_reset: ${e}`);
      } finally {
        await bridge.disconnect().catch(() => undefined);
        updateStatus();
      }
      if (getConfig().autoReconnectAfterReset && device) {
        void vscode.window.withProgress(
          {
            location: vscode.ProgressLocation.Notification,
            title: `mcuctl: waiting to reconnect ${device}…`,
            cancellable: true,
          },
          async (_progress, token) => {
            const ok = await bridge.reconnectAfterReset({ device, token });
            updateStatus();
            if (token.isCancellationRequested) {
              void vscode.window.showInformationMessage(
                "Reconnect cancelled — use Resume or Connect when ready"
              );
            } else if (ok) {
              void vscode.window.showInformationMessage(`mcuctl reconnected: ${device}`);
            } else {
              void vscode.window.showWarningMessage(
                "Hard reset sent — board did not come back; use Resume or Connect"
              );
            }
          }
        );
      } else {
        void vscode.window.showInformationMessage("Hard reset sent — reconnect when ready");
      }
    }),
    vscode.commands.registerCommand("mcuctl.bootloader", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      try {
        await Promise.race([
          bridge.request("bootloader"),
          new Promise((_, rej) => setTimeout(() => rej(new Error("bootloader timeout")), 5000)),
        ]);
      } catch (e) {
        log.appendLine(`bootloader: ${e}`);
      } finally {
        await bridge.disconnect().catch(() => undefined);
        updateStatus();
      }
      void vscode.window.showInformationMessage(
        "Entered bootloader — flash firmware, then Connect (auto-reconnect skipped)"
      );
    }),
    vscode.commands.registerCommand("mcuctl.runFile", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      const ed = vscode.window.activeTextEditor;
      if (!ed) {
        void vscode.window.showWarningMessage("mcuctl: open a .py editor tab to run the buffer");
        return;
      }
      const source = ed.document.getText();
      // follow=false: leave UART free for prints and input(); same as File Transfer → Run.
      await bridge.request("run_script", { source, follow: false });
      openRepl(bridge, activity);
    }),
    vscode.commands.registerCommand("mcuctl.eval", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      const expr = await vscode.window.showInputBox({ prompt: "Expression to eval on board" });
      if (!expr) {
        return;
      }
      const res = await bridge.request<{ value: string }>("eval", { expr });
      void vscode.window.showInformationMessage(res.value);
    }),
    vscode.commands.registerCommand("mcuctl.exec", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      const code = await vscode.window.showInputBox({ prompt: "Code to exec on board" });
      if (!code) {
        return;
      }
      const res = await bridge.request<{ output: string }>("exec", { code, follow: true });
      log.appendLine(res.output || "");
      log.show(true);
    }),
    vscode.commands.registerCommand("mcuctl.rtcGet", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      const res = await bridge.request<{ datetime: string }>("rtc_get");
      void vscode.window.showInformationMessage(`RTC: ${res.datetime}`);
    }),
    vscode.commands.registerCommand("mcuctl.rtcSet", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      const res = await bridge.request<{ datetime: number[] }>("rtc_set");
      void vscode.window.showInformationMessage(`RTC set: ${JSON.stringify(res.datetime)}`);
    }),
    vscode.commands.registerCommand("mcuctl.installPackage", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      const interpreter = bridge.interpreter || "micropython";
      if (interpreter === "circuitpython") {
        await vscode.commands.executeCommand("mcuctl.circupInstall");
        return;
      }
      const how = await vscode.window.showQuickPick(
        [
          {
            label: "omip",
            detail: "An OmniPython package and what it needs from micropython-lib",
            command: "mcuctl.omipInstall",
          },
          {
            label: "mip",
            detail: "A micropython-lib name, or github:org/repo",
            command: "mcuctl.mipInstall",
          },
        ],
        { placeHolder: "Install with" }
      );
      if (how) {
        await vscode.commands.executeCommand(how.command);
      }
    }),
    vscode.commands.registerCommand("mcuctl.searchPackages", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      const interpreter = bridge.interpreter || "micropython";
      const query = await vscode.window.showInputBox({
        prompt:
          interpreter === "circuitpython"
            ? "Search the Adafruit and community CircuitPython bundles"
            : "Search the OmniPython index and micropython-lib",
        placeHolder: "words from the package's name or description",
      });
      if (!query || !query.trim()) {
        return;
      }
      const res = await bridge.request<PackageSearchAnswer>("package_search", {
        query,
        interpreter,
        limit: 50,
      });
      if (res.note) {
        void vscode.window.showWarningMessage(res.note);
      }
      if (!res.results.length) {
        void vscode.window.showInformationMessage(`Nothing matches "${res.query}".`);
        return;
      }
      const pick = await vscode.window.showQuickPick(
        res.results.map((r) => ({
          label: r.name,
          description: [r.version, r.source_label].filter(Boolean).join(" · "),
          detail: r.description || r.install.command,
          result: r,
        })),
        {
          placeHolder:
            res.total > res.results.length
              ? `${res.results.length} of ${res.total} matches; pick one to install`
              : "Pick a package to install",
          matchOnDescription: true,
          matchOnDetail: true,
        }
      );
      if (!pick) {
        return;
      }
      const chosen = pick.result;
      const label = `${chosen.name} (${chosen.source_label})`;
      const out = await bridge.request<{ output: string; target?: string }>(
        chosen.install.method,
        chosen.install.params
      );
      log.appendLine(out.output || "");
      if (out.target) {
        log.appendLine(`target: ${out.target}`);
      }
      log.show(true);
      void vscode.window.showInformationMessage(`Installed ${label}`);
    }),
    vscode.commands.registerCommand("mcuctl.mipInstall", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      const pkg = await vscode.window.showInputBox({
        prompt: "Package to install via mip (host downloads, writes to board)",
        placeHolder: "github:org/repo or micropython-lib name",
      });
      if (!pkg) {
        return;
      }
      const res = await bridge.request<{ output: string; target?: string }>("mip_install", {
        packages: [pkg],
        mpy: true,
      });
      log.appendLine(res.output || "");
      if (res.target) {
        log.appendLine(`target: ${res.target}`);
      }
      log.show(true);
      void vscode.window.showInformationMessage(`mip installed ${pkg}`);
    }),
    vscode.commands.registerCommand("mcuctl.omipInstall", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      const pkg = await vscode.window.showInputBox({
        prompt: "Package to install via omip (host downloads, writes to board)",
        placeHolder: "OmniPython or micropython-lib name, e.g. palettes",
      });
      if (!pkg) {
        return;
      }
      const res = await bridge.request<{ output: string; target?: string }>("omip_install", {
        packages: [pkg],
        mpy: true,
      });
      log.appendLine(res.output || "");
      if (res.target) {
        log.appendLine(`target: ${res.target}`);
      }
      log.show(true);
      void vscode.window.showInformationMessage(`omip installed ${pkg}`);
    }),
    vscode.commands.registerCommand("mcuctl.circupInstall", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      const pkg = await vscode.window.showInputBox({
        prompt: "Package to install via circup (host downloads, serial write to /lib)",
        placeHolder: "adafruit_display_text",
      });
      if (!pkg) {
        return;
      }
      const res = await bridge.request<{ output: string; target?: string }>("circup_install", {
        packages: [pkg],
        py: false,
      });
      log.appendLine(res.output || "");
      if (res.target) {
        log.appendLine(`target: ${res.target}`);
      }
      log.show(true);
      void vscode.window.showInformationMessage(`circup installed ${pkg}`);
    }),
    vscode.commands.registerCommand("mcuctl.df", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      const res = await bridge.request<{ mounts: any[] }>("df");
      log.appendLine(JSON.stringify(res.mounts, null, 2));
      log.show(true);
    }),
    vscode.commands.registerCommand("mcuctl.mount", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      const uris = await vscode.window.showOpenDialog({
        canSelectFiles: false,
        canSelectFolders: true,
        canSelectMany: false,
        openLabel: "Mount on board as /remote",
      });
      if (!uris?.[0]) {
        return;
      }
      const res = await bridge.request<{ path: string; mount: string }>("mount", {
        path: uris[0].fsPath,
      });
      void vscode.window.showInformationMessage(`Mounted ${res.path} at ${res.mount}`);
    }),
    vscode.commands.registerCommand("mcuctl.umount", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      await bridge.request("umount");
      void vscode.window.showInformationMessage("Unmounted /remote");
    }),
    vscode.commands.registerCommand("mcuctl.romfsQuery", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      const res = await bridge.request<{ output: string }>("romfs_query");
      log.appendLine(res.output || "(no output)");
      log.show(true);
    }),
    vscode.commands.registerCommand("mcuctl.wifiStatus", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      const res = await bridge.request("wifi_status");
      log.appendLine(JSON.stringify(res, null, 2));
      log.show(true);
    }),
    vscode.commands.registerCommand("mcuctl.partitionTable", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      const res = await bridge.request<{ partitions: Array<Record<string, any>> }>("partition_table");
      const hex = (n: number) => "0x" + Number(n).toString(16);
      for (const p of res.partitions || []) {
        log.appendLine(
          `${String(p.label).padEnd(12)} type ${p.type} sub ${String(p.subtype).padEnd(3)} at ${hex(p.offset).padEnd(10)} ` +
            `${Math.round(p.size / 1024)} KB${p.encrypted ? " (encrypted)" : ""}`
        );
      }
      log.show(true);
    }),
    vscode.commands.registerCommand("mcuctl.clean", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      const plan = await bridge.request<{ matched: Array<{ path: string; isDir: boolean }>; patterns: string[] }>(
        "fs_clean",
        { path: "/", dry_run: true }
      );
      if (!plan.matched?.length) {
        void vscode.window.showInformationMessage(`Nothing to clean (looked for ${plan.patterns.join(", ")}).`);
        return;
      }
      const list = plan.matched.map((m) => m.path + (m.isDir ? "/" : ""));
      const ok = await vscode.window.showWarningMessage(
        `Delete ${list.length} from the board?`,
        { modal: true, detail: list.join("\n") },
        "Delete"
      );
      if (ok !== "Delete") {
        return;
      }
      const res = await bridge.request<{ removed: string[]; errors: Array<{ path: string; error: string }> }>(
        "fs_clean",
        { path: "/", dry_run: false }
      );
      for (const r of res.removed || []) {
        log.appendLine(`removed ${r}`);
      }
      for (const e of res.errors || []) {
        log.appendLine(`couldn't remove ${e.path}: ${e.error}`);
      }
      void vscode.window.showInformationMessage(
        `Removed ${res.removed?.length || 0}` + (res.errors?.length ? `; ${res.errors.length} couldn't be removed (see the log)` : "")
      );
      await ftpProvider.refresh().catch(() => undefined);
    }),
    vscode.commands.registerCommand("mcuctl.usbRestart", async () => {
      const engine = new FirmwareEngine(context.extensionPath);
      const state = await engine.cli<{ usable: boolean; reason?: string }>(["usb-restart", "--status"]).catch(
        (e: any) => ({ usable: false, reason: String(e?.message || e) })
      );
      if (!state.usable) {
        void vscode.window.showWarningMessage(`USB restart isn't available here: ${state.reason}`);
        return;
      }
      const listed = await engine.cli<{ devices: Array<{ instanceId: string; name: string; status: string }> }>([
        "usb-restart",
        "--list",
      ]);
      const pick = await vscode.window.showQuickPick(
        (listed.devices || []).map((d) => ({ label: d.name || d.instanceId, description: d.status, detail: d.instanceId })),
        { title: "Restart which board's USB?" }
      );
      if (!pick) {
        return;
      }
      const res = await vscode.window.withProgress(
        { location: vscode.ProgressLocation.Notification, title: `Restarting ${pick.label}'s USB…` },
        () => engine.cli<{ ok?: boolean; error?: string; status?: string }>(["usb-restart", "--instance", pick.detail])
      );
      log.appendLine(JSON.stringify(res, null, 2));
      if (res.ok) {
        void vscode.window.showInformationMessage(`${pick.label}'s USB restarted; connect when its port is back.`);
      } else {
        void vscode.window.showErrorMessage(`USB restart failed: ${res.error || res.status}`);
      }
    }),
    vscode.commands.registerCommand("mcuctl.hashRemote", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      const remote = await vscode.window.showInputBox({
        prompt: "Board file to hash",
        value: "/main.py",
      });
      if (!remote) {
        return;
      }
      const res = await bridge.request<{ hash: string; algo: string }>("fs_hash", {
        path: remote,
        algo: "sha256",
      });
      void vscode.window.showInformationMessage(`${res.algo}: ${res.hash}`);
      log.appendLine(`${remote}: ${res.hash}`);
    }),
    vscode.commands.registerCommand("mcuctl.enableWifiAccess", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      try {
        await wifiAccessCommand(bridge, wifiPasswords, "enable", log);
      } catch (e: any) {
        void vscode.window.showErrorMessage(`mcuctl: ${e.message || e}`);
      }
    }),
    vscode.commands.registerCommand("mcuctl.disableWifiAccess", async () => {
      if (!(await ensureConnected())) {
        return;
      }
      try {
        await wifiAccessCommand(bridge, wifiPasswords, "disable", log);
      } catch (e: any) {
        void vscode.window.showErrorMessage(`mcuctl: ${e.message || e}`);
      }
    }),
    vscode.commands.registerCommand("mcuctl.forgetWifiBoard", async () => {
      const boards = loadBoards();
      if (!boards.length) {
        void vscode.window.showInformationMessage("No Wi-Fi boards remembered.");
        return;
      }
      const pick = await vscode.window.showQuickPick(
        boards.map((b) => ({ label: b.name, description: deviceFor(b), detail: b.uid, uid: b.uid })),
        { title: "Forget a Wi-Fi board and its saved password" }
      );
      if (!pick) {
        return;
      }
      await wifiPasswords.delete(pick.uid);
      forgetBoard(pick.uid);
      void vscode.window.showInformationMessage(`Forgot ${pick.label} and its password.`);
    }),
    vscode.commands.registerCommand("mcuctl.refreshPorts", async () => {
      await bridge.ensureStarted();
      const ports = await bridge.listPorts();
      log.appendLine(ports.map((p) => `${p.device}\t${p.product || ""}\t${p.serial_number || ""}`).join("\n"));
      log.show(true);
    })
  );

  bridge.on("connected", (_device?: string, meta?: { silent?: boolean }) => {
    updateStatus();
    if (getConfig().openEditorOnConnect && !meta?.silent) {
      // Open UI only in this extension host / window — the one whose Agent RPC
      // handled the connect. Agents match cwd via ~/.mcuctl/workspace-rpc.json
      // so File Transfer + REPL appear beside the chat that issued connect, not
      // in a different Cursor window that merely holds ~/.mcuctl/rpc.port.
      ftpProvider.openInEditor();
      openRepl(bridge, activity);
    }
  });
  bridge.on("disconnected", updateStatus);

  const host = detectHost();
  const py = resolvePython(context.extensionPath, getConfig().pythonPath);
  log.appendLine(`[mcuctl] host=${host} python=${py}`);
  log.appendLine(`[mcuctl] session: ${bridge.sessionId}`);
  log.appendLine(`[mcuctl] agent RPC: ${agentRpc.path || "not listening (opens on connect)"}`);
  log.appendLine(`[mcuctl] activity log: ${activity.activityPath}`);
  log.appendLine(`[mcuctl] repl log: ${activity.replPath}`);
  activity.event("activate", {
    message: "extension activated",
    data: {
      host,
      python: py,
      rpc: agentRpc.path,
      sessionId: bridge.sessionId,
    },
  });
  updateStatus();

  context.subscriptions.push({
    dispose: () => {
      // Must dispose the bridge here too — Cursor/WSL reloads sometimes skip
      // deactivate(), which previously left python.exe sidecars holding COM ports.
      agentRpc.dispose();
      emuDisplayPanel?.dispose();
      bridge.dispose();
      activity.event("deactivate", { message: "extension deactivated" });
    },
  });

  if (getConfig().autoConnectDevice) {
    void connectCommand();
  }
}

type PortPickItem = vscode.QuickPickItem & { device: string; emuInstance?: EmuInstanceInfo };

/** The picker's "start ESP32 emulator" entry. */
const EMU_START = "emu:start";
/** The picker's "type an address" entry. */
const WIFI_ADDRESS = "wifi:address";
/** The picker's "scan for Bluetooth boards" entry. */
const BLE_SCAN = "ble:scan";
/** The picker's "look for Wi-Fi boards on this network" entry. */
const WIFI_SCAN = "wifi:scan";

async function listEmuInstances(engine: FirmwareEngine): Promise<EmuInstanceInfo[]> {
  try {
    const res = await engine.cli<{ instances?: EmuInstanceInfo[] }>(["emu", "list"]);
    return Array.isArray(res.instances) ? res.instances : [];
  } catch {
    return [];
  }
}

function emuQuickPicks(instances: EmuInstanceInfo[]): PortPickItem[] {
  const rows: PortPickItem[] = instances.map((i) => ({
    label: `$(vm-running) emu://${i.name}`,
    description: `${i.chip} · ${i.engine}`,
    detail: i.firmware ? `${i.firmware} · display ${i.displayUrl || ""}` : i.displayUrl,
    device: i.device,
    emuInstance: i,
  }));
  return [
    { label: "ESP32 Emulator", kind: vscode.QuickPickItemKind.Separator, device: "" },
    ...rows,
    {
      label: "$(add) Start ESP32 Emulator…",
      description: "boot any ESP32 firmware in esp-emu",
      device: EMU_START,
    },
  ];
}

function splitCliFlags(line: string): string[] {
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

function serialSection(items: PortPickItem[]): PortPickItem[] {
  if (!items.length) {
    return [];
  }
  return [{ label: "USB serial", kind: vscode.QuickPickItemKind.Separator, device: "" }, ...items];
}

/** Remembered Wi-Fi boards (last used first) and the typed-address entry. */
function wifiQuickPicks(lastDevice: string | undefined): PortPickItem[] {
  const boards = loadBoards();
  const rows: PortPickItem[] = boards.map((b) => ({
    label: `$(radio-tower) ${b.name}`,
    description: deviceFor(b),
    detail: [b.machine, `board ${b.uid}`, b.seen ? `seen ${b.seen}` : ""].filter(Boolean).join(" · "),
    device: deviceFor(b),
  }));
  const last = rows.findIndex((r) => r.device === lastDevice);
  if (last > 0) {
    rows.unshift(...rows.splice(last, 1));
  }
  return [
    { label: "Wi-Fi (WebREPL)", kind: vscode.QuickPickItemKind.Separator, device: "" },
    ...rows,
    {
      label: "$(search) Look for Wi-Fi boards…",
      description: "boards in Home on this network, over SSDP",
      device: WIFI_SCAN,
    },
    {
      label: "$(edit) Type a Wi-Fi address…",
      description: "IP or NAME.local",
      detail: boards.length
        ? undefined
        : "Boards appear here after a USB connection while their Wi-Fi is up",
      device: WIFI_ADDRESS,
    },
  ];
}

/** Bluetooth: the last bledev board used, if any, and the scan entry. */
function bleQuickPicks(lastDevice: string | undefined): PortPickItem[] {
  const rows: PortPickItem[] = [];
  if (lastDevice && isBleDevice(lastDevice)) {
    rows.push({
      label: `$(broadcast) ${lastDevice.replace(/^ble:\/\//i, "")}`,
      description: lastDevice,
      detail: "last used",
      device: lastDevice,
    });
  }
  return [
    { label: "Bluetooth (bledev)", kind: vscode.QuickPickItemKind.Separator, device: "" },
    ...rows,
    {
      label: "$(search) Look for Bluetooth boards…",
      description: "boards running bledev.repl or bledev.filetransfer",
      device: BLE_SCAN,
    },
  ];
}

function portQuickPick(p: PortInfo): PortPickItem {
  const vidpid =
    p.vid != null && p.pid != null
      ? `${p.vid.toString(16).padStart(4, "0")}:${p.pid.toString(16).padStart(4, "0")}`
      : "";
  const detailParts = [p.interface, p.serial_number || p.description].filter(Boolean);
  return {
    label: p.device,
    description: [p.product, p.manufacturer, vidpid].filter(Boolean).join(" · "),
    detail: detailParts.length ? detailParts.join(" · ") : undefined,
    device: p.device,
  };
}

function showPortQuickPick(
  items: PortPickItem[],
  title: string
): Promise<PortPickItem | undefined> {
  return new Promise((resolve) => {
    const qp = vscode.window.createQuickPick<PortPickItem>();
    let settled = false;
    const finish = (value: PortPickItem | undefined) => {
      if (settled) {
        return;
      }
      settled = true;
      qp.dispose();
      resolve(value);
    };
    qp.title = title;
    qp.placeholder = "Serial port";
    qp.items = items;
    const first = items.find((i) => i.kind !== vscode.QuickPickItemKind.Separator);
    if (first) {
      qp.activeItems = [first];
    }
    qp.onDidAccept(() => {
      finish(qp.selectedItems[0]);
    });
    qp.onDidHide(() => {
      finish(undefined);
    });
    qp.show();
  });
}

function updateStatus(): void {
  const session = bridge?.sessionId ? `session ${bridge.sessionId.slice(0, 8)}…` : "";
  if (bridge.connected) {
    const rt = bridge.interpreter === "circuitpython" ? "CP" : "MP";
    statusBar.text = `$(check) mcuctl: ${bridge.connectedDevice} (${rt})`;
    statusBar.tooltip =
      `mcuctl connected in this window (${bridge.interpreter || "micropython"}) — ` +
      `RPC ${agentRpc?.path || "not listening"} · ${session}. ` +
      `Other windows may own a different board concurrently; the same COM is exclusive.`;
  } else {
    statusBar.text = "$(plug) mcuctl";
    statusBar.tooltip =
      `Connect to a board in this window (RPC not listening until connected · ${session}). ` +
      `Not connected here — another window may own a different COM port.`;
  }
}

export function deactivate(): void {
  agentRpc?.dispose();
  bridge?.dispose();
}
