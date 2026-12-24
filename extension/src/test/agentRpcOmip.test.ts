import { strict as assert } from "node:assert";
import type { ChildProcessWithoutNullStreams } from "node:child_process";
import { EventEmitter } from "node:events";
import { createRequire } from "node:module";
import type { Socket } from "node:net";
import { setImmediate } from "node:timers/promises";
import { test } from "node:test";
import type { OutputChannel } from "vscode";
import type { ActivityLog } from "../activityLog";

// The RPC handlers run in Node and only need the VS Code host for startup.
const hostRequire = createRequire(__filename);
const loader = hostRequire("node:module");
const load = loader._load;
loader._load = (id: string, ...args: unknown[]) =>
  id === "vscode" ? { env: {} } : load.call(loader, id, ...args);
const { AgentRpcServer } = hostRequire("../agent/AgentRpcServer") as typeof import("../agent/AgentRpcServer");
const { SidecarBridge } = hostRequire("../bridge/SidecarBridge") as typeof import("../bridge/SidecarBridge");
loader._load = load;

class Client extends EventEmitter {
  readonly socket = this as unknown as Socket;
  readonly messages: Record<string, unknown>[] = [];
  writable = true;
  writableNeedDrain = false;

  write(line: string): void {
    assert.ok(this.writable);
    this.messages.push(JSON.parse(line));
  }

  close(): void {
    this.writable = false;
    this.emit("close");
  }
}

test("the TCP install forwards only its own notes and recovers the original result", async (t) => {
  const timers = new Map<NodeJS.Timeout, () => void>();
  t.mock.method(global, "setInterval", (tick: () => void, interval: number) => {
    assert.equal(interval, 10_000);
    const timer = { refresh() {} } as NodeJS.Timeout;
    timers.set(timer, tick);
    return timer;
  });
  t.mock.method(global, "clearInterval", (timer: NodeJS.Timeout) => timers.delete(timer));
  const bridge = new SidecarBridge("", {} as OutputChannel, undefined, undefined, "test");
  const forwarded: { id: number; method: string; _omip_wait?: boolean }[] = [];
  bridge["proc"] = {
    stdin: {
      write(line: string) { forwarded.push(JSON.parse(line)); },
    },
  } as unknown as ChildProcessWithoutNullStreams;
  const server = new AgentRpcServer(bridge, { event() {} } as unknown as ActivityLog, "");
  const token = "a".repeat(32);
  const first = new Client();
  const other = new Client();
  const send = (client: Client, msg: object) => server["handleLine"](client.socket, JSON.stringify(msg));
  const fromSidecar = (msg: object) => bridge["onStdout"](JSON.stringify(msg) + "\n");
  await send(first, { id: 1, method: "omip_install", _omip_wait: token });
  const otherDone = send(other, { id: 1, method: "omip_install" });
  await setImmediate();
  assert.deepEqual(forwarded.map((r) => r._omip_wait), [true, undefined]);
  const [ours, legacy] = forwarded;

  assert.equal(first.messages.length, 1);
  for (const tick of timers.values()) tick();
  assert.deepEqual(first.messages.map((m) => m.method), ["_omip_wait", "_omip_wait"]);
  fromSidecar({ id: legacy.id, type: "notify", method: "omip_log", params: { line: "another install" } });
  fromSidecar({ id: ours.id, type: "notify", method: "omip_log", params: { line: "copying" } });
  assert.deepEqual(first.messages.map((m) => m.method), ["_omip_wait", "_omip_wait", "omip_log"]);
  assert.deepEqual(other.messages, []);

  first.close();
  assert.equal(timers.size, 0);
  const waiting = new Client();
  await send(waiting, { id: 2, _omip_wait: token });
  assert.equal(timers.size, 1);
  const result = { output: "copied", skipped: [] };
  fromSidecar({ id: ours.id, type: "result", result });
  fromSidecar({ id: legacy.id, type: "error", error: "read-only filesystem", data: "trace", partialOutput: "copied" });
  await otherDone;
  assert.deepEqual(waiting.messages, [
    { type: "notify", id: 2, method: "_omip_wait" },
    { type: "result", id: 2, result },
  ]);
  assert.deepEqual(other.messages, [
    { type: "error", id: 1, error: "read-only filesystem", data: "trace", partialOutput: "copied" },
  ]);
  assert.equal(timers.size, 0);
  assert.equal(waiting.listenerCount("close"), 0);

  const finished = new Client();
  await send(finished, { id: 3, _omip_wait: token });
  assert.deepEqual(finished.messages.at(-1), { type: "result", id: 3, result });
  const missing = new Client();
  await send(missing, { id: 4, _omip_wait: "b".repeat(32) });
  assert.deepEqual(missing.messages, [{ type: "error", id: 4, error: "omip install result unavailable" }]);
  assert.equal(forwarded.length, 2);
});
