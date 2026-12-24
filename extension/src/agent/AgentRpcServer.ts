import * as fs from "fs";
import * as net from "net";
import * as os from "os";
import * as path from "path";
import * as vscode from "vscode";
import { ActivityLog } from "../activityLog";
import { SidecarBridge } from "../bridge/SidecarBridge";
import { FirmwareEngine } from "../firmware/engine";
import { getConfig } from "../platform";

const HOST = "127.0.0.1";
const OMIP_HEARTBEAT_MS = 10_000;
const OMIP_RESULTS_TO_KEEP = 16;
type Reply = Record<string, unknown>;
type OmipWait = {
  notify?: (method: string, params?: unknown) => void;
  finish?: (reply: Reply) => void;
  detach?: () => void;
};

/**
 * Local JSON-line TCP RPC so agents/CLI share the extension's sidecar session.
 * Uses TCP (not Unix sockets) so WSL UI + Windows python.exe CLI can both talk.
 * Protocol matches sidecar.py: {"id","method","params"} → result|error.
 * Extra methods: agent_status, agent_paths, status.
 *
 * The listener only exists while a board is connected in this window. There is
 * nothing to RPC into before a connection, and an always-open port on a fixed
 * number was both an unnecessary local attack surface and a source of
 * cross-window ambiguity once more than one window could claim it. start()
 * only prepares the server and subscribes to the bridge's connect/disconnect
 * lifecycle; listen()/close() do the actual open/close, and are idempotent so
 * bridge events (connected can fire on resume after an already-open session,
 * disconnected/exit can race each other) never double-bind or double-close.
 */
export class AgentRpcServer {
  private server: net.Server | undefined;
  private port: number | undefined;
  private readonly omipWaits = new Map<string, OmipWait>();
  private readonly omipResults = new Map<string, Reply>();

  private readonly firmware: FirmwareEngine;

  constructor(
    private readonly bridge: SidecarBridge,
    private readonly activity: ActivityLog,
    extensionPath: string
  ) {
    this.firmware = new FirmwareEngine(extensionPath);
  }

  /** `host:port` while a board is connected in this window, else `undefined`. */
  get path(): string | undefined {
    return this.port === undefined ? undefined : `${HOST}:${this.port}`;
  }

  get listening(): boolean {
    return this.port !== undefined;
  }

  start(): void {
    this.server = net.createServer((socket) => {
      let buf = "";
      socket.setEncoding("utf8");
      socket.on("error", () => socket.destroy());
      socket.on("data", (chunk: string) => {
        buf += chunk;
        let idx: number;
        while ((idx = buf.indexOf("\n")) >= 0) {
          const line = buf.slice(0, idx).trim();
          buf = buf.slice(idx + 1);
          if (!line) {
            continue;
          }
          void this.handleLine(socket, line);
        }
      });
    });
    this.server.on("error", (err: NodeJS.ErrnoException) => {
      this.activity.event("rpc_error", { message: String(err) });
    });

    const openIfConnected = () => {
      if (this.bridge.connected) {
        this.listen();
      }
    };
    this.bridge.on("connected", openIfConnected);
    this.bridge.on("disconnected", () => this.close());
    // Sidecar death does not always fire "disconnected" separately; treat it
    // as one too so the listener never outlives a session that no longer exists.
    this.bridge.on("exit", () => this.close());
    openIfConnected(); // in case a connection already exists (e.g. window reload)
  }

  /** Bind an ephemeral loopback port. No-op if already listening. */
  private listen(): void {
    if (this.server === undefined || this.listening) {
      return;
    }
    this.server.listen(0, HOST, () => {
      const addr = this.server!.address();
      if (addr === null || typeof addr === "string") {
        return;
      }
      this.port = addr.port;
      this.updateWorkspaceRegistry(this.path!);
      this.activity.event("rpc_listen", {
        message: `agent RPC listening on ${this.path}`,
        data: { host: HOST, port: this.port },
      });
    });
  }

