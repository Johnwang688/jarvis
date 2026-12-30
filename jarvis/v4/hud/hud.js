// The page shows the service's state and sends it commands. All words arrive as data and are only ever set as text.
// Elements are kept and updated, never rebuilt, so an update can't take his words, his focus or his place.
"use strict";

const $ = (id) => document.getElementById(id);
const on = (node, event, run) => node.addEventListener(event, run);
const focused = () => document.activeElement;
const OPEN_AGAIN = "Open this window again with `jarvis v4 hud`.";
const WORDS = {
  waiting: "Waiting", starting: "Starting", running: "Running", "needs-you": "Needs you", finished: "Finished",
  failed: "Failed", stopped: "Stopped", unknown: "Not known if it started", working: "Working",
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
let count = 0;            // decisions waiting for him
let inView = true;        // whether he can see them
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
  on(node, "click", () => press(node));
  return node;
}

const put = (node, text) => { if (node.textContent !== text) node.textContent = text; };
const able = (node, yes = true) => { node.disabled = !online || !yes || node.dataset.busy === "1"; };

// Good news clears by itself; what went wrong stays until the next action there.
function tell(out, message = "", bad = false) {
  put(out, message);
  out.classList.toggle("bad", bad);
  clearTimeout(out.timer);
  if (!bad) out.timer = setTimeout(() => put(out, ""), 8000);
}

// For a screen reader only. A line of its own each time, so several at once, or the same words twice, are all said.
function say(words) {
  const line = h("p", "", words);
  $("announce").append(line);
  setTimeout(() => line.remove(), 10000);
}

// Where the focus goes when `node` is taken away: the heading of its part, never another card's button.
const homeOf = (node) =>
  node.closest(".bar") ? $("state") : (node.closest(".pane") || document.body).querySelector("h1, h2, summary");

function settle(node, home) {
  const now = focused();
  if (node === document.body || node.dataset.busy || (now !== node && now !== document.body)) return;
  const usable = node.isConnected && node.checkVisibility() && !node.disabled;
  if (usable && now === node) return;
  (usable ? node : home.checkVisibility() ? home : $("words")).focus({ preventScroll: true });
}

function keeping(change) {
  const active = focused();
  const home = homeOf(active);
  change();
  settle(active, home);
}

// One request per press: the button stays off until the answer is in. `done` runs once Jarvis has taken it.
// quiet: say only what went wrong. leaves: success takes the card away, so the good news goes to the header.
async function send(body, pressed, out, { quiet, leaves, done } = {}) {
  if (!online || pressed.dataset.busy) return;
  const held = focused() === pressed;
  const home = homeOf(pressed);
  tell(out);
  tell($("toast"));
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
    answer = { ok: false, message: "No answer from Jarvis. Check the list before trying again." };
  }
  delete pressed.dataset.busy;
  able(pressed);
  if (answer.ok && done) done();
  render();
  if (held) settle(pressed, home);
  if (quiet && answer.ok) return;
  const gone = (leaves && answer.ok) || !out.isConnected || !out.parentElement.checkVisibility();
  tell(gone ? $("toast") : out, answer.message || (answer.ok ? "Done." : "That didn't work."), !answer.ok);
}

// A card is named by its title, and so is every button in it.
// Its `fill` shows a row, with every button on that shouldn't be off.
function newCard(name, kind = "title") {
  const card = h("article", "card");
  card.heading = h("p", kind);
  card.heading.id = "title-" + name;
  card.setAttribute("aria-labelledby", card.heading.id);
  card.out = h("p", "said");
  card.out.role = "status";
  card.fit = (nodes, fill) => {
    card.append(...nodes, card.out);
    const buttons = card.querySelectorAll("button");
    for (const node of buttons) node.setAttribute("aria-describedby", card.heading.id);
    card.fill = (item) => {
      for (const node of buttons) able(node);
      fill(item);
    };
  };
  return card;
}

function row(...nodes) {
  const node = h("div", "row");
  node.append(...nodes);
  return node;
}

// Close a part of a card. The focus goes back to what opened it, unless he has gone elsewhere.
function shut(part, opener) {
  const active = focused();
  const had = part.contains(active) || active === document.body;
  part.hidden = true;
  if (had) opener.focus();
}

