import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { BriefCard } from "../src/components/feed/BriefCard";
import type { Brief } from "../src/components/feed/feedApi";

const brief: Brief = {
  id: "fixture", proposal_id: "example:digest", kind: "decision", rank: 1, ask: "Review the example?",
  due: null, why_now: "The example is ready.", recommend: null, options: [], default: null,
  context: [], feedback: [], state: "open",
};
const proposal = {
  kind: "thread.start", level: "L2", why: "Fixture policy", state: "briefed", tainted: false, basis: [],
  action: { tool: "work_start", card: { title: "Start a coding thread", rows: [{ label: "Project", value: "example" }] } },
};

// While Details load, Chrome blurs the now-disabled button to the page (no focusin); a press
// elsewhere on the page also leaves focus on the page. Only the first may pull focus back.
it.each([
  ["the button is blurred as it turns disabled", false, true],
  ["the owner presses outside the card", true, false],
] as const)("when %s, Details focus follows only the owner's own wait", async (_name, pressOutside, reclaims) => {
  let respond!: (value: Response) => void;
  const pending = new Promise<Response>((resolve) => { respond = resolve; });
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("fetch", vi.fn(() => pending));
  const box = document.body.appendChild(document.createElement("div"));
  const outside = document.body.appendChild(document.createElement("p"));
  const root = createRoot(box);
  const write = vi.fn(async () => true);
  const action = () => box.querySelector<HTMLButtonElement>(".feed-actions .feed-primary")!;
  try {
    await act(async () => root.render(
      <BriefCard brief={brief} busy={false} write={write} setDraft={() => {}} missing={false} />,
    ));
    action().focus();
    await act(async () => action().click());
    expect(action().disabled).toBe(true);
    // jsdom will not blur a disabled button, so lift the attribute for the blur as Chrome would.
    action().disabled = false;
    action().blur();
    action().disabled = true;
    if (pressOutside) outside.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
    expect(document.activeElement).toBe(document.body);
    await act(async () => respond(Response.json({ proposal })));
    expect(action().textContent).toBe("Approve");
    const summary = box.querySelector("summary");
    expect(document.activeElement === summary).toBe(reclaims);
    if (!reclaims) {
      await act(async () => document.activeElement!.dispatchEvent(new KeyboardEvent("keydown", {
        key: "a", bubbles: true, cancelable: true,
      })));
      expect(write).not.toHaveBeenCalled();
    }
  } finally {
    act(() => root.unmount());
    box.remove();
    outside.remove();
    vi.unstubAllGlobals();
  }
});
