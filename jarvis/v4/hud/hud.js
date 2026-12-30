// The page shows the service's state and sends it commands. All words arrive as data and are only ever set as text.
// Elements are kept and updated, never rebuilt, so an update can't take what he is typing, his focus or his place.
"use strict";

const $ = (id) => document.getElementById(id);
const OPEN_AGAIN = "Open this window again with `jarvis v4 hud`.";
const WORDS = {
  waiting: "Waiting", starting: "Starting", running: "Running", "needs-you": "Needs you", finished: "Finished",
  failed: "Failed", stopped: "Stopped", unknown: "Unknown. Looking for its thread", working: "Working",
  approval: "Needs your approval", done: "Done",
};
const ENDED = new Set(["finished", "failed", "stopped", "done"]);
const VOICE = {
  off: "Voice is off. Nothing is listening.", starting: "Starting voice…", ready: "Ready to listen",
  listening: "Listening", working: "Working", speaking: "Speaking", error: "Voice has a problem",
};

let key = "";
let state = null;
let online = false;
let rev = -1;
let boot = "";
let run = 0;              // a new key starts a new polling run; the old one stops
let seen = null;          // what was already announced
const dirty = new Set();  // settings fields he changed and hasn't saved

function h(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function button(text, press) {
  const node = h("button", "", text);
  node.type = "button";
  if (press) node.addEventListener("click", () => press(node));
  return node;
}

const put = (node, text) => { if (node.textContent !== text) node.textContent = text; };
const able = (node, yes = true) => { node.disabled = !online || !yes || node.dataset.busy === "1"; };

function tell(out, message, bad) {
  put(out, message || "");
  out.classList.toggle("bad", !!bad);
  clearTimeout(out.timer);
  out.timer = setTimeout(() => put(out, ""), 8000);
}

// One request per press: the button stays off until the answer is in.
async function send(body, pressed, out) {
  if (!online || pressed.dataset.busy === "1") return false;
  const focused = document.activeElement === pressed;
  pressed.dataset.busy = "1";
  pressed.disabled = true;
  let answer;
  try {
    const reply = await fetch("/api/do", {
      method: "POST",
      headers: { Authorization: "Bearer " + key, "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(70000),
    });
    answer = await reply.json();
  } catch {
    answer = { ok: false, message: "That didn't reach Jarvis. Check the list before trying again." };
  }
  delete pressed.dataset.busy;
  able(pressed);
  render();
  if (focused && document.activeElement === document.body) pressed.focus({ preventScroll: true });
  const gone = !out.isConnected || !out.parentElement.checkVisibility();
  tell(gone ? $("toast") : out, answer.message || (answer.ok ? "Done." : "That didn't work."), !answer.ok);
  return answer.ok;
}

// A field with its send button. Enter sends; the words stay until Jarvis has taken them.
function field(label, action, body, out, close) {
  const form = h("form", "row");
  const input = h("input");
  input.type = "text";
  input.maxLength = 4000;
  input.autocomplete = "off";
  input.placeholder = label;
  input.setAttribute("aria-label", label);
  const go = h("button", "main", action);
  form.append(input, go);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const sent = input.value;
    if (!sent.trim()) return input.focus();
    if (await send(body(sent.trim()), go, out) && input.value === sent) {
      input.value = "";
      if (close) close();
    }
  });
  form.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    if (close) close();
    else input.blur();
  });
  form.input = input;
  form.go = go;
  return form;
}

// True while he is using something in this card, so it mustn't move or vanish.
function inUse(node) {
  const active = document.activeElement;
  return (node.contains(active) && active.tagName === "INPUT") ||
    [...node.querySelectorAll("form:not([hidden]) input")].some((input) => input.value);
}

// Put these nodes in the box in this order, keeping the focus where it was.
function place(box, nodes) {
  const active = document.activeElement;
  for (const node of [...box.children]) if (!nodes.includes(node)) node.remove();
  nodes.forEach((node, i) => { if (box.children[i] !== node) box.insertBefore(node, box.children[i] || null); });
  if (active && active.isConnected && document.activeElement !== active) active.focus({ preventScroll: true });
}

