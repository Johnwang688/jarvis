import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { BriefCard } from "../src/components/feed/BriefCard";
import type { Brief } from "../src/components/feed/feedApi";

it("leaves focus in the chat composer if the owner moves there while Details loads", async () => {
  const brief: Brief = {
    id: "fixture", proposal_id: "example:digest", kind: "decision", rank: 1, ask: "Review the example?",
    due: null, why_now: "The example is ready.", recommend: null, options: [], default: null,
    context: [], feedback: [], state: "open",
  };
  let respond!: (value: Response) => void;
  const pending = new Promise<Response>((resolve) => { respond = resolve; });
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("fetch", vi.fn(() => pending));
  const box = document.body.appendChild(document.createElement("div"));
  const root = createRoot(box);
  const write = vi.fn(async () => true);
  const action = () => box.querySelector<HTMLButtonElement>(".feed-actions .feed-primary")!;
  try {
    await act(async () => root.render(<>
      <BriefCard brief={brief} busy={false} write={write} setDraft={() => {}} missing={false} />
      <textarea aria-label="Chat message" />
    </>));
    expect(action().textContent).toBe("Show details");
    action().focus();
    await act(async () => action().click());
    expect(action().disabled).toBe(true);
    const composer = box.querySelector("textarea")!;
    composer.focus();
    expect(document.activeElement).toBe(composer);
    await act(async () => respond(Response.json({ proposal: {
      kind: "thread.start", level: "L2", why: "Fixture policy", state: "briefed", tainted: false, basis: [],
      action: { tool: "work_start", card: {
        title: "Start a coding thread", rows: [{ label: "Project", value: "example" }],
      } },
    } })));
    expect(action().textContent).toBe("Approve");
    await act(async () => document.activeElement!.dispatchEvent(new KeyboardEvent("keydown", {
      key: "a", bubbles: true, cancelable: true,
    })));
    expect.soft(document.activeElement === composer).toBe(true);
    expect(write).not.toHaveBeenCalled();
  } finally {
    act(() => root.unmount());
    box.remove();
    vi.unstubAllGlobals();
  }
});
