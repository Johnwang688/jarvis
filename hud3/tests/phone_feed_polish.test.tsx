import { expect, it } from "vitest";
import type { Brief } from "../src/components/feed/feedApi";
import { brief, json, phoneFixture } from "./phoneFixture";

// Audit follow-ups PF-5, PF-7, PF-11, PF-12 and PF-13 on the phone Feed and Chat tabs.
const phone = phoneFixture();

const notice: Brief = {
  ...brief, id: "notice-open", kind: "news", rank: 3, ask: "Fixture notice", why_now: "Notice context",
  default: null,
};
const settledNotice: Brief = { ...notice, id: "notice-settled", ask: "Settled notice", state: "dismissed" };
const thread = (thread_id: string, status: string, extra: object = {}) => ({
  thread_id, project: "fixture", title: `Thread ${thread_id}`, status, waiting_on_owner: false,
  started_at: 1, updated_at: 1, ...extra,
});

function serve(briefs: Brief[], recent: Brief[] = [], threads = [thread("run", "running"),
  thread("wait", "idle", { waiting_on_owner: true }), thread("done", "completed")]) {
  phone.reply((path) => {
    if (path === "/m/api/feed") return json({ briefs, recent });
    if (path === "/m/api/work") return json({ projects: [{ name: "fixture" }], threads });
  });
}

const feedTab = () => phone.box.querySelector<HTMLElement>("#phone-feed")!;
const visiblePanels = () => [...phone.box.querySelectorAll("[role=tabpanel]:not([hidden])")].map(({ id }) => id);

it("PF-5 lists threads waiting on you first, as amber rows that open the Work tab", async () => {
  serve([notice]);
  await phone.mount();
  const waiting = feedTab().querySelector<HTMLElement>(".phone-feed-waiting")!;
  expect(waiting).not.toBeNull();
  // It comes before the notices.
  const groups = [...feedTab().querySelectorAll(".phone-feed > section")];
  expect(groups.indexOf(waiting)).toBe(0);
  const row = waiting.querySelector<HTMLButtonElement>("button.phone-feed-thread")!;
  expect(row.textContent).toContain("Thread wait");
  expect(row.closest("[data-state]")?.getAttribute("data-state")).toBe("waiting");
  await phone.click(row.textContent!, waiting as HTMLDivElement);
  expect(visiblePanels()).toEqual(["phone-work"]);
});

it("PF-5 makes in-progress rows open the Work tab too", async () => {
  serve([notice]);
  await phone.mount();
  const running = feedTab().querySelector<HTMLElement>(".phone-feed-running")!;
  const row = running.querySelector<HTMLButtonElement>("button.phone-feed-thread")!;
  expect(row.textContent).toContain("Thread run");
  await phone.click(row.textContent!, running as HTMLDivElement);
  expect(visiblePanels()).toEqual(["phone-work"]);
});

it("PF-5 shows no Needs you section when nothing waits on you", async () => {
  serve([notice], [], [thread("run", "running")]);
  await phone.mount();
  expect(feedTab().querySelector(".phone-feed-waiting")).toBeNull();
});

it("PF-12 calls the running list In progress and says so when it is empty", async () => {
  serve([notice], [], []);
  await phone.mount();
  const running = feedTab().querySelector<HTMLElement>(".phone-feed-running")!;
  expect(running.querySelector("h3")?.textContent).toBe("In progress");
  expect(running.textContent).toContain("Nothing in progress.");
});

it("PF-7 shows open and settled notices as one-line rows, with Got it on the open ones", async () => {
  serve([notice], [settledNotice]);
  await phone.mount();
  const open = feedTab().querySelector<HTMLElement>("[aria-labelledby=feed-active] .feed-card")!;
  expect(open.classList.contains("feed-compact")).toBe(true);
  expect(open.hasAttribute("data-collapsed")).toBe(true);
  expect(phone.button("Got it", open as unknown as HTMLDivElement)).toBeDefined();
  const settled = feedTab().querySelector<HTMLElement>(".phone-feed-settled .feed-card")!;
  expect(settled.classList.contains("feed-compact")).toBe(true);
  expect(settled.hasAttribute("data-collapsed")).toBe(true);
});

it("PF-11 puts Close in the opened decision's header, apart from the answers", async () => {
  serve([brief]);
  await phone.mount();
  await phone.openDecision();
  const card = phone.box.querySelector<HTMLElement>("#phone-chat .phone-decisions .feed-card")!;
  const close = [...card.querySelectorAll("button")].find((item) => item.textContent === "Close")!;
  expect(close).toBeDefined();
  expect(close.closest(".feed-ask")).not.toBeNull();
  expect(close.closest(".feed-actions")).toBeNull();
});

it("PF-13 keeps the badge number out of the accessible name and states the counts in words", async () => {
  serve([brief, notice]);
  await phone.mount();
  const tab = phone.box.querySelector<HTMLButtonElement>("#tab-chat")!;
  expect(tab.querySelector(".phone-badge")?.getAttribute("aria-hidden")).toBe("true");
  expect(tab.querySelector(".phone-badge")?.hasAttribute("aria-label")).toBe(false);
  expect(tab.querySelector(".phone-sr-only")?.textContent).toBe("1 pending approval, 1 open decision");
});