function ago(at) {
  const s = Math.max(0, Date.now() / 1000 - at);
  if (!at) return "";
  if (s < 60) return "just now";
  return s < 3600 ? `${Math.floor(s / 60)} min ago` : `${Math.floor(s / 3600)} h ago`;
}

function left(expires) {
  const at = typeof expires === "number" ? (expires > 1e12 ? expires : expires * 1000) : Date.parse(expires);
  if (!at) return "";
  const s = Math.round((at - Date.now()) / 1000);
  return s <= 0 ? "Time is up" : `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")} left`;
}

const jobName = (id) => (state.jobs.find((job) => job.id === id) || {}).title || id;

// ---- Needs you ----

const needs = new Map();

function approvalCard(id) {
  const card = h("article", "card");
  const title = h("p", "title");
  const time = h("p", "muted");
  const out = h("p", "said");
  out.setAttribute("role", "status");
  const open = button("Open approval page", (b) => send({ op: "open", id }, b, out));
  const withdraw = button("Withdraw", (b) => send({ op: "withdraw", id }, b, $("toast")));
  const row = h("div", "row");
  row.append(open, withdraw);
  card.append(h("p", "status", "Held until you decide on the approval page"), title, time, row, out);
  card.fill = (item) => {
    put(title, item.summary || "An action is waiting.");
    card.expires = item.expiresAt;
    card.time = time;
    put(time, left(item.expiresAt));
    able(open);
    able(withdraw);
  };
  return card;
}

function questionCard(id) {
  const card = h("article", "card");
  const title = h("p", "title");
  const question = h("p");
  const out = h("p", "said");
  out.setAttribute("role", "status");
  const reply = field("Your reply", "Reply", (text) => ({ op: "steer", id, text }), out);
  const open = button("Open in T3", (b) => send({ op: "open", id }, b, out));
  const row = h("div", "row");
  row.append(open);
  card.append(title, question, reply, row, out);
  card.fill = (job) => {
    if (job) {
      put(title, job.title);
      put(question, job.question || "Its thread is waiting for you in T3, for an approval or an answer.");
      open.hidden = !job.link;
    } else {
      put(question, "This question is no longer open. What you typed can still be sent.");
    }
    able(reply.go);
    able(open);
  };
  return card;
}

function reportCard(id) {
  const card = h("article", "card");
  const title = h("p", "status");
  const text = h("p");
  const read = button("Mark as read", (b) => send({ op: "read", id }, b, $("toast")));
  const row = h("div", "row");
  row.append(read);
  card.append(title, text, row);
  card.fill = (report) => {
    put(title, `${report.job ? "Report: " + jobName(report.job) : "Report"}, ${ago(report.at)}`);
    put(text, report.text);
    able(read);
  };
  return card;
}

function renderNeeds() {
  const wanted = [
    ...state.approvals.map((a) => ["a" + a.id, approvalCard, a.id, a]),
    ...state.jobs.filter((job) => job.question || job.state === "needs-you").filter((job) => !ENDED.has(job.state))
      .map((job) => ["q" + job.id, questionCard, job.id, job]),
    ...state.reports.filter((r) => !r.heard).map((r) => ["r" + r.id, reportCard, r.id, r]),
  ];
  const nodes = wanted.map(([name, make, id, item]) => {
    if (!needs.has(name)) needs.set(name, make(id));
    needs.get(name).fill(item);
    return needs.get(name);
  });
  for (const [name, node] of needs) {
    if (nodes.includes(node)) continue;
    if (name[0] === "q" && inUse(node)) {
      node.fill(null);
      nodes.push(node);
    } else needs.delete(name);
  }
  place($("needs-list"), nodes);
  $("needs").hidden = !nodes.length;
  document.title = nodes.length ? `(${nodes.length}) Jarvis` : "Jarvis";
}

// ---- Running ----

const work = new Map();

