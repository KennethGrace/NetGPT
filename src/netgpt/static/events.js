"use strict";

// What is going on in the network, as NetGPT finds it in what it polls (the engine's
// /api/v1/events): a port down or flapping, busy, or counting errors, a cable losing
// packets, an adjacency lost, a device unreachable or restarted. These are the events
// the model reads first in list_devices, so the viewer can check what it says. Each
// event going on is marked on the map where it is (map.js: a warning beside its
// device's name, and the link at its port drawn in the warning color) and counted on
// the map's Devices button. The devices' card (devices.js) opens with them, and with
// what was over in the last 15 minutes; choosing one selects where it is, and a device's
// or link's inspector says each of its events with the readings that showed them. They
// are read again every poll. Device data reaches the page only as text.

// When an event began and ended, in words, on the viewer's clock, and which events are
// still told. Pure, so tests/page checks them.
const netwhen = (() => {
  // An event over longer ago than this isn't told: as list_devices keeps them (RECENT_CHANGES).
  const RECENT = 15 * 60;

  function ago(seconds) {
    // How long ago, as people say it, to the nearest minute, hour, or day: as the model reads it (history.ago).
    if (seconds < 60) return "less than a minute ago";
    for (const [name, size, below] of [["minute", 60, 120], ["hour", 3600, 48], ["day", 86400, Infinity]]) {
      const count = Math.round(seconds / size);
      if (count < below) return `${count} ${name}${count === 1 ? "" : "s"} ago`;
    }
    return "";
  }

  function clock(seconds, now, locale = undefined, timeZone = undefined) {
    // A moment on the viewer's clock: the time alone on today's date, the date too on any other.
    const moment = new Date(seconds * 1000);
    const time = { hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23", timeZone };
    const day = (date) => date.toLocaleDateString(locale, { timeZone });
    if (day(moment) === day(new Date(now * 1000))) return moment.toLocaleTimeString(locale, time);
    return moment.toLocaleString(locale, { day: "numeric", month: "short", year: "numeric", ...time });
  }

  const told = (event, now) => event.ended == null || now - event.ended <= RECENT;

  function order(events, now) {
    // What is told, as the model reads it: each event going on, the earliest begun first, then each over lately, the
    // latest over last.
    const going = events.filter((event) => event.ended == null).sort((a, b) => a.began - b.began);
    const over = events
      .filter((event) => event.ended != null && told(event, now))
      .sort((a, b) => a.ended - b.ended || a.began - b.began);
    return [...going, ...over];
  }

  function when(event, now, locale = undefined, timeZone = undefined) {
    // When it began and ended, in a sentence.
    const at = (seconds) => clock(seconds, now, locale, timeZone);
    const began = event.earliest == null
      ? `began before ${at(event.began)}, the earliest reading NetGPT looked at`
      : `began ${ago(now - event.began)}, between ${at(event.earliest)} and ${at(event.began)}`;
    if (event.ended == null) return `Going on, ${began}.`;
    if (event.kind === "restarted") {
      // A restart is over when it is seen: when it happened is all there is to say.
      const happened = began.replace(/^began /, "");
      return `${happened[0].toUpperCase()}${happened.slice(1)}.`;
    }
    return `Ended ${ago(now - event.ended)}, by ${at(event.ended)} (it ${began}).`;
  }

  return { RECENT, ago, clock, order, told, when };
})();

const netevents = (() => {
  const button = document.getElementById("map-devices");
  const card = document.getElementById("devices-card");
  const inspector = document.getElementById("map-inspector");
  // How far back to look: every event the poller's readings reach (400 polls at most), as list_devices does.
  const WINDOW = 24 * 60;
  let told = null; // the events going on and over lately, in order; null where NetGPT doesn't poll, or before the first read
  let polling = true;
  let asked = 0;
  let selected = null;

  const flag = document.createElement("span");
  flag.className = "flag";
  button.append(flag);

  function html(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined) element.textContent = text;
    return element;
  }

  const now = () => Date.now() / 1000;
  const going = () => (told || []).filter((event) => event.ended == null);
  // Now's events, so a view of the network as it was isn't marked with them.
  const past = () => netmap.view()?.at != null;

  async function read() {
    asked = Date.now();
    let body;
    try {
      const response = await fetch(`api/v1/events?minutes=${WINDOW}`);
      if (response.status === 404) {
        // NetGPT isn't polling: nothing is known to be going on, now or later.
        polling = false;
        told = null;
        show();
        return;
      }
      if (!response.ok) return;
      body = await response.json();
    } catch {
      return; // Keep what was last read; the next try may get through.
    }
    told = netwhen.order(body.events, now());
    show();
  }

  function show() {
    // Mark what goes on on the map, count it on the button, and say it again wherever it is said.
    const count = going().length;
    flag.textContent = count ? `⚠ ${count}` : "";
    button.setAttribute("aria-label", count ? `Devices: ${count} going on` : "Devices");
    netmap.events(going());
    const section = card.querySelector(".events");
    if (section) section.replaceWith(list());
    const panel = inspector.querySelector(".events");
    if (panel) panel.replaceWith(lines(selected));
  }

  function said(event) {
    // The event in a sentence, its names marked so they thread to the map, with a warning while it goes on.
    const sentence = html("p", "says");
    if (event.ended == null) sentence.append(html("span", "flag", "⚠ "));
    sentence.append(`${event.says}.`);
    netthreads.mark(sentence);
    return sentence;
  }

  function list() {
    // The devices' card's opening: what goes on, then what was over lately, or that nothing goes on.
    const section = html("div", "events");
    if (!told) return section;
    const moment = now();
    const count = going().length;
    section.append(html("span", "eyebrow", count ? "Going on" : "Nothing going on"));
    for (const event of told) {
      const entry = html("div", event.ended == null ? "event going" : "event over");
      entry.append(said(event), html("p", "when", netwhen.when(event, moment)));
      entry.addEventListener("click", (clicked) => {
        // Choosing an event selects where it is on the map, as its device's mention would.
        if (clicked.target.closest(".mention")) return;
        const [where] = netmap.involved(event);
        if (where) netmap.select(where);
        else entry.querySelector(".mention")?.click();
      });
      section.append(entry);
    }
    return section;
  }

  function lines(id) {
    // The inspector's account of a device's or link's events, each with the readings that showed it.
    const panel = html("div", "events");
    if (!told || !id || past()) return panel;
    const moment = now();
    for (const event of told) {
      if (!netmap.involved(event).includes(id)) continue;
      panel.append(said(event), html("p", "when", netwhen.when(event, moment)));
      if (!event.evidence.length) continue;
      const details = html("details", "evidence");
      details.append(html("summary", "", `Readings (${event.evidence.length})`));
      const readings = html("ul");
      for (const line of event.evidence) readings.append(html("li", "", line));
      details.append(readings);
      panel.append(details);
    }
    return panel;
  }

  netmap.on("select", (id) => {
    selected = id;
  });
  netmap.on("inspect", (id, panel) => {
    selected = id;
    panel.append(lines(id));
  });

  // Read again every poll, while there is a map to mark.
  setInterval(() => {
    if (polling && netmap.view() && Date.now() - asked >= netmap.every() * 1000) read();
  }, 5000);

  return { read, section: list };
})();
