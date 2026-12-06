import { expect, it } from "vitest";
import type { Brief } from "../src/components/feed/feedApi";
import { brief, json, phoneFixture } from "./phoneFixture";

const phone = phoneFixture();

const notice: Brief = {
  ...brief, id: "notice-open", kind: "news", rank: 3, ask: "Fixture notice", why_now: "Notice context",
  default: null,
};
const digest: Brief = { ...notice, id: "digest-open", kind: "digest", rank: 4, ask: "Fixture digest" };
const settledNotice: Brief = { ...notice, id: "notice-settled", ask: "Settled notice", state: "dismissed" };
const answeredDecision: Brief = { ...brief, id: "decision-answered", ask: "Answered decision", state: "approved" };
const thread = (thread_id: string, status: string, extra: object = {}) => ({
  thread_id, project: "fixture", title: `Thread ${thread_id}`, status, waiting_on_owner: false,
  started_at: 1, updated_at: 1, ...extra,
});

function serve(briefs: Brief[], recent: Brief[] = []) {
  phone.reply((path, init) => {
    if (path === "/m/api/feed") return json({ briefs, recent });
    if (path === "/m/api/feed/answer") {
      const { id } = JSON.parse(String(init.body));
      const answered = briefs.find((item) => item.id === id)!;
      return json({ brief: { ...answered, state: "dismissed" } });
    }
    if (path === "/m/api/work") {
      return json({ projects: [{ name: "fixture" }], threads: [
        thread("run", "running"),
        thread("wait", "idle", { waiting_on_owner: true }),
        thread("done", "completed"),
        thread("mail", "running", { message: true }),
      ] });
    }
  });
}

const feedTab = () => phone.box.querySelector<HTMLElement>("#phone-feed")!;
const headings = (root: Element) => [...root.querySelectorAll(".phone-feed > section > h3, .phone-feed > details > summary")]
  .map((el) => el.textContent?.trim());

it("puts threads that need you first, then notices and digests, threads in progress, messages, and settled last", async () => {
  serve([brief, notice, digest], [settledNotice, answeredDecision]);
  await phone.mount();
  const feed = feedTab();
  expect(headings(feed)).toEqual(
    ["Needs you", "Notices and digests", "In progress", "Messages", "Settled 1"]);
  const active = feed.querySelector("[aria-labelledby=feed-active]")!;
  expect(active.textContent).toContain("Fixture notice");
  expect(active.textContent).toContain("Fixture digest");
  expect(active.textContent).toContain("Notice");
  // Decisions belong to Chat, and the filter chips are gone.
  expect(feed.textContent).not.toContain("Approve the fixture?");
  expect(feed.textContent).not.toContain("Answered decision");
  expect(feed.querySelector(".feed-filters")).toBeNull();

  const titles = (selector: string) => [...feed.querySelectorAll(`${selector} .work-title`)].map((el) => el.textContent);
  expect(titles(".phone-feed-waiting")).toEqual(["Thread wait"]);
  expect(titles(".phone-feed-running")).toEqual(["Thread run"]);

  const settled = feed.querySelector<HTMLDetailsElement>(".phone-feed-settled")!;
  expect(settled.open).toBe(false);
  expect(settled.textContent).toContain("Settled notice");
});

it("moves an acknowledged notice into Settled", async () => {
  serve([notice]);
  await phone.mount();
  expect(feedTab().querySelector(".phone-feed-settled")).toBeNull();
  await phone.click("Got it", feedTab() as HTMLDivElement);
  const active = feedTab().querySelector("[aria-labelledby=feed-active]")!;
  expect(active.textContent).toContain("Nothing new.");
  expect(feedTab().querySelector(".phone-feed-settled")?.textContent).toContain("Fixture notice");
});

it("shows decisions as closed one-line rows in Chat and counts them on the Chat tab", async () => {
  serve([brief, notice]);
  await phone.mount();
  const badge = phone.box.querySelector("#tab-chat .phone-badge")!;
  expect(badge.textContent).toBe("2");
  // The number is decoration; the tab's name carries the words.
  expect(badge.getAttribute("aria-hidden")).toBe("true");
  expect(phone.box.querySelector("#tab-chat .phone-sr-only")?.textContent).toBe("1 pending approval, 1 open decision");

  await phone.selectTab("Chat");
  const decisions = phone.box.querySelector("#phone-chat .phone-decisions")!;
  expect(decisions.textContent).not.toContain("Fixture notice");
  const card = decisions.querySelector<HTMLElement>(".feed-card")!;
  // Rank 1 would open on its own elsewhere; here it waits for a tap.
  expect(card.hasAttribute("data-collapsed")).toBe(true);
  expect(decisions.querySelector(".feed-actions")?.hasAttribute("hidden")).toBe(true);
  await phone.openDecision();
  expect(card.hasAttribute("data-collapsed")).toBe(false);
  expect(phone.button("Unlock to approve", decisions as HTMLDivElement)).toBeDefined();
});