  /** Stop listening and drop the registry entry. No-op if not listening. */
  private close(): void {
    if (!this.listening) {
      return;
    }
    const our = this.path!;
    this.port = undefined;
    try {
      this.server?.close();
    } catch {
      /* ignore */
    }
    this.pruneWorkspaceRegistry(our);
    this.activity.event("rpc_close", { message: `agent RPC closed (${our})` });
  }

  private updateWorkspaceRegistry(addr: string): void {
    const homeDir = path.join(os.homedir(), ".mcuctl");
    // Map each open workspace root → this window's RPC under ~/.mcuctl so the
    // CLI (cwd inside that tree) can find us without littering the repo with
    // a .mcuctl/ directory. There is no home-wide last-writer fallback file:
    // with an ephemeral port per window, "last writer" is not a meaningful
    // answer once more than one window can be connected at once.
    //
    // Two editor windows open on the *same* workspace root still collide on
    // this one key — there is no way to register both. What changed
    // (mcuctl#21) is that the entry now carries who most recently won that
    // race (editor name + this process's pid + a timestamp), logged as a
    // collision when it overwrites a different still-recent one, so `mcuctl
    // status` can say whose session a caller actually reached instead of
    // just "a session exists here."
    try {
      fs.mkdirSync(homeDir, { recursive: true, mode: 0o700 });
      const registryPath = path.join(homeDir, "workspace-rpc.json");
      const registry = readWorkspaceRpcRegistry(registryPath);
      const entry: WorkspaceRpcEntry = {
        addr,
        editor: vscode.env.appName,
        pid: process.pid,
        updatedAt: new Date().toISOString(),
      };
      for (const folder of vscode.workspace.workspaceFolders || []) {
        const key = path.resolve(folder.uri.fsPath);
        const existing = registry[key];
        if (existing && existing.addr !== addr && existing.pid !== entry.pid) {
          this.activity.event("rpc_registry_collision", {
            message:
              `${key} was registered to ${existing.editor ?? "an unknown editor"} ` +
              `(pid ${existing.pid ?? "?"}) — now claimed by ${entry.editor} (pid ${entry.pid})`,
            data: { path: key, previous: existing, next: entry },
          });
        }
        registry[key] = entry;
      }
      fs.writeFileSync(registryPath, JSON.stringify(registry, null, 2) + "\n", "utf8");
    } catch {
      /* ignore */
    }
  }

  private pruneWorkspaceRegistry(addr: string): void {
    const homeDir = path.join(os.homedir(), ".mcuctl");
    try {
      const registryPath = path.join(homeDir, "workspace-rpc.json");
      const registry = readWorkspaceRpcRegistry(registryPath);
      let changed = false;
      for (const [key, val] of Object.entries(registry)) {
        if (val.addr === addr) {
          delete registry[key];
          changed = true;
        }
      }
      if (changed) {
        fs.writeFileSync(registryPath, JSON.stringify(registry, null, 2) + "\n", "utf8");
      }
    } catch {
      /* ignore */
    }
  }

  private async handleLine(socket: net.Socket, line: string): Promise<void> {
    let msg: {
      id?: number;
      method?: string;
      params?: Record<string, unknown>;
      _omip_wait?: string;
    };
    try {
      msg = JSON.parse(line);
    } catch {
      socket.write(JSON.stringify({ type: "error", id: null, error: "invalid json" }) + "\n");
      return;
    }
    const id = msg.id ?? 0;
    const method = msg.method || "";
    const params = msg.params || {};
    const token = msg._omip_wait;
    if (typeof token === "string" && /^[a-f0-9]{32}$/.test(token)) {
      if (method === "omip_install" || !method) {
        // A reconnect carries the token alone, so it cannot start an install.
        this.handleOmipWait(socket, id, token, method === "omip_install" ? params : undefined);
        return;
      }
    }
    if (method === "repl_stream") {
      await this.handleReplStream(socket, id);
      return;
    }
    const reply = await this.dispatchReply(method, params);
    socket.write(JSON.stringify({ ...reply, id }) + "\n");
  }

