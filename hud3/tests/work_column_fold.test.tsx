// The desk window's columns fold finished items away: Done threads, handled
// briefs, and briefs or messages the owner marked "Got it" (kept in localStorage).
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FeedPanel } from "../src/components/feed/FeedPanel";
import { FeedMessages } from "../src/components/feed/FeedMessages";
import type { Brief, FeedSnapshot } from "../src/components/feed/feedApi";
import { resetGotIt } from "../src/components/feed/gotIt";
import { groupThreads, ThreadList } from "../src/components/work/WorkList";
import type { WorkResult, WorkThread } from "../src/components/work/workApi";

const NOW = Date.UTC(2030, 0, 2, 12);
const thread = (id: string, status: string, extra: Partial<WorkThread> = {}): WorkThread => ({
  thread_id: id, project: "alpha", title: `Fixture ${id}`, status, waiting_on_owner: false,
  started_at: NOW / 1000 - 600, updated_at: NOW / 1000 - 60, ...extra,
});
const decision: Brief = {
  id: "brief-decision", kind: "decision", rank: 4, due: null, ask: "Publish the sample report?",
  why_now: "The review window closes Thursday.", recommend: null, options: [],
  default: { action: "none", at: null }, context: [], state: "open", feedback: [],
};
const news: Brief = { ...decision, id: "brief-news", kind: "news", ask: "The sample release is ready.", default: null };
const handled: Brief = { ...decision, id: "brief-handled", ask: "Order the sample parts?", state: "approved" };

const fetchMock = vi.fn<(url: string, options?: RequestInit) => Promise<Response>>();
let box: HTMLElement;
let root: Root;

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(NOW);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("fetch", fetchMock);
  fetchMock.mockReset();
  resetGotIt();
  box = document.body.appendChild(document.createElement("div"));
  root = createRoot(box);
});

afterEach(() => {
  act(() => root.unmount());
  box.remove();
  resetGotIt();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status });
const button = (label: string, scope: ParentNode = box) => {
  const match = [...scope.querySelectorAll("button")].find((item) => item.textContent === label);
  expect(match, label).toBeDefined();
  return match!;
};
const click = (label: string, scope: ParentNode = box) => act(async () => button(label, scope).click());
const section = (id: string) => box.querySelector<HTMLDetailsElement>(`[aria-labelledby="${id}"]`);
const asks = (scope: ParentNode) => [...scope.querySelectorAll("article .feed-toggle")].map((item) => item.textContent);

describe("Done threads", () => {
  const work: WorkResult = {
    projects: [{ name: "alpha" }],
    threads: [
      thread("done-1", "completed"),
      thread("running-1", "running", { updated_at: NOW / 1000 - 30 }),
      thread("done-2", "failed", { updated_at: NOW / 1000 - 90 }),
      thread("waiting-1", "waiting"),
    ],
  };

  function render(selected = "running-1") {
    const groups = groupThreads(work, "all");
    act(() => root.render(<ThreadList work={work} filter="all" groups={groups} selected={selected} onSelect={() => {}} />));
  }

  it("sit last in a folded Done section that the owner can open and close", () => {
    render();
    const groups = [...box.querySelectorAll<HTMLElement>(".work-group")];
    expect(groups.map((group) => group.querySelector("h3")?.textContent)).toEqual(["Needs you", "Running", "Done"]);
    const done = groups[2] as HTMLDetailsElement;
    expect(done.tagName).toBe("DETAILS");
    expect(done.open).toBe(false);
    expect(done.querySelector("summary")?.textContent).toBe("Done2");
    expect(done.querySelector(".work-fold-count")?.textContent).toBe("2");
    expect([...done.querySelectorAll("[data-thread-id]")].map((row) => row.getAttribute("data-thread-id")))
      .toEqual(["done-1", "done-2"]);
    expect(groups.slice(0, 2).every((group) => group.tagName === "DIV")).toBe(true);

    act(() => done.querySelector("summary")!.click());
    expect(done.open).toBe(true);
    // A refresh keeps the owner's choice.
    render();
    expect((box.querySelector(".work-fold") as HTMLDetailsElement).open).toBe(true);
    act(() => done.querySelector("summary")!.click());
    expect(done.open).toBe(false);
  });

  it("has no Done section when nothing is done", () => {
    const groups = groupThreads({ ...work, threads: [thread("running-1", "running")] }, "all");
    act(() => root.render(<ThreadList work={work} filter="all" groups={groups} selected="running-1" onSelect={() => {}} />));
    expect(box.querySelector("details")).toBeNull();
  });
});