// Enter sends and Escape leaves. The words stay until Jarvis has taken them.
function sends(form, input, out, body, close) {
  on(form, "submit", (event) => {
    event.preventDefault();
    const sent = input.value;
    if (!sent.trim()) return input.focus();
    if (form.hold && form.hold()) return;
    send({ ...body, text: sent.trim() }, form.querySelector("button"), out, { leaves: form.leaves, done: () => {
      if (input.value !== sent) return;
      input.value = "";
      if (close) close();
    } });
  });
  on(form, "keydown", (event) => {
    if (event.key !== "Escape") return;
    if (close) close();
    else input.blur();
  });
}

// A field in a card, for words to that job or task.
function field(card, id, label, action, close) {
  const form = h("form", "row");
  const input = Object.assign(h("input"), { maxLength: 4000, autocomplete: "off", placeholder: label, ariaLabel: label });
  form.append(input, h("button", "main", action));
  form.input = input;
  sends(form, input, card.out, { op: "steer", id }, close);
  return form;
}

// While he is using something in this card it mustn't move or vanish.
function inUse(node) {
  const active = focused();
  return (node.contains(active) && active.tagName === "INPUT") ||
    [...node.querySelectorAll("form:not([hidden]) input")].some((input) => input.value);
}

// Put these nodes in the box in order, keeping the focus where it was.
function place(box, nodes) {
  const active = focused();
  for (const node of [...box.children]) if (!nodes.includes(node)) node.remove();
  nodes.forEach((node, i) => { if (box.children[i] !== node) box.insertBefore(node, box.children[i] || null); });
  if (active.isConnected && focused() !== active) active.focus({ preventScroll: true });
}

function ago(at) {
  const s = Math.max(0, Date.now() / 1000 - at);
  if (!at) return "";
  if (s < 60) return "just now";
  return s < 3600 ? `${Math.floor(s / 60)} min ago` : `${Math.floor(s / 3600)} h ago`;
}

// Seconds left on a held action (its end is in seconds or a date), or NaN.
const left = ({ expiresAt: at }) => Math.round(((at < 1e12 ? at : new Date(at) / 1000) || NaN) - Date.now() / 1000);
const held = () => state.approvals.filter((a) => !(left(a) <= 0));

// Marked and said once in its last minute, and no way on after that.
function countdown(card) {
  const s = left(card.item);
  const over = s <= 0;
  put(card.time, s > 0 ? `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")} left` : "");
  put(card.status, over ? "Expired" : "Held until you decide on the approval page");
  card.time.classList.toggle("soon", s < 60);
  able(card.open, !over);
  if (card.left >= 60 && s < 60 && !over) say("Less than a minute left to decide: " + card.heading.textContent);
  card.left = s;
}

const jobName = (id) => (state.jobs.find((job) => job.id === id) || {}).title || id;
// A job like this has its card under Needs you.
const asking = (job) => !!(job.question || job.state === "needs-you") && !ENDED.has(job.state);

const opener = (card, id, text) => button(text, (b) => send({ op: "open", id }, b, card.out));

// Stop, with a second press for a job, asked in the card itself.
function stopper(card, id, isJob) {
  const stop = button("Stop", (b) => {
    if (!isJob) return send({ op: "stop", id }, b, card.out);
    put(ask, `Stop “${card.heading.textContent}”?`);
    confirm.hidden = false;
    keep.focus();
  });
  const ask = h("span");
  const close = () => shut(confirm, stop);
  const yes = button("Yes, stop it", async (b) => {
    await send({ op: "stop", id }, b, card.out);
    close();
  });
  const keep = button("Keep it running", close);
  const confirm = row(ask, yes, keep);
  confirm.classList.add("confirm");
  confirm.hidden = true;
  on(confirm, "keydown", (event) => { if (event.key === "Escape") close(); });
  return { stop, confirm };
}

// ---- Needs you ----

const needs = new Map();

function approvalCard(id, name) {
  const card = newCard(name);
  const withdraw = button("Withdraw", (b) => send({ op: "withdraw", id }, b, card.out, { leaves: true }));
  card.open = opener(card, id, "Open approval page");
  card.open.className = "main";
  withdraw.className = "quiet";
  card.status = h("p", "status");
  card.time = h("p", "countdown");
  const head = row(card.status, card.time);
  head.classList.add("head");
  card.fit([head, card.heading, row(card.open, withdraw)], (item) => {
    put(card.heading, item.summary || "An action is waiting.");
    card.item = item;
    countdown(card);
  });
  return card;
}

