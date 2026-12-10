import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import App from "../src/App";

it("preserves focus the owner moves to the chat after closing a thread", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.useFakeTimers();
  sessionStorage.clear();
  vi.spyOn(document, "hidden", "get").mockReturnValue(false);
  const thread = {
    thread_id: "fixture-thread", project: "demo", title: "Fixture thread",
    status: "running", waiting_on_owner: false, started_at: 1, updated_at: 2,
  };
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url === "/v3/owner/work") {
      return Response.json({ projects: [{ name: "demo" }], threads: [thread] });
    }
    if (url === "/v3/owner/work/show") {
      return Response.json({
        ...thread, drive: false, pending_requests: 0, provider: "fixture", model: "fixture",
        run_count: 1, settled_at: null, branch: null, messages: [],
      });
    }
    if (url === "/v3/owner/chat") {
      return Response.json({
        state: "idle", session_id: "fixture-chat", seq: 0, draft: "",
        tools: [], history: [], approvals: 0,
      });
    }
    return Response.json({});
  }));
  const host = document.body.appendChild(document.createElement("div"));
  const root = createRoot(host);

  try {
    await act(async () => root.render(<App />));
    const row = host.querySelector<HTMLButtonElement>("[data-thread-id]")!;
    await act(async () => row.click());
    const close = host.querySelector<HTMLButtonElement>('[aria-label="Close thread"]')!;
    await act(async () => {
      close.focus();
      close.click();
    });
    expect(close.isConnected).toBe(false);

    const composer = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="Message"]')!;
    act(() => composer.focus());
    expect(document.activeElement).toBe(composer);
    await act(async () => { await vi.advanceTimersByTimeAsync(20); });
    expect(document.activeElement).toBe(composer);
  } finally {
    act(() => root.unmount());
    host.remove();
    sessionStorage.clear();
    vi.restoreAllMocks();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  }
});
