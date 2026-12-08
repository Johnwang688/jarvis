import { act, StrictMode, useState } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { BriefCard } from "../src/components/feed/BriefCard";
import type { Brief } from "../src/components/feed/feedApi";

const brief: Brief = {
  id: "fixture", proposal_id: "example:digest", kind: "decision", rank: 1,
  ask: "Review the example?", due: null, why_now: "", recommend: null,
  options: [], default: null, context: [], feedback: [], state: "open",
};
const proposal = {
  kind: "thread.start", level: "L2", why: "Fixture policy", state: "briefed",
  tainted: false, basis: [], action: { tool: "work_start", card: {
    title: "Start a coding thread", rows: [{ label: "Project", value: "example" }],
  } },
};

it.each(["same-commit autofocus", "window blur"] as const)(
  "leaves approval unfocused after %s during the Details load", async (handoff) => {
    let respond!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => { respond = resolve; });
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    vi.stubGlobal("fetch", vi.fn(() => pending));
    const write = vi.fn(async () => true);
    const box = document.body.appendChild(document.createElement("div"));
    const root = createRoot(box);
    const primary = () => box.querySelector<HTMLButtonElement>(".feed-primary")!;
    let dismissControl!: () => void;

    function Fixture() {
      const [showControl, setShowControl] = useState(false);
      dismissControl = () => setShowControl(false);
      return <div onClick={(event) => {
        if (handoff === "same-commit autofocus" && event.target === primary()) setShowControl(true);
      }}>
        <BriefCard brief={brief} busy={false} write={write} setDraft={() => {}} missing={false} />
        {showControl && <button type="button" autoFocus>Temporary control</button>}
      </div>;
    }

    const windowFocused = vi.spyOn(document, "hasFocus");
    try {
      await act(async () => root.render(<StrictMode><Fixture /></StrictMode>));
      primary().focus();
      await act(async () => primary().click());
      expect(primary().textContent).toBe("Loading details…");

      if (handoff === "same-commit autofocus") {
        expect(document.activeElement?.textContent).toBe("Temporary control");
        await act(async () => dismissControl());
      } else {
        // Model Chromium moving focus to the body when the button becomes disabled.
        primary().disabled = false;
        primary().blur();
        primary().disabled = true;
        windowFocused.mockReturnValue(false);
        window.dispatchEvent(new FocusEvent("blur"));
      }
      expect(document.activeElement).toBe(document.body);

      await act(async () => respond(Response.json({ proposal })));
      expect(primary().textContent).toBe("Approve");
      if (handoff === "window blur") {
        windowFocused.mockReturnValue(true);
        window.dispatchEvent(new FocusEvent("focus"));
      }

      expect.soft(box.querySelector("article")!.contains(document.activeElement)).toBe(false);
      await act(async () => document.activeElement!.dispatchEvent(new KeyboardEvent("keydown", {
        key: "a", bubbles: true, cancelable: true,
      })));
      expect(write).not.toHaveBeenCalled();
    } finally {
      act(() => root.unmount());
      box.remove();
      windowFocused.mockRestore();
      vi.unstubAllGlobals();
    }
  },
);