describe("briefs", () => {
  function returns(briefs: Brief[], recent: Brief[] = []) {
    fetchMock.mockImplementation(async () => json({ briefs, recent } satisfies FeedSnapshot));
  }
  const mount = () => act(async () => root.render(<FeedPanel />));

  it("fold handled briefs into a closed Done section at the bottom", async () => {
    returns([decision], [handled]);
    await mount();
    const done = section("feed-recent")!;
    expect(done.tagName).toBe("DETAILS");
    expect(done.open).toBe(false);
    expect(done.querySelector("summary")?.textContent).toBe("Done1");
    expect(asks(done)).toEqual([handled.ask]);
    expect(asks(box.querySelector(".feed-list")!)).toEqual([decision.ask]);
    expect(done.compareDocumentPosition(box.querySelector(".feed-list")!) & Node.DOCUMENT_POSITION_PRECEDING).toBeTruthy();
    act(() => done.querySelector("summary")!.click());
    expect(done.open).toBe(true);
  });

  it("Got it on a decision folds it away without answering, keeps it after a reload, and Move back returns it", async () => {
    returns([decision, news]);
    await mount();
    const calls = fetchMock.mock.calls.length;
    const card = box.querySelector("article")!;
    await act(async () => card.querySelector<HTMLButtonElement>(".feed-toggle")!.click());
    await click("Got it", card);
    expect(fetchMock.mock.calls.length).toBe(calls);
    const gotIt = section("feed-got-it")!;
    expect(gotIt.open).toBe(false);
    expect(gotIt.querySelector("summary")?.textContent).toBe("Got it1");
    expect(asks(gotIt)).toEqual([decision.ask]);
    expect(asks(box.querySelector(".feed-list")!)).toEqual([news.ask]);
    expect(JSON.parse(localStorage.getItem("hud3.gotIt")!)).toEqual(["brief:brief-decision"]);

    // A fresh mount (a reload) reads the mark back.
    act(() => root.unmount());
    root = createRoot(box);
    await mount();
    expect(asks(section("feed-got-it")!)).toEqual([decision.ask]);

    const folded = section("feed-got-it")!.querySelector("article")!;
    await act(async () => folded.querySelector<HTMLButtonElement>(".feed-toggle")!.click());
    await click("Move back", folded);
    expect(section("feed-got-it")).toBeNull();
    expect(asks(box.querySelector(".feed-list")!)).toEqual([decision.ask, news.ask]);
    expect(JSON.parse(localStorage.getItem("hud3.gotIt")!)).toEqual([]);
  });

  it("Got it on a notice acknowledges it and folds it under Got it only once the daemon agrees", async () => {
    returns([news]);
    await mount();
    fetchMock.mockResolvedValueOnce(json({ error: "busy" }, 503));
    await click("Got it");
    expect(section("feed-got-it")).toBeNull();
    expect(box.textContent).toContain("Feed is busy.");
    fetchMock.mockResolvedValueOnce(json({ brief: { ...news, state: "dismissed" } }));
    await click("Got it");
    expect(asks(section("feed-got-it")!)).toEqual([news.ask]);
    expect(section("feed-recent")).toBeNull();
    expect(box.querySelector('[role="status"]')?.textContent).toBe("No open briefs.");

    // The acknowledged notice is closed now, and Move back returns it to Done.
    await click("Move back", section("feed-got-it")!);
    expect(section("feed-got-it")).toBeNull();
    expect(asks(section("feed-recent")!)).toEqual([news.ask]);
    expect(section("feed-recent")!.querySelector(".feed-actions")).toBeNull();
  });

  it("says where the rest went when every open brief is marked", async () => {
    localStorage.setItem("hud3.gotIt", JSON.stringify(["brief:brief-decision"]));
    returns([decision]);
    await mount();
    expect(box.querySelector('[role="status"]')?.textContent).toBe("Nothing new. The rest is under Got it.");
  });

  it("treats damaged storage as no marks", async () => {
    localStorage.setItem("hud3.gotIt", "{not json");
    returns([decision]);
    await mount();
    expect(section("feed-got-it")).toBeNull();
    expect(asks(box.querySelector(".feed-list")!)).toEqual([decision.ask]);
  });
});