function workCard(id, isJob) {
  const card = h("article");
  const title = h("p", "title");
  const status = h("p", "status");
  const info = h("p", "muted");
  const last = h("p");
  const out = h("p", "said");
  out.setAttribute("role", "status");
  const steer = button("Steer", () => { form.hidden = false; form.input.focus(); });
  const form = field("Tell it what to change", "Send", (text) => ({ op: "steer", id, text }), out,
    () => { form.hidden = true; steer.focus(); });
  form.hidden = true;
  const stop = button("Stop", (b) => {
    if (!isJob) return send({ op: "stop", id }, b, out);
    confirm.hidden = false;
    keep.focus();
  });
  const confirm = h("div", "row");
  const yes = button("Yes, stop it", async (b) => {
    await send({ op: "stop", id }, b, out);
    close();
  });
  const close = () => { confirm.hidden = true; stop.focus(); };
  const keep = button("Keep it running", close);
  confirm.append(h("span", "", "Stop this job?"), yes, keep);
  confirm.hidden = true;
  confirm.addEventListener("keydown", (event) => { if (event.key === "Escape") close(); });
  const open = button("Open in T3", (b) => send({ op: "open", id }, b, out));
  const row = h("div", "row");
  row.append(stop, steer, open);
  card.append(title, status, info, last, row, confirm, form, out);
  card.fill = (item) => {
    const ended = ENDED.has(item.state);
    card.className = "card " + item.state;
    put(title, isJob ? item.title : item.text);
    let words = WORDS[item.state] || item.state;
    if (isJob && item.state === "waiting" && item.after) words = `Waiting for “${jobName(item.after)}”`;
    if (item.stopAsked && !ended) words += ". Stop asked";
    put(status, words);
    const where = isJob ? item.project : item.kind === "manager" ? "With the manager" : "On this PC";
    put(info, [id, where, !ended && item.step, ago(item.at)].filter(Boolean).join(" · "));
    put(last, (isJob && item.last) || "");
    open.hidden = !(isJob && item.link);
    stop.hidden = steer.hidden = ended;
    if (ended || item.stopAsked) confirm.hidden = true;
    if (ended && !inUse(card)) form.hidden = true;
    for (const node of [steer, form.go, yes, keep, open]) able(node);
    able(stop, !item.stopAsked);
  };
  return card;
}

function renderWork() {
  // A manager task is over once its job exists; both are listed while they run.
  const items = [...state.jobs.map((job) => [job, true]), ...state.tasks.map((task) => [task, false])];
  const running = [];
  const finished = [];
  for (const [item, isJob] of items) {
    if (!work.has(item.id)) work.set(item.id, workCard(item.id, isJob));
    const card = work.get(item.id);
    card.fill(item);
    const held = card.parentElement === $("running") && inUse(card);
    (ENDED.has(item.state) && !held ? finished : running).push(card);
  }
  for (const id of work.keys()) if (!items.some(([item]) => item.id === id)) work.delete(id);
  place($("running"), running);
  place($("finished"), finished.reverse());
  $("idle").hidden = !!running.length;
  $("done").hidden = !finished.length;
  put($("done-h"), `Finished (${finished.length})`);
}

// ---- Conversation ----

const lines = new Map();

function renderLines() {
  const box = $("lines");
  const following = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  const nodes = state.transcript.map((line) => {
    if (!lines.has(line.id)) {
      const node = h("div");
      node.append(h("b"), h("p"));
      lines.set(line.id, node);
    }
    const node = lines.get(line.id);
    node.className = `line ${line.who === "jarvis" ? "jarvis" : "you"}${line.final ? "" : " partial"}`;
    const who = line.who === "jarvis" ? "Jarvis" : line.via === "typed" ? "You, typed" : "You";
    put(node.firstChild, line.final ? who : who + (line.who === "jarvis" ? ", speaking" : ", still hearing"));
    put(node.lastChild, line.text);
    return node;
  });
  for (const [id, node] of lines) if (!nodes.includes(node)) lines.delete(id);
  if (!nodes.length) nodes.push(renderLines.empty || (renderLines.empty = h("p", "muted", "Nothing said yet.")));
  place(box, nodes);
  if (following) box.scrollTop = box.scrollHeight;
}

// ---- Top bar and settings ----

