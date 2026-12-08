import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import type { Brief } from "../src/components/feed/feedApi";

const brief: Brief = {
  id: "fixture", proposal_id: "example:digest", kind: "decision", rank: 1,
  ask: "Review the example?", due: null, why_now: "The example is ready.",
  recommend: null, options: [], default: null, context: [], feedback: [], state: "open",
};
const proposal = {
  kind: "thread.start", level: "L2", why: "Fixture policy", state: "briefed",
  tainted: false, basis: [], action: { tool: "work_start", card: {
    title: "Start a coding thread", rows: [{ label: "Project", value: "example" }],
  } },
};

it.each([
  ["window", false],
  ["phone", true],
] as const)("does not reclaim focus on %s after the focused Chat control disappears", async (surface, retry) => {
  vi.resetModules();
  const { setSurface } = await import("../src/api");
  const { BriefCard } = await import("../src/components/feed/BriefCard");
  const { ChatPanel } = await import("../src/components/chat/ChatPanel");
  setSurface(surface);

  let resolveDetails!: (response: Response) => void;
  const details = new Promise<Response>((resolve) => { resolveDetails = resolve; });
  let firstRead = true;
  vi.useFakeTimers();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("fetch", vi.fn(async (path: string) => {
    if (path.endsWith("/proposal")) {
      if (retry && firstRead) {
        firstRead = false;
        return new Response(null, { status: 503 });
      }
      return details;
    }
    if (path.endsWith("/chat")) return Response.json({
      state: "running", session_id: "fixture", seq: 0, history: [], draft: "", tools: [],
    });
    if (path.endsWith("/chat/events")) return Response.json({ state: "idle", seq: 0, gap: false, events: [] });
    throw new Error("Unexpected fixture request");
  }));
  const box = document.body.appendChild(document.createElement("div"));
  const root = createRoot(box);
  const write = vi.fn(async () => true);
  const primary = () => box.querySelector<HTMLButtonElement>(".feed-primary")!;
  const focusAndClick = (button: HTMLButtonElement) => act(async () => {
    button.focus();
    button.click();
  });

  try {
    await act(async () => root.render(<>
      <BriefCard brief={brief} busy={false} write={write} setDraft={() => {}}
        missing={false} compact={surface === "phone"} />
      <ChatPanel />
    </>));
    if (surface === "phone") await focusAndClick(box.querySelector<HTMLButtonElement>(".feed-toggle")!);
    expect(primary().textContent).toBe("Show details");
    await focusAndClick(primary());
    if (retry) {
      expect(primary().textContent).toBe("Retry details");
      await focusAndClick(primary());
    }
    expect(primary().textContent).toBe("Loading details…");

    const stop = box.querySelector<HTMLButtonElement>(".chat-working button")!;
    stop.focus();
    expect(document.activeElement).toBe(stop);
    await act(async () => { await vi.advanceTimersByTimeAsync(700); });
    expect(stop.isConnected).toBe(false);
    expect(document.activeElement).toBe(document.body);

    await act(async () => resolveDetails(Response.json({ proposal })));
    expect(primary().textContent).toBe("Approve");
    expect.soft(box.querySelector("article")!.contains(document.activeElement)).toBe(false);
    await act(async () => document.activeElement!.dispatchEvent(new KeyboardEvent("keydown", {
      key: "a", bubbles: true, cancelable: true,
    })));
    expect(write).not.toHaveBeenCalled();
  } finally {
    act(() => root.unmount());
    box.remove();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  }
});
