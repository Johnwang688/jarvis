import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { resetReplies } from "../src/components/work/replyStore";
import { WorkView } from "../src/components/work/WorkView";

it("does not resend a timed-out reply from the same held Enter key", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.spyOn(document, "hidden", "get").mockReturnValue(false);
  const thread = {
    thread_id: "fixture-held-enter", project: "demo", title: "Fixture thread",
    status: "idle", waiting_on_owner: false, started_at: 1, updated_at: 2,
  };
  const send = vi.fn((signal: AbortSignal) => new Promise<Response>((_resolve, reject) => {
    signal.addEventListener("abort", () => reject(signal.reason), { once: true });
  }));
  vi.stubGlobal("fetch", async (path: string, options: RequestInit) => {
    if (path === "/v3/owner/work/send") return send(options.signal!);
    if (path === "/v3/owner/work/show") return Response.json({
      ...thread, pending_requests: 0, provider: "fixture", model: "fixture",
      run_count: 1, settled_at: null, branch: null, drive: false, messages: [],
    });
    throw new Error(`Unexpected fixture request ${path}`);
  });
  const host = document.body.appendChild(document.createElement("div"));
  const root = createRoot(host);
  const draft = "Run the fixture checks.";
  const notice = "No answer from T3. Check the thread before sending again.";

  try {
    await act(async () => root.render(<WorkView
      work={{ projects: [{ name: "demo" }], threads: [thread] }}
      filter="all" onFilterChange={() => {}}
    />));
    const reply = host.querySelector<HTMLTextAreaElement>('textarea[name="reply"]')!;
    const pressEnter = (repeat: boolean) => reply.dispatchEvent(new KeyboardEvent("keydown", {
      key: "Enter", repeat, bubbles: true, cancelable: true,
    }));
    act(() => {
      reply.focus();
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(reply, draft);
      reply.dispatchEvent(new Event("input", { bubbles: true }));
    });
    act(() => { pressEnter(false); });
    await act(async () => { await vi.advanceTimersByTimeAsync(29_999); });
    act(() => { pressEnter(true); });
    expect(send).toHaveBeenCalledTimes(1);
    expect(send.mock.calls[0][0].aborted).toBe(false);

    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(send.mock.calls[0][0].aborted).toBe(true);
    expect(reply.value).toBe(draft);
    expect(host.textContent).toContain(notice);

    act(() => { pressEnter(true); });
    expect(send, "The same held Enter key submitted the reply again").toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain(notice);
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
