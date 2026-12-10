import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "../src/App";
import type { Brief } from "../src/components/feed/feedApi";
import { resetGotIt } from "../src/components/feed/gotIt";

const decision: Brief = {
  id: "sample-decision", kind: "decision", rank: 4, due: null,
  ask: "Publish the sample report?", why_now: "The sample is ready.",
  recommend: null, options: [], default: { action: "none", at: null },
  context: [], state: "open", feedback: [],
};
const handled: Brief = { ...decision, id: "handled-decision", ask: "Order the sample parts?", state: "approved" };
const thread = {
  thread_id: "sample-thread", project: "demo", title: "Sample thread", status: "running",
  waiting_on_owner: false, started_at: 1, updated_at: 2,
};

let box: HTMLDivElement;
let root: Root;

beforeEach(() => {
  sessionStorage.clear();
  resetGotIt();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.spyOn(document, "hidden", "get").mockReturnValue(false);
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    switch (url) {
      case "/v3/owner/feed":
        return Response.json({ briefs: [decision], recent: [handled] });
      case "/v3/owner/work":
        return Response.json({ projects: [{ name: "demo" }], threads: [thread] });
      case "/v3/owner/work/show":
        return Response.json({ ...thread, drive: false, pending_requests: 0, provider: "fixture",
          model: "fixture", run_count: 1, settled_at: null, branch: null, messages: [] });
      case "/v3/owner/chat":
        return Response.json({ state: "idle", session_id: "sample", seq: 0, history: [], draft: "", tools: [] });
      default:
        return Response.json({});
    }
  }));
  box = document.body.appendChild(document.createElement("div"));
  root = createRoot(box);
});

afterEach(() => {
  act(() => root.unmount());
  box.remove();
  sessionStorage.clear();
  resetGotIt();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const mount = () => act(async () => root.render(<App />));
const click = (button: HTMLElement) => act(async () => button.click());
const panel = () => box.querySelector<HTMLElement>('[data-panel="briefs"]')!;
const badge = () => box.querySelector<HTMLButtonElement>(".agent-needs-you")!;

it("reveals the only counted decision when it is under Got it", async () => {
  await mount();
  await click(panel().querySelector<HTMLButtonElement>(".feed-toggle")!);
  await click(panel().querySelector<HTMLButtonElement>(".feed-got-it")!);
  expect(panel().querySelector<HTMLDetailsElement>(".feed-got-it-section")?.open).toBe(false);
  expect(badge().textContent).toBe("1 need you");

  await click(badge());

  expect(panel().querySelector('.feed-filters [aria-pressed="true"]')?.textContent).toBe("Decisions");
  expect(panel().querySelector(".feed-got-it-section[open] .feed-toggle")?.textContent).toBe(decision.ask);
  expect(panel().querySelector<HTMLDetailsElement>(".feed-recent")?.open).toBe(false);
});

it("scrolls the first decision's title fully into the Briefs strip with a thread open", async () => {
  await mount();
  await click(box.querySelector<HTMLButtonElement>("button[data-thread-id]")!);
  expect(box.querySelector(".agent-center[data-split]")).not.toBeNull();

  // At phone widths the open thread leaves a short Briefs strip. Only the top
  // few pixels of the first card fit below the heading and filters.
  const feed = panel();
  const card = feed.querySelector<HTMLElement>(".feed-card")!;
  const title = card.querySelector<HTMLButtonElement>(".feed-toggle")!;
  vi.spyOn(feed, "getBoundingClientRect").mockReturnValue(new DOMRect(10, 574, 370, 56));
  vi.spyOn(card, "getBoundingClientRect").mockImplementation(() =>
    new DOMRect(20, 626 - feed.scrollTop, 350, 38));
  vi.spyOn(title, "getBoundingClientRect").mockImplementation(() =>
    new DOMRect(30, 624 - feed.scrollTop, 330, 24));

  await click(badge());

  expect(title.getBoundingClientRect().bottom).toBeLessThanOrEqual(feed.getBoundingClientRect().bottom);
});