const questionOf = (job) => job.question || "Its thread is waiting for you in T3, for an approval or an answer.";

function questionCard(id, name) {
  const card = newCard(name);
  const where = h("p", "muted");
  const question = h("p");
  const status = h("p", "status");
  status.role = "status";
  const reply = field(card, id, "Your reply", "Reply");
  reply.leaves = true;
  const open = opener(card, id, "Open in T3");
  const { stop, confirm } = stopper(card, id, true);
  // He typed an answer and the question became another one: the next press only points that out.
  let changed = false;
  let note = "";
  reply.hold = () => {
    if (!changed) return false;
    changed = false;
    put(status, note = "The question changed. Press Reply again to send this answer.");
    return true;
  };
  card.box = reply.input;
  card.fit([card.heading, where, question, status, reply, row(stop, open), confirm], (job) => {
    if (!job && reply.lastChild.dataset.busy) return;      // it closed because of the reply that is on its way
    if (!card.box.value.trim()) {
      changed = false;
      note = "";
    }
    if (job) {
      const words = questionOf(job);
      if (question.textContent && card.asked !== words && card.box.value.trim()) {
        changed = true;
        note = "The question changed.";
      }
      card.asked = words;
      put(card.heading, job.title);
      put(where, [id, job.project].filter(Boolean).join(" · "));
      put(question, words);
      open.hidden = !job.link;
    } else put(question, "This question is no longer open. What you typed can still be sent.");
    put(status, job && job.stopAsked ? "Stop asked" : note);
    stop.hidden = !job;
    if (!job || job.stopAsked) confirm.hidden = true;
    able(stop, !!job && !job.stopAsked);
  });
  return card;
}

function reportCard(id, name) {
  const card = newCard(name, "status");
  card.classList.add("report");
  const text = h("p");
  const read = button("Mark as read", (b) => send({ op: "read", id }, b, card.out, { leaves: true }));
  card.fit([card.heading, text, row(read)], (report) => {
    put(card.heading, `${report.job ? "Report: " + jobName(report.job) : "Report"}, ${ago(report.at)}`);
    put(text, report.text);
  });
  return card;
}

function renderNeeds() {
  const wanted = [
    ...state.approvals.map((a) => ["a" + a.id, approvalCard, a.id, a]),
    ...state.jobs.filter(asking).map((job) => ["q" + job.id, questionCard, job.id, job]),
    ...state.reports.filter((r) => !r.heard).map((r) => ["r" + r.id, reportCard, r.id, r]),
  ];
  const nodes = wanted.map(([name, make, id, item]) => {
    if (!needs.has(name)) needs.set(name, make(id, name));
    needs.get(name).fill(item);
    return needs.get(name);
  });
  for (const [name, node] of needs) {
    if (nodes.includes(node)) continue;
    if (node.box && node.box.value.trim()) {
      node.fill(null);
      nodes.push(node);
    } else needs.delete(name);
  }
  place($("needs-list"), nodes);
  const panel = $("needs");
  if (nodes.length && panel.hidden) {
    inView = true;            // until the observer has looked again
    looking.unobserve(panel);
    looking.observe(panel);
  }
  panel.hidden = !nodes.length;
  tally();
}

// Reports and what has expired are no decisions: not counted, and no amber.
function tally() {
  count = held().length + state.jobs.filter(asking).length;
  $("needs").classList.toggle("neutral", !count);
  put($("needs-h"), count ? "Needs you" : state.reports.some((r) => !r.heard) ? "New reports" : "Nothing needs you");
  document.title = count ? `(${count}) Jarvis` : "Jarvis";
  point();
}

// The way back to Needs you while it is out of sight.
function point() {
  for (const id of ["want", "bar-want"]) {
    put($(id), count === 1 ? "1 needs you" : `${count} need you`);
    $(id).hidden = !online || !count || inView;
  }
}

// ---- Running ----

const work = new Map();