it("leaves no decisions section in Chat when none are open", async () => {
  serve([notice]);
  await phone.mount();
  await phone.selectTab("Chat");
  expect(phone.box.querySelector(".phone-decisions")).toBeNull();
  expect(phone.box.querySelector("#tab-chat .phone-sr-only")?.textContent).toBe("1 pending approval");
});

it("closes an opened decision and gives the whole tab to it while open", async () => {
  serve([brief]);
  await phone.mount();
  await phone.openDecision();
  const decisions = phone.box.querySelector<HTMLElement>("#phone-chat .phone-decisions")!;
  const card = decisions.querySelector<HTMLElement>(".feed-card")!;
  expect(card.hasAttribute("data-collapsed")).toBe(false);
  // The chat stays mounted under an opened decision.
  expect(phone.box.querySelector("#phone-chat .agent-chat")).not.toBeNull();
  await phone.click("Close", decisions as HTMLDivElement);
  expect(card.hasAttribute("data-collapsed")).toBe(true);
  expect([...decisions.querySelectorAll("button")].some((item) => item.textContent === "Close")).toBe(false);
});

it("offers no Close while an answer is being written", async () => {
  serve([brief]);
  await phone.mount();
  await phone.openDecision();
  const decisions = phone.box.querySelector<HTMLDivElement>("#phone-chat .phone-decisions")!;
  await phone.click("Other…", decisions);
  expect(decisions.querySelector(".feed-editor")).not.toBeNull();
  expect([...decisions.querySelectorAll("button")].some((item) => item.textContent === "Close")).toBe(false);
});

it("says to read the details first on a locked decision with a proposal", async () => {
  serve([{ ...brief, proposal_id: "proposal-fixture" }]);
  await phone.mount();
  await phone.openDecision();
  const decisions = phone.box.querySelector<HTMLDivElement>("#phone-chat .phone-decisions")!;
  expect(phone.box.querySelector(".phone-lock")?.textContent).toBe("Locked");
  expect(phone.button("Read the details first", decisions).disabled).toBe(true);
  expect(phone.button("Unlock to edit", decisions).disabled).toBe(true);
});

it("shows a feed that cannot be read in the Feed group and in Chat", async () => {
  phone.reply((path) => path === "/m/api/feed" ? json({ error: "fixture" }, 500) : undefined);
  await phone.mount();
  const active = feedTab().querySelector("[aria-labelledby=feed-active]")!;
  expect(active.querySelector(".feed-error")?.textContent).toBe("Feed unavailable. Retrying…");
  expect(feedTab().querySelector(":scope > .phone-feed > .feed-error")).toBeNull();
  const decisions = phone.box.querySelector("#phone-chat .phone-decisions")!;
  expect(decisions.querySelector("[role=status]")?.textContent).toBe("Feed unavailable. Retrying…");
});

it("nests brief headings under their section headings", async () => {
  serve([brief, notice], [settledNotice]);
  await phone.mount();
  const active = feedTab().querySelector("[aria-labelledby=feed-active]")!;
  expect(active.querySelector(":scope > h3")?.textContent).toBe("Notices and digests");
  expect([...active.querySelectorAll(".feed-card .feed-ask > *:first-child")].map((el) => el.tagName)).toEqual(["H4"]);
  const settled = feedTab().querySelector(".phone-feed-settled")!;
  expect(settled.querySelector(":scope > summary > h3")?.textContent).toBe("Settled 1");
  expect([...settled.querySelectorAll(".feed-card .feed-ask > *:first-child")].map((el) => el.tagName)).toEqual(["H4"]);
  const decisions = phone.box.querySelector("#phone-chat .phone-decisions")!;
  expect(decisions.querySelector(":scope > h2")).not.toBeNull();
  expect(decisions.querySelector(".feed-card .feed-ask > *:first-child")?.tagName).toBe("H3");
});
