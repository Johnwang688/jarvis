import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { resetReplies } from "../src/components/work/replyStore";
import { WorkView } from "../src/components/work/WorkView";

it("re-enables a stalled reply after returning to Work and preserves its draft", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.spyOn(document, "hidden", "get").mockReturnValue(false);
  const thread = {
    thread_id: "fixture-stalled", project: "demo", title: "Fixture thread",
    status: "idle", waiting_on_owner: false, started_at: 1, updated_at: 2,
  };
  const work = { projects: [{ name: "demo" }], threads: [thread] };
  const send = vi.fn((signal?: AbortSignal | null) => new Promise<Response>((_resolve, reject) => {
    if (signal?.aborted) reject(signal.reason);
    else signal?.addEventListener("abort", () => reject(signal.reason), { once: true });
  }));
  vi.stubGlobal("fetch", async (path: string, options?: RequestInit) => {
    if (path === "/v3/owner/work/send") return send(options?.signal);
    if (path === "/v3/owner/work/show") return Response.json({
      ...thread, drive: false, pending_requests: 0, provider: "fixture", model: "fixture",
      run_count: 1, settled_at: null, branch: null, messages: [],
    });
    throw new Error(`Unexpected fixture request ${path}`);
  });
  const host = document.body.appendChild(document.createElement("div"));
  const root = createRoot(host);
  const view = <WorkView work={work} filter="all" onFilterChange={() => {}} />;
  const textarea = () => host.querySelector<HTMLTextAreaElement>('textarea[name="reply"]')!;
  const button = () => host.querySelector<HTMLButtonElement>(".work-reply button[type=submit]")!;
  const draft = "Run the fixture checks.";

  try {
    await act(async () => root.render(view));
    act(() => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(textarea(), draft);
      textarea().dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => button().click());
    expect(send).toHaveBeenCalledTimes(1);
    expect(button().disabled).toBe(true);

    act(() => root.render(null));
    await act(async () => root.render(view));
    expect(textarea().value).toBe(draft);
    expect(button().disabled).toBe(true);

    await act(async () => { await vi.advanceTimersByTimeAsync(5 * 60_000); });
    expect(textarea().value).toBe(draft);
    expect(button().disabled, "Send remains locked five minutes after the request stalled").toBe(false);
  } finally {
    act(() => root.unmount());
    resetReplies();
    host.remove();
    sessionStorage.removeItem("hud3.thread");
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  }
});