function workCard(id, isJob) {
  const card = newCard("w" + id);
  const meta = h("p", "meta");
  const status = h("span", "status");
  const info = h("span", "muted");
  meta.append(status, info);
  const last = h("p");
  const steer = button("Steer", () => { form.hidden = false; form.input.focus(); });
  const form = field(card, id, "Tell it what to change", "Send", () => shut(form, steer));
  form.hidden = true;
  const { stop, confirm } = stopper(card, id, isJob);
  const open = opener(card, id, "Open in T3");
  card.fit([card.heading, meta, last, row(stop, steer, open), confirm, form], (item) => {
    const ended = ENDED.has(item.state);
    card.className = "card " + item.state;
    put(card.heading, isJob ? item.title : item.text);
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
    able(stop, !item.stopAsked);
  });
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
    const used = here && (card.contains(focused()) || card.querySelector(":is(form, .confirm):not([hidden])"));
    if (isJob && asking(item) && !used) {
      asked = true;
      continue;
    }
    // What went well at the desk is in the conversation already.
    if (!ENDED.has(item.state) || (here && inUse(card))) running.push(card);
    else if (item.kind !== "desk" || item.state !== "done") finished.push(card);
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
const NOTHING = h("p", "muted", "Nothing said yet.");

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
    const his = line.who === "jarvis";
    node.className = `line${his ? " jarvis" : ""}${line.final ? "" : " partial"}`;
    const who = his ? "Jarvis" : line.via === "typed" ? "You, typed" : "You";
    put(node.firstChild, line.final ? who : who + (his ? ", speaking" : ", still talking"));
    put(node.lastChild, line.text);
    return node;
  });
  for (const [id, node] of lines) if (!nodes.includes(node)) lines.delete(id);
  if (!nodes.length) nodes.push(NOTHING);
  place(box, nodes);
  if (following) box.scrollTop = box.scrollHeight;
}

// ---- Top bar and settings ----

const FIELDS = ["voiceId", "voiceDescription", "usdLimit"];
const VOICE_ONLY = ["mic", "speaker", "hush", "bar-mic"];
const headline = (words) => { put($("state"), words); put($("bar-state"), words); };

function renderVoice() {
  const voice = state.voice;
  const muted = !!(voice.on && voice.micMuted);
  document.body.dataset.voice = voice.state || "off";
  document.body.toggleAttribute("data-muted", muted);
  let words = VOICE[voice.state] || voice.state;
  const doing = ["speaking", "working", "error"].includes(voice.state);
  if (muted) words = doing ? words + " · mic muted" : "Mic muted. Nothing is heard.";
  headline(words);
  put($("note"), [voice.note, voice.on && voice.speakerMuted ? "Speaker muted." : ""].filter(Boolean).join(" "));
  const { watching, app, project, title } = state.desktop;
  const where = project && !(title || "").includes(project) ? ` (${project})` : "";
  const sees = watching && app ? `Sees ${app}: ${title || "no title"}${where}` : "";
  put($("sees"), sees);
  $("sees").title = sees;
  put($("voice"), voice.on ? "Turn voice off" : "Turn voice on");
  $("voice").classList.toggle("main", !voice.on);
  able($("voice"));
  for (const id of ["mic", "bar-mic", "speaker"]) {
    const [what, off] = id === "speaker" ? [id, voice.speakerMuted] : ["mic", voice.micMuted];
    put($(id), `${off ? "Unmute" : "Mute"} ${what}`);
    $(id).toggleAttribute("data-muted", !!off);
  }
  for (const id of VOICE_ONLY) {
    $(id).hidden = !voice.on;
    able($(id), voice.on && (id !== "hush" || voice.state === "speaking"));
  }
}

const capital = (word) => word === "gpt" ? "GPT" : word.charAt(0).toUpperCase() + word.slice(1);
// "claude-opus-5-6" reads as "Claude Opus 5.6".
const modelName = (id) => String(id || "").replace(/(\d)-(?=\d)/g, "$1.").split("-").map(capital).join(" ");
const providerName = (id) => id === "claude" ? "Claude Code" : capital(id);

function options(select, values, chosen, name = String) {
  if ([...select.options].map((o) => o.value).join() !== values.join()) {
    select.replaceChildren(...values.map((value) => new Option(name(value), value)));
  }
  if (chosen !== undefined && values.includes(chosen)) select.value = chosen;
}

