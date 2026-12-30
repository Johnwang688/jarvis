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
let heard = 0;            // when the service last answered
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
// A quiet press says only what went wrong: the page itself shows that it worked.
async function send(body, pressed, out, quiet) {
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
  if (quiet && answer.ok) {
    put(out, "");
    return true;
  }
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

// Time left on a held action, marked in its last minute.
function countdown(card) {
  const given = card.expires;
  const at = typeof given === "number" ? (given > 1e12 ? given : given * 1000) : Date.parse(given);
  const s = Math.round((at - Date.now()) / 1000);
  put(card.time, !at ? "" : s <= 0 ? "Time is up" : `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")} left`);
  card.time.classList.toggle("soon", s < 60);
}

const jobName = (id) => (state.jobs.find((job) => job.id === id) || {}).title || id;
// A job like this has its card under Needs you.
const asking = (job) => !!(job.question || job.state === "needs-you") && !ENDED.has(job.state);

// Stop, with a second press for a job, asked in the card itself.
function stopper(id, out, isJob) {
  const stop = button("Stop", (b) => {
    if (!isJob) return send({ op: "stop", id }, b, out);
    confirm.hidden = false;
    keep.focus();
  });
  const confirm = h("div", "row confirm");
  const close = () => { confirm.hidden = true; stop.focus(); };
  const yes = button("Yes, stop it", async (b) => {
    await send({ op: "stop", id }, b, out);
    close();
  });
  const keep = button("Keep it running", close);
  confirm.append(h("span", "", "Stop this job?"), yes, keep);
  confirm.hidden = true;
  confirm.addEventListener("keydown", (event) => { if (event.key === "Escape") close(); });
  return { stop, confirm, yes, keep };
}

// ---- Needs you ----

const needs = new Map();

function approvalCard(id) {
  const card = h("article", "card");
  const title = h("p", "title");
  const time = h("p", "countdown");
  const out = h("p", "said");
  out.setAttribute("role", "status");
  const open = button("Open approval page", (b) => send({ op: "open", id }, b, out));
  const withdraw = button("Withdraw", (b) => send({ op: "withdraw", id }, b, $("toast")));
  open.className = "main";
  withdraw.className = "quiet";
  const row = h("div", "row");
  row.append(open, withdraw);
  const head = h("div", "row head");
  head.append(h("p", "status", "Held until you decide on the approval page"), time);
  card.append(head, title, row, out);
  card.fill = (item) => {
    put(title, item.summary || "An action is waiting.");
    card.expires = item.expiresAt;
    card.time = time;
    countdown(card);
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
  const status = h("p", "status");
  const { stop, confirm, yes, keep } = stopper(id, out, true);
  const row = h("div", "row");
  row.append(stop, open);
  card.append(title, question, status, reply, row, confirm, out);
  card.fill = (job) => {
    if (job) {
      put(title, job.title);
      put(question, job.question || "Its thread is waiting for you in T3, for an approval or an answer.");
      open.hidden = !job.link;
    } else {
      put(question, "This question is no longer open. What you typed can still be sent.");
    }
    put(status, job && job.stopAsked ? "Stop asked" : "");
    stop.hidden = !job;
    if (!job || job.stopAsked) confirm.hidden = true;
    for (const node of [reply.go, open, yes, keep]) able(node);
    able(stop, !!job && !job.stopAsked);
  };
  return card;
}

function reportCard(id) {
  const card = h("article", "card report");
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
    ...state.jobs.filter(asking).map((job) => ["q" + job.id, questionCard, job.id, job]),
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
  // Finished reports are news, not decisions: they are not counted and don't turn the panel amber.
  const news = nodes.every((node) => node.classList.contains("report"));
  $("needs").classList.toggle("neutral", news);
  put($("needs-h"), news ? "New reports" : "Needs you");
  const count = state.approvals.length + state.jobs.filter(asking).length;
  document.title = count ? `(${count}) Jarvis` : "Jarvis";
}

// ---- Running ----

const work = new Map();

function workCard(id, isJob) {
  const card = h("article");
  const title = h("p", "title");
  const meta = h("p", "meta");
  const status = h("span", "status");
  const info = h("span", "muted");
  meta.append(status, info);
  const last = h("p");
  const out = h("p", "said");
  out.setAttribute("role", "status");
  const steer = button("Steer", () => { form.hidden = false; form.input.focus(); });
  const form = field("Tell it what to change", "Send", (text) => ({ op: "steer", id, text }), out,
    () => { form.hidden = true; steer.focus(); });
  form.hidden = true;
  const { stop, confirm, yes, keep } = stopper(id, out, isJob);
  const open = button("Open in T3", (b) => send({ op: "open", id }, b, out));
  const row = h("div", "row");
  row.append(stop, steer, open);
  card.append(title, meta, last, row, confirm, form, out);
  card.fill = (item) => {
    const ended = ENDED.has(item.state);
    card.className = "card " + item.state;
    put(title, isJob ? item.title : item.text);
    let words = WORDS[item.state] || item.state;
    if (isJob && item.state === "waiting" && item.after) words = `Waiting for “${jobName(item.after)}”`;
    if (item.stopAsked && !ended) words += ". Stop asked";
    put(status, words);
    const where = isJob ? item.project : item.kind === "manager" ? "With the manager" : "On this PC";
    put(info, " · " + [id, where, !ended && item.step, ago(item.at)].filter(Boolean).join(" · "));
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
  let asked = false;
  for (const [item, isJob] of items) {
    if (!work.has(item.id)) work.set(item.id, workCard(item.id, isJob));
    const card = work.get(item.id);
    card.fill(item);
    const here = card.parentElement === $("running");
    // A job that asks is shown under Needs you. Its card here stays while he is in it.
    if (isJob && asking(item) &&
        !(here && (card.contains(document.activeElement) || inUse(card) || card.querySelector("form:not([hidden]), .confirm:not([hidden])")))) {
      asked = true;
      continue;
    }
    const held = here && inUse(card);
    (ENDED.has(item.state) && !held ? finished : running).push(card);
  }
  for (const id of work.keys()) if (!items.some(([item]) => item.id === id)) work.delete(id);
  place($("running"), running);
  place($("finished"), finished.reverse());
  $("idle").hidden = !!running.length;
  put($("idle"), asked ? "Nothing else is running." : "Nothing is running.");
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

const VOICE_ONLY = ["mic", "speaker", "hush", "bar-mic"];
const title = (words) => { put($("state"), words); put($("bar-state"), words); };

function renderVoice() {
  const voice = state.voice;
  const muted = !!(voice.on && voice.micMuted);
  document.body.dataset.voice = voice.state || "off";
  document.body.toggleAttribute("data-muted", muted);
  let words = VOICE[voice.state] || voice.state;
  if (muted) {
    words = ["speaking", "working", "error"].includes(voice.state) ? words + " · mic muted" : "Mic muted. Nothing is heard.";
  }
  title(words);
  put($("note"), [voice.note, voice.on && voice.speakerMuted ? "Speaker muted." : ""].filter(Boolean).join(" "));
  const seeing = state.desktop;
  let sees = "";
  if (seeing.watching && seeing.app) {
    const front = seeing.title || "no title";
    const project = seeing.project && !front.includes(seeing.project) ? ` (${seeing.project})` : "";
    sees = `Sees ${seeing.app}: ${front}${project}`;
  }
  put($("sees"), sees);
  $("sees").title = sees;
  put($("voice"), voice.on ? "Turn voice off" : "Turn voice on");
  for (const id of ["mic", "bar-mic"]) {
    put($(id), voice.micMuted ? "Unmute mic" : "Mute mic");
    $(id).setAttribute("aria-pressed", !!voice.micMuted);
  }
  put($("speaker"), voice.speakerMuted ? "Unmute speaker" : "Mute speaker");
  $("speaker").setAttribute("aria-pressed", !!voice.speakerMuted);
  able($("voice"));
  for (const id of VOICE_ONLY) {
    if (!voice.on && document.activeElement === $(id)) $("voice").focus();
    $(id).hidden = !voice.on;
    able($(id), voice.on);
  }
}

function options(select, values, chosen) {
  if ([...select.options].map((o) => o.value).join() !== values.join()) {
    select.replaceChildren(...values.map((value) => new Option(value, value)));
  }
  if (chosen !== undefined && values.includes(chosen)) select.value = chosen;
}

const capital = (word) => word === "gpt" ? "GPT" : word.charAt(0).toUpperCase() + word.slice(1);
// "claude-opus-5-6" reads as "Claude Opus 5.6".
const modelName = (id) => String(id || "").replace(/(\d)-(?=\d)/g, "$1.").split("-").map(capital).join(" ");

function renderManager() {
  const manager = state.manager;
  const choices = manager.choices || {};
  const picked = dirty.has("manager");
  const provider = picked ? $("provider").value : manager.provider;
  const set = choices[provider] || { models: [], efforts: [] };
  options($("provider"), Object.keys(choices), provider);
  options($("model"), set.models, picked ? $("model").value : manager.model);
  options($("effort"), set.efforts, picked ? $("effort").value : manager.effort);
  put($("manager-state"), manager.state
    ? `${capital(manager.state)}: ${modelName(manager.model)}, ${manager.effort} effort. ${manager.note || ""}` : "");
  able($("manager").querySelector("button"), !!manager.provider);
}

function renderSettings() {
  const settings = state.settings;
  renderManager();
  put($("cloud"), settings.cloudAllowed ? "Turn cloud voice off" : "Allow cloud voice");
  put($("cloud-state"), [settings.cloudAllowed ? "Cloud voice is allowed." : "Cloud voice is off.",
    settings.keySet ? "" : "No OpenAI key yet: run `jarvis v4 voice key` in a terminal.",
    settings.localReady === false ? "Local voice isn't installed." : "",
    state.voice.on && state.voice.engine === "local" ? "Local voice. The models are still in the cloud." : ""].filter(Boolean).join(" "));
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

// Never while disconnected: that would put old news back as if it were live.
function render() {
  if (!state || !online) return;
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
  const old = problem && state
    ? ` Showing what was last received at ${new Date(heard).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hourCycle: "h23" })}.`
    : "";
  $("banner").hidden = !problem;
  put($("banner"), problem ? problem + old : "");
  document.body.classList.toggle("offline", !!problem);
  if (!yes) {
    for (const node of document.querySelectorAll("button")) node.disabled = true;
    for (const id of VOICE_ONLY) $(id).hidden = false;
    title(problem ? "Not connected" : "Connecting…");
    put($("note"), "");
    put($("sees"), "");
    document.body.dataset.voice = "off";
    document.body.removeAttribute("data-muted");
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
      if (reply.status === 204) {
        heard = Date.now();
        continue;
      }
      if (!reply.ok) throw new Error();
      const next = await reply.json();
      if (mine !== run) return;
      if (next.boot !== boot) startFresh();
      ({ boot, rev } = next);
      state = next;
      heard = Date.now();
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

function press(id, body, out = "top-said") {
  $(id).addEventListener("click", () => send(body(), $(id), $(out), true));
}
press("voice", () => ({ op: "voice", on: !state.voice.on }));
press("mic", () => ({ op: "mute", mic: !state.voice.micMuted }));
press("bar-mic", () => ({ op: "mute", mic: !state.voice.micMuted }), "toast");
press("speaker", () => ({ op: "mute", speaker: !state.voice.speakerMuted }));
press("hush", () => ({ op: "hush" }));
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

// The short bar takes over once the header has scrolled away.
new IntersectionObserver(([entry]) => { $("bar").hidden = entry.isIntersecting; }).observe($("top"));

// Settings sits with the other panels on a wide window and after the conversation on a narrow one, so the
// keyboard order matches what he sees.
const wide = matchMedia("(min-width: 860px) and (min-height: 440px)");
function arrange() {
  const panel = $("settings");
  const active = document.activeElement;
  (wide.matches ? $("side") : $("side").parentElement).append(panel);
  if (panel.contains(active)) active.focus({ preventScroll: true });
}
wide.addEventListener("change", arrange);
arrange();

// Time left and "min ago" move without news from the service.
setInterval(() => {
  for (const node of needs.values()) if (node.time) countdown(node);
}, 1000);
setInterval(render, 30000);
addEventListener("hashchange", () => { if (location.hash.startsWith("#k=")) begin(); });
begin();
