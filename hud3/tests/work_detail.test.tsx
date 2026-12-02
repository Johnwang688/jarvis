import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { WorkView } from "../src/components/work/WorkView";

const NOW = Date.UTC(2030, 0, 2, 12) / 1000;
const threads = ["fixture-one", "fixture-two"].map((thread_id) => ({
  thread_id, project: "alpha", title: thread_id, status: "running", waiting_on_owner: false,
  started_at: NOW - 60, updated_at: NOW - 5,
}));
const snapshot = { projects: [{ name: "alpha" }], threads };
const detail = (id: string) => Response.json({
  ...threads.find((thread) => thread.thread_id === id), run_count: null, pending_requests: 0,
  provider: "codex", model: "fixture-model", branch: null, settled_at: null, drive: false,
  messages: [{ role: "assistant", text: "First line\n[link](https://example.invalid)" }],
});

let root: Root;
let host: HTMLElement;
let hidden: boolean;
const show = vi.fn<(id: string, signal: AbortSignal) => Promise<Response>>();
const send = vi.fn<(id: string, text: string) => Promise<Response>>();

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(NOW * 1000);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  sessionStorage.clear();
  hidden = false;
  vi.spyOn(document, "hidden", "get").mockImplementation(() => hidden);
  show.mockReset().mockImplementation(async (id) => detail(id));
  send.mockReset().mockImplementation(async () => Response.json({ status: "queued" }));
  vi.stubGlobal("fetch", (url: string, init: RequestInit) => {
    const { thread_id, text } = JSON.parse(String(init.body));
    if (url === "/v3/owner/work/show") return show(thread_id, init.signal!);
    if (url === "/v3/owner/work/send") return send(thread_id, text);
    throw new Error("Unexpected fixture route");
  });
  host = document.body.appendChild(document.createElement("div"));
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  sessionStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const mount = () => act(async () => root.render(<WorkView work={snapshot} filter="all" onFilterChange={() => {}} />));
const advance = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
const row = (id: string) => host.querySelector<HTMLButtonElement>(`[data-thread-id="${id}"]`)!;
const pane = () => host.querySelector("[data-detail]")!;
const reply = () => pane().querySelector("textarea")!;
const sendButton = () => pane().querySelector<HTMLButtonElement>("button[type=submit]")!;

async function type(text: string) {
  await act(async () => {
    const area = reply();
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(area, text);
    area.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

it("never overlaps polls and ignores a late response from an aborted thread", async () => {
  let finish!: (response: Response) => void;
  show.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
  await mount();
  await advance(15_000);
  expect(show).toHaveBeenCalledTimes(1);

  await act(async () => row("fixture-two").click());
  expect(show.mock.calls[0][1].aborted).toBe(true);
  expect(pane().querySelector("h3")?.textContent).toBe("fixture-two");
  await act(async () => finish(detail("fixture-one")));
  expect(pane().querySelector("h3")?.textContent).toBe("fixture-two");
});

it("aborts on hide, resumes immediately, and keeps the last good detail on a route error", async () => {
  show.mockImplementationOnce(() => new Promise(() => {}));
  await mount();
  const visibility = (next: boolean) => act(async () => {
    hidden = next;
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await visibility(true);
  expect(show.mock.calls[0][1].aborted).toBe(true);
  await advance(20_000);
  expect(show).toHaveBeenCalledTimes(1);

  await visibility(false);
  expect(show).toHaveBeenCalledTimes(2);
  expect(pane().textContent).toContain("Runs—");
  expect(pane().textContent).toContain("First line\n[link](https://example.invalid)");
  expect(pane().querySelector("a")).toBeNull();
  show.mockResolvedValueOnce(Response.json({ error: "<b>Fixture error</b>" }, { status: 502 }));
  await advance(5_000);
  expect(pane().textContent).toContain("<b>Fixture error</b>");
  expect(pane().querySelector("b")).toBeNull();
  expect(pane().textContent).toContain("First line");
});

it("keeps drafts and single-flight sends per thread, refreshing only the selected thread", async () => {
  let finish!: (response: Response) => void;
  send.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
  await mount();
  const firstText = `  ${"é".repeat(4094)}\nx `;
  expect(new TextEncoder().encode(firstText).length).toBe(8193);
  const boundaryText = firstText.slice(0, -1);
  await type(boundaryText);
  await act(async () => {
    sendButton().click();
    sendButton().click();
  });
  expect(send).toHaveBeenCalledExactlyOnceWith("fixture-one", boundaryText);
  expect(sendButton().disabled).toBe(true);

  await act(async () => row("fixture-two").click());
  await type("  independent draft ");
  await act(async () => row("fixture-one").click());
  expect(reply().value).toBe(boundaryText);
  expect(sendButton().disabled).toBe(true);

  show.mockImplementationOnce(() => new Promise(() => {}));
  await advance(5_000);
  const inFlight = show.mock.lastCall![1];
  await act(async () => finish(Response.json({ status: "queued" })));
  expect(inFlight.aborted).toBe(true);
  expect(show.mock.lastCall?.[0]).toBe("fixture-one");
  expect(show.mock.lastCall?.[1]).not.toBe(inFlight);
  expect(reply().value).toBe("");
  expect(pane().textContent).toContain("Sent. Queued as its next turn.");

  await act(async () => row("fixture-two").click());
  expect(reply().value).toBe("  independent draft ");
  send.mockRejectedValueOnce(new TypeError("Fixture network error"));
  await act(async () => sendButton().click());
  expect(reply().value).toBe("  independent draft ");
  expect(pane().textContent).toContain("Could not send. Try again.");
});
