// Acceptance tests for HUD rework F3: the Work view's thread list, detail and reply box (plan P3, P4).
// Written by the lead before the build. The implementer may not edit this file.
// Contract (F2 + this card): WorkView({ work, filter, onFilterChange }) renders
//   - rows [data-thread-id="<id>"] (clickable) grouped under headings "Needs you", "Running", "Done";
//   - the selected thread's detail in [data-detail]; message roles "You" / "Thread";
// Amended for the centre split (2026-12-09, owner): nothing opens until a row is
// clicked, and the detail is App's ThreadPanel (WorkHarness wires the two here).
//   - "T3 is asking (n)" when pending_requests > 0;
//   - a reply box textarea[name="reply"] and a "Send" button, absent for drive threads.
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkHarness } from "./workHarness";
import type { WorkResult } from "../src/components/work/workApi";
import { resetReplies } from "../src/components/work/replyStore";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const now = Date.now() / 1000;
const thread = (id: string, extra: object) => ({ thread_id: id, project: "demo", title: `Thread ${id}`, status: "running", waiting_on_owner: false, started_at: now - 600, updated_at: now - 60, ...extra });
const WORK: WorkResult = { projects: [{ name: "demo" }], threads: [
  thread("run-1", {}),
  thread("wait-1", { status: "completed", waiting_on_owner: true, title: "Fix cron retry backoff" }),
  thread("done-1", { status: "completed" }),
  thread("fail-1", { status: "failed" }),
  thread("mail-1", { status: "waiting", waiting_on_owner: true, message: true }),
] };
const detail = (id: string, extra: object = {}) => ({
  thread_id: id, status: "completed", waiting_on_owner: true, pending_requests: 0, provider: "codex", model: "fixture-model",
  run_count: 3, settled_at: now - 30, branch: "jarvis/fixture", started_at: now - 600, title: `Thread ${id}`, project: "demo",
  drive: false, messages: [{ role: "user", text: "Please add backoff." }, { role: "assistant", text: "Done. <img src=x onerror=alert(1)>" }],
  ...extra,
});

let root: Root; let box: HTMLElement;
let shows: string[]; let sends: { thread_id: string; text: string }[];
let showAnswer: (id: string) => Response; let sendAnswer: () => Response;
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

beforeEach(() => {
  vi.useFakeTimers();
  shows = []; sends = [];
  showAnswer = (id) => json(detail(id));
  sendAnswer = () => json({ status: "queued" });
  try { sessionStorage.clear(); } catch { /* ignore */ }
  resetReplies(); // drafts live for the page; each test is a fresh page
  vi.spyOn(document, "hidden", "get").mockReturnValue(false);
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input instanceof Request ? input.url : input);
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    if (url === "/v3/owner/work/show") { shows.push(body.thread_id); return showAnswer(body.thread_id); }
    if (url === "/v3/owner/work/send") { sends.push(body); return sendAnswer(); }
    return json({ error: "not in this fixture" }, 503);
  }));
  box = document.createElement("div"); document.body.append(box);
});
afterEach(() => { act(() => root.unmount()); box.remove(); vi.restoreAllMocks(); vi.useRealTimers(); vi.unstubAllGlobals(); });