  private async dispatchReply(
    method: string,
    params: Record<string, unknown>,
    notify?: OmipWait["notify"]
  ): Promise<Reply> {
    try {
      const result = await this.dispatch(method, params, notify);
      return { type: "result", result };
    } catch (e: any) {
      const reply: Reply = { type: "error", error: e?.message || String(e) };
      if (e?.partialOutput !== undefined) {
        reply.partialOutput = e.partialOutput; // mcuctl#25
      }
      if (e?.data !== undefined) {
        reply.data = e.data; // mcuctl#404
      }
      return reply;
    }
  }

  private handleOmipWait(
    socket: net.Socket,
    id: number,
    token: string,
    params?: Record<string, unknown>
  ): void {
    const send = (reply: Reply) => {
      if (socket.writable) {
        socket.write(JSON.stringify({ ...reply, id }) + "\n");
      }
    };
    const heartbeat = { type: "notify", method: "_omip_wait" };
    const cached = this.omipResults.get(token);
    if (cached) {
      send(heartbeat);
      send(cached);
      return;
    }

    let wait = this.omipWaits.get(token);
    if (!wait) {
      if (!params) {
        send({ type: "error", error: "omip install result unavailable" });
        return;
      }
      const install: OmipWait = {};
      this.omipWaits.set(token, install);
      void this.dispatchReply("omip_install", params, (method, data) => {
        install.notify?.(method, data);
      }).then((reply) => {
        this.omipWaits.delete(token);
        this.omipResults.set(token, reply);
        if (this.omipResults.size > OMIP_RESULTS_TO_KEEP) {
          const oldest = this.omipResults.keys().next().value!;
          this.omipResults.delete(oldest);
        }
        install.finish?.(reply);
      });
      wait = install;
    }
    // The install belongs to the sidecar. Only the subscription belongs to this socket.
    wait.detach?.();
    const install = wait;
    const timer = setInterval(() => {
      if (!socket.writableNeedDrain) {
        send(heartbeat);
      }
    }, OMIP_HEARTBEAT_MS);
    const detach = () => {
      clearInterval(timer);
      socket.off("close", detach);
      install.notify = install.finish = install.detach = undefined;
    };
    install.detach = detach;
    install.finish = (reply) => {
      detach();
      send(reply);
    };
    install.notify = (method, data) => {
      if (!socket.writableNeedDrain) {
        send({ type: "notify", method, params: data });
        timer.refresh();
      }
    };
    socket.once("close", detach);
    send(heartbeat);
  }

  /**
   * Subscribe this connection to the board's own stdout (repl_data) without
   * ever touching raw REPL — no Ctrl-C, so a running script keeps running
   * (mcuctl#10). The connection stays open and gets a `notify` line per event
   * until the client disconnects; there is exactly one `result` reply, for
   * the subscribe itself.
   */
  private async handleReplStream(socket: net.Socket, id: number): Promise<void> {
    try {
      await this.bridge.ensureStarted();
      await this.bridge.request("repl_start");
    } catch (e: any) {
      socket.write(
        JSON.stringify({ type: "error", id, error: e?.message || String(e) }) + "\n"
      );
      return;
    }
    const onData = (params: unknown) => {
      try {
        socket.write(JSON.stringify({ type: "notify", method: "repl_data", params }) + "\n");
      } catch {
        /* socket likely closing */
      }
    };
    const onError = (params: unknown) => {
      try {
        socket.write(JSON.stringify({ type: "notify", method: "repl_error", params }) + "\n");
      } catch {
        /* socket likely closing */
      }
    };
    const cleanup = () => {
      this.bridge.off("repl_data", onData);
      this.bridge.off("repl_error", onError);
    };
    this.bridge.on("repl_data", onData);
    this.bridge.on("repl_error", onError);
    socket.once("close", cleanup);
    socket.once("error", cleanup);
    socket.write(JSON.stringify({ type: "result", id, result: { ok: true, streaming: true } }) + "\n");
  }

