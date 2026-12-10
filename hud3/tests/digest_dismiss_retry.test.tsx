import { expect, it } from "vitest";
import { json, phoneFixture } from "./phoneFixture";

const phone = phoneFixture();
const workPath = "/m/api/work";
const closePath = "/m/api/work/close";

function digest(thread_id: string, title: string, started_at: number) {
  return {
    thread_id, title, project: "jarvis", message: true, digest: true,
    status: "completed", waiting_on_owner: false, started_at, updated_at: started_at,
  };
}

it("recovers from a stalled dismissal and keeps a successful retry hidden through a stale poll", async () => {
  const now = Date.now() / 1000;
  const threads = [
    digest("morning", "Morning brief", now - 60),
    digest("evening", "Evening wrap-up", now - 120),
  ];
  phone.reply((path) => {
    if (path === workPath) return json({ projects: [], threads });
  });

  const originalFetch = phone.fetch.getMockImplementation()!;
  let attempts = 0;
  phone.fetch.mockImplementation((path, init) => {
    if (path !== closePath) return originalFetch(path, init);
    if (++attempts > 1) return Promise.resolve(json({ closed: true }));
    return new Promise<Response>((_, reject) => {
      init.signal?.addEventListener("abort", () => {
        reject(new DOMException("Request aborted", "AbortError"));
      }, { once: true });
    });
  });

  const messages = () => phone.box.querySelector<HTMLDivElement>(".feed-messages")!;
  const buttons = () => [...messages().querySelectorAll<HTMLButtonElement>(".work-dismiss")];
  const titles = () => [...messages().querySelectorAll(".work-title")].map((row) => row.textContent);

  await phone.mount();
  expect(titles()).toEqual(["Morning brief", "Evening wrap-up"]);
  await phone.click("Dismiss", messages());
  expect(attempts).toBe(1);

  await phone.advance(60_000);
  expect(buttons().map((button) => button.disabled)).toEqual([false, false]);
  expect(messages().textContent).toContain("Could not dismiss. Try again.");
  expect(titles()).toEqual(["Morning brief", "Evening wrap-up"]);

  await phone.click("Dismiss", messages());
  expect(attempts).toBe(2);
  expect(titles()).toEqual(["Evening wrap-up"]);
  const polls = phone.requests(workPath).length;
  await phone.advance(10_000);
  expect(phone.requests(workPath).length).toBeGreaterThan(polls);
  expect(titles()).toEqual(["Evening wrap-up"]);
  expect(messages().textContent).not.toContain("Could not dismiss. Try again.");
});
