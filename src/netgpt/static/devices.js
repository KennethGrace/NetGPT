"use strict";

// The devices: what each device in the inventory says about itself (its hardware, its
// software, and how long it has been up), as NetGPT last read it, from the engine's
// API (/api/v1/devices). They are on an index card on the table, opened from the
// map's controls, in the inspector's place: the card and the inspector take turns,
// and the camera fits the drawing beside whichever is open. Each device's name is a
// mention (threads.js), so pointing at it runs a thread to the device on the map, and
// choosing a row selects the device, whose inspector says the same facts and leads
// back to the list. A device NetGPT couldn't read says why. Where NetGPT polls, the
// card opens with what is going on in the network (events.js), as the model's list of
// the devices does. Device data reaches the page only as text.

// How long a device has been up, and since when, in words. Pure, so tests/page checks them.
const netuptime = (() => {
  const MINUTE = 60;
  const HOUR = 60 * MINUTE;
  const DAY = 24 * HOUR;

  function words(seconds, short = false) {
    // In the largest unit that says it: 40 minutes, 17 hours, 186 days (40 min, 17 h, 186 d in the table).
    if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) return "";
    const [unit, size, abbreviation] = seconds >= 2 * DAY ? ["day", DAY, "d"] : seconds >= 2 * HOUR ? ["hour", HOUR, "h"] : ["minute", MINUTE, "min"];
    const count = Math.floor(seconds / size);
    if (count < 1) return short ? "<1 min" : "under a minute";
    if (short) return `${count} ${abbreviation}`;
    return `${count} ${unit}${count === 1 ? "" : "s"}`;
  }

  function since(iso, locale = undefined, timeZone = undefined) {
    // When it started, on the viewer's clock (or the time zone given, for the tests).
    const moment = new Date(iso);
    if (Number.isNaN(moment.getTime())) return "";
    return moment.toLocaleString(locale, { dateStyle: "medium", timeStyle: "short", timeZone });
  }

  return { words, since };
})();