describe("messages", () => {
  const messages: WorkResult = {
    projects: [{ name: "alpha" }],
    threads: [
      thread("m-1", "completed", { message: true, started_at: NOW / 1000 - 60 }),
      thread("m-2", "running", { message: true, started_at: NOW / 1000 - 120 }),
    ],
  };
  const box3 = () => box.querySelector<HTMLElement>(".feed-messages")!;
  const titles = (scope: ParentNode) => [...scope.querySelectorAll(":scope > ul > li .work-title")].map((row) => row.textContent);

  it("each row gets Got it, which folds it into a closed section at the bottom and persists", () => {
    act(() => root.render(<FeedMessages work={messages} acknowledge />));
    expect([...box3().querySelectorAll("button")].map((item) => item.textContent)).toEqual(["Got it", "Got it"]);
    act(() => button("Got it", box3().querySelector("li")!).click());
    expect(titles(box3())).toEqual(["Fixture m-2"]);
    const folded = section("feed-messages-got-it")!;
    expect(folded.open).toBe(false);
    expect(folded.querySelector("summary")?.textContent).toBe("Got it1");
    expect(titles(folded)).toEqual(["Fixture m-1"]);
    expect(folded.compareDocumentPosition(box3().querySelector("ul")!) & Node.DOCUMENT_POSITION_PRECEDING).toBeTruthy();

    act(() => root.unmount());
    root = createRoot(box);
    act(() => root.render(<FeedMessages work={messages} acknowledge />));
    expect(titles(section("feed-messages-got-it")!)).toEqual(["Fixture m-1"]);

    act(() => button("Got it", box3()).click());
    expect(box3().textContent).toContain("Nothing new.");
    act(() => button("Move back", section("feed-messages-got-it")!).click());
    expect(titles(box3())).toEqual(["Fixture m-1"]);
    expect(titles(section("feed-messages-got-it")!)).toEqual(["Fixture m-2"]);
  });

  it("keeps every marked message reachable, beyond the twelve the main list shows", () => {
    const many: WorkResult = { projects: [{ name: "alpha" }], threads: Array.from({ length: 13 }, (_, i) =>
      thread(`n-${i + 1}`, "completed", { message: true, started_at: NOW / 1000 - (i + 1) * 60 })) };
    act(() => root.render(<FeedMessages work={many} acknowledge />));
    for (let i = 0; i < 13; i += 1) act(() => button("Got it", box3()).click());
    expect(box3().textContent).toContain("Nothing new.");
    expect(titles(section("feed-messages-got-it")!)).toHaveLength(13);
  });

  it("the phone's list (no acknowledge) offers no Got it and ignores marks", () => {
    localStorage.setItem("hud3.gotIt", JSON.stringify(["thread:m-1"]));
    act(() => root.render(<FeedMessages work={messages} />));
    expect(box3().querySelector("button")).toBeNull();
    expect(box3().querySelector("details")).toBeNull();
    expect(titles(box3())).toEqual(["Fixture m-1", "Fixture m-2"]);
  });

  it("follows marks made in another window", () => {
    act(() => root.render(<FeedMessages work={messages} acknowledge />));
    localStorage.setItem("hud3.gotIt", JSON.stringify(["thread:m-2"]));
    act(() => { window.dispatchEvent(new StorageEvent("storage", { key: "hud3.gotIt" })); });
    expect(titles(box3())).toEqual(["Fixture m-1"]);
    expect(titles(section("feed-messages-got-it")!)).toEqual(["Fixture m-2"]);
  });
});
