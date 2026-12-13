// Tests for the devices' card (src/netgpt/static/devices.js): how long a device has
// been up, and since when, in words. Run by tests/test_page.py, with Node's own test
// runner: node --test tests/page/devices_test.js
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

function uptime() {
  // The script as the page loads it, beside stand-ins for the page it wires itself into.
  const source = fs.readFileSync(path.join(__dirname, "../../src/netgpt/static/devices.js"), "utf8");
  const element = () => ({ addEventListener() {}, setAttribute() {}, classList: { toggle() {} }, style: { setProperty() {} } });
  const context = vm.createContext({
    document: { getElementById: element, addEventListener() {} },
    netmap: { on() {}, select() {}, reaim() {} },
    netthreads: { listen() {}, mark() {} },
    netregistry: { tone: () => 0 },
  });
  vm.runInContext(`${source}\nthis.netuptime = netuptime;`, context);
  return context.netuptime;
}

test("an uptime is said in the largest unit that says it", () => {
  const { words } = uptime();
  assert.equal(words(30), "under a minute");
  assert.equal(words(90), "1 minute");
  assert.equal(words(40 * 60), "40 minutes");
  assert.equal(words(119 * 60), "119 minutes");
  assert.equal(words(17 * 3600 + 40 * 60), "17 hours");
  assert.equal(words(47 * 3600), "47 hours");
  assert.equal(words(186 * 86400 + 7 * 3600), "186 days");
});

test("the table says it short", () => {
  const { words } = uptime();
  assert.deepEqual([30, 40 * 60, 17 * 3600, 186 * 86400].map((seconds) => words(seconds, true)), ["<1 min", "40 min", "17 h", "186 d"]);
});

test("an uptime the device didn't give is said as nothing", () => {
  const { words } = uptime();
  assert.deepEqual([null, undefined, -5, Number.NaN, "17"].map((seconds) => words(seconds)), ["", "", "", "", ""]);
});

test("when a device started is told on the viewer's clock", () => {
  const { since } = uptime();
  assert.equal(since("2026-12-12T06:21:19Z", "en-US", "UTC"), "Dec 12, 2026, 6:21 AM");
  assert.equal(since("2026-12-12T06:21:19Z", "en-US", "America/Los_Angeles"), "Dec 11, 2026, 10:21 PM");
  assert.equal(since("not a time"), "");
});
