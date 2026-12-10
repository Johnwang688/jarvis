import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import type { Brief, ProposalDetails } from "../src/components/feed/feedApi";

const brief: Brief = {
  id: "fixture-brief", proposal_id: "fixture-proposal:fixture-hash", kind: "decision", rank: 1,
  ask: "Review the fixture?", due: null, why_now: "", recommend: null, options: [],
  default: { action: "none", at: null }, context: [], feedback: [], state: "open",
};
const proposal: ProposalDetails = {
  kind: "thread.start", level: "L2", why: "Fixture policy", state: "briefed",
  tainted: false, basis: [], action: { tool: "work_start", card: {
    title: "Start a fixture thread", rows: [{ label: "Project", value: "example.invalid" }],
  } },
};

it.each([
  ["window", "cached", "a"],
  ["window", "cached", "Enter"],
  ["window", "cached", " "],
  ["window", "pending", "a"],
  ["phone", "retry", "a"],
] as const)("blocks a stray key after opening %s Details (%s, %j)", async (surface, path, key) => {
  vi.resetModules();
  const { setSurface } = await import("../src/api");
  const { BriefCard } = await import("../src/components/feed/BriefCard");
  setSurface(surface);

  let respond!: (response: Response) => void;
  const pending = new Promise<Response>((resolve) => { respond = resolve; });
  const read = vi.fn<() => Promise<Response>>().mockReturnValue(pending);
  if (path === "retry") read.mockResolvedValueOnce(new Response(null, { status: 503 }));
  const expectedPath = surface === "phone" ? "/m/api/proposal" : "/v3/owner/proposal";
  vi.stubGlobal("fetch", (url: string) => {
    if (url !== expectedPath) throw new Error(`Unexpected fixture request: ${url}`);
    return read();
  });
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const write = vi.fn(async () => true);
  const box = document.body.appendChild(document.createElement("div"));
  const root = createRoot(box);
  const primary = () => box.querySelector<HTMLButtonElement>(".feed-actions .feed-primary")!;
  const click = (element: HTMLElement) => act(async () => element.click());
  const finish = () => act(async () => respond(Response.json({ proposal })));

  try {
    await act(async () => root.render(
      <BriefCard brief={brief} busy={false} write={write} setDraft={() => {}}
        missing={false} compact={surface === "phone"} />,
    ));
    if (surface === "phone") await click(box.querySelector<HTMLButtonElement>(".feed-toggle")!);
    if (path !== "pending") {
      await click(primary());
      if (path === "cached") {
        await finish();
        await click(box.querySelector<HTMLElement>(".feed-proposal summary")!);
      }
    }

    const detailsButton = primary();
    expect(detailsButton.textContent).toBe(path === "retry" ? "Retry details" : "Show details");
    detailsButton.focus();
    expect(document.activeElement).toBe(detailsButton);
    await click(detailsButton);
    if (path !== "cached") {
      expect(primary().textContent).toBe("Loading details…");
      expect(primary().disabled).toBe(true);
      // jsdom models a browser that retains focus on a disabled button.
      await finish();
    }
    expect(primary().textContent).toBe("Approve");
    expect(read).toHaveBeenCalledTimes(path === "retry" ? 2 : 1);
    expect(write).not.toHaveBeenCalled();

    await act(async () => {
      const target = document.activeElement!;
      const event = new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true });
      const pressed = target.dispatchEvent(event);
      const released = key !== " " || target.dispatchEvent(new KeyboardEvent("keyup", {
        key, bubbles: true, cancelable: true,
      }));
      // jsdom omits the native button click synthesized by Enter or Space.
      if (key !== "a" && pressed && released && target instanceof HTMLButtonElement
        && document.activeElement === target) target.click();
    });
    expect(write).not.toHaveBeenCalled();
  } finally {
    act(() => root.unmount());
    box.remove();
    vi.unstubAllGlobals();
  }
});