const netdevices = (() => {
  const card = document.getElementById("devices-card");
  const button = document.getElementById("map-devices");
  const stage = document.getElementById("stage");
  // /api/v1/devices's latest answer: {events, items, errors, changes}. The card's events are events.js's, read as
  // records, so they can be placed on the map.
  let listed = null;
  let reading = null;

  function html(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined) element.textContent = text;
    return element;
  }

  async function read() {
    // The devices as the engine last read them. Without an answer, the map offers no card.
    const asked = (reading = fetch("api/v1/devices")
      .then((response) => (response.ok ? response.json() : null))
      .catch(() => null));
    const answer = await asked;
    if (reading !== asked) return;
    listed = answer && Array.isArray(answer.items) ? answer : null;
    button.hidden = !listed;
    if (!card.hidden) render();
  }

  function software(system) {
    return [system.os, system.version].filter(Boolean).join(" ");
  }

  function render() {
    card.replaceChildren();
    const head = html("div", "head");
    const close = html("button", "close", "×");
    close.type = "button";
    close.setAttribute("aria-label", "Close");
    close.addEventListener("click", () => {
      show(false);
      button.focus();
    });
    const count = listed ? listed.items.length : 0;
    head.append(html("h3", "", "Devices"), html("span", "eyebrow", count === 1 ? "1 device" : `${count} devices`), close);
    card.append(head, netevents.section());
    if (!listed) {
      card.append(html("p", "hint", "Reading the devices…"));
      return;
    }
    // The card's top edge: the devices' tones, in inventory order, as the map wears them.
    const tones = listed.items.map((device) => netregistry.tone(device.name));
    const step = 100 / Math.max(tones.length, 1);
    const stops = tones.map((tone, index) => `var(--tone-${tone}) ${(index * step).toFixed(2)}% ${((index + 1) * step).toFixed(2)}%`);
    card.style.setProperty("--edge", `linear-gradient(90deg, ${stops.join(", ") || "var(--ink) 0 100%"})`);

    const why = new Map(listed.errors.map((error) => [error.device, error.error]));
    const table = html("table");
    const columns = html("tr");
    for (const [label, className] of [["Device", ""], ["Model · software", ""], ["Up", "up"]]) {
      const cell = html("th", className, label);
      cell.scope = "col";
      columns.append(cell);
    }
    const heading = html("thead");
    heading.append(columns);
    const body = html("tbody");
    for (const device of listed.items) {
      const row = html("tr", `tone-${netregistry.tone(device.name)}`);
      row.dataset.id = device.name;
      const name = html("td", "device");
      const label = html("span", "name", device.name);
      // Its role and address may wrap between them, never inside the address.
      const where = html("span", "sub", device.role ? `${device.role} · ` : "");
      where.append(html("span", "address", device.host));
      name.append(label, where);
      row.append(name);
      const system = device.system;
      if (system) {
        // The model on a line of its own, never broken at a hyphen; the software under it, the version wrapping.
        const what = html("td", "what");
        what.append(html("span", "model", system.model || "—"));
        const runs = html("span", "sub", system.os || "");
        if (system.version) runs.append(" ", html("span", "version", system.version));
        if (runs.textContent) what.append(runs);
        row.append(what);
        const up = html("td", "up", netuptime.words(system.uptime_seconds, true) || "—");
        if (system.booted) up.title = `Up since ${netuptime.since(system.booted)}`;
        row.append(up);
      } else {
        const failed = html("td", "failed", why.get(device.name) || "NetGPT hasn't read it yet.");
        failed.colSpan = 2;
        row.append(failed);
      }
      body.append(row);
    }
    table.append(heading, body);
    card.append(table);
    for (const label of table.querySelectorAll(".name")) netthreads.mark(label);
    // What changed lately in what the devices say about themselves: a restart, a new version.
    for (const line of listed.changes || []) {
      const said = html("p", "remark", line);
      card.append(said);
      netthreads.mark(said);
    }
  }

  function show(open) {
    if (open) {
      netmap.select(null); // The card takes the inspector's place.
      render();
      read();
    }
    card.hidden = !open;
    // On a narrow screen the card covers the map's foot, where its legend is.
    stage.classList.toggle("devices-open", open);
    button.setAttribute("aria-expanded", String(open));
    netmap.reaim();
    if (open) card.querySelector(".close").focus();
  }

  button.addEventListener("click", () => show(card.hidden));
  netthreads.listen(card);
  card.addEventListener("click", (event) => {
    // A row chooses its device as its name's mention does, which draws a layer that has it if the map doesn't.
    const row = event.target.closest("tr[data-id]");
    if (!row || event.target.closest(".mention")) return;
    row.querySelector(".mention")?.click();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !card.hidden) {
      show(false);
      button.focus();
    }
  });
  // Selecting something on the map puts the card away for its inspector.
  netmap.on("select", (id) => {
    if (id && !card.hidden) show(false);
  });
  // A device's inspector says what the device says about itself, and leads back to the list.
  netmap.on("inspect", (id, panel) => {
    const device = listed && listed.items.find((candidate) => candidate.name === id);
    if (!device) return;
    const system = device.system;
    if (system) {
      const what = [system.model, software(system)].filter(Boolean).join(" · ");
      if (what) panel.append(html("p", "kind", what));
      const up = netuptime.words(system.uptime_seconds);
      if (up) panel.append(html("p", "kind", system.booted ? `Up ${up}, since ${netuptime.since(system.booted)}` : `Up ${up}`));
      if (system.hostname && system.hostname !== device.name) panel.append(html("p", "kind", `Calls itself ${system.hostname}`));
      if (system.serial) panel.append(html("p", "kind", `Serial ${system.serial}`));
    }
    const back = html("p", "devices-back");
    const all = html("button", "", "All devices");
    all.type = "button";
    all.addEventListener("click", () => show(true));
    back.append(all);
    panel.append(back);
  });

  return { read, show };
})();