function renderManager() {
  const manager = state.manager;
  const choices = manager.choices || {};
  const picked = dirty.has("manager");
  const provider = picked ? $("provider").value : manager.provider;
  const set = choices[provider] || { models: [], efforts: [] };
  options($("provider"), Object.keys(choices), provider, providerName);
  options($("model"), set.models, picked ? $("model").value : manager.model, modelName);
  options($("effort"), set.efforts, picked ? $("effort").value : manager.effort);
  put($("manager-state"), manager.state
    ? `${capital(manager.state)}: ${modelName(manager.model)}, ${manager.effort} effort. ${manager.note || ""}` : "");
  able($("manager").querySelector("button"), !!manager.provider);
}

function renderSettings() {
  const { settings, voice } = state;
  renderManager();
  put($("cloud"), settings.cloudAllowed ? "Turn cloud voice off" : "Allow cloud voice");
  put($("cloud-state"), [settings.cloudAllowed ? "Cloud voice is allowed." : "Cloud voice is off.",
    settings.keySet ? "" : "No OpenAI key yet: run `jarvis v4 voice key` in a terminal.",
    settings.localReady === false ? "Local voice isn't installed." : "",
    voice.on && voice.engine === "local" ? "Your voice is processed on this PC. The words still go to cloud models." : "",
  ].filter(Boolean).join(" "));
  able($("cloud"), "cloudAllowed" in settings);
  for (const id of FIELDS) {
    if (!dirty.has(id) && focused() !== $(id)) $(id).value = settings[id] ?? "";
  }
  const usd = (amount) => "$" + (amount || 0).toFixed(2);
  const minutes = Math.round((voice.secondsToday || 0) / 60);
  put($("spend"), `Today: ${usd(voice.usdToday)} of ${usd(settings.usdLimit)}, ${minutes} min of audio.`);
  able($("voice-form").querySelector("button"), "usdLimit" in settings);
}

// Says what is new since the last look: nothing the first time, and not what he hears Jarvis say.
function announce() {
  const { voice } = state;
  const muted = !!(voice.on && voice.micMuted);
  const wasOn = seen && seen.has("on-true");
  const now = new Map([
    ["on-" + !!voice.on, voice.on ? "Voice is on." : `${VOICE.off} ${voice.note || ""}`],
    ["mic-" + muted, muted ? "Mic muted." : voice.on && wasOn && "Mic unmuted."],
    voice.state === "error" ? ["e" + voice.note, `${VOICE.error}. ${voice.note || ""}`] : ["fine", ""],
    ...held().map((a) => ["a" + a.id, "Jarvis needs your approval: " + a.summary]),
    ...state.jobs.filter(asking).map((j) => ["q" + j.id + j.question, `Question about ${j.title}: ${questionOf(j)}`]),
    ...state.reports.filter((r) => !r.heard).map((r) => ["r" + r.id, "New report: " + r.text]),
    ...state.transcript.filter((l) => l.final && l.who === "jarvis")
      .map((l) => ["l" + l.id, (l.via !== "voice" || voice.speakerMuted) && "Jarvis: " + l.text]),
  ]);
  if (seen) for (const [name, words] of now) if (words && !seen.has(name)) say(words);
  seen = new Set(now.keys());
}

// Never while disconnected: that would put old news back as if it were live.
function render() {
  if (!state || !online) return;
  keeping(() => {
    renderVoice();
    renderNeeds();
    renderWork();
    renderLines();
    renderSettings();
    able($("composer").querySelector("button"));
  });
  announce();
}

// ---- Connection ----

function connected(yes, problem) {
  online = yes;
  const old = state ? ` Showing what was last received at ${new Date(heard).toTimeString().slice(0, 5)}.` : "";
  $("banner").hidden = !problem;
  put($("banner"), problem ? problem + old : "");
  document.body.classList.toggle("offline", !!problem);
  if (!yes) {
    keeping(() => {
      for (const node of document.querySelectorAll("button:not(#type, .want)")) node.disabled = true;
      for (const id of VOICE_ONLY) $(id).hidden = false;
      point();
    });
    headline(problem ? "Not connected" : "Connecting…");
    put($("note"), "");
    put($("sees"), "");
    document.body.dataset.voice = "off";
    document.body.removeAttribute("data-muted");
  }
}