function renderVoice() {
  const voice = state.voice;
  document.body.dataset.voice = voice.state || "off";
  let words = VOICE[voice.state] || voice.state;
  if (voice.on && voice.micMuted) words = "Mic muted. Nothing is heard.";
  put($("state"), words);
  put($("note"), [voice.note, voice.on && voice.engine === "local" ? "Local voice. The models are still in the cloud." : "",
    voice.on && voice.speakerMuted ? "Speaker muted." : ""].filter(Boolean).join(" "));
  const seeing = state.desktop;
  put($("sees"), seeing.watching && seeing.app
    ? `Sees ${seeing.app}: ${seeing.title || "no title"}${seeing.project ? ` (${seeing.project})` : ""}` : "");
  put($("voice"), voice.on ? "Turn voice off" : "Turn voice on");
  put($("mic"), voice.micMuted ? "Unmute mic" : "Mute mic");
  put($("speaker"), voice.speakerMuted ? "Unmute speaker" : "Mute speaker");
  $("mic").setAttribute("aria-pressed", !!voice.micMuted);
  $("speaker").setAttribute("aria-pressed", !!voice.speakerMuted);
  able($("voice"));
  for (const id of ["mic", "speaker", "hush"]) able($(id), voice.on);
}

function options(select, values, chosen) {
  if ([...select.options].map((o) => o.value).join() !== values.join()) {
    select.replaceChildren(...values.map((value) => new Option(value, value)));
  }
  if (chosen !== undefined && values.includes(chosen)) select.value = chosen;
}

function renderManager() {
  const manager = state.manager;
  const choices = manager.choices || {};
  const picked = dirty.has("manager");
  const provider = picked ? $("provider").value : manager.provider;
  const set = choices[provider] || { models: [], efforts: [] };
  options($("provider"), Object.keys(choices), provider);
  options($("model"), set.models, picked ? $("model").value : manager.model);
  options($("effort"), set.efforts, picked ? $("effort").value : manager.effort);
  put($("manager-state"), manager.state ? `Now ${manager.provider}, ${manager.model}, ${manager.effort}: ${manager.state}. ${manager.note || ""}` : "");
  able($("manager").querySelector("button"), !!manager.provider);
}

function renderSettings() {
  const settings = state.settings;
  renderManager();
  put($("cloud"), settings.cloudAllowed ? "Turn cloud voice off" : "Allow cloud voice");
  put($("cloud-state"), [settings.cloudAllowed ? "Cloud voice is allowed." : "Cloud voice is off.",
    settings.keySet ? "" : "No OpenAI key yet: run `jarvis v4 voice key` in a terminal.",
    settings.localReady === false ? "Local voice isn't installed." : ""].filter(Boolean).join(" "));
  able($("cloud"), "cloudAllowed" in settings);
  for (const id of ["voiceId", "voiceDescription", "usdLimit"]) {
    if (!dirty.has(id) && document.activeElement !== $(id)) $(id).value = settings[id] ?? "";
  }
  const minutes = Math.round((state.voice.secondsToday || 0) / 60);
  put($("spend"), `Today: $${Number(state.voice.usdToday || 0).toFixed(2)} of $${Number(settings.usdLimit || 0).toFixed(2)}, ${minutes} min of audio.`);
  able($("voice-form").querySelector("button"), "usdLimit" in settings);
}

function announce() {
  const now = new Map([
    ...state.reports.filter((r) => !r.heard).map((r) => ["r" + r.id, "New report: " + r.text]),
    ...state.approvals.map((a) => ["a" + a.id, "Jarvis needs your approval: " + a.summary]),
    ...state.jobs.filter((j) => j.question).map((j) => ["q" + j.id + j.question, "Question: " + j.question]),
    ...state.transcript.filter((l) => l.final && l.who === "jarvis").map((l) => ["l" + l.id, "Jarvis: " + l.text]),
  ]);
  if (seen) {
    const fresh = [...now].filter(([name]) => !seen.has(name)).map(([, words]) => words);
    if (fresh.length) put($("announce"), fresh.join(" "));
  }
  seen = new Set(now.keys());
}

function render() {
  if (!state) return;
  renderVoice();
  renderNeeds();
  renderWork();
  renderLines();
  renderSettings();
  able($("composer").querySelector("button"));
}

// ---- Connection ----

