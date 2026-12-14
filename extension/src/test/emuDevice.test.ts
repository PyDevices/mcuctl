import { strict as assert } from "assert";
import { test } from "node:test";
import { instanceForDevice } from "../emu/device";

const alpha = { name: "alpha", uartPort: 4321, socketUrl: "socket://127.0.0.1:4321" };
const beta = { name: "beta", uartPort: 4322, socketUrl: "socket://127.0.0.1:4322" };
const fallback = { name: "default", uartPort: 4323, socketUrl: "socket://127.0.0.1:4323" };

for (const device of [
  "emu://alpha",
  "EMU://alpha",
  "emu://alpha/",
  " \tEmU:// /alpha// \r\n",
  "emu://../alpha--",
  "socket://127.0.0.1:4321",
  "socket://localhost:4321",
  " \tSoCkEt://LOCALHOST:004321\n",
]) {
  test(`${JSON.stringify(device)} selects alpha`, () => {
    assert.equal(instanceForDevice(device, [alpha, beta]), alpha);
  });
}

for (const device of ["emu://", " EMU:// /// "]) {
  test(`${JSON.stringify(device)} selects the default or the sole running instance`, () => {
    assert.equal(instanceForDevice(device, [alpha, fallback]), fallback);
    assert.equal(instanceForDevice(device, [alpha]), alpha);
    assert.equal(instanceForDevice(device, [alpha, beta]), undefined);
    assert.equal(instanceForDevice(device, []), undefined);
  });
}

test("an explicit name that sanitizes to default still needs a default instance", () => {
  assert.equal(instanceForDevice("emu://...", [alpha]), undefined);
  assert.equal(instanceForDevice("emu://...", [alpha, fallback]), fallback);
});

test("a sanitized name matches the whole stored name", () => {
  const named = { ...alpha, name: "alpha-board" };
  assert.equal(instanceForDevice("emu://alpha / board", [alpha, named]), named);
});

test("an address for a different running instance selects that instance", () => {
  assert.equal(instanceForDevice("emu://beta", [alpha, beta]), beta);
  assert.equal(instanceForDevice("socket://localhost:4322", [alpha, beta]), beta);
});

for (const device of [
  undefined,
  "",
  "emu://beta",
  "emu://alpha-more",
  "emu://alp",
  "emu://ALPHA",
  "socket://localhost:4322",
  "socket://127.0.0.2:4321",
  "socket://[::1]:4321",
  "socket://localhost.example:4321",
  "socket://localhost:4321/",
  "socket://localhost:+4321",
  "socket://localhost:4321?x",
  "/dev/ttyUSB0",
]) {
  test(`${JSON.stringify(device)} does not select alpha`, () => {
    assert.equal(instanceForDevice(device, [alpha]), undefined);
  });
}