const settle = async () => { for (let i = 0; i < 5; i++) await act(async () => { await vi.advanceTimersByTimeAsync(0); }); };
async function mount(filter: "all" | "needs-you" = "all", work: WorkResult | undefined = WORK) {
  root = createRoot(box);
  await act(async () => { root.render(createElement(WorkHarness, { work, filter })); });
  await settle();
}
const row = (id: string) => box.querySelector<HTMLElement>(`[data-thread-id="${id}"]`);
const detailPane = () => box.querySelector<HTMLElement>("[data-detail]");
const click = async (el: HTMLElement) => { await act(async () => { el.click(); }); await settle(); };
const openThread = (id: string) => click(row(id)!);
const reply = () => box.querySelector<HTMLTextAreaElement>('textarea[name="reply"]');
const sendButton = () => [...box.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent?.trim() === "Send");
async function type(text: string) {
  const area = reply()!;
  await act(async () => {
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
    setter.call(area, text);
    area.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

describe("Work list", () => {
  it("groups threads and leaves message threads out", async () => {
    await mount();
    const text = box.textContent ?? "";
    for (const heading of ["Needs you", "Running", "Done"]) expect(text).toContain(heading);
    for (const id of ["run-1", "wait-1", "done-1", "fail-1"]) expect(row(id)).not.toBeNull();
    expect(row("mail-1")).toBeNull();
  });

  it("shows only waiting threads under the needs-you filter", async () => {
    await mount("needs-you");
    expect(row("wait-1")).not.toBeNull();
    expect(row("run-1")).toBeNull();
    expect(row("done-1")).toBeNull();
  });

  it("opens no thread until a row is clicked, then loads its detail", async () => {
    await mount();
    expect(shows).toEqual([]);
    expect(detailPane()).toBeNull();
    await openThread("wait-1");
    expect(shows[0]).toBe("wait-1");
    expect(detailPane()?.textContent).toContain("Thread wait-1");
    expect(row("wait-1")!.getAttribute("aria-pressed")).toBe("true");
  });

  it("closes the opened thread from its close button", async () => {
    await mount();
    await openThread("wait-1");
    await click(detailPane()!.querySelector<HTMLElement>('button[aria-label="Close thread"]')!);
    expect(detailPane()).toBeNull();
    expect(row("wait-1")!.getAttribute("aria-pressed")).toBe("false");
  });

  it("says when T3 threads cannot be reached", async () => {
    await mount("all", "unreachable");
    expect(box.textContent).toMatch(/not reachable/i);
  });
});

describe("Thread detail", () => {
  it("shows the facts and the latest messages as plain text", async () => {
    await mount();
    await openThread("wait-1");
    const pane = detailPane()!;
    for (const fact of ["demo", "jarvis/fixture", "fixture-model", "3"]) expect(pane.textContent).toContain(fact);
    expect(pane.textContent).toContain("You");
    expect(pane.textContent).toContain("Thread");
    expect(pane.textContent).toContain("Please add backoff.");
    expect(pane.textContent).toContain("<img src=x onerror=alert(1)>");
    expect(pane.querySelector("img")).toBeNull();
  });

  it("names T3's own pending requests", async () => {
    showAnswer = (id) => json(detail(id, { pending_requests: 2 }));
    await mount();
    await openThread("wait-1");
    expect(detailPane()?.textContent).toContain("T3 is asking (2)");
  });

  it("switches threads on click and polls only the selected one", async () => {
    await mount();
    await openThread("wait-1");
    await click(row("run-1")!);
    expect(shows.at(-1)).toBe("run-1");
    expect(detailPane()?.textContent).toContain("Thread run-1");
    shows = [];
    await act(async () => { await vi.advanceTimersByTimeAsync(5_100); });
    await settle();
    expect(shows.length).toBeGreaterThanOrEqual(1);
    expect(new Set(shows)).toEqual(new Set(["run-1"]));
  });

  it("stops polling while the window is hidden", async () => {
    await mount();
    await openThread("wait-1");
    vi.spyOn(document, "hidden", "get").mockReturnValue(true);
    document.dispatchEvent(new Event("visibilitychange"));
    shows = [];
    await act(async () => { await vi.advanceTimersByTimeAsync(20_000); });
    expect(shows).toEqual([]);
  });

});

describe("Reply box", () => {
  it("sends the typed text straight to the thread and confirms", async () => {
    await mount();
    await openThread("wait-1");
    await type("Reset after three in a row.");
    await click(sendButton()!);
    expect(sends).toEqual([{ thread_id: "wait-1", text: "Reset after three in a row." }]);
    expect(reply()!.value).toBe("");
    expect(detailPane()?.textContent).toMatch(/sent/i);
  });

  it("sends on Enter and keeps Shift+Enter for a new line", async () => {
    await mount();
    await openThread("wait-1");
    await type("line one");
    await act(async () => { reply()!.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", shiftKey: true, bubbles: true })); });
    expect(sends).toEqual([]);
    await act(async () => { reply()!.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true })); });
    await settle();
    expect(sends.map((s) => s.text)).toEqual(["line one"]);
  });

  it("keeps the draft and shows the error when sending fails", async () => {
    sendAnswer = () => json({ error: "T3 is unavailable." }, 503);
    await mount();
    await openThread("wait-1");
    await type("Keep this.");
    await click(sendButton()!);
    expect(reply()!.value).toBe("Keep this.");
    expect(detailPane()?.textContent).toMatch(/unavailable|could not|failed/i);
  });

  it("will not send empty text or more than 8192 bytes", async () => {
    await mount();
    await openThread("wait-1");
    expect(sendButton()!.disabled).toBe(true);
    await type("   ");
    expect(sendButton()!.disabled).toBe(true);
    await type("é".repeat(4097));
    expect(sendButton()!.disabled).toBe(true);
    await type("ok");
    expect(sendButton()!.disabled).toBe(false);
  });

  it("is absent for a drive thread", async () => {
    showAnswer = (id) => json(detail(id, { drive: true }));
    await mount();
    await openThread("wait-1");
    expect(reply()).toBeNull();
  });
});
