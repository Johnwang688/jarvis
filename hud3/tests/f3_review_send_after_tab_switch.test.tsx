import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import App from "../src/App";

it("allows just one in-flight reply to a thread across shell tab changes", async () => {
  const thread = {
    thread_id: "fixture-thread", project: "demo", title: "Fixture thread",
    status: "running", waiting_on_owner: false, started_at: 1, updated_at: 2,
  };
  const send = vi.fn(() => new Promise<Response>(() => {}));
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.spyOn(document, "hidden", "get").mockReturnValue(false);
  sessionStorage.clear();
  vi.stubGlobal("fetch", async (path: string) => {
    if (path === "/v3/owner/work/send") return send();
    if (path === "/v3/owner/work") return Response.json({ projects: [{ name: "demo" }], threads: [thread] });
    if (path === "/v3/owner/work/show") return Response.json({
      ...thread, drive: false, pending_requests: 0, provider: "fixture", model: "fixture",
      run_count: 1, settled_at: null, branch: null, messages: [],
    });
    return Response.json({ error: "Fixture route unavailable" }, { status: 503 });
  });
  const host = document.body.appendChild(document.createElement("div"));
  const root = createRoot(host);
  const tab = (name: string) => [...host.querySelectorAll<HTMLButtonElement>('[role="tab"]')]
    .find((button) => button.textContent === name)!;
  const typeAndSend = async () => {
    const reply = host.querySelector<HTMLTextAreaElement>('textarea[name="reply"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(reply, "Run the checks.");
      reply.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => host.querySelector<HTMLButtonElement>("[data-detail] button[type=submit]")!.click());
  };

  const openRow = async () => {
    await vi.waitFor(() => expect(host.querySelector('[data-thread-id="fixture-thread"]')).not.toBeNull());
    await act(async () => host.querySelector<HTMLButtonElement>('[data-thread-id="fixture-thread"]')!.click());
    await vi.waitFor(() => expect(host.querySelector('textarea[name="reply"]')).not.toBeNull());
  };

  try {
    await act(async () => root.render(<App />));
    await openRow();
    await typeAndSend();
    expect(send).toHaveBeenCalledTimes(1);

    // The opened thread lives in the centre, so a tab change leaves it open.
    await act(async () => tab("Cron").click());
    expect(host.querySelector("[data-detail]")).not.toBeNull();
    // Closing and reopening it remounts the panel; the send lock still holds.
    await act(async () => host.querySelector<HTMLButtonElement>('[aria-label="Close thread"]')!.click());
    expect(host.querySelector("[data-detail]")).toBeNull();
    await act(async () => tab("Work").click());
    await openRow();
    await typeAndSend();
    expect(send).toHaveBeenCalledTimes(1);
  } finally {
    act(() => root.unmount());
    host.remove();
    sessionStorage.clear();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});
