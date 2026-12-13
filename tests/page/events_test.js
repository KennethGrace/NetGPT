// Tests for what is going on (src/netgpt/static/events.js): which events are told, in
// what order, and when each began and ended, in words. Run by tests/test_page.py, with
// Node's own test runner: node --test tests/page/events_test.js
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

function when() {
  // The script as the page loads it, beside stand-ins for the page it wires itself into.
  const source = fs.readFileSync(path.join(__dirname, "../../src/netgpt/static/events.js"), "utf8");
  const element = () => ({ append() {}, setAttribute() {}, querySelector: () => null, addEventListener() {} });
  const context = vm.createContext({
    document: { getElementById: element, createElement: element },
    netmap: { on() {}, view: () => null, every: () => 30, events() {}, involved: () => [] },
    netthreads: { mark() {} },
    setInterval() {},
    Date,
  });
  vm.runInContext(`${source}\nthis.netwhen = netwhen;`, context);
  return context.netwhen;
}

// 18:40:00 UTC on 2026-12-13, and moments before it, in seconds since the epoch.
const NOW = Date.UTC(2026, 11, 13, 18, 40, 0) / 1000;
const at = (time) => {
  const [hours, minutes, seconds] = time.split(":").map(Number);
  return Date.UTC(2026, 11, 13, hours, minutes, seconds) / 1000;
};
const event = (kind, earliest, began, ended = null) => ({
  kind, earliest: earliest && at(earliest), began: at(began), ended: ended && at(ended), says: kind, evidence: [],
});

test("how long ago is said as the model reads it, to the nearest minute, hour, or day", () => {
  const { ago } = when();
  assert.deepEqual([30, 90, 150, 119 * 60, 3 * 3600, 47 * 3600, 3 * 86400].map(ago), [
    "less than a minute ago", "2 minutes ago", "3 minutes ago", "119 minutes ago", "3 hours ago", "47 hours ago", "3 days ago",
  ]);
});

test("a moment is the time alone today, and the date too on another day", () => {
  const { clock } = when();
  assert.equal(clock(at("18:37:25"), NOW, "en-GB", "UTC"), "18:37:25");
  assert.equal(clock(at("18:37:25") - 86400, NOW, "en-GB", "UTC"), "12 Dec 2026, 18:37:25");
  // On the viewer's clock, not UTC's.
  assert.equal(clock(at("18:37:25"), NOW, "en-GB", "America/Los_Angeles"), "10:37:25");
});

test("what goes on is told, the earliest begun first, then what was over in the last 15 minutes, the latest over last", () => {
  const { order } = when();
  const events = [
    event("adjacency_down", "18:37:25", "18:37:55"),
    event("errors", null, "18:20:00"),
    event("loss", "18:30:24", "18:30:54", "18:36:54"),
    event("port_down", "18:10:00", "18:10:30", "18:24:59"), // over more than 15 minutes ago
    event("restarted", "18:32:50", "18:33:20", "18:33:20"),
  ];
  assert.deepEqual(Array.from(order(events, NOW), (told) => told.kind), ["errors", "adjacency_down", "restarted", "loss"]);
});

test("when an event began and ended is said as the model reads it, on the viewer's clock", () => {
  const { when: words } = when();
  const say = (told) => words(told, NOW, "en-GB", "UTC");
  assert.equal(say(event("adjacency_down", "18:37:25", "18:37:55")), "Going on, began 2 minutes ago, between 18:37:25 and 18:37:55.");
  assert.equal(say(event("errors", null, "18:20:00")), "Going on, began before 18:20:00, the earliest reading NetGPT looked at.");
  assert.equal(
    say(event("loss", "18:30:24", "18:30:54", "18:36:54")),
    "Ended 3 minutes ago, by 18:36:54 (it began 9 minutes ago, between 18:30:24 and 18:30:54).",
  );
  // A restart is over when it is seen.
  assert.equal(say(event("restarted", "18:32:50", "18:33:20", "18:33:20")), "7 minutes ago, between 18:32:50 and 18:33:20.");
});
