// The "need you" count is waiting threads plus open decision briefs (rework plan §3), so
// pressing it shows both lists: Work's Needs you filter and Briefs' Decisions filter.
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "../src/App";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const STATUS = { service: "jarvis-agentd", version: "v3", pid: 4242, started_at: "2026-11-24T05:00:00+00:00", uptime_s: 61, data_dir: "/x/v3", jobs: {} };
const thread = (id: string, extra: object) => ({ thread_id: id, project: "demo", title: `Thread ${id}`, status: "running", waiting_on_owner: false, started_at: 1, updated_at: 2, ...extra });
const brief = (id: string, kind: string) => ({ id, kind, rank: 3, due: null, ask: `Ask ${id}`, why_now: "Because.", recommend: null, options: [], default: kind === "decision" ? { action: "not_now", at: null } : null, context: [], state: "open", feedback: [] });
const CHAT = { state: "idle", session_id: "sample", seq: 0, history: [], draft: "", tools: [] };

let root: Root; let box: HTMLElement;
let work: object; let feed: object;
const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
function answer(url: string): Response {
  if (url === "/v3/status") return json(STATUS);
  if (url === "/v3/owner/work") return json(work);
  if (url === "/v3/owner/feed") return json(feed);
  if (url === "/v3/owner/chat") return json(CHAT);
  if (url === "/v3/owner/approvals") return json({ approvals: [] });
  return new Response("{}", { status: 503 });
}
beforeEach(() => {
  vi.useFakeTimers();
  try { sessionStorage.clear(); } catch { /* ignore */ }
  work = { projects: [{ name: "demo" }], threads: [thread("t1", { status: "waiting", waiting_on_owner: true }), thread("t2", {})] };
  feed = { briefs: [brief("n1", "news"), brief("d1", "decision"), brief("g1", "digest"), brief("d2", "decision")], recent: [] };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => answer(String(input instanceof Request ? input.url : input))));
  box = document.createElement("div"); document.body.append(box);
});
afterEach(() => { act(() => root.unmount()); box.remove(); vi.useRealTimers(); vi.unstubAllGlobals(); });
const settle = async () => { for (let i = 0; i < 4; i++) await act(async () => { await vi.advanceTimersByTimeAsync(0); }); };
const mount = async () => { root = createRoot(box); await act(async () => { root.render(createElement(App)); }); await settle(); };
const click = async (el: HTMLElement) => { await act(async () => { el.click(); }); await settle(); };
const briefs = () => box.querySelector<HTMLElement>('[data-panel="briefs"]')!;
const needs = () => [...box.querySelectorAll<HTMLElement>("button")].find((b) => /need you/i.test(b.textContent ?? ""))!;
const pressedFilter = () => briefs().querySelector('.feed-filters [aria-pressed="true"]')?.textContent;
const asks = () => [...briefs().querySelectorAll(".feed-list > .feed-card .feed-toggle")].map((b) => b.textContent);

it("shows every item it counts: the waiting thread and both open decisions", async () => {
  await mount();
  expect(needs().textContent).toBe("3 need you");
  expect(pressedFilter()).toBe("All");
  expect(asks()).toEqual(["Ask n1", "Ask d1", "Ask g1", "Ask d2"]);
  briefs().scrollTop = 120;
  needs().focus();
  await click(needs());
  expect(box.querySelector<HTMLElement>('[data-panel="work"]')!.dataset.filter).toBe("needs-you");
  expect(box.querySelectorAll(".work-thread")).toHaveLength(1);
  expect(pressedFilter()).toBe("Decisions");
  expect(asks()).toEqual(["Ask d1", "Ask d2"]);
  expect(briefs().scrollTop).toBe(0);
  // The badge does not take focus away from itself.
  expect(document.activeElement).toBe(needs());
});

it("shows Decisions again on a second press after the owner changed the filter", async () => {
  await mount();
  await click(needs());
  const all = [...briefs().querySelectorAll<HTMLElement>(".feed-filters button")].find((b) => b.textContent === "All")!;
  await click(all);
  expect(pressedFilter()).toBe("All");
  await click(needs());
  expect(pressedFilter()).toBe("Decisions");
});

it("leaves Briefs alone when only threads need the owner", async () => {
  feed = { briefs: [brief("n1", "news")], recent: [] };
  await mount();
  expect(needs().textContent).toBe("1 need you");
  await click(needs());
  expect(box.querySelector<HTMLElement>('[data-panel="work"]')!.dataset.filter).toBe("needs-you");
  expect(pressedFilter()).toBe("All");
});
