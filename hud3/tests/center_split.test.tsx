// The centre of the window (owner, 2026-12-09): the Jarvis chat alone, or an
// opened thread on the left with the Jarvis chat always on the right. Threads
// close with their X; the Jarvis chat has none and never closes.
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "../src/App";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const NOW = Date.UTC(2030, 0, 2, 12, 0, 0);
const thread = (id: string) => ({
  thread_id: id, project: "alpha", title: `Fixture ${id}`, status: "running", waiting_on_owner: false,
  started_at: NOW / 1000 - 600, updated_at: NOW / 1000 - 60,
});
const json = (body: unknown) => Response.json(body);
let threads: ReturnType<typeof thread>[];
let root: Root; let box: HTMLElement;

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(NOW);
  sessionStorage.clear();
  threads = [thread("t-1"), thread("t-2"), thread("t-3")];
  vi.spyOn(document, "hidden", "get").mockReturnValue(false);
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input instanceof Request ? input.url : input);
    if (url === "/v3/owner/work") return json({ projects: [{ name: "alpha" }], threads });
    if (url === "/v3/owner/work/show") {
      const { thread_id } = JSON.parse(String(init!.body));
      return json({ ...thread(thread_id), drive: false, pending_requests: 0, provider: "fixture", model: "fixture",
        run_count: 1, settled_at: null, branch: null, messages: [] });
    }
    if (url === "/v3/owner/chat") return json({ state: "idle", seq: 0, session_id: "fixture-session", draft: "",
      history: [], tools: [], approvals: 0 });
    return json({ error: "not in this fixture" });
  }));
  box = document.body.appendChild(document.createElement("div"));
});
afterEach(() => { act(() => root.unmount()); box.remove(); vi.restoreAllMocks(); vi.useRealTimers(); vi.unstubAllGlobals(); });

const settle = async () => { for (let i = 0; i < 5; i++) await act(async () => { await vi.advanceTimersByTimeAsync(0); }); };
const mount = async () => { root = createRoot(box); await act(async () => { root.render(createElement(App)); }); await settle(); };
const center = () => box.querySelector<HTMLElement>(".agent-center")!;
const panels = () => [...center().children].map((el) => (el as HTMLElement).dataset.panel ?? (el.hasAttribute("data-detail") ? "thread" : el.className));
const row = (id: string) => box.querySelector<HTMLButtonElement>(`button[data-thread-id="${id}"]`)!;
const open = async (id: string) => { await act(async () => row(id).click()); await settle(); };
const closeButton = () => center().querySelector<HTMLButtonElement>('button[aria-label="Close thread"]');
const chatBox = () => center().querySelector<HTMLTextAreaElement>('[data-panel="chat"] textarea')!;

it("starts with the Jarvis chat alone in the centre, with no close button", async () => {
  await mount();
  expect(panels()).toEqual(["chat"]);
  expect(center().hasAttribute("data-split")).toBe(false);
  expect(closeButton()).toBeNull();
  expect(row("t-1").getAttribute("aria-pressed")).toBe("false");
});

it("opens a thread on the left and keeps the Jarvis chat on the right", async () => {
  await mount();
  await open("t-2");
  expect(center().hasAttribute("data-split")).toBe(true);
  expect(panels()).toEqual(["thread", "chat"]);
  expect(center().querySelector("[data-detail] h3")?.textContent).toBe("Fixture t-2");
  // Only the thread can close: one X, inside the thread's panel.
  expect(center().querySelectorAll('button[aria-label="Close thread"]')).toHaveLength(1);
  expect(center().querySelector('[data-panel="chat"] button[aria-label^="Close"]')).toBeNull();
});

it("replaces the open thread when another one is opened", async () => {
  await mount();
  await open("t-1");
  await open("t-3");
  expect(panels()).toEqual(["thread", "chat"]);
  expect(center().querySelector("[data-detail] h3")?.textContent).toBe("Fixture t-3");
  expect(row("t-1").getAttribute("aria-pressed")).toBe("false");
  expect(row("t-3").getAttribute("aria-pressed")).toBe("true");
});

it("closes back to the Jarvis chat alone and returns focus to the thread's row", async () => {
  await mount();
  await open("t-1");
  act(() => closeButton()!.focus());
  await act(async () => closeButton()!.click());
  await act(async () => { await vi.advanceTimersByTimeAsync(20); });
  expect(panels()).toEqual(["chat"]);
  expect(center().hasAttribute("data-split")).toBe(false);
  expect(document.activeElement).toBe(row("t-1"));
});

it("keeps the same Jarvis chat, draft included, while threads open and close", async () => {
  await mount();
  const composer = chatBox();
  act(() => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(composer, "half-typed");
    composer.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await open("t-1");
  expect(chatBox()).toBe(composer);
  await act(async () => closeButton()!.click());
  expect(chatBox()).toBe(composer);
  expect(composer.value).toBe("half-typed");
});

it("keeps the open thread across a tab change and a reload", async () => {
  await mount();
  await open("t-2");
  await act(async () => box.querySelector<HTMLButtonElement>("#tab-cron")!.click());
  expect(panels()).toEqual(["thread", "chat"]);
  act(() => root.unmount());
  await mount();
  expect(panels()).toEqual(["thread", "chat"]);
  expect(center().querySelector("[data-detail] h3")?.textContent).toBe("Fixture t-2");
});

it("closes a thread that leaves T3's list, including a stale one from storage", async () => {
  sessionStorage.setItem("hud3.open", "t-gone");
  await mount();
  expect(panels()).toEqual(["chat"]);
  expect(sessionStorage.getItem("hud3.open")).toBeNull();

  await open("t-3");
  threads = [thread("t-1")];
  await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
  await settle();
  expect(panels()).toEqual(["chat"]);
});