// Another service, with other jobs. What he was typing to an old one moves to the message box.
function startFresh() {
  const boxes = [...document.querySelectorAll("article form:not([hidden]) input")].filter((box) => box.value.trim());
  const typed = boxes.map((box) => box.value.trim()).join(" ");
  const typing = boxes.includes(focused());
  state = seen = null;
  for (const map of [needs, work, lines]) map.clear();
  for (const id of ["needs-list", "running", "finished", "lines"]) $(id).replaceChildren();
  dirty.clear();
  if (!typed) return;
  const free = !$("words").value.trim();
  if (free) $("words").value = typed;
  if (typing) $("words").focus();
  tell($("toast"), `Jarvis restarted. Your unsent text ${free ? "is in the message box." : `was: “${typed}”`}`, !free);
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
  on($(id), "click", () => send(body(), $(id), $(out), { quiet: true }));
}
press("voice", () => ({ op: "voice", on: !state.voice.on }));
const flipMic = () => ({ op: "mute", mic: !state.voice.micMuted });
press("mic", flipMic);
press("bar-mic", flipMic, "toast");
press("speaker", () => ({ op: "mute", speaker: !state.voice.speakerMuted }));
press("hush", () => ({ op: "hush" }));
on($("cloud"), "click", ({ target }) =>
  send({ op: "settings", cloudAllowed: !state.settings.cloudAllowed }, target, target.nextElementSibling));

sends($("composer"), $("words"), $("words-said"), { op: "say" });

const submit = (form, body, done) => send(body, form.querySelector("button"), form.querySelector(".said"), { done });

on($("manager"), "change", () => { dirty.add("manager"); if (state) renderManager(); });
on($("manager"), "submit", (event) => {
  event.preventDefault();
  const body = { op: "manager", provider: $("provider").value, model: $("model").value, effort: $("effort").value };
  submit(event.target, body, () => dirty.delete("manager"));
});

on($("voice-form"), "input", (event) => dirty.add(event.target.id));
on($("voice-form"), "submit", (event) => {
  event.preventDefault();
  const form = event.target;
  const body = { op: "settings" };
  for (const id of FIELDS) {
    if (dirty.has(id)) body[id] = id === "usdLimit" ? Number($(id).value) : $(id).value.trim();
  }
  if (Object.keys(body).length === 1) return tell(form.querySelector(".said"), "Nothing was changed.");
  submit(form, body, () => { for (const id of Object.keys(body)) dirty.delete(id); });
});

// The short bar takes over once the header has scrolled away.
new IntersectionObserver(([entry]) => keeping(() => { $("bar").hidden = entry.isIntersecting; })).observe($("top"));
on($("type"), "click", () => $("words").focus());

// Under the short bar is out of sight too.
const looking = new IntersectionObserver((entries) => {
  inView = entries[entries.length - 1].isIntersecting;
  keeping(point);
}, { rootMargin: "-44px 0px 0px" });
looking.observe($("needs"));
for (const id of ["want", "bar-want"]) {
  on($(id), "click", () => {
    $("needs").scrollIntoView();
    $("needs-h").focus({ preventScroll: true });
  });
}

on($("settings"), "toggle", (event) => { if (event.target.open) event.target.scrollIntoView(); });

// The keyboard order matches what he sees. Wide: conversation, then the panels and settings beside it. Narrow:
// panels, conversation, settings. The conversation itself never moves, so it keeps its place.
const wide = matchMedia("(min-width: 860px) and (min-height: 440px)");
function arrange() {
  const active = focused();
  const side = $("side");
  if (wide.matches) {
    side.append($("settings"));
    side.parentElement.append(side);
  } else {
    side.parentElement.prepend(side);
    side.parentElement.append($("settings"));
  }
  if (focused() !== active) active.focus();
}
on(wide, "change", arrange);
arrange();

// Time left and "min ago" move without news from the service.
setInterval(() => {
  if (online) keeping(() => {
    for (const node of needs.values()) if (node.time) countdown(node);
    tally();
  });
}, 1000);
setInterval(render, 30000);
addEventListener("hashchange", () => { if (location.hash.startsWith("#k=")) begin(); });
begin();
