import assert from "node:assert/strict";
import { test } from "node:test";
import { connectPickedDevice, forgetWifiBoard } from "../src/connect";

test("connect opens an existing emulator's display before asking for its REPL", async () => {
  const device = "emu://cli";
  let displayOpen = false;
  await connectPickedDevice(
    device,
    async (selected) => {
      assert.equal(selected, device);
      assert.equal(displayOpen, true);
    },
    async (selected) => {
      assert.equal(selected, device);
      await Promise.resolve();
      displayOpen = true;
    }
  );
});

test("connect does not open an ESP32 display for the desktop simulator", async () => {
  const device = "sim://simulator";
  let connected = false;
  await connectPickedDevice(
    device,
    async (selected) => {
      assert.equal(selected, device);
      connected = true;
    },
    async () => assert.fail("opened an ESP32 display for the simulator")
  );
  assert.equal(connected, true);
});

test("forgetting a board with a saved password sends its uid and says so", async () => {
  const calls: Array<[string, Record<string, unknown> | undefined]> = [];
  const said: Array<[string, string]> = [];
  const gone = await forgetWifiBoard(
    {
      call: async (method, params) => {
        calls.push([method, params]);
        return { ok: true };
      },
    },
    { uid: "e8f60ae0f070", name: "mpy-esp32p4", hasPassword: true },
    (text, kind) => said.push([kind, text])
  );
  assert.equal(gone, true);
  assert.deepEqual(calls, [["wifi_board_forget", { uid: "e8f60ae0f070" }]]);
  assert.deepEqual(said, [["info", "Forgot mpy-esp32p4 and its saved password."]]);
});

test("forgetting a board with no saved password does not claim one", async () => {
  const said: Array<[string, string]> = [];
  const gone = await forgetWifiBoard(
    { call: async () => ({ ok: true }) },
    { uid: "e8f60ae0f070", name: "mpy-esp32p4", hasPassword: false },
    (text, kind) => said.push([kind, text])
  );
  assert.equal(gone, true);
  assert.deepEqual(said, [["info", "Forgot mpy-esp32p4."]]);
});

test("a failed forget says why and leaves the board listed", async () => {
  const said: Array<[string, string]> = [];
  const gone = await forgetWifiBoard(
    {
      call: async () => {
        throw new Error("config is read-only");
      },
    },
    { uid: "e8f60ae0f070", name: "mpy-esp32p4", hasPassword: true },
    (text, kind) => said.push([kind, text])
  );
  assert.equal(gone, false);
  assert.equal(said[0][0], "error");
  assert.match(said[0][1], /read-only/);
});