  private async dispatch(
    method: string,
    params: Record<string, unknown>,
    notify?: OmipWait["notify"]
  ): Promise<unknown> {
    this.activity.event("agent_rpc", {
      source: "agent",
      message: method,
      data: { method, keys: Object.keys(params) },
    });

    if (method === "agent_status" || method === "status") {
      await this.bridge.ensureStarted();
      return {
        connected: this.bridge.connected,
        device: this.bridge.connectedDevice || null,
        interpreter: this.bridge.interpreter || null,
        rpc: this.path,
        session_id: this.bridge.sessionId,
        activityLog: this.activity.activityPath,
        replLog: this.activity.replPath,
      };
    }
    if (method === "agent_paths") {
      return {
        rpc: this.path,
        session_id: this.bridge.sessionId,
        activityLog: this.activity.activityPath,
        replLog: this.activity.replPath,
        home: this.activity.dir,
      };
    }
    if (method === "connect") {
      const device = String(params.device || "");
      if (!device) {
        throw new Error("device required");
      }
      // A ws:// device carries the CLI's WebREPL password and whether the
      // board is a remembered one (for the busy-loop message).
      const res = await this.bridge.connect(device, params.baud as number | undefined, {
        password: typeof params.password === "string" ? params.password : undefined,
        known: params.known === true,
      });
      return {
        device,
        baud: params.baud ?? 115200,
        interpreter: this.bridge.interpreter || null,
        ...(res && typeof res === "object" ? res : {}),
      };
    }
    if (method === "resume") {
      await this.bridge.resume(params.baud as number | undefined);
      return {
        device: this.bridge.connectedDevice,
        resumed: true,
        interpreter: this.bridge.interpreter || null,
      };
    }
    if (method === "disconnect") {
      await this.bridge.disconnect();
      return { ok: true };
    }
    if (method.startsWith("firmware_")) {
      return this.dispatchFirmware(method.slice("firmware_".length), params);
    }
    return this.bridge.request(method, params, notify);
  }

