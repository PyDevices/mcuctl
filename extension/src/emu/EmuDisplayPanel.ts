import * as vscode from "vscode";

export interface EmuInstanceInfo {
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
}

/**
 * VS Code Webview panel showing an ESP32 hardware emulator's live display
 * (MIPI-DSI, SPI/QSPI LCD, HTTP RemoteDisplay / mirror, or WASM runner on Windows).
 */
export class EmuDisplayPanel {
  private readonly panels = new Map<string, vscode.WebviewPanel>();
  private readonly urls = new WeakMap<vscode.WebviewPanel, string>();

  constructor(private readonly extensionUri: vscode.Uri) {}

  async show(inst: EmuInstanceInfo): Promise<void> {
    if (!inst.displayUrl) {
      void vscode.window.showWarningMessage(`mcuctl: emu://${inst.name} has no display server URL`);
      return;
    }
    const existing = this.panels.get(inst.name);
    if (existing && this.urls.get(existing) !== inst.displayUrl) {
      this.close(inst.name); // the emulator was restarted on another port
    } else if (existing) {
      existing.reveal(vscode.ViewColumn.Beside, true);
      return;
    }

    const external = await vscode.env.asExternalUri(vscode.Uri.parse(inst.displayUrl));
    const panel = vscode.window.createWebviewPanel(
      "mcuctl.emuDisplay",
      `ESP32 Display — ${inst.name} (${inst.chip})`,
      { viewColumn: vscode.ViewColumn.Beside, preserveFocus: true },
      {
        enableScripts: true,
        retainContextWhenHidden: true,
      }
    );
    panel.iconPath = vscode.Uri.joinPath(this.extensionUri, "resources", "mcuctl.svg");
    panel.webview.html = this.getHtml(external.toString(), inst);
    panel.webview.onDidReceiveMessage((msg) => {
      if (msg?.type === "openExternal") {
        void vscode.env.openExternal(external);
      } else if (msg?.type === "stop") {
        void vscode.commands.executeCommand("mcuctl.stopEmu", inst.name);
      }
    });
    panel.onDidDispose(() => {
      if (this.panels.get(inst.name) === panel) {
        this.panels.delete(inst.name);
      }
    });
    this.panels.set(inst.name, panel);
    this.urls.set(panel, inst.displayUrl);
  }

  close(name: string): void {
    const panel = this.panels.get(name);
    if (panel) {
      this.panels.delete(name);
      panel.dispose();
    }
  }

  dispose(): void {
    for (const panel of this.panels.values()) {
      panel.dispose();
    }
    this.panels.clear();
  }

  private getHtml(url: string, inst: EmuInstanceInfo): string {
    const safeUrl = url.replace(/"/g, "&quot;");
    const title = `emu://${inst.name} (${inst.chip} · ${inst.engine})`.replace(/</g, "&lt;");
    return `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-src http://127.0.0.1:* http://localhost:* https:; connect-src http://127.0.0.1:* http://localhost:* ws://127.0.0.1:* ws://localhost:*;" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>${title}</title>
  <style>
    html, body { margin: 0; padding: 0; width: 100%; height: 100%; overflow: hidden; background: #14161a; display: flex; flex-direction: column; }
    .bar { display: flex; align-items: center; gap: 8px; padding: 4px 10px; background: var(--vscode-editorGroupHeader-tabsBackground, #1e222a); color: var(--vscode-foreground, #ddd); border-bottom: 1px solid var(--vscode-panel-border, #2f3542); font: 12px var(--vscode-font-family, system-ui); }
    .bar span { flex: 1; font-family: var(--vscode-editor-font-family, monospace); }
    .bar button { background: var(--vscode-button-secondaryBackground, #2c313c); color: var(--vscode-button-secondaryForeground, #eee); border: 0; border-radius: 3px; padding: 3px 8px; cursor: pointer; font: inherit; }
    .bar button:hover { background: var(--vscode-button-secondaryHoverBackground, #3a404e); }
    iframe { flex: 1; width: 100%; border: 0; background: #0c0e12; }
  </style>
</head>
<body>
  <div class="bar">
    <span>${title}</span>
    <button id="btnBrowser" type="button">Open in Browser</button>
    <button id="btnStop" type="button">Stop Emulator</button>
  </div>
  <iframe src="${safeUrl}" allow="fullscreen"></iframe>
  <script>
    const vscode = acquireVsCodeApi();
    document.getElementById("btnBrowser").addEventListener("click", () => vscode.postMessage({ type: "openExternal" }));
    document.getElementById("btnStop").addEventListener("click", () => vscode.postMessage({ type: "stop" }));
  </script>
</body>
</html>`;
  }
}
