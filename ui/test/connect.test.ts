import assert from "node:assert/strict";
import { test } from "node:test";
import { connectPickedDevice } from "../src/connect";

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