  /** Host-side firmware engine methods (build/flash never touch the sidecar). */
  private async dispatchFirmware(
    op: string,
    params: Record<string, unknown>
  ): Promise<unknown> {
    const cfg = getConfig();
    const pathArgs: Record<string, string> = {};
    const mp = (params.mp as string) || cfg.micropythonPath;
    if (mp) {
      pathArgs.mp = mp;
    }
    const buildSystem = (params.build_system as string) || (params.buildSystem as string) || "";
    if (buildSystem) {
      pathArgs.buildSystem = buildSystem;
    }
    const interpreter = (params.interpreter as string) || "";
    if (interpreter) {
      pathArgs.interpreter = interpreter;
    }
    const roots: string[] = [];
    if (cfg.workspacePath) {
      roots.push(cfg.workspacePath);
    }
    for (const f of vscode.workspace.workspaceFolders || []) {
      const p = f.uri.fsPath;
      if (!roots.includes(p)) {
        roots.push(p);
      }
    }
    if (roots.length) {
      pathArgs.workspace = roots.join(path.delimiter);
    }
    if (!pathArgs.mp) {
      for (const root of roots) {
        const nested = path.join(root, "micropython");
        if (
          fs.existsSync(path.join(nested, "ports")) &&
          fs.existsSync(path.join(nested, "py"))
        ) {
          pathArgs.mp = nested;
          break;
        }
        if (
          fs.existsSync(path.join(root, "ports")) &&
          fs.existsSync(path.join(root, "py"))
        ) {
          pathArgs.mp = root;
          break;
        }
      }
    }
    if (cfg.idfPath) {
      pathArgs.idf = cfg.idfPath;
    }
    if (cfg.emsdkPath) {
      pathArgs.emsdk = cfg.emsdkPath;
    }
    const sel = {
      port: (params.port as string) || "",
      board: (params.board as string) || "",
      variant: (params.variant as string) || "",
      outDir: (params.out_dir as string) || (params.outDir as string) || "",
    };
    const mods = params.modules;
    const selection = {
      preset: (params.preset as string) || "",
      modules: Array.isArray(mods) ? mods.join(",") : (mods as string) || "",
      flash: (params.flash as string) || "",
      noAutosize: params.autosize === false || !!params.no_autosize,
    };

    switch (op) {
      case "discover":
        return this.firmware.run("discover", pathArgs);
      case "list":
      case "tree":
        return this.firmware.run("tree", pathArgs);
      case "modules":
      case "cmods":
        return this.firmware.run("modules", pathArgs);
      case "flashers":
        return this.firmware.run("flashers");
      case "artifact":
        return this.firmware.run("artifact", { ...pathArgs, ...sel });
      case "build":
      case "clean": {
        const log: string[] = [];
        const handle = this.firmware.stream(
          op === "clean" ? "clean" : "build",
          op === "clean"
            ? { ...pathArgs, ...sel }
            : { ...pathArgs, ...sel, ...selection, clean: !!params.clean },
          (line) => {
            if (log.length < 4000) {
              log.push(line);
            }
          }
        );
        const result = await handle.done;
        return { ...result, log };
      }
      case "flash": {
        const log: string[] = [];
        const handle = this.firmware.stream(
          "flash",
          {
            ...pathArgs,
            ...sel,
            family: (params.family as string) || undefined,
            device: (params.device as string) || "",
            artifact: (params.artifact as string) || undefined,
            erase: !!params.erase,
            esptool: this.firmware.esptoolCommand() || undefined,
          },
          (line) => {
            if (log.length < 4000) {
              log.push(line);
            }
          }
        );
        const result = await handle.done;
        return { ...result, log };
      }
      case "download_tree":
      case "download-tree":
        return this.firmware.run("download-tree", {
          force: params.force ? true : undefined,
        });
      case "download_list":
      case "download-list":
        return this.firmware.run("download-list", {
          board: (params.board as string) || sel.board,
          variant: (params.variant as string) || sel.variant || undefined,
          preview: params.preview ? true : undefined,
          force: params.force ? true : undefined,
        });
      case "download": {
        const log: string[] = [];
        const handle = this.firmware.stream(
          "download",
          {
            board: (params.board as string) || sel.board,
            variant: (params.variant as string) || sel.variant || undefined,
            version: (params.version as string) || undefined,
            preview: params.preview ? true : undefined,
            force: params.force ? true : undefined,
          },
          (line) => {
            if (log.length < 4000) {
              log.push(line);
            }
          }
        );
        const result = await handle.done;
        return { ...result, log };
      }
      case "partitions": {
        const action = (params.action as string) || "get";
        const args: Record<string, string | undefined> = { ...pathArgs, board: sel.board, variant: sel.variant };
        if (params.rows) {
          args.rows = typeof params.rows === "string" ? params.rows : JSON.stringify(params.rows);
        }
        if (params.csvFile) {
          args.csvFile = params.csvFile as string;
        }
        return this.firmware.run("partitions", args, [action]);
      }
      default:
        throw new Error(`unknown firmware op: ${op}`);
    }
  }

  dispose(): void {
    this.close();
    this.server = undefined;
  }
}

/** One workspace-rpc.json entry. `addr` is the only field a legacy (pre-#21)
 * extension build ever wrote; the rest are this session's diagnostics. */
interface WorkspaceRpcEntry {
  addr: string;
  editor?: string;
  pid?: number;
  updatedAt?: string;
}

function readWorkspaceRpcRegistry(registryPath: string): Record<string, WorkspaceRpcEntry> {
  try {
    if (!fs.existsSync(registryPath)) {
      return {};
    }
    const raw = JSON.parse(fs.readFileSync(registryPath, "utf8")) as unknown;
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
      return {};
    }
    const out: Record<string, WorkspaceRpcEntry> = {};
    for (const [k, v] of Object.entries(raw as Record<string, unknown>)) {
      if (typeof k !== "string") {
        continue;
      }
      if (typeof v === "string" && v.trim()) {
        out[k] = { addr: v.trim() }; // legacy bare-string entry
        continue;
      }
      if (v && typeof v === "object") {
        const entry = v as Record<string, unknown>;
        if (typeof entry.addr === "string" && entry.addr.trim()) {
          out[k] = {
            addr: entry.addr.trim(),
            editor: typeof entry.editor === "string" ? entry.editor : undefined,
            pid: typeof entry.pid === "number" ? entry.pid : undefined,
            updatedAt: typeof entry.updatedAt === "string" ? entry.updatedAt : undefined,
          };
        }
      }
    }
    return out;
  } catch {
    return {};
  }
}
