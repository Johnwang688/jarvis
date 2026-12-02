import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { ReplyBox } from "../src/components/work/ReplyBox";

it("disables Send for a reply containing only Unicode whitespace", () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    act(() => root.render(<ReplyBox text={"\u0085"} sending={false} onChange={() => {}} onSend={() => {}} />));
    expect(host.querySelector("button")!.disabled).toBe(true);
  } finally {
    act(() => root.unmount());
    vi.unstubAllGlobals();
  }
});
