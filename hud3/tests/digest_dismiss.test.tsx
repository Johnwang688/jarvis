import { expect, it } from "vitest";
import { json, phoneFixture } from "./phoneFixture";

// Daily digests sit in the phone Feed's Messages list until the owner dismisses them.
const phone = phoneFixture();
const now = () => Date.now() / 1000;
const message = (thread_id: string, title: string, extra: object = {}) => ({
  thread_id, project: "jarvis", title, message: true, digest: true, status: "completed",
  waiting_on_owner: false, started_at: now() - 3 * 3600, updated_at: now() - 3 * 3600, ...extra,
});

function serve(threads: object[], close = () => json({ closed: true })) {
  phone.reply((path) => {
    if (path === "/m/api/work") return json({ projects: [{ name: "jarvis" }], threads });
    if (path === "/m/api/work/close") return close();
  });
}

const messages = () => phone.box.querySelector<HTMLElement>(".feed-messages")!;
const rows = () => [...messages().querySelectorAll(".work-row")].map((row) => row.textContent);

it("shows each digest's real age", async () => {
  serve([message("morning", "Morning brief")]);
  await phone.mount();
  expect(rows()[0]).toContain("3 h 0 min ago");
});

it("offers Dismiss on digests only", async () => {
  serve([message("morning", "Morning brief"), message("plain", "Check the build", { digest: false })]);
  await phone.mount();
  const [morning, plain] = [...messages().querySelectorAll<HTMLElement>(".work-row")];
  expect(morning.querySelector("button")?.textContent).toBe("Dismiss");
  expect(plain.querySelector("button")).toBeNull();
});

it("dismissing a digest posts its thread id and removes the row", async () => {
  serve([message("morning", "Morning brief"), message("evening", "Evening wrap-up")]);
  await phone.mount();
  const row = messages().querySelectorAll<HTMLElement>(".work-row")[0];
  await phone.click("Dismiss", row as unknown as HTMLDivElement);
  const [request] = phone.requests("/m/api/work/close");
  expect(JSON.parse(String(request.body))).toEqual({ thread_id: expect.stringMatching(/morning|evening/) });
  expect(request.method).toBe("POST");
  expect(rows()).toHaveLength(1);
});

it("keeps the row and says so when the digest could not be closed", async () => {
  serve([message("morning", "Morning brief")], () => json({ error: "Service Unavailable" }, 503));
  await phone.mount();
  await phone.click("Dismiss", messages() as HTMLDivElement);
  expect(rows()).toHaveLength(1);
  expect(messages().textContent).toContain("Could not dismiss. Try again.");
});

it("the window's Feed panel does not offer Dismiss", async () => {
  const { renderToStaticMarkup } = await import("react-dom/server");
  const { createElement } = await import("react");
  const { FeedMessages } = await import("../src/components/feed/FeedMessages");
  const html = renderToStaticMarkup(createElement(FeedMessages, {
    work: { projects: [], threads: [message("morning", "Morning brief")] },
  }));
  expect(html).toContain("Morning brief");
  expect(html).not.toContain("Dismiss");
});