function connected(yes, problem) {
  online = yes;
  $("banner").hidden = !problem;
  put($("banner"), problem || "");
  if (!yes) {
    for (const node of document.querySelectorAll("button")) node.disabled = true;
    put($("state"), problem ? "Not connected" : "Connecting…");
    document.body.dataset.voice = "off";
  }
}

function startFresh() {
  state = seen = null;
  for (const map of [needs, work, lines]) map.clear();
  for (const id of ["needs-list", "running", "finished", "lines"]) $(id).replaceChildren();
  dirty.clear();
}

async function poll(mine) {
  while (mine === run) {
    try {
      const reply = await fetch(`/api/state?rev=${rev}&boot=${boot}`, {
        headers: { Authorization: "Bearer " + key }, signal: AbortSignal.timeout(30000),
      });
      if (mine !== run) return;
      if (reply.status === 401 || reply.status === 403) return connected(false, OPEN_AGAIN);
      if (reply.status === 204) continue;
      if (!reply.ok) throw new Error();
      const next = await reply.json();
      if (mine !== run) return;
      if (next.boot !== boot) startFresh();
      ({ boot, rev } = next);
      state = next;
      connected(true);
      render();
    } catch {
      if (mine !== run) return;
      connected(false, "Jarvis isn't running. This page reconnects by itself.");
      rev = -1;
      await new Promise((done) => setTimeout(done, 1500));
    }
  }
}

function begin() {
  const given = location.hash.match(/^#k=(.+)$/);
  if (given) {
    sessionStorage.setItem("jarvis-key", given[1]);
    history.replaceState(null, "", location.pathname);
  }
  key = sessionStorage.getItem("jarvis-key") || "";
  rev = -1;
  run += 1;
  connected(false, key ? "" : OPEN_AGAIN);
  if (key) poll(run);
}

$("voice").addEventListener("click", () => send({ op: "voice", on: !state.voice.on }, $("voice"), $("top-said")));
$("mic").addEventListener("click", () => send({ op: "mute", mic: !state.voice.micMuted }, $("mic"), $("top-said")));
$("speaker").addEventListener("click", () => send({ op: "mute", speaker: !state.voice.speakerMuted }, $("speaker"), $("top-said")));
$("hush").addEventListener("click", () => send({ op: "hush" }, $("hush"), $("top-said")));
$("cloud").addEventListener("click", () =>
  send({ op: "settings", cloudAllowed: !state.settings.cloudAllowed }, $("cloud"), $("cloud").nextElementSibling));

$("composer").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = $("words");
  const sent = input.value;
  if (!sent.trim()) return input.focus();
  const go = event.target.querySelector("button");
  if (await send({ op: "say", text: sent.trim() }, go, $("words-said")) && input.value === sent) input.value = "";
});
$("words").addEventListener("keydown", (event) => { if (event.key === "Escape") event.target.blur(); });

$("manager").addEventListener("change", () => { dirty.add("manager"); if (state) renderManager(); });
$("manager").addEventListener("submit", async (event) => {
  event.preventDefault();
  const body = { op: "manager", provider: $("provider").value, model: $("model").value, effort: $("effort").value };
  const form = event.target;
  if (await send(body, form.querySelector("button"), form.querySelector(".said"))) {
    dirty.delete("manager");
    render();
  }
});

$("voice-form").addEventListener("input", (event) => dirty.add(event.target.id));
$("voice-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target;
  const body = { op: "settings" };
  for (const id of ["voiceId", "voiceDescription", "usdLimit"]) {
    if (dirty.has(id)) body[id] = id === "usdLimit" ? Number($(id).value) : $(id).value.trim();
  }
  if (Object.keys(body).length === 1) return tell(form.querySelector(".said"), "Nothing was changed.");
  if (await send(body, form.querySelector("button"), form.querySelector(".said"))) {
    for (const id of Object.keys(body)) dirty.delete(id);
    render();
  }
});

// Time left and "min ago" move without news from the service.
setInterval(() => {
  for (const node of needs.values()) if (node.time) put(node.time, left(node.expires));
}, 1000);
setInterval(render, 30000);
addEventListener("hashchange", () => { if (location.hash.startsWith("#k=")) begin(); });
begin();
